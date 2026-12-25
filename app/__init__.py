import csv
import hmac
import io
import json
import logging
import os
import threading
import time
import zipfile
from dataclasses import asdict, replace
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from flask import (Flask, Response, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

from itsdangerous import BadSignature, URLSafeTimedSerializer
from flask.sessions import SecureCookieSessionInterface
from werkzeug.middleware.proxy_fix import ProxyFix

from . import alerts, backup, calendar_feed, db, grammar, live, notify, offwork, parts, pdf, pdf_v2, places, points, sample, service, settings
from . import ai, auth, webpush, equipment, invoice_request, kits, late, logs, mailer, message_v2, photos, receipt_inbox, receipts, summary, vendors
from . import status as app_status
from . import report as reports
from .config import Config
from .geo import haversine_m
from .places import PlacesError, UsageCounter, known, ranking
from . import recorder as recorder_mod
from .recorder import RecorderClient


TEXT_SEARCH_FALLOFF_M = 50000  # free-text hits: nearer-to-stop still ranks first



FILE_TOKEN_S = 600       # a download link made for Safari works for 10 minutes
FILE_PATHS = ("/api/export.", "/api/debug/", "/api/parts/template.csv", "/api/parts/export.csv", "/api/tools/export.csv",
              "/api/tools/template.csv", "/api/places/export.csv", "/settings/log")
# (backups are not on this list: a leaked link must never hand out the whole database)
OPEN_ENDPOINTS = ("health", "login", "logout", "static", "manifest", "forgot", "reset_password", "service_worker")
# Only JobHub's own script files and the map library run: text that slipped into a page as HTML cannot run script
CSP = ("script-src 'self' https://unpkg.com/leaflet@1.9.4/; object-src 'none'; frame-ancestors 'self'; "
       "base-uri 'self'; form-action 'self'")
SESSION_DAYS = 30        # stay signed in this long after the last visit (the Home Screen app would otherwise ask daily)

class _Sessions(SecureCookieSessionInterface):
    """The sign-in cookie is marked Secure when the visitor came over https (the tunnel), so it is never sent over plain
    http; on the home network (http) it still works."""
    def get_cookie_secure(self, app):
        return request.is_secure

    def save_session(self, app, session, response):
        if request.path in app_status.PATHS:          # monitors neither use nor renew a sign-in
            return
        super().save_session(app, session, response)


def create_app(cfg=None, client=None, provider=None, start_background=None):
    base = cfg or Config.from_env()
    client_given = client is not None
    if client is None:
        if os.environ.get("SAMPLE_DATA") == "1":
            client = sample.ListRecorder(
                sample.normal_day("2026-11-18") + sample.short_stop_day("2026-11-17"))
        else:
            client = RecorderClient(base, resolve=lambda: eff())
    app = Flask(__name__)
    inner_wsgi = app.wsgi_app

    def method_override(environ, start_response):
        """POST + X-Method-Override: DELETE/PUT/PATCH is handled as that method. The pages send deletes this way because
        some routers' intrusion prevention blocks a device for minutes after an HTTP DELETE."""
        if environ.get("REQUEST_METHOD") == "POST":
            m = (environ.get("HTTP_X_METHOD_OVERRIDE") or "").upper()
            if m in ("DELETE", "PUT", "PATCH"):
                environ["REQUEST_METHOD"] = m
        return inner_wsgi(environ, start_response)
    # Behind the Cloudflare tunnel: X-Forwarded-Proto says the visitor used https (for the Secure cookie)
    app.wsgi_app = ProxyFix(method_override, x_for=0, x_proto=1, x_host=0)
    app.session_interface = _Sessions()
    tz = ZoneInfo(base.app_tz)
    app.jinja_env.filters["slug"] = settings.slug
    app.jinja_env.filters["split_help"] = settings.split_help
    app.jinja_env.filters["ts_local"] = lambda t: datetime.fromtimestamp(t, tz).strftime("%b %-d, %-I:%M %p")
    app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_NAME="jobhub_session", PERMANENT_SESSION_LIFETIME=SESSION_DAYS * 86400,
                      MAX_CONTENT_LENGTH=4 * 1024 * 1024,
                      SEND_FILE_MAX_AGE_DEFAULT=0)   # browsers re-check the page scripts, so an update is used at once

    def eff():
        """Env defaults with Settings-page overrides applied (read per request)."""
        conn = db.connect(base.data_dir)
        try:
            return settings.effective(base, conn)
        finally:
            conn.close()

    conn0 = db.connect(base.data_dir)
    app.secret_key = settings.secret_key(conn0)
    cfg0 = settings.effective(base, conn0)
    log = logs.setup(cfg0.log_level)
    try:
        n_stops = conn0.execute("SELECT COUNT(*) FROM stops").fetchone()[0]
        n_parts = conn0.execute("SELECT COUNT(*) FROM parts WHERE active=1").fetchone()[0]
        n_places = conn0.execute("SELECT COUNT(*) FROM known_sites").fetchone()[0]
        on = [name for name, v in (("recorder", cfg0.recorder_url), ("email", mailer.enabled(cfg0)),
                                    ("calendar feed", cfg0.calendar_url), ("calendar invites", cfg0.calendar_invites == "on"),
                                    ("pushover", cfg0.pushover_token), ("AI", cfg0.anthropic_key),
                                    ("receipts", cfg0.receipt_reader != "off")) if v]
        log.info("JobHub started: timezone %s, %d stops, %d parts, %d places; on: %s; log detail %s",
                 base.app_tz, n_stops, n_parts, n_places, ", ".join(on) or "nothing extra", cfg0.log_level)
    except Exception as e:
        log.warning("start-up summary failed: %s", type(e).__name__)
    conn0.close()
    reqlog = logs.get("http")
    clog = logs.get("page")

    @app.context_processor
    def _log_level():
        try:
            return {"jobhub_log_level": eff().log_level}
        except Exception:
            return {"jobhub_log_level": "info"}

    @app.post("/api/client-log")
    def client_log():
        """Errors and (with Log detail = debug) steps reported by the page on the phone."""
        b = request.get_json(silent=True, force=True) or {}
        lvl = str(b.get("level") or "info").lower()
        msg = str(b.get("msg") or "")[:300].replace("\n", " ")
        where = str(b.get("page") or "")[:80].split("?")[0]
        {"error": clog.error, "warning": clog.warning, "debug": clog.debug}.get(lvl, clog.info)("%s | %s", where, msg)
        return ("", 204)

    @app.before_request
    def _t0():
        request.environ["jobhub.t0"] = time.monotonic()
        logs.request_started(request.method, request.path)

    @app.teardown_request
    def _t_end(exc=None):
        logs.request_ended()

    @app.after_request
    def _logreq(resp):
        # path only (never the query string: it can hold coordinates); no static files or health checks
        if request.endpoint not in ("static", "health", "manifest"):
            ms = (time.monotonic() - request.environ.get("jobhub.t0", time.monotonic())) * 1000
            lvl = reqlog.warning if resp.status_code >= 500 or ms > 5000 else (
                reqlog.debug if request.endpoint == "client_log" else reqlog.info)
            if request.path in app_status.PATHS:       # asked every minute, and 503 is an answer there
                lvl = reqlog.debug
            lvl("%s %s %s %.0fms %sB", request.method, request.path, resp.status_code, ms,
                resp.calculate_content_length() if not resp.is_streamed else "?")
        return resp

    @app.errorhandler(Exception)
    def _crash(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        if isinstance(e, csv.Error):
            return jsonify(error="That CSV file could not be read. Save it again as CSV (UTF-8) and retry."), 400
        code = logs.ref()
        logs.get("error").exception("error %s on %s %s", code, request.method, request.path)
        msg = f"Something went wrong (error {code}). The details are in the JobHub log (Settings → Log and backups)."
        if request.path.startswith("/api/") or request.method != "GET":
            return jsonify(error=msg), 500
        return Response(f"<p style='font:16px sans-serif;padding:16px'>{msg}</p>", status=500, mimetype="text/html")

    throttle = auth.Throttle()
    app.extensions["jobhub_throttle"] = throttle
    seclog = logs.get("security")

    def _db():
        return db.connect(base.data_dir)

    def _same_site():
        """A change (POST etc.) must come from JobHub's own pages. Browsers always send Origin (or Referer) on those;
        a request without either is not from a browser page and still needs the sign-in cookie."""
        src = request.headers.get("Origin")
        if not src or src == "null":
            src = request.headers.get("Referer") or (src or "")
        if not src:
            return True
        if src == "null":
            return False
        host = urlsplit(src).netloc.lower()
        ok = {request.host.lower()}
        if request.headers.get("X-Forwarded-Host"):
            ok.add(request.headers["X-Forwarded-Host"].split(",")[0].strip().lower())
        app_url = eff().app_url
        if app_url:
            ok.add(urlsplit(app_url).netloc.lower())
        return host in ok

    def _signed_in(conn):
        """The signed-in user row, True (old APP_PASSWORD sign-in, before an account exists), or None."""
        uid = session.get("uid")
        if uid:
            u = auth.get(conn, uid)
            if u and session.get("gen") == u["session_gen"]:
                return u
            session.clear()
            return None
        if session.get("auth") == 1 and base.app_password and not auth.has_users(conn):
            return True
        return None

    @app.before_request
    def gate():
        if request.path in app_status.PATHS:   # no sign-in: /healthz says ok or down, /api/status checks its own token
            if request.method != "GET":
                return jsonify(error="method not allowed"), 405, {"Allow": "GET"}
            return None
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_site():
            seclog.warning("refused a %s to %s from another site", request.method, request.path)
            return jsonify(error="This request came from another website, so it was refused."), 403
        if request.endpoint in OPEN_ENDPOINTS:
            return None
        conn = _db()
        try:
            users = auth.has_users(conn)
            if not users and not base.app_password:
                if auth.via_tunnel(request.headers):     # never open to the internet without a login
                    return Response("<p style='font:16px sans-serif;padding:16px'>JobHub has no login yet. Create it "
                                    "on your home network first (Settings → Account), then use this address.</p>",
                                    status=403, mimetype="text/html")
                return None                              # home network, no login set up (first install)
            if _signed_in(conn):
                return None
        finally:
            conn.close()
        if request.method == "GET" and request.args.get("ft") and request.path.startswith(FILE_PATHS):
            if _file_link_ok():      # a short-lived download link (Home Screen app -> Safari, which has no login cookie)
                return None
        if request.path.startswith("/api/") or request.method != "GET":
            return jsonify(error="login required"), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?") if request.query_string else request.path))

    def _file_key(path, args):
        """What a download link is for: the path and its choices (ft = the token, inline only says show or save)."""
        return [path, sorted([k, v] for k, v in args if k not in ("ft", "inline"))]

    def _file_link_ok():
        try:
            t = URLSafeTimedSerializer(app.secret_key, salt="file").loads(request.args["ft"], max_age=FILE_TOKEN_S)
            if t["file"] != _file_key(request.path, request.args.items(multi=True)):
                return False
        except (BadSignature, KeyError, TypeError):
            return False
        conn = _db()
        try:                         # signing out everywhere or a new password ends the links too
            if t["uid"] is None:
                return not auth.has_users(conn)
            u = auth.get(conn, t["uid"])
            return bool(u) and u["session_gen"] == t["gen"]
        finally:
            conn.close()

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=(self)")
        # Nothing behind the sign-in is kept by a browser or a proxy (Cloudflare caches .pdf and .csv by default).
        # Photos say "private" themselves, so the phone may keep those.
        if (request.endpoint not in ("static", "manifest", "service_worker")
                and "private" not in resp.headers.get("Cache-Control", "")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/api/file-token")
    def file_token():
        """For share.js: lets one download open in Safari for a few minutes. Body: {url: "/api/export.pdf?from=…"}."""
        b = request.get_json(silent=True)
        u = urlsplit(str(b.get("url") or "") if isinstance(b, dict) else "")
        if u.scheme or u.netloc or not u.path.startswith(FILE_PATHS):
            return jsonify(error="No download link is available for that."), 400
        claim = {"file": _file_key(u.path, parse_qsl(u.query, keep_blank_values=True)),
                 "uid": session.get("uid"), "gen": session.get("gen")}
        return jsonify(token=URLSafeTimedSerializer(app.secret_key, salt="file").dumps(claim), ttl=FILE_TOKEN_S)

    def _safe_next(nxt):
        # isprintable: browsers drop tabs and line breaks, which would turn "/<tab>/host" into "//host"
        ok = nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and nxt.isprintable()
        return nxt if ok else "/"

    def _start_session(u):
        session.clear()                                   # a fresh cookie at every sign-in
        session.permanent = True
        session["uid"], session["gen"] = u["id"], u["session_gen"]

    def _alert(text):
        """Generic Pushover note (no names, no places)."""
        try:
            cfg = eff()
            if notify.configured(cfg):
                notify.send(cfg, "JobHub", text, 0, cfg.app_url or None)
        except Exception as e:
            seclog.warning("security alert not sent (%s)", type(e).__name__)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        conn = _db()
        try:
            users = auth.has_users(conn)
        finally:
            conn.close()
        legacy = not users and bool(base.app_password)
        if not users and not legacy:
            return redirect(url_for("account_page"))
        err, status, username = None, 200, ""
        msg = {"reset": "Your password was changed. Sign in with the new one.",
               "out": "You are signed out."}.get(request.args.get("m", ""))
        if request.method == "POST":
            username = request.form.get("username", "").strip()[:80]
            pw = request.form.get("password", "")
            ip = auth.client_ip(request.headers, request.remote_addr)
            wait = throttle.wait_s(ip, username, home=auth.at_home(request.headers, request.remote_addr))
            if wait:
                err, status = f"Too many wrong tries. Try again in {max(1, round(wait / 60))} min.", 429
            else:
                conn = _db()
                try:
                    u = auth.verify(conn, username, pw) if users else None
                    if legacy and hmac.compare_digest(pw.encode(), base.app_password.encode()):
                        session.clear()
                        session.permanent = True
                        session["auth"] = 1
                        return redirect(_safe_next(request.args.get("next")))
                    if u:
                        throttle.succeeded(ip)
                        auth.touch_login(conn, u["id"])
                        _start_session(u)
                        seclog.info("signed in")
                        return redirect(_safe_next(request.args.get("next")))
                finally:
                    conn.close()
                seclog.warning("wrong sign-in attempt")
                if throttle.failed(ip, username):
                    seclog.warning("sign-in paused for 15 minutes after repeated wrong attempts")
                    _alert("Several wrong JobHub sign-in attempts. Sign-in is paused for 15 minutes.")
                err, status = ("Wrong password." if legacy else "Wrong username or password."), 401
        return render_template("login.html", error=err, message=msg, legacy=legacy, username=username,
                               can_reset=users), status

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login", m="out"))

    def _reset_base():
        """The address a reset link points to: App address, else the one used to open JobHub if that is a home network
        address. Never another Host header: anyone can send one, and the link carries the reset token."""
        cfg = eff()
        if cfg.app_url:
            return cfg.app_url.rstrip("/")
        if auth.at_home(request.headers, request.remote_addr) and auth.is_home_host(request.host):
            return request.host_url.rstrip("/")
        return None

    @app.route("/forgot", methods=["GET", "POST"])
    def forgot():
        """Password reset by email: always the same answer, so it never tells whether an account exists."""
        sent = False
        if request.method == "POST":
            sent = True
            who = request.form.get("who", "").strip()[:120]
            ip = auth.client_ip(request.headers, request.remote_addr)
            conn = _db()
            try:
                u = auth.find(conn, who)
                base_url = _reset_base()
                if u and u["email"] and not base_url:
                    seclog.warning("password reset email not sent: set Settings → Address and access → App address")
                elif u and u["email"] and throttle.reset_allowed(ip, u["id"]):
                    cfg = eff()
                    token = auth.new_reset(conn, u["id"])
                    link = f"{base_url}/reset/{token}"
                    try:
                        msg = mailer._message(cfg, "JobHub password reset", auth.reset_email(u["username"], link))
                        msg.replace_header("To", u["email"])
                        mailer.send(cfg, msg)
                        seclog.info("password reset email sent")
                    except mailer.MailError as e:
                        seclog.warning("password reset email failed: %s", str(e)[:120])
                elif u and not u["email"]:
                    seclog.warning("password reset asked for an account with no email")
                elif not u:
                    throttle.reset_allowed(ip)              # count it, so guessing names is slow too
            finally:
                conn.close()
        return render_template("forgot.html", sent=sent)

    @app.route("/reset/<token>", methods=["GET", "POST"])
    def reset_password(token):
        conn = _db()
        try:
            u = auth.reset_user(conn, token)
            if not u:
                return render_template("reset.html", bad=True, error=None), 404
            err = None
            if request.method == "POST":
                pw, pw2 = request.form.get("password", ""), request.form.get("password2", "")
                try:
                    auth.check_password_rules(pw, pw2, u["username"])
                    auth.set_password(conn, u["id"], pw)
                    session.clear()
                    seclog.info("password changed with a reset link")
                    _alert("Your JobHub password was changed (reset link).")
                    return redirect(url_for("login", m="reset"))
                except auth.AuthError as e:
                    err = str(e)
            return render_template("reset.html", bad=False, error=err, username=u["username"]), (400 if err else 200)
        finally:
            conn.close()

    # ---- native notifications (Web Push) ---------------------------------------------------------------------------
    @app.get("/sw.js")
    def service_worker():
        """The phone's background script (shows notifications). Served from / so it covers every page."""
        resp = send_file(os.path.join(app.static_folder, "sw.js"), mimetype="text/javascript", max_age=0)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    def _uid():
        return session.get("uid")

    @app.get("/api/push")
    def push_info():
        conn = _db()
        try:
            _, pub = webpush.keys(conn)
            return jsonify(key=pub, devices=[{k: d[k] for k in ("id", "label", "created_ts", "last_ok_ts", "last_error")}
                                             | {"endpoint_tail": d["endpoint"][-12:]} for d in webpush.devices(conn)])
        finally:
            conn.close()

    @app.post("/api/push/subscribe")
    def push_subscribe():
        conn = _db()
        try:
            webpush.subscribe(conn, _uid(), (request.get_json(silent=True) or {}).get("subscription"),
                              request.headers.get("User-Agent", ""))
            logs.get("notify").info("a device turned notifications on")
            return jsonify(ok=True)
        except webpush.PushError as e:
            return jsonify(error=str(e)), 400
        finally:
            conn.close()

    @app.post("/api/push/remove")
    def push_remove():
        b = request.get_json(silent=True) or {}
        conn = _db()
        try:
            if b.get("endpoint"):
                webpush.remove(conn, endpoint=str(b["endpoint"]))
            else:
                webpush.remove(conn, device_id=int(b.get("id") or 0))
            return jsonify(ok=True)
        finally:
            conn.close()

    @app.post("/api/push/test")
    def push_test():
        cfg = eff()
        try:
            n = webpush.send_all(cfg, "JobHub", "Test notification – notifications are working.", 0, "/account")
            ok, msg = True, f"Sent to {n} device{'s' if n != 1 else ''}. It should appear in a few seconds."
        except webpush.PushError as e:
            ok, msg = False, str(e)
        conn = _db()
        try:
            notify.record(conn, "JobHub test (iPhone)", "Test notification", ok, None if ok else msg)
        finally:
            conn.close()
        return jsonify(ok=ok, message=msg)

    @app.route("/account", methods=["GET", "POST"])
    def account_page():
        """Create the first login, or change the password / email, or sign out everywhere."""
        conn = _db()
        try:
            cfg = eff()
            me = _signed_in(conn)
            user = me if me is not None and me is not True else None
            users = auth.has_users(conn)
            if users and not user:
                return redirect(url_for("login", next="/account"))
            msg, err = request.args.get("m", ""), None
            if request.method == "POST":
                action = request.form.get("action", "")
                try:
                    if action == "create" and not users:
                        pw = request.form.get("password", "")
                        auth.check_password_rules(pw, request.form.get("password2", ""),
                                                  request.form.get("username", ""))
                        uid = auth.create(conn, request.form.get("username", ""), pw, request.form.get("email", ""))
                        _start_session(auth.get(conn, uid))
                        seclog.info("account created")
                        return redirect(url_for("account_page", m="created"))
                    if action == "password" and user:
                        if not auth.verify(conn, user["username"], request.form.get("current", "")):
                            raise auth.AuthError("The current password is wrong.")
                        pw = request.form.get("password", "")
                        auth.check_password_rules(pw, request.form.get("password2", ""), user["username"])
                        gen = auth.set_password(conn, user["id"], pw)
                        session["gen"] = gen                     # this device stays signed in, the others are not
                        seclog.info("password changed")
                        _alert("Your JobHub password was changed.")
                        return redirect(url_for("account_page", m="password"))
                    if action == "email" and user:
                        if not auth.verify(conn, user["username"], request.form.get("current", "")):
                            raise auth.AuthError("The current password is wrong.")
                        auth.set_email(conn, user["id"], request.form.get("email", ""))
                        seclog.info("reset email changed")
                        _alert("Your JobHub password reset email was changed.")
                        return redirect(url_for("account_page", m="email"))
                    if action == "everywhere" and user:
                        session["gen"] = auth.sign_out_everywhere(conn, user["id"])
                        seclog.info("signed out on every other device")
                        return redirect(url_for("account_page", m="everywhere"))
                    raise auth.AuthError("Nothing to do.")
                except auth.AuthError as e:
                    err = str(e)
            if user:
                user = auth.get(conn, user["id"])
            return render_template("account.html", user=user, users=users, msg=msg, error=err,
                                   legacy=bool(base.app_password) and not users, form=request.form,
                                   tech_email=cfg.tech_email, mail_ready=bool(cfg.smtp_user and cfg.smtp_password),
                                   app_url=cfg.app_url, min_pw=auth.MIN_PASSWORD,
                                   tunnel=auth.via_tunnel(request.headers)), (400 if err else 200)
        finally:
            conn.close()

    started = time.time()

    @app.get("/health")
    def health():
        # uptime_s lets a restart loop be spotted by polling: it keeps dropping back to 0
        return jsonify(ok=True, uptime_s=int(time.time() - started))

    # For a dashboard and an uptime monitor (app/status.py)
    monitor = app_status.Status(base, lambda cfg: client if client_given else RecorderClient(cfg), started)
    app_status.quiet_access_log()

    @app.get("/healthz")
    def healthz():
        ok = monitor.healthy()
        return jsonify(status="ok" if ok else "down"), 200 if ok else 503

    @app.get("/api/status")
    def api_status():
        if not base.status_token:
            return jsonify(error="not found"), 404
        scheme, _, given = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), base.status_token.encode()):
            return jsonify(error="unauthorized"), 401
        body, code = monitor.report()
        return jsonify(body), code

    @app.get("/")
    def index():
        return render_template("home.html")

    @app.get("/day")
    def day_today():
        today = datetime.now(tz).date().isoformat()
        return render_template("day.html", date=today, tz=base.app_tz)

    @app.get("/day/<date>")
    def day_page(date):
        datetime.fromisoformat(date)  # 400s on junk via ValueError -> 500; fine for v1
        return render_template("day.html", date=date, tz=base.app_tz)

    @app.get("/tools")
    def tools_page():
        return render_template("tools.html")

    # ---- the editable day ---------------------------------------------
    def with_conn(fn, *a, **kw):
        """Run fn(conn, cfg, ...) with effective settings; EditError -> 400."""
        conn = db.connect(base.data_dir)
        try:
            return fn(conn, settings.effective(base, conn), *a, **kw)
        except service.EditError as e:
            return jsonify(error=str(e)), 400
        finally:
            conn.close()

    def check_date(date):
        try:
            datetime.fromisoformat(date)
        except ValueError:
            raise service.EditError("Dates look like 2026-11-18.")

    def fetch_day(conn, cfg, date, refresh=False):
        if not (cfg.recorder_url and cfg.recorder_user and cfg.recorder_device):
            raise service.EditError("Set up the Recorder first: Settings → My phone (OwnTracks) → Find on Recorder.")
        points.load_day(conn, client, cfg, date, refresh=refresh)

    def ensure_day(conn, cfg, date, refresh=False):
        if refresh or not service.is_processed(conn, date):
            fetch_day(conn, cfg, date, refresh=refresh)
        if not service.is_processed(conn, date):
            service.materialize(conn, cfg, date, service.kept_points(conn, cfg, date), cfg)

    def payload(conn, cfg, date, path=False):
        return jsonify(service.day_payload(conn, cfg, date, include_path=path))

    fuel_busy = threading.Lock()    # one background gas-station check at a time

    def fuel_checks(conn, cfg, date):
        """Short unnamed stops: are they at a gas station? (one map lookup per stop, a few per call). With the real
        map service this runs in the background, so a slow or dead Overpass server never holds up the day page
        (it did: 14 to 25 s per load, 2026-12-01); the hint shows on the page's next refresh."""
        if provider is None and client_given:
            return                  # tests and sample data: no real map lookups
        if provider is not None:    # tests with a fake provider: inline, so they can check the result
            prov = provider.get("osm") if isinstance(provider, dict) else provider
            try:
                service.check_fuel_stops(conn, date, prov.search_nearby)
            except Exception:
                pass
            return
        if not service.fuel_checks_pending(conn, date) or not fuel_busy.acquire(blocking=False):
            return

        def run():
            c = db.connect(base.data_dir)
            try:
                service.check_fuel_stops(c, date, places.get_provider(cfg, "osm").search_nearby)
            except Exception as e:  # a hint only: never in the way of the day page
                logging.getLogger("jobhub.places").warning("gas station check failed: %s", type(e).__name__)
            finally:
                c.close()
                fuel_busy.release()
        threading.Thread(target=run, daemon=True, name="jobhub-fuel-check").start()

    @app.get("/api/day/<date>")
    def day_api(date):
        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            fuel_checks(conn, cfg, date)
            return payload(conn, cfg, date, path=True)
        return with_conn(go)

    # ---- export (PDF + JSON report) -------------------------------------
    def build_report(conn, cfg, filtered=True):
        start = request.args.get("from", "")
        dates = reports.date_range(start, request.args.get("to") or start)
        rep = reports.build(conn, cfg, dates, lambda c, cf, d: ensure_day(c, cf, d))
        return rep if not filtered else reports.apply_omit(rep, reports.parse_omit(request.args.get("omit")))

    def export_format(cfg, given=None):
        fmt = str(given or request.args.get("format") or cfg.message_format or "1")
        if fmt not in ("1", "2"):
            raise service.EditError("Format is 1 or 2.")
        return fmt

    def export_data(conn, cfg, fmt, rep):
        """What a download exports, in format 1 or 2: (JSON object, file name stem, [(picture file name, photo id)]).
        The PDF is drawn from this same object (export_pdf_bytes), so it shows exactly what the JSON holds."""
        a, z = rep["date_from"], rep["date_to"]
        if fmt == "2":
            rev, sup = message_v2.daily_revision(conn, a, z)
            msg, files = message_v2.daily_summary(conn, cfg, reports.date_range(a, z), lambda c, cf, d: ensure_day(c, cf, d),
                                                  reports.parse_omit(request.args.get("omit")), rev, sup,
                                                  datetime.now(ZoneInfo(cfg.app_tz)).timestamp())
            return msg, message_v2.daily_stem(a, z, rev), files
        obj = json.loads(json.dumps(rep, ensure_ascii=False))     # exactly what the .json file holds
        name = f"jobhub-daily-summary-{a}" if a == z else f"jobhub-daily-summary-{a}_to_{z}"
        return obj, name, [(p["file"], p["id"]) for d in obj["days"] for p in d.get("photos") or []]

    def export_pdf_bytes(conn, cfg, obj, files):
        """The PDF drawn from the exported JSON object (format 1: app/pdf.py, format 2: app/pdf_v2.py)."""
        load = lambda pid: photos.get(conn, cfg.data_dir, pid)
        if str(obj.get("schema_version")) == "2":
            by_name = dict(files)
            return pdf_v2.render(obj, lambda name: load(by_name[name]) if name in by_name else None)
        return pdf.render(obj, load)

    @app.get("/api/export/check")
    def export_check():
        return with_conn(lambda conn, cfg: jsonify(reports.check(build_report(conn, cfg, filtered=False))))

    @app.get("/api/export.json")
    def export_json():
        """The JSON report in format 1 or 2 (?format=, else Settings → Message format). Format 2 is numbered as the
        next send would be (revision)."""
        def go(conn, cfg):
            rep = build_report(conn, cfg)
            obj, name, _ = export_data(conn, cfg, export_format(cfg), rep)
            return Response(json.dumps(obj, indent=2, ensure_ascii=False), mimetype="application/json",
                            headers={"Content-Disposition": f"{'inline' if request.args.get('inline') else 'attachment'}; "
                                                            f"filename={name}.json"})
        return with_conn(go)

    @app.get("/api/export.pdf")
    def export_pdf():
        """The PDF drawn from the JSON of the same format (?format=), so it shows what that JSON holds."""
        def go(conn, cfg):
            rep = build_report(conn, cfg)
            obj, name, files = export_data(conn, cfg, export_format(cfg), rep)
            return Response(export_pdf_bytes(conn, cfg, obj, files), mimetype="application/pdf",
                            headers={"Content-Disposition": f"{'inline' if request.args.get('inline') else 'attachment'}; "
                                                            f"filename={name}.pdf"})
        return with_conn(go)

    @app.post("/api/export/email")
    def export_email():
        """Email report (Reports page): the same range and Include ticks as the downloads; body {pdf, json, photos, anyway}.
        Refused while stops are not confirmed unless `anyway`, like the downloads."""
        def go(conn, cfg):
            b = request.get_json(silent=True) or {}
            if not cfg.mail_to:
                raise service.EditError("Email is not set up: add the address to send to in Settings → Work AI agent.")
            full = build_report(conn, cfg, filtered=False)
            if reports.check(full)["not_confirmed"] and not b.get("anyway"):
                raise service.EditError("Some stops are not confirmed yet. Confirm them, or tick “Export anyway”.")
            rep = reports.apply_omit(full, reports.parse_omit(request.args.get("omit")))
            a, z = rep["date_from"], rep["date_to"]
            name = f"jobhub-daily-summary-{a}" if a == z else f"jobhub-daily-summary-{a}_to_{z}"
            load = lambda pid: photos.get(conn, cfg.data_dir, pid)
            make_pdf = (lambda obj, files: export_pdf_bytes(conn, cfg, obj, files)) if b.get("pdf") else None
            fmt = export_format(cfg, b.get("format"))        # "2": the agent's test day before switching
            v2 = None
            if fmt == "2":
                omit = reports.parse_omit(request.args.get("omit"))
                v2 = lambda rev, sup, mid: message_v2.daily_summary(conn, cfg, reports.date_range(a, z),
                                                                    lambda c, cf, d: ensure_day(c, cf, d), omit, rev, sup,
                                                                    datetime.now(ZoneInfo(cfg.app_tz)).timestamp(), mid)
            try:
                sent = mailer.send_report(conn, cfg, rep, name, make_pdf,
                                          {k: bool(b.get(k)) for k in ("pdf", "json", "photos")}, load, v2)
            except mailer.MailError as e:
                raise service.EditError(str(e))
            return jsonify(ok=True, **sent, history=mailer.history(conn, a, z))
        return with_conn(go)

    # ---- Send for invoice (one finished Time & Material stop) ----------------------
    @app.get("/api/stops/<int:sid>/invoice-request")
    def invoice_preview(sid):
        def go(conn, cfg):
            req, warn, _ = invoice_request.build(conn, cfg, sid)
            return jsonify(request=req, warnings=warn, to=cfg.mail_to, ready=mailer.enabled(cfg),
                           history=invoice_request.history(conn, req["stop_uid"], cfg.app_tz),
                           billing_email=invoice_request.billing_email_for(conn, sid), format=cfg.message_format)
        return with_conn(go)

    @app.post("/api/stops/<int:sid>/invoice-request")
    def invoice_send(sid):
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            load = lambda pid: photos.get(conn, cfg.data_dir, pid)
            try:
                invoice_request.send(conn, cfg, sid, {**{k: bool(b.get(k)) for k in ("pdf", "photos")},
                                                      "invoice_to_email": str(b.get("invoice_to_email") or ""),
                                                      "format": str(b.get("format") or "")},
                                     lambda obj, fmt, pics, by_name: pdf_v2.render_invoice_request(obj, by_name)
                                     if fmt == "2" else pdf.render_invoice_request(obj, pics, load), load)
            except mailer.MailError as e:
                raise service.EditError(str(e))
            return payload(conn, cfg, conn.execute("SELECT date FROM stops WHERE id=?", (sid,)).fetchone()["date"])
        return with_conn(go)

    @app.get("/api/export/emails")
    def export_emails():
        def go(conn, cfg):
            start = request.args.get("from", "")
            dates = reports.date_range(start, request.args.get("to") or start)
            return jsonify(on=bool(cfg.mail_to), ready=mailer.enabled(cfg), to=cfg.mail_to, format=cfg.message_format,
                           history=mailer.history(conn, dates[0], dates[-1]))
        return with_conn(go)

    @app.get("/api/export.view")
    def export_view():
        """The PDF's pages as pictures in one HTML page (the iPhone Home Screen viewer: iOS shows only page 1 of a PDF there)."""
        def go(conn, cfg):
            from . import pdfview
            rep = build_report(conn, cfg)
            obj, _, files = export_data(conn, cfg, export_format(cfg), rep)
            body = export_pdf_bytes(conn, cfg, obj, files)
            a, b = rep["date_from"], rep["date_to"]
            try:
                page = pdfview.html_page(body, f"JobHub Daily Summary {a}" + ("" if a == b else f" to {b}"))
            except pdfview.ViewError as e:
                return Response(f"<p style='font:16px sans-serif;padding:16px'>{e}</p>", mimetype="text/html", status=500)
            return Response(page, mimetype="text/html")
        return with_conn(go)

    @app.get("/api/export.zip")
    def export_zip():
        """The PDF, its JSON twin and every picture in the report, filed as photos/YYYY/MM/DD/<name>.jpg
        (the names the PDF and the JSON give them). The same Include ticks apply."""
        def go(conn, cfg):
            rep = build_report(conn, cfg)
            obj, name, files = export_data(conn, cfg, export_format(cfg), rep)
            load = lambda pid: photos.get(conn, cfg.data_dir, pid)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(f"{name}.pdf", export_pdf_bytes(conn, cfg, obj, files))
                z.writestr(f"{name}.json", json.dumps(obj, indent=2, ensure_ascii=False))
                for fname, pid in files:
                    data = load(pid)
                    if data:          # JPEGs are already compressed: stored as they are
                        z.writestr(zipfile.ZipInfo(fname, date_time=time.localtime()[:6]), data,
                                   compress_type=zipfile.ZIP_STORED)
            return Response(buf.getvalue(), mimetype="application/zip",
                            headers={"Content-Disposition": f"{'inline' if request.args.get('inline') else 'attachment'}; "
                                                            f"filename={name}.zip"})
        return with_conn(go)

    @app.post("/api/day/<date>/sync")
    def day_sync(date):
        """Fetch new points from the Recorder and add stops detected since last time."""
        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            fetch_day(conn, cfg, date, refresh=True)
            n = service.sync_new(conn, cfg, date, service.kept_points(conn, cfg, date), cfg)
            return jsonify({**service.day_payload(conn, cfg, date, include_path=True),
                            "added": n})
        return with_conn(go)

    @app.post("/api/day/<date>/auto-sync")
    def day_auto_sync(date):
        """The page's timer: fetch only the points newer than the ones stored, and only when the Recorder has some."""
        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            if cfg.recorder_url and cfg.recorder_user and cfg.recorder_device:
                try:
                    if service.catch_up(conn, client, cfg, date):
                        fuel_checks(conn, cfg, date)
                except Exception:
                    return jsonify(error="Recorder not reachable"), 502
            return jsonify(service.day_payload(conn, cfg, date))
        return with_conn(go)

    @app.post("/api/stops/<int:sid>/follow-gps")
    def stop_follow_gps(sid):
        return mutate(service.follow_gps, sid)

    @app.post("/api/stops/<int:sid>/leave")
    def stop_leave(sid):
        return mutate(lambda conn, cfg: service.leave_now(conn, cfg, sid))

    @app.post("/api/day/<date>/confirm-known")
    def day_confirm_known(date):
        def go(conn, cfg):
            check_date(date)
            return payload(conn, cfg, service.confirm_known(conn, cfg, date), path=True)
        return with_conn(go)

    @app.post("/api/stops/<int:sid>/confirm-known")
    def stop_confirm_known(sid):
        return mutate(lambda conn, cfg, i: service.confirm_known(
            conn, cfg, service._stop(conn, i)["date"], i), sid)

    @app.get("/api/debug/<date>.json")
    def day_debug(date):
        """Everything needed to review a day offline: raw points, what was detected and
        edited, and the detection settings. Contains locations: share it deliberately."""
        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            s, e = service.day_range(date, cfg.app_tz)
            raw = [dict(r) for r in conn.execute(
                "SELECT tst_utc AS tst, lat, lon, acc, raw_json FROM points "
                "WHERE device=? AND tst_utc BETWEEN ? AND ? ORDER BY tst_utc",
                (cfg.recorder_device, s, e))]
            for r in raw:
                try:
                    j = json.loads(r.pop("raw_json") or "{}")
                except ValueError:
                    j = {}
                r.update({k: j[k] for k in ("vel", "batt", "alt", "conn", "m") if k in j})
            keys = ("stop_min_minutes", "stop_radius_m", "stop_max_gap_min", "stop_merge_gap_min",
                    "max_acc_m", "app_tz", "places_provider", "places_radius_m", "work_days",
                    "work_start", "work_end")
            body = {"debug_version": 1, "date": date, "settings": {k: getattr(cfg, k) for k in keys},
                    "points": raw, "day": service.day_payload(conn, cfg, date)}
            return Response(json.dumps(body), mimetype="application/json", headers={
                "Content-Disposition": f'attachment; filename="jobhub-debug-{date}.json"'})
        return with_conn(go)

    @app.post("/api/day/<date>/mark")
    def day_mark(date):
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            check_date(date)
            service.set_mark(conn, cfg, date, b.get("which"), b.get("time"), bool(b.get("clear")))
            return payload(conn, cfg, date)
        return with_conn(go)

    @app.post("/api/day/<date>/end-at-home")
    def day_end_home(date):
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            check_date(date)
            service.end_at_home(conn, cfg, date, b.get("time"))
            return payload(conn, cfg, date)
        return with_conn(go)

    @app.post("/api/stops/<int:sid>/mark")
    def stop_mark(sid):
        b = request.get_json(silent=True) or {}
        return mutate(service.mark_from_stop, sid, b.get("which"))

    @app.post("/api/day/<date>/undo")
    def day_undo(date):
        def go(conn, cfg):
            check_date(date)
            return payload(conn, cfg, service.undo_last(conn, cfg, date), path=True)
        return with_conn(go)

    @app.post("/api/day/<date>/redetect")
    def day_redetect(date):
        """Discard detected stops and their edits; detect again with new thresholds."""
        b = request.get_json(silent=True) or {}

        def num(k, d):
            try:
                return int(b.get(k, d))
            except (TypeError, ValueError):
                raise service.EditError("Thresholds must be whole numbers.")

        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            run = replace(cfg, stop_min_minutes=num("min", cfg.stop_min_minutes),
                          stop_radius_m=num("radius", cfg.stop_radius_m),
                          stop_max_gap_min=num("gap", cfg.stop_max_gap_min))
            service.redetect(conn, cfg, date, service.kept_points(conn, run, date), run)
            return payload(conn, cfg, date, path=True)
        return with_conn(go)

    @app.post("/api/day/<date>/stops")
    def stop_add(date):
        def go(conn, cfg):
            check_date(date)
            ensure_day(conn, cfg, date)
            service.add_manual(conn, cfg, date, request.get_json(silent=True) or {})
            return payload(conn, cfg, date)
        return with_conn(go)

    def mutate(fn, *args):
        def go(conn, cfg):
            date = fn(conn, cfg, *args)
            return payload(conn, cfg, date)
        return with_conn(go)

    @app.patch("/api/stops/<int:sid>")
    def stop_patch(sid):
        return mutate(service.patch_stop, sid, request.get_json(silent=True) or {})

    @app.delete("/api/stops/<int:sid>")
    def stop_delete(sid):
        return mutate(service.delete_stop, sid)

    @app.post("/api/stops/<int:sid>/split")
    def stop_split(sid):
        return mutate(service.split_stop, sid, (request.get_json(silent=True) or {}).get("at", ""))

    @app.post("/api/stops/merge")
    def stop_merge():
        ids = (request.get_json(silent=True) or {}).get("ids") or []
        if len(ids) != 2:
            return jsonify(error="Pick two stops to merge."), 400
        return mutate(service.merge_stops, int(ids[0]), int(ids[1]))

    @app.patch("/api/drives/<int:did>")
    def drive_patch(did):
        return mutate(service.patch_drive, did, request.get_json(silent=True) or {})

    # ---- parts used at a stop -----------------------------------------
    @app.post("/api/stops/<int:sid>/parts")
    def stop_part_add(sid):
        return mutate(service.add_stop_part, sid, request.get_json(silent=True) or {})

    @app.patch("/api/stop-parts/<int:spid>")
    def stop_part_patch(spid):
        return mutate(service.patch_stop_part, spid, request.get_json(silent=True) or {})

    @app.delete("/api/stop-parts/<int:spid>")
    def stop_part_delete(spid):
        return mutate(service.remove_stop_part, spid)

    # ---- bought at a vendor stop ("Bought here": adds to truck stock) ------------
    @app.post("/api/stops/<int:sid>/bought")
    def stop_bought_add(sid):
        return mutate(service.add_bought, sid, request.get_json(silent=True) or {})

    @app.patch("/api/purchases/<int:puid>")
    def purchase_patch(puid):
        return mutate(service.patch_bought, puid, request.get_json(silent=True) or {})

    @app.delete("/api/purchases/<int:puid>")
    def purchase_delete(puid):
        return mutate(service.remove_bought, puid)

    @app.post("/api/stops/<int:sid>/bought-for")
    def stop_bought_for(sid):
        return mutate(service.set_bought_for, sid, request.get_json(silent=True) or {})

    @app.post("/api/stop-parts/<int:spid>/to-bought")
    def stop_part_to_bought(spid):
        return mutate(service.stop_part_to_bought, spid)

    # ---- photos and receipts ----------------------------------------------
    @app.post("/api/stops/<int:sid>/photos")
    def stop_photo_add(sid):
        f = request.files.get("file")
        def go(conn, cfg):
            date = service._stop(conn, sid)["date"]
            kind = request.form.get("kind", "receipt")
            pid, jpeg = photos.add(conn, cfg.data_dir, sid, f.read() if f else b"", kind, request.form.get("caption", ""),
                                   request.form.get("taken", ""), cfg.app_tz)
            if kind == "receipt" and cfg.receipt_reader in receipts.READERS:
                receipts.read(conn, cfg, pid, jpeg)        # suggestions only; a failure is stored, never raised
            return payload(conn, cfg, date)
        return with_conn(go)

    @app.post("/api/photos/<int:pid>/read")
    def photo_read(pid):
        """Read a receipt again (or for the first time, e.g. one added before reading was switched on)."""
        def go(conn, cfg):
            r = conn.execute("SELECT s.date FROM photos p JOIN stops s ON s.id=p.stop_id WHERE p.id=?", (pid,)).fetchone()
            if not r:
                raise service.EditError("That picture is gone.")
            jpeg = photos.get(conn, cfg.data_dir, pid)
            if not jpeg:
                raise service.EditError("The picture file is missing.")
            receipts.read(conn, cfg, pid, jpeg)
            return payload(conn, cfg, r["date"])
        return with_conn(go)

    @app.post("/api/photos/<int:pid>/dismiss-read")
    def photo_dismiss_read(pid):
        """Ignore a receipt's suggestion (kept as dismissed, so it is not offered again)."""
        def go(conn, cfg):
            r = conn.execute("SELECT p.read_json, s.date FROM photos p JOIN stops s ON s.id=p.stop_id WHERE p.id=?",
                             (pid,)).fetchone()
            if not r:
                raise service.EditError("That picture is gone.")
            d = json.loads(r["read_json"] or "{}")
            d["dismissed"] = True
            conn.execute("UPDATE photos SET read_json=? WHERE id=?", (json.dumps(d), pid))
            conn.commit()
            return payload(conn, cfg, r["date"])
        return with_conn(go)

    @app.get("/api/photos/<int:pid>.jpg")
    def photo_get(pid):
        def go(conn, cfg):
            data = photos.get(conn, cfg.data_dir, pid)
            if data is None:
                return jsonify(error="Not found"), 404
            return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
        return with_conn(go)

    @app.delete("/api/photos/<int:pid>")
    def photo_delete(pid):
        return mutate(lambda conn, cfg: photos.delete(conn, cfg.data_dir, pid))

    # ---- fuel (Gas stops) ------------------------------------------------
    @app.put("/api/stops/<int:sid>/fuel")
    def stop_fuel(sid):
        return mutate(service.set_fuel, sid, request.get_json(silent=True) or {})

    @app.get("/api/fuel")
    def fuel_api():
        a, b = request.args.get("from") or None, request.args.get("to") or None
        return with_conn(lambda conn, cfg: jsonify(service.fuel_stats(conn, cfg, a, b)))

    # ---- follow-ups ----------------------------------------------------
    @app.post("/api/stops/<int:sid>/finish")
    def stop_finish(sid):
        return mutate(service.finish_stop, sid, request.get_json(silent=True) or {})

    @app.post("/api/stops/<int:sid>/unfinish")
    def stop_unfinish(sid):
        return mutate(service.unfinish, sid, request.get_json(silent=True) or {})

    @app.post("/api/stops/<int:sid>/not-here")
    def stop_not_here(sid):
        return mutate(service.not_here, sid)

    @app.post("/api/stops/<int:sid>/follow-ups")
    def followup_add(sid):
        return mutate(service.add_followup, sid, request.get_json(silent=True) or {})

    @app.patch("/api/follow-ups/<int:fid>")
    def followup_patch(fid):
        return mutate(service.patch_followup, fid, request.get_json(silent=True) or {})

    @app.delete("/api/follow-ups/<int:fid>")
    def followup_delete(fid):
        return mutate(service.remove_followup, fid)

    # ---- catalog / truck inventory ------------------------------------
    def catalog(fn):
        """Run fn(conn) -> JSON-able; EditError -> 400."""
        return with_conn(lambda conn, cfg: jsonify(fn(conn)))

    @app.get("/truck")
    def truck_page():
        return render_template("truck.html")

    @app.get("/api/parts")
    def parts_list():
        q, everything = request.args.get("q", ""), request.args.get("all") == "1"
        kind = request.args.get("kind") if request.args.get("kind") in parts.KINDS else None
        return catalog(lambda conn: {"parts": parts.list_parts(conn, q, everything, kind)})

    @app.get("/api/note-phrases")
    def note_phrases():
        return jsonify(phrases=[l for l in eff().note_phrases.split("\n") if l.strip()])

    @app.get("/api/ai/status")
    def ai_status():
        return jsonify(notes=ai.enabled(eff()))

    @app.post("/api/notes/polish")
    def notes_polish():
        b = request.get_json(silent=True) or {}
        return with_conn(lambda conn, cfg: jsonify(text=ai.polish(conn, cfg, b.get("text", ""))))

    @app.post("/api/grammar")
    def grammar_check():
        text = (request.get_json(silent=True) or {}).get("text", "")

        def go(conn, cfg):
            if not (cfg.languagetool_url or "").strip():
                return jsonify(enabled=False, issues=[])
            try:
                return jsonify(enabled=True, issues=grammar.check(cfg, text))
            except grammar.GrammarError as e:
                return jsonify(error=str(e)), 502
        return with_conn(go)

    @app.get("/api/grammar/status")
    def grammar_status():
        return with_conn(lambda conn, cfg: jsonify(enabled=bool((cfg.languagetool_url or "").strip())))

    @app.get("/api/parts/choices")
    def parts_choices():
        return catalog(parts.choices)

    @app.get("/api/parts/count-sheet")
    def parts_count_sheet():
        kind = request.args.get("kind") if request.args.get("kind") in parts.KINDS else None
        return catalog(lambda conn: {"parts": parts.count_sheet(conn, kind)})

    @app.post("/api/parts/count")
    def parts_count():
        b = (request.get_json(silent=True) or {}).get("counts") or {}
        if not isinstance(b, dict) or not b:
            return jsonify(error="Nothing to save."), 400
        return catalog(lambda conn: parts.apply_counts(conn, b))

    @app.get("/api/parts/shopping")
    def parts_shopping():
        return catalog(lambda conn: {"groups": parts.shopping_list(conn)})

    @app.post("/api/parts")
    def parts_create():
        b = request.get_json(silent=True) or {}

        def go(conn):
            pid = parts.create_part(conn, b)
            conn.commit()
            return parts.part_dict(parts.get_part(conn, pid))
        return catalog(go)

    @app.get("/api/purchases")
    def purchases_list():
        a = request.args

        def go(conn, cfg):
            for k in ("from", "to"):
                if a.get(k):
                    check_date(a[k])
            tzinfo = ZoneInfo(cfg.app_tz)
            ts = lambda d: int(datetime.fromisoformat(d).replace(tzinfo=tzinfo).timestamp()) if d else None
            end = a.get("to")
            end_ts = ts(end) + 86400 if end else None
            return jsonify(parts.purchases(conn, ts(a.get("from")), end_ts, a.get("vendor") or None,
                                           int(a["part"]) if a.get("part", "").isdigit() else None))
        return with_conn(go)

    # ---- tools and equipment (Truck → Tools) ------------------------------------------------
    @app.get("/api/tools")
    def tools_list():
        return catalog(equipment.list_tools)

    @app.post("/api/tools")
    def tools_create():
        return catalog(lambda conn: equipment.create(conn, request.get_json(silent=True) or {}))

    @app.patch("/api/tools/<int:tid>")
    def tools_update(tid):
        return catalog(lambda conn: equipment.update(conn, tid, request.get_json(silent=True) or {}))

    @app.delete("/api/tools/<int:tid>")
    def tools_delete(tid):
        return with_conn(lambda conn, cfg: jsonify(equipment.delete(conn, cfg.data_dir, tid) or {"ok": True}))

    @app.post("/api/tools/<int:tid>/files")
    def tools_file_add(tid):
        f = request.files.get("file")

        def go(conn, cfg):
            reader = (lambda data: receipts.extract(conn, cfg, data)) if cfg.receipt_reader in receipts.READERS else None
            return jsonify(equipment.add_file(conn, cfg.data_dir, tid, f.read() if f else b"",
                                              request.form.get("kind", "receipt"), reader))
        return with_conn(go)

    @app.post("/api/tool-files/<int:fid>/read")
    def tools_file_read(fid):
        def go(conn, cfg):
            data = equipment.get_file(conn, cfg.data_dir, fid)
            if data is None:
                raise service.EditError("The picture file is missing.")
            equipment.set_read(conn, fid, receipts.extract(conn, cfg, data))
            tid = conn.execute("SELECT tool_id FROM tool_files WHERE id=?", (fid,)).fetchone()["tool_id"]
            return jsonify(equipment.tool_dict(conn, equipment.get(conn, tid)))
        return with_conn(go)

    @app.post("/api/tool-files/<int:fid>/dismiss-read")
    def tools_file_dismiss(fid):
        return catalog(lambda conn: equipment.dismiss_read(conn, fid))

    # ---- Add stops from receipts (Truck → Receipts) ---------------------------------
    rlog = logs.get("receipts")

    @app.get("/api/receipts/inbox")
    def receipt_inbox_list():
        return with_conn(lambda conn, cfg: jsonify(items=receipt_inbox.listing(conn, cfg),
                                                   ready=bool(cfg.anthropic_key)))

    @app.post("/api/receipts/inbox")
    def receipt_inbox_add():
        f = request.files.get("file")

        def go(conn, cfg):
            it = receipt_inbox.add(conn, cfg, f.read() if f else b"")
            rlog.info("receipt %s added to the inbox (%s)", it["id"], "read" if not it["error"] else "not read")
            return jsonify(item=it)
        return with_conn(go)

    @app.get("/api/receipts/inbox/<int:iid>.jpg")
    def receipt_inbox_image(iid):
        def go(conn, cfg):
            return Response(receipt_inbox.image(cfg, receipt_inbox._row(conn, iid)), mimetype="image/jpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
        return with_conn(go)

    @app.post("/api/receipts/inbox/<int:iid>/read")
    def receipt_inbox_read(iid):
        return with_conn(lambda conn, cfg: jsonify(item=receipt_inbox.read_again(conn, cfg, iid)))

    @app.post("/api/receipts/inbox/<int:iid>/apply")
    def receipt_inbox_apply(iid):
        def go(conn, cfg):
            b = request.get_json(silent=True) or {}
            date = receipt_inbox.apply(conn, cfg, iid, b, ensure_day)
            rlog.info("receipt %s added as a %s stop on %s", iid, b.get("type"), date)
            return jsonify(item=receipt_inbox.item(conn, cfg, receipt_inbox._row(conn, iid)))
        return with_conn(go)

    @app.post("/api/receipts/inbox/<int:iid>/skip")
    def receipt_inbox_skip(iid):
        return with_conn(lambda conn, cfg: (receipt_inbox.skip(conn, iid), jsonify(ok=True))[1])

    @app.delete("/api/receipts/inbox/<int:iid>")
    def receipt_inbox_delete(iid):
        return with_conn(lambda conn, cfg: (receipt_inbox.delete(conn, cfg, iid), jsonify(ok=True))[1])

    @app.get("/api/receipts/jobs")
    def receipt_jobs():
        return with_conn(lambda conn, cfg: jsonify(jobs=receipt_inbox.jobs_near(conn, cfg, request.args.get("date", ""))))

    @app.get("/api/tool-files/<int:fid>.jpg")
    def tools_file_get(fid):
        def go(conn, cfg):
            data = equipment.get_file(conn, cfg.data_dir, fid)
            if data is None:
                return jsonify(error="not found"), 404
            return Response(data, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
        return with_conn(go)

    @app.delete("/api/tool-files/<int:fid>")
    def tools_file_delete(fid):
        return with_conn(lambda conn, cfg: jsonify(equipment.delete_file(conn, cfg.data_dir, fid)))

    @app.get("/api/tools/export.csv")
    def tools_export():
        conn = db.connect(base.data_dir)
        try:
            return csv_response(equipment.export_csv(conn), "jobhub-tools.csv")
        finally:
            conn.close()

    @app.get("/api/tools/template.csv")
    def tools_template():
        return Response(equipment.template_csv(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=jobhub-tools-template.csv"})

    @app.post("/api/tools/import")
    def tools_import():
        f = request.files.get("file")
        if not f:
            return jsonify(error="Choose a CSV file."), 400
        try:
            text = f.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify(error="The file is not UTF-8 text (save it as CSV UTF-8)."), 400
        return catalog(lambda conn: equipment.import_csv(conn, text, dry=request.args.get("dry") == "1"))

    @app.get("/api/kits")
    def kits_list():
        return catalog(lambda conn: {"kits": kits.list_kits(conn)})

    @app.post("/api/kits")
    def kits_create():
        return catalog(lambda conn: kits.save_kit(conn, request.get_json(silent=True) or {}))

    @app.put("/api/kits/<int:kid>")
    def kits_update(kid):
        return catalog(lambda conn: kits.save_kit(conn, request.get_json(silent=True) or {}, kid))

    @app.delete("/api/kits/<int:kid>")
    def kits_delete(kid):
        return catalog(lambda conn: kits.delete_kit(conn, kid) or {"ok": True})

    @app.post("/api/stops/<int:sid>/kits/<int:kid>")
    def stop_kit_add(sid, kid):
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            date = service._stop(conn, sid)["date"]
            kits.add_to_stop(conn, sid, kid, b.get("times", 1))
            conn.execute("UPDATE stops SET edited=1 WHERE id=?", (sid,))
            conn.commit()
            return payload(conn, cfg, date)
        return with_conn(go)

    @app.post("/api/parts/bought")
    def parts_bought():
        b = request.get_json(silent=True) or {}
        return catalog(lambda conn: parts.mark_bought(conn, b.get("items") or [], b.get("vendor", "")))

    @app.get("/api/parts/similar")
    def parts_similar():
        a = request.args
        return catalog(lambda conn: {"parts": parts.similar(conn, a.get("name", ""), a.get("sku", ""),
                                                            int(a["exclude"]) if a.get("exclude", "").isdigit() else None)})

    @app.get("/api/parts/<int:pid>/history")
    def parts_history(pid):
        return catalog(lambda conn: parts.history(conn, pid))

    @app.patch("/api/parts/<int:pid>")
    def parts_patch(pid):
        b = request.get_json(silent=True) or {}

        def go(conn):
            parts.update_part(conn, pid, b)
            return parts.part_dict(parts.get_part(conn, pid))
        return catalog(go)

    @app.delete("/api/parts/<int:pid>")
    def parts_purge(pid):
        def go(conn):
            r = parts.purge_part(conn, pid)
            logs.get("parts").info("part deleted for good (%d stock changes, %d purchases)", r["stock_changes"], r["purchases"])
            return r
        return catalog(go)

    @app.post("/api/parts/<int:pid>/adjust")
    def parts_adjust(pid):
        b = request.get_json(silent=True) or {}

        def go(conn):
            parts.adjust(conn, pid, b.get("delta"), b.get("set"), b.get("note", ""), b.get("packs"),
                         b.get("paid"), b.get("vendor", ""))
            return parts.part_dict(parts.get_part(conn, pid))
        return catalog(go)

    @app.post("/api/parts/import")
    def parts_import():
        f = request.files.get("file")
        raw = f.read() if f else request.get_data()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")  # Excel "CSV" exports are often not UTF-8
        dry = request.args.get("dry") == "1"
        swk = eff().qbo_service_with_sku != "off"

        def go(conn):
            r = parts.preview_csv(conn, text, swk) if dry else parts.import_csv(conn, text, swk)
            logs.get("import").info("parts import%s: %d new, %d updated, %d skipped, %d errors",
                                    " (check only)" if dry else "", r["created"], r["updated"], r["skipped"], len(r["errors"]))
            return r
        return catalog(go)

    def csv_response(body, name):
        return Response(body, mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={name}"})

    @app.get("/api/parts/export.csv")
    def parts_export():
        conn = db.connect(base.data_dir)
        try:
            return csv_response(parts.export_csv(conn), "parts.csv")
        finally:
            conn.close()

    @app.get("/api/parts/template.csv")
    def parts_template():
        return csv_response(parts.template_csv(), "parts-template.csv")

    def run_suggest(lat, lon, minutes, qtext, force_google):
        """Ranked business candidates around a point; optional free-text query.

        Cascade: known sites always; then OSM (modes osm, osm_google); Google only
        in mode google, when forced, or in osm_google mode when no known site is
        nearby and OSM found fewer than google_fallback_min business-like places."""
        cfg = eff()
        radius = cfg.places_radius_m
        conn = db.connect(base.data_dir)
        try:
            cands = known.nearby(conn, lat, lon, radius)
            known_near = len(cands)
            if qtext:
                cands += known.search(conn, qtext)
        finally:
            conn.close()
        errors, sources = [], ["your sites"]

        def attempt(name):
            try:
                if isinstance(provider, dict):
                    prov = provider[name]
                else:
                    prov = provider or places.get_provider(cfg, name)
                found = (prov.search_text(qtext, lat, lon) if qtext
                         else prov.search_nearby(lat, lon, radius))
                sources.append(name)
                return found
            except PlacesError as e:  # message is safe to show
                errors.append(str(e))
            except Exception as e:
                errors.append(f"{name} lookup failed ({type(e).__name__})")
            return []

        mode = cfg.places_provider
        external = attempt("osm") if mode in ("osm", "osm_google") else []
        if mode == "google":
            want_google = True
        else:
            thin = (len(external) if qtext else
                    sum(1 for c in external if ranking.is_business(c.category)))
            want_google = force_google or (
                mode == "osm_google" and not known_near and thin < cfg.google_fallback_min)
        if want_google:
            external += attempt("google")
        ranked = ranking.rank(cands + external, lat, lon, minutes,
                              search_radius_m=radius if not qtext else TEXT_SEARCH_FALLOFF_M)
        return {"candidates": [asdict(c) for c in ranked[:25]],
                "error": " ".join(errors) or None, "sources": sources,
                "google_used": "google" in sources,
                "google_available": bool(cfg.google_places_key) or isinstance(provider, dict)}

    def body_dict():
        """The JSON body of a lookup. Coordinates, search text and names are sent this way, never in the address:
        proxies in front of JobHub log addresses."""
        b = request.get_json(silent=True)
        return b if isinstance(b, dict) else {}

    @app.post("/api/suggest")
    def suggest():
        b = body_dict()
        try:
            lat, lon = float(b["lat"]), float(b["lon"])
            minutes = int(b.get("minutes") or 0)
        except (KeyError, TypeError, ValueError):
            return jsonify(error="lat and lon are required"), 400
        return jsonify(run_suggest(lat, lon, minutes, str(b.get("q") or "").strip(), bool(b.get("google"))))

    # ---- places: home / office / vendors / clients ----------------------
    def current_position(conn):
        """Phone's latest position: Recorder first, else the newest cached point."""
        try:
            p = client.last_point()
            if p:
                return p["lat"], p["lon"]
        except Exception:
            pass
        r = conn.execute("SELECT lat, lon FROM points ORDER BY tst_utc DESC LIMIT 1").fetchone()
        if r:
            return r["lat"], r["lon"]
        raise service.EditError("No location available yet. Open OwnTracks on your phone and try again.")

    @app.get("/places")
    def places_page():
        return render_template("places.html")

    @app.get("/api/places")
    def places_list():
        return catalog(lambda conn: {"places": known.list_sites(
            conn, request.args.get("kind", ""), request.args.get("q", ""))})

    @app.post("/api/places")
    def places_create():
        b = request.get_json(silent=True) or {}
        return catalog(lambda conn: known.site_dict(known.get_site(conn, known.create_site(conn, b))))

    def reverse_address(lat, lon):
        """Best-effort street address for a coordinate (OSM); "" if unavailable."""
        try:
            prov = provider.get("osm") if isinstance(provider, dict) else provider
            if prov is None or not hasattr(prov, "reverse"):
                prov = places.get_provider(eff(), "osm")
            return prov.reverse(lat, lon)
        except Exception:
            return ""

    def live_now(cfg, now):
        """(status dict, None, 200) or (None, error, http code): where the phone is and how long it has been there."""
        if not (cfg.recorder_url and cfg.recorder_user and cfg.recorder_device):
            return None, "Set up the Recorder first: Settings → OwnTracks Recorder and My phone.", 400
        try:
            pts = client.fetch(datetime.fromtimestamp(now - live.LOOKBACK_S, timezone.utc),
                               datetime.fromtimestamp(now, timezone.utc))
            if not pts:
                lp = client.last_point()
                pts = [lp] if lp else []
        except Exception as e:
            return None, f"Could not reach the Recorder ({type(e).__name__}).", 502
        st = live.status(pts, now, cfg.stop_radius_m, cfg.max_acc_m)
        if st is None:
            return None, "No location data yet. Open OwnTracks on your phone.", 404
        return st, None, 200

    @app.get("/api/summary")
    def summary_api():
        """The home page: next appointment with drive time / ETA, where you are, what is still open today."""
        def go(conn, cfg):
            now = int(time.time())
            date = datetime.fromtimestamp(now, tz).date().isoformat()
            if cfg.recorder_url and cfg.recorder_user and cfg.recorder_device:
                try:
                    ensure_day(conn, cfg, date)
                    service.catch_up(conn, client, cfg, date)
                except Exception:
                    pass                       # show what is stored; the live box says if the Recorder is down
            st, err, _ = live_now(cfg, now)
            if st:
                site = known.match_any(conn, st["lat"], st["lon"])
                st["place"] = site["name"] if site else ""
            osm = places.get_provider(cfg, "osm")
            out = summary.build(conn, cfg, date, now, st, osm.search_text)
            if out["live"]:                    # the page needs no coordinates
                out["live"] = {k: v for k, v in out["live"].items() if k not in ("lat", "lon", "acc")}
            out["live_error"] = err or ""
            out["off_work"] = off_work_json(conn, cfg, now)
            out["trip"] = trip_json(conn, now)
            done = service.last_trip(conn, date)
            out["trip_done"] = ({"name": done["name"], "url": f"/day/{date}?stop={done['stop_id']}"}
                                if done and now - done["set_at"] < 4 * 3600 else None)
            return jsonify(out)
        return with_conn(go)

    # ---- Off work (vacation, sick, holiday, personal, calendar Out of office): no alerts while off ----------------
    def off_work_json(conn, cfg, now):
        from .alerts import today_marks
        cur = offwork.active(conn, now, today_marks(conn, cfg, now))
        return {**offwork.listing(conn, cfg, now),
                "active": offwork.row_dict(cfg, cur, now) if cur else None,
                "overridden": bool(not cur and conn.execute(
                    "SELECT 1 FROM off_work WHERE start_utc <= ? AND end_utc > ?", (now, now)).fetchone())}

    @app.get("/api/off-work")
    def off_work_list():
        return with_conn(lambda conn, cfg: jsonify(off_work_json(conn, cfg, int(time.time()))))

    @app.post("/api/off-work")
    def off_work_add():
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            offwork.add(conn, cfg, b)
            return jsonify(off_work_json(conn, cfg, int(time.time())))
        return with_conn(go)

    @app.post("/api/off-work/<int:pid>/back")
    def off_work_back(pid):
        def go(conn, cfg):
            offwork.back_now(conn, pid)
            return jsonify(off_work_json(conn, cfg, int(time.time())))
        return with_conn(go)

    @app.delete("/api/off-work/<int:pid>")
    def off_work_delete(pid):
        def go(conn, cfg):
            offwork.delete(conn, pid)
            return jsonify(off_work_json(conn, cfg, int(time.time())))
        return with_conn(go)

    @app.post("/api/late-notice")
    def late_notice():
        """Tell the customer: email the work AI agent a JobHub Late Notice for the next appointment (only on this tap)."""
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            now = int(time.time())
            date = datetime.fromtimestamp(now, tz).date().isoformat()
            st, err, _ = live_now(cfg, now)
            if not st:
                raise service.EditError(err or "JobHub does not know where you are right now.")
            try:
                r = late.send(conn, cfg, date, str(b.get("uid") or ""), now, st,
                              places.get_provider(cfg, "osm").search_text, str(b.get("note") or ""))
            except ValueError as e:
                raise service.EditError(str(e))
            except mailer.MailError as e:
                return jsonify(error=str(e)), 502
            return jsonify(sent=r)
        return with_conn(go)

    # ---- Go to a place (Home page) ----------------------------------------
    def trip_json(conn, now):
        t = service.active_trip(conn, now)
        if not t:
            return None
        return {"site_id": t["site_id"], "name": t["name"], "address": t["address"] or "", "kind": t["kind"] or "client",
                "lat": t["lat"], "lon": t["lon"],
                "since": datetime.fromtimestamp(t["set_at"], tz).strftime("%-I:%M %p")}

    @app.get("/api/go/places")
    def go_places():
        """Saved places to drive to, nearest first when the phone's position is known (current addresses only)."""
        def go(conn, cfg):
            now = int(time.time())
            st, _, _ = live_now(cfg, now)
            pos = (st["lat"], st["lon"]) if st and st.get("lat") is not None else None
            rows = conn.execute(
                "SELECT k.id, k.name, k.address, k.kind, k.lat, k.lon, "
                "(SELECT MAX(date) FROM stops s WHERE s.known_site_id=k.id) AS last_visit "
                "FROM known_sites k WHERE COALESCE(k.old_address,0)=0 AND (k.lat IS NOT NULL OR COALESCE(k.address,'')!='')"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["kind"] = d["kind"] or "client"
                d["miles"] = (round(haversine_m(pos[0], pos[1], r["lat"], r["lon"]) / 1609.344, 1)
                              if pos and r["lat"] is not None else None)
                out.append(d)
            out.sort(key=lambda x: (x["miles"] is None, x["miles"] or 0, -(int((x["last_visit"] or "0").replace("-", "")))))
            return jsonify(places=out[:300], located=bool(pos), trip=trip_json(conn, now))
        return with_conn(go)

    @app.post("/api/go")
    def go_start():
        """Heading to a saved place: the next stop there is filled in with it."""
        def go(conn, cfg):
            sid = (request.get_json(silent=True) or {}).get("site_id")
            if not isinstance(sid, int):
                raise service.EditError("Pick a place.")
            service.start_trip(conn, cfg, sid)
            return jsonify(trip=trip_json(conn, int(time.time())))
        return with_conn(go)

    @app.delete("/api/go")
    def go_cancel():
        return with_conn(lambda conn, cfg: (service.cancel_trip(conn), jsonify(trip=None))[1])

    @app.get("/api/live")
    def live_status():
        """Where the phone last reported and how long it has been there."""
        cfg = eff()
        now = int(time.time())
        st, err, code = live_now(cfg, now)
        if st is None:
            return jsonify(error=err), code
        conn = db.connect(base.data_dir)
        try:
            site = known.match_any(conn, st["lat"], st["lon"])
        finally:
            conn.close()
        st["place"] = site["name"] if site else ""
        st["kind"] = (site["kind"] if site else "") or ""
        st["address"] = ""
        if not site and not st["moving"]:
            st["address"] = reverse_address(st["lat"], st["lon"])
        st["now"] = now
        st["tz"] = cfg.app_tz
        return jsonify(st)

    @app.post("/api/places/from-last")
    def places_from_last():
        """Save wherever the phone is right now (handy when standing at the office)."""
        b = request.get_json(silent=True) or {}

        def go(conn):
            lat, lon = current_position(conn)
            kind = b.get("kind") or "vendor"
            name = str(b.get("name") or "").strip() or known.KIND_LABEL.get(kind, "Place")
            address = str(b.get("address") or "").strip() or reverse_address(lat, lon)
            sid = known.create_site(conn, {"name": name, "address": address,
                                           "lat": lat, "lon": lon, "kind": kind})
            return known.site_dict(known.get_site(conn, sid))
        return catalog(go)

    @app.post("/api/places/search")
    def places_search():
        """Address / business search for adding a place, biased to where the phone is."""
        b = body_dict()
        q = str(b.get("q") or "").strip()
        if len(q) < 3:
            return jsonify(error="Type at least 3 letters."), 400

        def go(conn):
            try:
                lat, lon = current_position(conn)
            except service.EditError:
                lat, lon = 39.5, -98.35
            r = run_suggest(lat, lon, 0, q, bool(b.get("google")))
            r["candidates"] = [c for c in r["candidates"] if c["source"] != "known"]
            return r
        return catalog(go)

    @app.get("/api/places/<int:sid>/history")
    def places_history(sid):
        return with_conn(lambda conn, cfg: jsonify(service.place_history(conn, cfg, sid)))

    @app.get("/api/vendors")
    def vendors_list():
        return catalog(lambda conn: {"vendors": vendors.list_vendors(conn)})

    @app.post("/api/vendors/detail")
    def vendors_detail():
        name = str(body_dict().get("name") or "")
        return with_conn(lambda conn, cfg: jsonify(vendors.detail(conn, cfg, name)))

    @app.put("/api/vendors")
    def vendors_save():
        b = request.get_json(silent=True) or {}
        return catalog(lambda conn: {"name": vendors.save(conn, b.get("name", ""), b)})

    @app.post("/api/places/group-history")
    def places_group_history():
        b = body_dict()
        name, group = str(b.get("name") or ""), str(b.get("group") or "")
        return with_conn(lambda conn, cfg: jsonify(service.group_history(
            conn, cfg, name, int(group) if group.isdigit() else None)))

    @app.get("/api/gas-stations")
    def gas_stations():
        return with_conn(lambda conn, cfg: jsonify(stations=service.gas_stations(conn, cfg)))

    @app.post("/api/gas-stations/history")
    def gas_station_history():
        key = str(body_dict().get("key") or "")
        return with_conn(lambda conn, cfg: jsonify(service.station_history(conn, cfg, key)))

    @app.patch("/api/places/<int:sid>")
    def places_patch(sid):
        b = request.get_json(silent=True) or {}

        def go(conn):
            known.update_site(conn, sid, b)
            if "hubspot_company_id" in b:
                known.fill_stop_hubspot(conn, [sid])
                conn.commit()
            return known.site_dict(known.get_site(conn, sid))
        return catalog(go)

    @app.get("/api/places/export.csv")
    def places_export():
        def go(conn, cfg):
            return Response(known.export_csv(conn), mimetype="text/csv",
                            headers={"Content-Disposition": "attachment; filename=jobhub-places.csv"})
        return with_conn(go)

    @app.post("/api/places/import")
    def places_import():
        """Fill in HubSpot company IDs in bulk from the places CSV (Check file = ?dry=1)."""
        f = request.files.get("file")
        if not f:
            return jsonify(error="Choose a CSV file."), 400
        try:
            text = f.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            return jsonify(error="The file is not UTF-8 text (save it as CSV UTF-8)."), 400
        def go(conn):
            r = known.import_csv(conn, text, dry=request.args.get("dry") == "1")
            logs.get("import").info("places import%s: %d updated, %d unchanged, %d not found, %d errors",
                                    " (check only)" if r["dry"] else "", r["updated"], r["unchanged"],
                                    len(r["not_found"]), len(r["errors"]))
            return r
        return catalog(go)

    @app.delete("/api/places/<int:sid>")
    def places_delete(sid):
        return catalog(lambda conn: known.delete_site(conn, sid) or {"ok": True})

    @app.post("/api/stops/<int:sid>/save-place")
    def stop_save_place(sid):
        b = request.get_json(silent=True) or {}

        def go(conn, cfg):
            s = conn.execute("SELECT address, lat, lon FROM stops WHERE id=?", (sid,)).fetchone()
            if s and not (s["address"] or "").strip() and s["lat"] is not None:
                b["address"] = reverse_address(s["lat"], s["lon"])
            return service.save_place(conn, cfg, sid, b)
        return mutate(go)

    def _settings_status(cfg, n_devices, backups_list):
        """One short line per Settings group: (state, text); state ok / warn / "" (neutral)."""
        chans = notify.channels(cfg)
        alerts = " and ".join(({"iphone": f"iPhone ({n_devices} device{'s' if n_devices != 1 else ''})",
                                "pushover": "Pushover"})[c] for c in chans)
        app_url = cfg.app_url or ""
        return {
            "Me": ("ok", "Set") if cfg.tech_name and cfg.tech_email else ("warn", "Name or email missing"),
            "Work hours": ("", f"{cfg.work_days}, {cfg.work_start}–{cfg.work_end}"),
            "My phone (OwnTracks)": (("ok", f"{cfg.recorder_user} / {cfg.recorder_device}")
                                     if cfg.recorder_user and cfg.recorder_device else ("warn", "Pick your phone")),
            "My calendar": ("ok", "Link saved" + (" · invites on" if cfg.calendar_invites == "on" else ""))
                           if cfg.calendar_url else ("", "Not set up"),
            "My alerts": ("ok", "To " + alerts) if chans else ("warn", "No way to send alerts yet"),
            "My notes": ("", f"{len([x for x in (cfg.note_phrases or '').splitlines() if x.strip()])} quick phrases"),
            "Work AI agent": ("ok", f"Format {cfg.message_format}" + (" · signed" if cfg.report_signing_key else ""))
                             if cfg.mail_to else ("warn", "No agent address"),
            "Email": ("ok", "Set up") if cfg.smtp_user and cfg.smtp_password else ("warn", "Not set up"),
            "Address and access": ("ok", app_url) if app_url.startswith("https://") else
                                  (("warn", "Not https") if app_url else ("warn", "Not set")),
            "Pay rules": ("", "Lunch paid" if cfg.lunch_paid == "on" else "Lunch unpaid"),
            "OwnTracks Recorder": ("ok", "Set") if cfg.recorder_url else ("warn", "Not set up"),
            "Places": ("", {"osm": "OpenStreetMap", "osm_google": "OpenStreetMap, then Google",
                            "google": "Google"}.get(cfg.places_provider, cfg.places_provider)),
            "AI": ("ok", "Key set") if cfg.anthropic_key else ("", "Off (optional)"),
            "Receipts": ("", "Off" if cfg.receipt_reader == "off" else {"google_vision": "Google Vision",
                                                                         "claude": "Claude"}.get(cfg.receipt_reader,
                                                                                                  cfg.receipt_reader)),
            "Pushover": ("ok", "Set") if cfg.pushover_token else ("", "Not used"),
            "Road distance and grammar": ("", ", ".join(x for x, on in (("road distance", cfg.routing_url),
                                                                      ("grammar", cfg.languagetool_url)) if on)
                                          or "Off"),
            "Parts import": ("", "Service items with SKU: " + cfg.qbo_service_with_sku),
            "Stop detection": ("", f"Stops of {cfg.stop_min_minutes}+ min within {cfg.stop_radius_m} m"),
            "Log and backups": ("", f"Log {cfg.log_level} · {len(backups_list)} backup"
                                    f"{'s' if len(backups_list) != 1 else ''}"),
        }

    # ---- settings page ------------------------------------------------
    def settings_context(**extra):
        conn = db.connect(base.data_dir)
        try:
            ov = settings.overrides(conn)
            recent = notify.recent(conn)
            has_users = auth.has_users(conn)
        finally:
            conn.close()
        cfg = eff()
        values = {k: ov.get(k, "") for k, f in settings.FIELDS.items() if f["kind"] != "secret"}
        defaults = {k: getattr(base, k) for k, f in settings.FIELDS.items() if f["kind"] != "secret"}
        secret_info = {k: {"hint": settings.key_hint(getattr(cfg, k)),
                           "from_env": bool(getattr(base, k)) and not ov.get(k)}
                       for k in settings.SECRETS}
        conn = db.connect(base.data_dir)
        try:
            n_devices = len(webpush.devices(conn))
            me = _signed_in(conn)
            me_name = me["username"] if me is not None and me is not True else ""
        finally:
            conn.close()
        backups_list = backup.list_backups(base.data_dir)
        return dict(groups=settings.GROUPS, advanced=settings.ADVANCED, values=values,
                    status=_settings_status(cfg, n_devices, backups_list), me_name=me_name, n_devices=n_devices, defaults=defaults, secret_info=secret_info,
                    usage=UsageCounter(base.data_dir, "google").count(),
                    cap=cfg.google_daily_cap, provider=cfg.places_provider,
                    pushover_ready=notify.pushover_configured(cfg), recent=recent,
                    backups=backups_list,
                    has_password=bool(base.app_password) or has_users, **extra)

    @app.get("/settings")
    def settings_page():
        return render_template("settings.html", errors={}, saved=request.args.get("saved"),
                               **settings_context())

    @app.post("/settings")
    def settings_save():
        conn = db.connect(base.data_dir)
        try:
            errors = settings.save(conn, request.form)
        finally:
            conn.close()
        if errors:
            ctx = settings_context()
            ctx["values"] = {k: request.form.get(k, "") for k, f in settings.FIELDS.items()
                             if f["kind"] != "secret"}
            return render_template("settings.html", errors=errors, saved=None, **ctx), 400
        cfg = eff()
        logs.set_level(cfg.log_level)
        logs.get("settings").info("settings saved (log detail %s)", cfg.log_level)
        return redirect(url_for("settings_page", saved=1))

    @app.get("/settings/log")
    def settings_log():
        """The last lines of the JobHub log (also in the container log), newest last. ?download=1 saves it as a file."""
        text = "\n".join(logs.recent(int(request.args.get("n") or 300))) or "(nothing logged since the app started)"
        if request.args.get("download"):
            return Response(text + "\n", mimetype="text/plain",
                            headers={"Content-Disposition": "attachment; filename=jobhub-log.txt"})
        return Response(text + "\n", mimetype="text/plain")

    @app.post("/settings/test-google")
    def settings_test_google():
        """One real Google request (counts toward the daily cap) to validate the key."""
        cfg = replace(eff(), places_provider="google")
        try:
            found = places.get_provider(cfg).search_text("post office", 39.5, -98.35)
            return jsonify(ok=True, message=f"Google key works ({len(found)} results).")
        except PlacesError as e:
            return jsonify(ok=False, message=str(e))
        except Exception as e:
            return jsonify(ok=False, message=f"Test failed ({type(e).__name__}).")

    @app.post("/settings/test-calendar")
    def settings_test_calendar():
        """Reads the calendar (the link typed in the form, else the saved one): events this week, how many on site."""
        cfg = eff()
        url = (request.form.get("calendar_url") or "").strip() or cfg.calendar_url
        kw = (request.form.get("calendar_keyword") or "").strip() or cfg.calendar_keyword
        if not url:
            return jsonify(ok=False, message="Paste the ICS link first.")
        try:
            calendar_feed.clear_cache()
            n, on = calendar_feed.test(replace(cfg, calendar_url=url, calendar_keyword=kw))
        except calendar_feed.CalendarError as e:
            return jsonify(ok=False, message=str(e))
        try:
            now = int(time.time())
            ooo = len(calendar_feed.out_of_office(replace(cfg, calendar_url=url), now, now + 30 * 86400))
        except calendar_feed.CalendarError:
            ooo = 0
        return jsonify(ok=True, message=f"Read the calendar: {n} timed event{'s' if n != 1 else ''} in the next 7 days, "
                                       f"{on} marked “{kw}”." + ("" if on else " Add the word to an appointment to try it.")
                                       + f" Out of office in the next 30 days: {ooo} event{'s' if ooo != 1 else ''}"
                                       + (" (JobHub pauses alerts then)." if ooo else
                                          " (if you have some, publish the calendar with at least limited details)."))

    @app.post("/settings/test-email")
    def settings_test_email():
        """Sends a short test email using the form's values (else the saved ones); the password only from the saved
        settings unless one is typed."""
        cfg = eff()
        f = request.form
        try:
            port = int(f.get("smtp_port") or cfg.smtp_port)
        except ValueError:
            return jsonify(ok=False, message="The port must be a number.")
        t = replace(cfg, mail_to=(f.get("mail_to") or "").strip() or cfg.mail_to,
                    smtp_user=(f.get("smtp_user") or "").strip() or cfg.smtp_user,
                    smtp_password=(f.get("smtp_password") or "").strip() or cfg.smtp_password,
                    mail_from=(f.get("mail_from") or "").strip() or cfg.mail_from,
                    smtp_host=(f.get("smtp_host") or "").strip() or cfg.smtp_host, smtp_port=port)
        if not t.mail_to:
            return jsonify(ok=False, message="Fill in “Send reports to” first.")
        try:
            mailer.test(t)
        except mailer.MailError as e:
            return jsonify(ok=False, message=str(e))
        return jsonify(ok=True, message=f"Sent a test email to {t.mail_to}. Check that inbox (and its junk folder).")

    @app.post("/settings/test-invite")
    def settings_test_invite():
        """A 15-minute test event starting in 5 minutes, sent as an invite to "Send reports to" (saved settings)."""
        from . import calendar_out
        cfg = eff()
        if not mailer.enabled(cfg):
            return jsonify(ok=False, message="Save the Email settings first (address, Gmail address, App password).")
        now = int(time.time())
        ev = {"title": calendar_out.TITLE_PREFIX + "Test event", "start": now + 300, "end": now + 1200,
              "location": "", "desc": "A test from JobHub (Settings → Email). You can delete it."}
        try:
            calendar_out._send(cfg, f"test-{now}@{calendar_out.UID_DOMAIN}", 0, ev, "REQUEST")
        except mailer.MailError as e:
            return jsonify(ok=False, message=str(e))
        return jsonify(ok=True, message=f"Sent a test invite to {cfg.mail_to}. It should appear on that calendar in a "
                                        "minute or two (accept it if Outlook asks).")

    @app.post("/settings/test-grammar")
    def settings_test_grammar():
        """Uses the address typed in the form (even if not saved yet) and a fixed test sentence."""
        ok, message = grammar.test(request.form.get("languagetool_url") or eff().languagetool_url)
        return jsonify(ok=ok, message=message)

    @app.post("/settings/recorder/discover")
    def settings_recorder_discover():
        """List the users/devices the Recorder has, so they can be picked instead of typed."""
        cfg = eff()
        url = (request.form.get("recorder_url") or cfg.recorder_url).strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            return jsonify(ok=False, message="Enter the Recorder address first (http://host:8083).")
        try:
            found = recorder_mod.discover(url, cfg.recorder_auth)
        except Exception as e:
            return jsonify(ok=False, message=f"Could not reach the Recorder ({type(e).__name__}).")
        if not found:
            return jsonify(ok=False, message="Connected, but the Recorder has no users yet.")
        for u in found:
            for d in u["devices"]:
                d["last"] = (datetime.fromtimestamp(d["last_tst"], tz).strftime("%b %-d, %-I:%M %p")
                             if d["last_tst"] else "no data")
        return jsonify(ok=True, users=found)

    @app.post("/settings/backup-now")
    def settings_backup_now():
        cfg = eff()
        try:
            name = backup.snapshot(cfg.data_dir, cfg.app_tz, cfg.backup_keep or 7, stamp_time=True)
            return jsonify(ok=True, message=f"Saved {name}. Reload to see it in the list.")
        except Exception as e:
            return jsonify(ok=False, message=f"Backup failed ({type(e).__name__}).")

    @app.get("/settings/backup-full.zip")
    def settings_backup_full():
        """Everything to keep off the server: the database and the photos folder, in one download."""
        cfg = eff()
        f, name = backup.full_zip(cfg.data_dir, cfg.app_tz)
        return send_file(f, as_attachment=True, download_name=name, mimetype="application/zip")

    @app.get("/settings/backup/<name>")
    def settings_backup_download(name):
        if not backup.NAME.match(name):
            return jsonify(error="not found"), 404
        path = os.path.join(backup.folder(base.data_dir), name)
        if not os.path.isfile(path):
            return jsonify(error="not found"), 404
        return send_file(path, as_attachment=True, download_name=name)

    @app.post("/settings/test-pushover")
    def settings_test_pushover():
        """Send one real test notification to validate the Pushover keys."""
        cfg = eff()
        try:
            notify.send_pushover(cfg, "JobHub", "Test notification – Pushover is working.", 0,
                        cfg.app_url or None)
            ok, msg = True, "Sent. Check your phone."
        except notify.NotifyError as e:
            ok, msg = False, str(e)
        conn = db.connect(base.data_dir)
        try:
            notify.record(conn, "JobHub test", "Test notification", ok, None if ok else msg)
        finally:
            conn.close()
        return jsonify(ok=ok, message=msg)

    @app.get("/manifest.webmanifest")
    def manifest():
        icon = lambda n: url_for("static", filename=f"icon-{n}.png")  # noqa: E731
        return Response(json.dumps({
            "name": "JobHub", "short_name": "JobHub", "start_url": "/", "scope": "/",
            "display": "standalone", "background_color": "#ffffff", "theme_color": "#0b66d0",
            "icons": [{"src": icon(192), "sizes": "192x192", "type": "image/png"},
                      {"src": icon(512), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
        }), mimetype="application/manifest+json")

    if start_background is None:  # real deployments only: not tests, not sample mode
        start_background = (not client_given and os.environ.get("SAMPLE_DATA") != "1"
                            and os.environ.get("DISABLE_ALERTS") != "1")
    if start_background:
        logs.start_watchdog()
        alerts.start(base, client)
        backup.start(base, eff)

    return app

"""The persisted day: detected stops/drives are materialized into editable rows.

Edits live in the stops/drives tables on top of detection; raw points are never
touched. Drives are derived from the stop order (one between each neighbouring
pair) and keep their notes / edited times while the pair still exists.

Totals rules (documented here because the UI and PDF rely on them):
  * on-site time counts every stop that is a real stop and not Personal, Lunch or Traffic, plus
    short stops the user has Confirmed;
  * a drive counts unless one of its two ends is a Personal or Lunch stop, except that lunch between two different
    work stops is part of the trip, so the drives before and after it count (see drive_counts);
  * a Traffic stop (a slow-down mistaken for a stop) is not on-site time; its minutes count as drive time;
  * "draft" counts Draft stops of kind 'stop' (Draft short stops are clutter and
    are counted separately).
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import calendar_feed, detect, offwork, parts, photos as photo_store, points as point_store, routing
from .errors import EditError
from .geo import haversine_m
from .places import known

STATUSES = ("Draft", "Confirmed", "Personal", "Lunch", "Traffic")
OFF_CLOCK = ("Personal", "Lunch")   # not work: the stop and the drives to and from it are excluded

# What a stop is for (`stops.stop_type`), picked first on the stop card. The time rules still run on the status:
# a type listed in TYPE_STATUS sets that status (Gas is on the road like Traffic: its minutes are drive time,
# not on-site time); the others are Draft until confirmed. Stops saved before types existed derive one.
STOP_TYPES = {"job": "Job", "vendor": "Vendor", "office": "Office", "gas": "Gas", "break": "Short break",
              "lunch": "Lunch", "personal": "Personal", "traffic": "Traffic"}
# gas and a short break (restroom, coffee) run on the Traffic time rules: paid, counted as drive time, not on-site time
TYPE_STATUS = {"gas": "Traffic", "break": "Traffic", "lunch": "Lunch", "personal": "Personal", "traffic": "Traffic"}
STATUS_TYPE = {"Lunch": "lunch", "Personal": "personal", "Traffic": "traffic"}
FUEL_CATEGORIES = ("amenity=fuel", "place=fuel", "google=gas_station")


def _type_fits(t, status):
    return TYPE_STATUS.get(t) == status if t in TYPE_STATUS else status in ("Draft", "Confirmed")


def stop_type(row, site_kind=""):
    """The stop's type: the stored one when it agrees with the status, else one derived from the status and the
    saved place ('' = not chosen yet, a new Draft stop)."""
    st, t = row["status"] or "Draft", row["stop_type"]
    if t in STOP_TYPES and _type_fits(t, st):
        return t
    if st in STATUS_TYPE:
        return STATUS_TYPE[st]
    if site_kind in ("vendor", "office"):
        return site_kind
    return "job" if st == "Confirmed" or site_kind in ("client", "home") else ""

# Work categories (the SOP's seven, plus Site survey). The value is how the hours are billed: hourly (time and
# material), project (tracked against a quote or migration), non_billable, or "" for Site survey (a walk-through
# before a quote: the office decides per job whether it is billed; added 2026-12-04, the user's decision).
# The technician only picks the category.
WORK_CATEGORIES = {
    "Quoted project": "project", "Time & Material": "hourly", "White-label migration": "project",
    "Internal operations": "non_billable", "Administrative": "non_billable",
    "Customer outreach": "non_billable", "Training": "non_billable",
    "Site survey": "",
}
VISIT_RESULTS = {"complete": "Complete", "return": "Return visit needed",
                 "waiting_parts": "Waiting for parts", "waiting_customer": "Waiting for customer"}
# "waiting" (parts or customer, before the split on 2026-11-24) is read as waiting for parts (db migration, old Undo)
VISIT_ALIASES = {"waiting": "waiting_parts"}
OPEN_RESULTS = ("return", "waiting_parts", "waiting_customer")     # the job is not done: the next visit continues it


def visit_code(v):
    v = (v or "").strip()
    return VISIT_ALIASES.get(v, v)




# ---- time helpers ------------------------------------------------------
def day_range(date, tz):
    d = datetime.fromisoformat(date).replace(tzinfo=ZoneInfo(tz))
    return int(d.timestamp()), int((d + timedelta(days=1)).timestamp()) - 1


def now_if_today(cfg, date, now=None):
    """The current time when `date` is today (detection keeps the last stop open), else None."""
    now = now or int(time.time())
    lo, hi = day_range(date, cfg.app_tz)
    return now if lo <= now <= hi else None


def parse_time(cfg, date, text):
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            t = datetime.strptime(str(text).strip(), fmt)
            break
        except ValueError:
            continue
    else:
        raise EditError("Times must look like 14:30.")
    d = datetime.fromisoformat(date).replace(
        hour=t.hour, minute=t.minute, second=t.second, tzinfo=ZoneInfo(cfg.app_tz))
    return int(d.timestamp())


def fmt_time(cfg, ts):
    return datetime.fromtimestamp(ts, ZoneInfo(cfg.app_tz)).strftime("%H:%M")


def clock_minutes(a, b):
    """Minutes between two times as the clock shows them (fmt_time drops the seconds), so 08:56 to 09:00 is 4 and
    back-to-back rows add up to the whole span (the user's report review, 2026-12-04)."""
    return int(b // 60 - a // 60)


# ---- points ------------------------------------------------------------
def kept_points(conn, cfg, date, lo=None, hi=None):
    s, e = day_range(date, cfg.app_tz)
    rows = conn.execute(
        "SELECT tst_utc AS tst, lat, lon, acc FROM points "
        "WHERE device=? AND tst_utc BETWEEN ? AND ? ORDER BY tst_utc",
        (cfg.recorder_device, s if lo is None else lo, e if hi is None else hi))
    return [dict(r) for r in rows if r["acc"] is None or r["acc"] <= cfg.max_acc_m]


def _dist(conn, cfg, date, a, b):
    pts = kept_points(conn, cfg, date, a, b)
    return sum(haversine_m(p["lat"], p["lon"], q["lat"], q["lon"])
               for p, q in zip(pts, pts[1:]))


# ---- row access --------------------------------------------------------
def _ordered(conn, date):
    return conn.execute("SELECT * FROM stops WHERE date=? ORDER BY arrive_utc, id",
                        (date,)).fetchall()


def _stop(conn, sid):
    r = conn.execute("SELECT * FROM stops WHERE id=?", (sid,)).fetchone()
    if not r:
        raise EditError("That stop no longer exists.")
    return r


def _resequence(conn, date):
    for i, r in enumerate(_ordered(conn, date), 1):
        conn.execute("UPDATE stops SET seq=? WHERE id=?", (i, r["id"]))


GAP_SPEED_MS = 11.2      # about 25 mph: used to estimate a drive the phone did not record
GAP_MIN_DRIVE_S = 300


def data_gap(conn, cfg, date, start, end):
    """The longest stretch with no location points between start and end, as (from_ts, to_ts), or None
    when it is not longer than the max-gap setting."""
    times = [start] + [p["tst"] for p in kept_points(conn, cfg, date, start, end)] + [end]
    best = max(zip(times, times[1:]), key=lambda g: g[1] - g[0], default=None)
    if best and best[1] - best[0] > cfg.stop_max_gap_min * 60:
        return best
    return None


def stop_pos(conn, cfg, date, r):
    """Where a stop was, for distances: its GPS position, or its saved place's when the stop has no GPS of its own
    (added by hand, or its times were moved to when the phone sent nothing). Returns (lat, lon, from_place)."""
    site = conn.execute("SELECT lat, lon FROM known_sites WHERE id=?", (r["known_site_id"],)).fetchone() \
        if r["known_site_id"] else None
    if site is None or site["lat"] is None:
        return r["lat"], r["lon"], False
    if r["lat"] is None or not kept_points(conn, cfg, date, r["arrive_utc"], r["depart_utc"]):
        return site["lat"], site["lon"], True
    return r["lat"], r["lon"], False


def _straight_m(conn, cfg, date, a, b):
    pa, pb = stop_pos(conn, cfg, date, a), stop_pos(conn, cfg, date, b)
    if pa[0] is None or pb[0] is None:
        return None
    return haversine_m(pa[0], pa[1], pb[0], pb[1])


def quiet_gap(conn, cfg, date, a, b):
    """The phone went quiet at stop a and its departure was estimated (detect: quiet phone): the silence from the
    last point at a to the first point after it, as (from_ts, to_ts), or None."""
    pts = kept_points(conn, cfg, date, a["arrive_utc"], b["arrive_utc"])
    at = [p["tst"] for p in pts if p["tst"] <= a["depart_utc"]]
    after = [p["tst"] for p in pts if p["tst"] > a["depart_utc"]]
    if at and after and a["depart_utc"] - at[-1] > cfg.stop_max_gap_min * 60:
        return at[-1], after[0]
    return None


def _times_typed(a, b):
    """True when you typed the departure of stop a or the arrival of stop b: those times are trusted as they are."""
    return bool(a["times_edited"] or a["depart_set"] or b["times_edited"] or b["arrive_set"])


def _hole_after_leaving(conn, cfg, date, dep, gap):
    """True when the phone recorded you driving off and went silent later in the trip (Nov 25: left 11:18, points
    to 11:48, the phone died, arrival typed 12:06). The departure is then real and is kept; only a silence that
    begins when you left moves the start of the drive."""
    if gap[0] <= dep:
        return False
    first = next((p["tst"] for p in kept_points(conn, cfg, date, dep, gap[0]) if p["tst"] > dep), None)
    return first is not None and first - dep <= cfg.stop_max_gap_min * 60


def _gap_estimate(conn, cfg, date, a, b, dep, arr, dist):
    """A drive that crosses a hole in the data (phone off or frozen) is not an hour long just because the phone was
    silent. Unless you typed one of the times yourself, assume the trip took distance / ~25 mph (min 5 min) and ended
    when the next point arrived. Returns the departure to use."""
    if _times_typed(a, b):
        return dep
    gap = data_gap(conn, cfg, date, dep, arr)
    if not gap or _hole_after_leaving(conn, cfg, date, dep, gap):
        return dep
    if not dist and a["lat"] is not None and b["lat"] is not None:
        dist = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) * CROW_FLIES_FACTOR
    est = max(GAP_MIN_DRIVE_S, int(dist / GAP_SPEED_MS))
    return max(dep, arr - est)


CROW_FLIES_FACTOR = 1.25   # straight-line to road distance, only when a drive has no GPS points
SHORT_GPS_FACTOR = 0.9     # GPS distance under this share of the straight line: points are missing, estimate instead


def rebuild_drives(conn, cfg, date):
    stops = _ordered(conn, date)
    existing = {(d["from_stop_id"], d["to_stop_id"]): d for d in
                conn.execute("SELECT * FROM drives WHERE date=?", (date,))}
    keep = set()
    for seq, (a, b) in enumerate(zip(stops, stops[1:]), 1):
        d = existing.get((a["id"], b["id"]))
        if d and d["edited"]:
            dep, arr = d["depart_utc"], d["arrive_utc"]
        else:
            dep, arr = a["depart_utc"], max(b["arrive_utc"], a["depart_utc"])
        dist = _dist(conn, cfg, date, dep, arr)
        line = _straight_m(conn, cfg, date, a, b)
        est = bool(line is not None and dist < line * SHORT_GPS_FACTOR)
        if est:
            # no points, or fewer than a straight line needs (the phone missed part of the trip): estimate
            dist = line * CROW_FLIES_FACTOR
        if not (d and d["edited"]):
            dep = _gap_estimate(conn, cfg, date, a, b, dep, arr, dist)     # same distance as the mileage
        if d:
            conn.execute("UPDATE drives SET seq=?, depart_utc=?, arrive_utc=?, "
                         "distance_m=?, distance_est=? WHERE id=?", (seq, dep, arr, dist, int(est), d["id"]))
            keep.add(d["id"])
        else:
            cur = conn.execute(
                "INSERT INTO drives(date,seq,from_stop_id,to_stop_id,depart_utc,"
                "arrive_utc,distance_m,distance_est,edited) VALUES (?,?,?,?,?,?,?,?,0)",
                (date, seq, a["id"], b["id"], dep, arr, dist, int(est)))
            keep.add(cur.lastrowid)
    for d in existing.values():
        if d["id"] not in keep:
            conn.execute("DELETE FROM drives WHERE id=?", (d["id"],))


def _owners(cfg):
    from .settings import owner_emails
    return owner_emails(cfg)


def _finish(conn, cfg, date):
    known.fill_stop_hubspot(conn)      # confirmed stops on a place with a HubSpot company ID get it (never rewritten)
    _resequence(conn, date)
    rebuild_drives(conn, cfg, date)
    conn.commit()


# ---- materialize / sync ------------------------------------------------
def is_processed(conn, date):
    r = conn.execute("SELECT processed_at FROM days WHERE date=?", (date,)).fetchone()
    return bool(r and r["processed_at"])


def _mark_processed(conn, date, params):
    import json
    conn.execute(
        "INSERT INTO days(date, processed_at, params_json) VALUES (?,?,?) "
        "ON CONFLICT(date) DO UPDATE SET processed_at=excluded.processed_at, "
        "params_json=excluded.params_json",
        (date, datetime.now(timezone.utc).isoformat(), json.dumps(params)))


def _insert_detected(conn, date, it):
    conn.execute(
        "INSERT INTO stops(date,lat,lon,arrive_utc,depart_utc,kind,status,source,edited)"
        " VALUES (?,?,?,?,?,?,'Draft','detected',0)",
        (date, it["lat"], it["lon"], it["arrive"], it["depart"], it["kind"]))


def apply_places(conn, date):
    """Pre-fill untouched Draft stops that sit on a saved Home/Office/Vendor place, else on a saved client (only a
    real stop, and only when exactly one client fits there: with two in one building the page asks)."""
    for s in _ordered(conn, date):
        if s["status"] != "Draft" or s["edited"] or s["business_name"] or s["lat"] is None:
            continue
        site = known.match_place(conn, s["lat"], s["lon"])
        if site:
            conn.execute(
                "UPDATE stops SET business_name=?, address=?, category=?, known_site_id=?, status=? "
                "WHERE id=?", (site["name"], site["address"] or "", f"place={site['kind']}",
                               site["id"], site["default_status"] or "Draft", s["id"]))
        elif (s["kind"] or "stop") == "stop" and not s["stop_type"]:
            fits = known.clients_at(conn, s["lat"], s["lon"])
            if len(fits) == 1:
                _set(conn, s["id"], _client_fill(fits[0]))
    apply_trip(conn, date)


# ---- what JobHub filled in by itself (`stops.auto_fill`, JSON) ---------------
# site: the saved client it put on the stop; cal: {uid, <field>: value} taken from the matching appointment;
# no: a client you said you were not at ("Not here?"). Values you typed or changed are never touched.
CAL_FIELDS = {"work_category": "category", "ticket": "ticket", "qbo_estimate": "estimate"}   # stop column: calendar key


def auto_fill(s):
    try:
        return json.loads(s["auto_fill"] or "{}")
    except ValueError:
        return {}


def _set(conn, sid, upd):
    conn.execute(f"UPDATE stops SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), sid))


def _client_fill(site):
    return {"business_name": site["name"], "address": site["address"] or "", "category": "place=client",
            "known_site_id": site["id"], "stop_type": "job", "auto_fill": json.dumps({"site": site["id"]})}


def _filled_client(s):
    """JobHub put this saved client on the stop and it is still the one there."""
    a = auto_fill(s)
    return bool(a.get("site") and a["site"] == s["known_site_id"])


def _clear_fill(s):
    """The columns that take back what JobHub filled in (the client, and appointment details you did not change)."""
    cal = auto_fill(s).get("cal") or {}
    return {"business_name": "", "address": "", "category": "", "known_site_id": None, "hubspot_company_id": None,
            "auto_fill": None, **{k: None for k in CAL_FIELDS if cal.get(k) and s[k] == cal[k]}}


def not_here(conn, cfg, sid):
    """"Not here?": take the filled-in client off the stop. Notes, parts and photos stay; that client is not put
    back on this stop."""
    s = _stop(conn, sid)
    if s["status"] != "Draft" or not _filled_client(s):
        raise EditError("This stop was not filled in by JobHub. Change the name on the stop instead.")
    _set(conn, sid, {**_clear_fill(s), "stop_type": None, "edited": 1,
                     "auto_fill": json.dumps({"no": s["known_site_id"]})})
    _finish(conn, cfg, s["date"])
    return s["date"]


def client_choices(conn, s):
    """Saved clients an unnamed Draft stop could be at (the page offers them as buttons)."""
    return _clients_for(conn, s) if s["status"] == "Draft" and (s["kind"] or "stop") == "stop" else []


def _clients_for(conn, s):
    if s["business_name"] or s["lat"] is None:
        return []
    no = auto_fill(s).get("no")
    return [r for r in known.clients_at(conn, s["lat"], s["lon"]) if r["id"] != no]


def _fill_calendar(conn, stops, events):
    """Copy the category, ticket and estimate of the appointment a Draft job matches by name or address into its
    empty fields, each once (a field you clear stays clear). When the appointment turns out to belong to another
    stop, values it left here untouched are taken back. Returns True when something changed."""
    seen = {_cal_id(e) for e in events}
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM stops WHERE id IN (%s)" % ",".join("?" * len(stops)),
                                             [st["id"] for st in stops])}
    changed = False
    for st in stops:
        s = rows.get(st["id"])
        if s is None or s["status"] != "Draft" or st["kind"] != "stop":
            continue
        auto = auto_fill(s)
        cal = dict(auto.get("cal") or {})
        c = st.get("calendar") if st["stop_type"] == "job" and (st.get("calendar") or {}).get("named") else None
        upd = {}
        if cal and (not c or c["id"] != cal["uid"]) and cal["uid"] in seen:
            upd = {k: None for k in CAL_FIELDS if cal.get(k) and s[k] == cal[k]}
            cal = {}
        if c:
            if cal.get("uid") != c["id"]:
                cal = {"uid": c["id"]}
            for k, src in CAL_FIELDS.items():
                val = str(c.get(src) or "").strip()
                val = hubspot_ticket_id(val)[:80] if k == "ticket" else val[:40]
                if val and k not in cal and not upd.get(k, s[k]):
                    upd[k] = cal[k] = val
        if cal != (auto.get("cal") or {}):
            auto = {**auto, "cal": cal}
            upd["auto_fill"] = json.dumps({k: v for k, v in auto.items() if v})
        if upd:
            _set(conn, st["id"], upd)
            changed = True
    if changed:
        conn.commit()
    return changed


def _filled_text(s, st):
    """For the page: what was filled in ({place, calendar: the appointment's start}), or None."""
    if s["status"] != "Draft":
        return None
    cal, c = auto_fill(s).get("cal") or {}, st.get("calendar") or {}
    start = c.get("start", "") if cal and c.get("id") == cal.get("uid") and any(
        cal.get(k) and s[k] == cal[k] for k in CAL_FIELDS) else ""
    place = _filled_client(s)
    return {"place": place, "calendar": start} if place or start else None


# ---- Go to a place (Home page) --------------------------------------------
TRIP_MAX_S = 12 * 3600       # a trip you started this long ago is forgotten
TRIP_NEAR_M = 300            # the stop must be this close to the place (or inside its radius)
TRIP_EARLY_S = 120           # a stop that began just before you tapped still counts (tapped in the driveway)
KIND_TYPE = {"client": "job", "vendor": "vendor", "office": "office", "home": "personal"}


def active_trip(conn, now=None):
    """The place you are heading to (Home page → Go to a place), until a stop there is filled in or you cancel."""
    now = now or int(time.time())
    r = conn.execute("SELECT t.*, k.name, k.address, k.kind, k.lat, k.lon, k.radius_m FROM trips t "
                     "JOIN known_sites k ON k.id=t.site_id WHERE t.cleared=0 ORDER BY t.id DESC LIMIT 1").fetchone()
    if not r or now - r["set_at"] > TRIP_MAX_S:
        return None
    return r


def start_trip(conn, cfg, site_id, now=None):
    now = now or int(time.time())
    site = conn.execute("SELECT * FROM known_sites WHERE id=?", (site_id,)).fetchone()
    if not site:
        raise EditError("That place no longer exists.")
    date = datetime.fromtimestamp(now, ZoneInfo(cfg.app_tz)).date().isoformat()
    conn.execute("UPDATE trips SET cleared=1 WHERE cleared=0")
    conn.execute("INSERT INTO trips(site_id, date, set_at) VALUES (?,?,?)", (site_id, date, now))
    conn.commit()
    return site


def cancel_trip(conn):
    conn.execute("UPDATE trips SET cleared=1 WHERE cleared=0")
    conn.commit()


def apply_trip(conn, date):
    """When you picked a place on the Home page and then stop there, the stop is filled in with that place (name,
    address, saved place, type) without asking. Only the first stop near it that began after you tapped, with no
    name yet (or a name filled in from a saved place, never one you typed), and only once."""
    t = active_trip(conn)
    if not t or t["stop_id"] or t["date"] != date or t["lat"] is None:
        return None
    near = max(TRIP_NEAR_M, t["radius_m"] or 0)
    for s in _ordered(conn, date):
        if s["arrive_utc"] < t["set_at"] - TRIP_EARLY_S or s["lat"] is None:
            continue
        if haversine_m(s["lat"], s["lon"], t["lat"], t["lon"]) > near:
            continue
        if s["edited"] or s["status"] == "Confirmed" or (s["business_name"] and not s["known_site_id"]):
            return None          # you already dealt with it
        typ = KIND_TYPE.get(t["kind"] or "client", "job")
        status = TYPE_STATUS.get(typ, "Draft")
        _set(conn, s["id"], {"business_name": t["name"], "address": t["address"] or "", "known_site_id": t["site_id"],
                             "category": f"place={t['kind'] or 'client'}", "stop_type": typ, "status": status,
                             "auto_fill": json.dumps({"site": t["site_id"]}) if typ == "job" else None})
        conn.execute("UPDATE trips SET stop_id=?, cleared=1 WHERE id=?", (s["id"], t["id"]))
        return s["id"]
    return None


def last_trip(conn, date):
    """The trip that filled in a stop today (for the Home page: "Arrived at X, stop filled in")."""
    return conn.execute("SELECT t.stop_id, t.set_at, k.name FROM trips t JOIN known_sites k ON k.id=t.site_id "
                        "WHERE t.date=? AND t.stop_id IS NOT NULL ORDER BY t.id DESC LIMIT 1", (date,)).fetchone()


def _after_end(conn, cfg, date, arrive):
    """Once End day is set, nothing that begins after it is added to the day."""
    end = day_marks(conn, cfg, date)["end_ts"]
    return bool(end) and arrive > end + END_SLACK_S


def materialize(conn, cfg, date, kept, run_cfg):
    items, _ = detect.detect(kept, run_cfg, now=now_if_today(cfg, date))
    for it in items:
        if _after_end(conn, cfg, date, it["arrive"]):
            continue
        _insert_detected(conn, date, it)
    _mark_processed(conn, date, {"min": run_cfg.stop_min_minutes,
                                 "radius": run_cfg.stop_radius_m,
                                 "gap": run_cfg.stop_max_gap_min})
    apply_places(conn, date)
    offwork.apply_to_stops(conn, cfg, date)      # stops while off work default to Personal
    _finish(conn, cfg, date)


def sync_new(conn, cfg, date, kept, run_cfg):
    """Add stops detected since the day was materialized, and let stops that are still
    going (you are on site) grow. Untouched Draft stops follow the detection exactly; a
    stop you edited or confirmed keeps its details and pin, and only grows in time
    unless you set its times yourself."""
    items, _ = detect.detect(kept, run_cfg, now=now_if_today(cfg, date))
    added = 0
    for it in items:
        ov = [s for s in _ordered(conn, date)
              if s["arrive_utc"] < it["depart"] and it["arrive"] < s["depart_utc"]]
        if not ov:
            if _after_end(conn, cfg, date, it["arrive"]):
                continue
            _insert_detected(conn, date, it)
            added += 1
            continue
        if len(ov) != 1 or ov[0]["source"] != "detected":
            continue
        s = ov[0]
        if not s["edited"] and s["status"] == "Draft":
            conn.execute("UPDATE stops SET arrive_utc=?, depart_utc=?, lat=?, lon=?, "
                         "kind=? WHERE id=?", (it["arrive"], it["depart"], it["lat"],
                                               it["lon"], it["kind"], s["id"]))
        elif (not s["times_edited"] and
              ((not s["depart_set"] and it["depart"] > s["depart_utc"]) or
               (not s["arrive_set"] and it["arrive"] < s["arrive_utc"]))):
            arrive = s["arrive_utc"] if s["arrive_set"] else min(s["arrive_utc"], it["arrive"])
            depart = s["depart_utc"] if s["depart_set"] else max(s["depart_utc"], it["depart"])
            if _free(conn, date, s["id"], arrive, depart):
                kind = "stop" if depart - arrive >= run_cfg.stop_min_minutes * 60 else s["kind"]
                conn.execute("UPDATE stops SET arrive_utc=?, depart_utc=?, kind=? WHERE id=?",
                             (arrive, depart, kind, s["id"]))
    apply_places(conn, date)
    offwork.apply_to_stops(conn, cfg, date)      # stops while off work default to Personal
    _finish(conn, cfg, date)
    return added


def _free(conn, date, sid, a, d):
    """True when [a, d] overlaps no other stop (so growing a stop can't collide)."""
    return not any(o["id"] != sid and o["arrive_utc"] < d and a < o["depart_utc"]
                   for o in _ordered(conn, date))


def redetect(conn, cfg, date, kept, run_cfg):
    """Discard detected stops (and all their edits) and detect again. Manual stops stay."""
    snapshot_day(conn, date, "Re-detected the day")
    gone = [r["id"] for r in conn.execute("SELECT id FROM stops WHERE date=? AND source!='manual'", (date,))]
    # photos are kept: each goes to the new stop that covers the middle of its old stop's time
    pics = conn.execute("SELECT p.id, (s.arrive_utc + s.depart_utc) / 2 AS mid FROM photos p JOIN stops s ON s.id=p.stop_id "
                        "WHERE s.date=? AND s.source!='manual'", (date,)).fetchall()
    buys = conn.execute("SELECT pu.id, (s.arrive_utc + s.depart_utc) / 2 AS mid FROM purchases pu JOIN stops s "
                        "ON s.id=pu.stop_id WHERE s.date=? AND s.source!='manual'", (date,)).fetchall()
    # stable IDs carry over the same way: each goes to the new stop covering the middle of its old stop
    uids = conn.execute("SELECT uid, (arrive_utc + depart_utc) / 2 AS mid FROM stops WHERE date=? AND source!='manual' "
                        "ORDER BY arrive_utc", (date,)).fetchall()
    parts.release_stops(conn, gone)
    conn.executemany("DELETE FROM follow_ups WHERE stop_id=?", [(i,) for i in gone])
    conn.executemany("DELETE FROM fuel WHERE stop_id=?", [(i,) for i in gone])
    conn.execute("DELETE FROM stops WHERE date=? AND source!='manual'", (date,))
    conn.execute("DELETE FROM drives WHERE date=?", (date,))
    materialize(conn, cfg, date, kept, run_cfg)
    for p in pics:
        to = conn.execute("SELECT id FROM stops WHERE date=? AND arrive_utc<=? AND depart_utc>=? ORDER BY arrive_utc LIMIT 1",
                          (date, p["mid"], p["mid"])).fetchone()
        if to:
            conn.execute("UPDATE photos SET stop_id=? WHERE id=?", (to["id"], p["id"]))
    for p in buys:          # purchases too (they stay in truck stock either way)
        to = conn.execute("SELECT id FROM stops WHERE date=? AND arrive_utc<=? AND depart_utc>=? ORDER BY arrive_utc LIMIT 1",
                          (date, p["mid"], p["mid"])).fetchone()
        conn.execute("UPDATE purchases SET stop_id=? WHERE id=?", (to["id"] if to else None, p["id"]))
    taken = set()
    for u in uids:
        to = conn.execute("SELECT id FROM stops WHERE date=? AND source!='manual' AND arrive_utc<=? AND depart_utc>=? "
                          "ORDER BY arrive_utc LIMIT 1", (date, u["mid"], u["mid"])).fetchone()
        if to and to["id"] not in taken and u["uid"]:
            taken.add(to["id"])
            conn.execute("UPDATE stops SET uid=? WHERE id=?", (u["uid"], to["id"]))
    conn.commit()


# ---- day start / end marks -----------------------------------------------
def day_marks(conn, cfg, date):
    r = conn.execute("SELECT * FROM day_marks WHERE date=?", (date,)).fetchone()
    s, e = (r["start_utc"], r["end_utc"]) if r else (None, None)
    return {"start": fmt_time(cfg, s) if s else "", "end": fmt_time(cfg, e) if e else "",
            "start_ts": s, "end_ts": e}


def set_mark(conn, cfg, date, which, time_text=None, clear=False, ts=None):
    """Record when the work day started or ended. Time defaults to now (today only)."""
    if which not in ("start", "end"):
        raise EditError("Choose start or end.")
    col = f"{which}_utc"
    if clear:
        conn.execute("UPDATE day_marks SET %s=NULL WHERE date=?" % col, (date,))
        conn.commit()
        return date
    if ts is not None:
        pass
    elif time_text:
        ts = parse_time(cfg, date, time_text)
    else:
        now = int(time.time())
        lo, hi = day_range(date, cfg.app_tz)
        if not lo <= now <= hi:
            raise EditError("Enter a time for days other than today.")
        ts = now
    cur = day_marks(conn, cfg, date)
    other = cur["end_ts"] if which == "start" else cur["start_ts"]
    if other and ((which == "start" and ts >= other) or (which == "end" and ts <= other)):
        raise EditError("The day must end after it starts.")
    conn.execute("INSERT INTO day_marks(date) VALUES (?) ON CONFLICT(date) DO NOTHING", (date,))
    conn.execute("UPDATE day_marks SET %s=? WHERE date=?" % col, (ts, date))
    conn.commit()
    return date


def off_clock_edge(s):
    """A stop that frames the work day from outside: Personal, Lunch or a Short break (not Gas or Traffic)."""
    t = s["stop_type"] if "stop_type" in s.keys() else ""
    return s["status"] in OFF_CLOCK or (s["status"] == "Traffic" and t == "break")


def mark_from_stop(conn, cfg, sid, which):
    """Make a stop the start or the end of the work day. At a work stop (job, vendor, office, gas) the day
    starts when you arrived and ends when you left. At a stop off the clock (Personal, Lunch, Short break:
    home, breakfast) it is the other way round: the day starts when you LEFT it and ends when you ARRIVED, and a
    Lunch or Short break stop becomes Personal (it is outside the work day)."""
    s = _stop(conn, sid)
    if which not in ("start", "end"):
        raise EditError("Choose start or end.")
    off = off_clock_edge(s)
    if which == "start":
        ts = s["depart_utc"] if off else s["arrive_utc"]
    else:
        ts = s["arrive_utc"] if off else s["depart_utc"]
    date = s["date"]
    set_mark(conn, cfg, date, which, ts=ts)       # validates the order before anything else changes
    # everything outside the work day is Personal: stops before the start, stops after the end
    ordered = _ordered(conn, date)
    out = [o for o in ordered if o["id"] != sid and o["status"] != "Personal" and (
        o["arrive_utc"] < s["arrive_utc"] if which == "start" else o["arrive_utc"] > s["arrive_utc"])]
    if off and s["status"] != "Personal":
        out.append(s)
    if out:
        snapshot_day(conn, date, "Start day here" if which == "start" else "End day here")
        for o in out:
            conn.execute("UPDATE stops SET status='Personal', edited=1 WHERE id=?", (o["id"],))
        _finish(conn, cfg, date)
    return date


def end_at_home(conn, cfg, date, time_text=None):
    """Basic end-of-day: end the day at the saved Home place. Uses the last stop if it is already a
    Personal stop there; otherwise adds a one-minute Personal Home stop (no GPS) at the given time/now."""
    home = conn.execute("SELECT * FROM known_sites WHERE kind='home' AND lat IS NOT NULL ORDER BY id LIMIT 1").fetchone()
    stops = _ordered(conn, date)
    last = stops[-1] if stops else None
    if last is not None and last["status"] == "Personal" and (
            home is None or last["known_site_id"] == home["id"]
            or (last["lat"] is not None and haversine_m(last["lat"], last["lon"], home["lat"], home["lon"]) <= 200)):
        return mark_from_stop(conn, cfg, last["id"], "end")
    if home is None:
        raise EditError("Save your Home first (Places page), or tap End day.")
    if time_text:
        a = parse_time(cfg, date, time_text)
    else:
        a = int(time.time())
    lo, hi = day_range(date, cfg.app_tz)
    if time_text is None and not lo <= a <= hi:
        raise EditError("Enter a time for days other than today.")
    d = a + 60
    _check_window(conn, cfg, date, None, a, min(d, hi))
    conn.execute(
        "INSERT INTO stops(date,lat,lon,arrive_utc,depart_utc,business_name,address,known_site_id,category,"
        "kind,status,source,edited) VALUES (?,?,?,?,?,?,?,?,?,'stop','Personal','manual',1)",
        (date, home["lat"], home["lon"], a, min(d, hi), home["name"], home["address"] or "", home["id"], "place=home"))
    _finish(conn, cfg, date)
    set_mark(conn, cfg, date, "end", ts=a)
    return date


# ---- saved place for a picked type ---------------------------------------
HOME_NEAR_M = 300      # a Personal stop this close to Home is Home


def _place_for_type(conn, s, t):
    """Picking Office fills the saved Office (nearest one); picking Personal at Home fills Home; picking Job on a
    stop with no name fills the saved client there when exactly one fits.
    Only when the stop has no name yet, or its name came from a saved place of another kind."""
    if t == "job":
        fits = _clients_for(conn, s)
        return fits[0] if len(fits) == 1 else None
    kind = {"office": "office", "personal": "home"}.get(t)
    if not kind:
        return None
    if (s["business_name"] or "").strip():
        cur = conn.execute("SELECT kind FROM known_sites WHERE id=?", (s["known_site_id"],)).fetchone() \
            if s["known_site_id"] else None
        if not cur or (cur["kind"] or "client") == kind:
            return None
    rows = conn.execute("SELECT * FROM known_sites WHERE kind=?", (kind,)).fetchall()
    if not rows:
        return None
    if s["lat"] is None:
        return rows[0] if len(rows) == 1 and kind == "office" else None
    dist = lambda r: haversine_m(s["lat"], s["lon"], r["lat"], r["lon"]) if r["lat"] is not None else 1e12
    best = min(rows, key=dist)
    if kind == "home" and dist(best) > max(HOME_NEAR_M, best["radius_m"] or 0):
        return None        # a Personal errand somewhere else stays unnamed
    return best


# ---- one-tap confirm for saved places -----------------------------------
def suggestion(conn, s):
    """The saved vendor, office or home a Draft stop sits on (or is already filled in from), if any. Never a client:
    a job is finished with its work and visit result, not by its name alone."""
    if s["status"] != "Draft" or (s["kind"] or "stop") != "stop" or s["stop_type"] == "job":
        return None
    site = None
    if s["business_name"]:
        if s["known_site_id"]:
            site = conn.execute("SELECT * FROM known_sites WHERE id=?", (s["known_site_id"],)).fetchone()
    elif s["lat"] is not None:
        site = known.match_place(conn, s["lat"], s["lon"])
    if not site or (site["kind"] or "client") == "client":
        return None
    return {"id": site["id"], "name": site["name"], "address": site["address"] or "",
            "kind": site["kind"] or "client"}


def confirm_known(conn, cfg, date, sid=None):
    """Confirm Draft stops that match a saved place (one stop, or the whole day)."""
    rows = [r for r in _ordered(conn, date) if sid is None or r["id"] == sid]
    todo = [(r, suggestion(conn, r)) for r in rows]
    todo = [(r, g) for r, g in todo if g]
    if not todo:
        raise EditError("No stops here match a saved place.")
    snapshot_day(conn, date, "Confirmed known stops")
    for r, g in todo:
        patch_stop(conn, cfg, r["id"], {"business_name": g["name"],
                                        "address": g["address"] or r["address"] or "",
                                        "status": "Confirmed"})
    return date


# ---- undo ----------------------------------------------------------------
UNDO_KEEP = 10  # snapshots kept per day


def _columns(conn, table):
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]


def snapshot_day(conn, date, label):
    """Save the day's stops, drives and part lines so a destructive edit can be undone."""
    stops = [dict(r) for r in conn.execute("SELECT * FROM stops WHERE date=?", (date,))]
    ids = [s["id"] for s in stops]
    marks = ",".join("?" * len(ids))
    sp = [dict(r) for r in conn.execute(
        f"SELECT * FROM stop_parts WHERE stop_id IN ({marks})", ids)] if ids else []
    fu = [dict(r) for r in conn.execute(
        f"SELECT * FROM follow_ups WHERE stop_id IN ({marks})", ids)] if ids else []
    fl = [dict(r) for r in conn.execute(
        f"SELECT * FROM fuel WHERE stop_id IN ({marks})", ids)] if ids else []
    buys = [{"id": r["id"], "stop_id": r["stop_id"]} for r in conn.execute(
        f"SELECT id, stop_id FROM purchases WHERE stop_id IN ({marks})", ids)] if ids else []
    drives = [dict(r) for r in conn.execute("SELECT * FROM drives WHERE date=?", (date,))]
    conn.execute("INSERT INTO undo_log(date,ts,label,payload) VALUES (?,?,?,?)",
                 (date, int(time.time()), label,
                  json.dumps({"stops": stops, "drives": drives, "stop_parts": sp, "follow_ups": fu, "fuel": fl,
                              "purchases": buys})))
    conn.execute("DELETE FROM undo_log WHERE date=? AND id NOT IN "
                 "(SELECT id FROM undo_log WHERE date=? ORDER BY id DESC LIMIT ?)",
                 (date, date, UNDO_KEEP))


def undo_available(conn, date):
    r = conn.execute("SELECT label, ts FROM undo_log WHERE date=? ORDER BY id DESC LIMIT 1",
                     (date,)).fetchone()
    return {"label": r["label"], "ts": r["ts"]} if r else None


def undo_last(conn, cfg, date):
    """Put the day back as it was before the last delete / merge / split / re-detect.
    Edits made after that action are lost with it."""
    row = conn.execute("SELECT * FROM undo_log WHERE date=? ORDER BY id DESC LIMIT 1",
                       (date,)).fetchone()
    if not row:
        raise EditError("Nothing to undo for this day.")
    snap = json.loads(row["payload"])
    gone = [r["id"] for r in conn.execute("SELECT id FROM stops WHERE date=?", (date,))]
    parts.release_stops(conn, gone)
    conn.executemany("DELETE FROM follow_ups WHERE stop_id=?", [(i,) for i in gone])
    conn.executemany("DELETE FROM fuel WHERE stop_id=?", [(i,) for i in gone])
    conn.execute("DELETE FROM drives WHERE date=?", (date,))
    conn.execute("DELETE FROM stops WHERE date=?", (date,))

    def put(table, rec):
        cols = [c for c in _columns(conn, table) if c in rec]  # column names come from the schema
        conn.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                     [rec[c] for c in cols])

    for rec in snap["stops"]:
        put("stops", rec)
    for rec in snap["drives"]:
        put("drives", rec)
    for rec in snap["stop_parts"]:
        put("stop_parts", rec)
        part = conn.execute("SELECT * FROM parts WHERE id=?", (rec["part_id"],)).fetchone() \
            if rec.get("part_id") else None
        parts.move(conn, part, -rec["qty"], "used", rec["id"], "undo")
    for rec in snap.get("follow_ups", []):
        put("follow_ups", rec)
    for rec in snap.get("fuel", []):
        put("fuel", rec)
    for rec in snap.get("purchases", []):      # purchases stay in stock; only which stop they belong to is put back
        conn.execute("UPDATE purchases SET stop_id=? WHERE id=?", (rec["stop_id"], rec["id"]))
    conn.execute("DELETE FROM undo_log WHERE id=?", (row["id"],))
    _finish(conn, cfg, date)
    return date


# ---- validation --------------------------------------------------------
def _check_window(conn, cfg, date, sid, a, d):
    lo, hi = day_range(date, cfg.app_tz)
    if not (lo <= a <= hi and lo <= d <= hi):
        raise EditError("Times must fall within this day.")
    if d <= a:
        raise EditError("Departure must be after arrival.")
    for o in _ordered(conn, date):
        if o["id"] != sid and o["arrive_utc"] < d and a < o["depart_utc"]:
            raise EditError(f"Overlaps another stop ({fmt_time(cfg, o['arrive_utc'])}"
                            f"–{fmt_time(cfg, o['depart_utc'])}).")


def _float(v, lo, hi, what):
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise EditError(f"{what} must be a number.")
    if not lo <= f <= hi:
        raise EditError(f"{what} is out of range.")
    return f


# ---- stop operations ---------------------------------------------------
def patch_stop(conn, cfg, sid, f):
    s = _stop(conn, sid)
    date = s["date"]
    upd = {}
    for k in ("business_name", "address", "notes", "category"):
        if k in f:
            upd[k] = str(f[k] or "").strip() if k != "notes" else str(f[k] or "")
    if "known_site_id" in f:
        upd["known_site_id"] = int(f["known_site_id"]) if f["known_site_id"] else None
    if "work_category" in f:
        wc = str(f["work_category"] or "").strip()
        if wc and wc not in WORK_CATEGORIES:
            raise EditError("Choose one of the listed categories.")
        upd["work_category"] = wc or None
    if "qbo_estimate" in f:
        q = str(f["qbo_estimate"] or "").strip().lstrip("#").strip()
        if len(q) > 40:
            raise EditError("The QuickBooks estimate number is too long (40 characters at most).")
        upd["qbo_estimate"] = q or None
    if "ticket_action" in f:
        ta = str(f["ticket_action"] or "").strip().lower()
        if ta and ta not in TICKET_CHOICES:
            raise EditError("This visit is: continue, new or unsure.")
        upd["ticket_action"] = ta or None
    if "ticket" in f:
        f = dict(f, ticket=hubspot_ticket_id(str(f["ticket"] or "")))
        t = str(f["ticket"] or "").strip()
        if len(t) > 80:
            raise EditError("The job or ticket reference is too long (80 characters at most).")
        upd["ticket"] = t or None
    if "visit_result" in f:
        vr = visit_code(str(f["visit_result"] or ""))
        if vr and vr not in VISIT_RESULTS:
            raise EditError("Choose one of the listed visit results.")
        upd["visit_result"] = vr or None
    if "status" in f:
        if f["status"] not in STATUSES:
            raise EditError("Status must be Draft, Confirmed, Personal, Lunch or Traffic.")
        upd["status"] = f["status"]
    if "stop_type" in f:          # the type decides the status for gas/lunch/personal/traffic
        t = str(f["stop_type"] or "").strip().lower() or None
        if t and t not in STOP_TYPES:
            raise EditError("Stop type must be one of: " + ", ".join(STOP_TYPES.values()) + ".")
        upd["stop_type"] = t
        if t in TYPE_STATUS:
            upd["status"] = TYPE_STATUS[t]
        elif upd.get("status", s["status"]) not in ("Draft", "Confirmed"):
            upd["status"] = "Draft"
        fill = _place_for_type(conn, s, t) if t != s["stop_type"] and "business_name" not in f else None
        if t != "job" and "business_name" not in f and _filled_client(s):
            upd.update(_clear_fill(s))      # lunch next to a client is not a visit to it (Job fills it in again)
        if fill and t == "job":
            upd.update(_client_fill(fill))
        elif fill:
            upd.update(business_name=fill["name"], address=fill["address"] or "", known_site_id=fill["id"])
    elif "status" in f:           # status set the old way: keep the stored type in step
        new = upd["status"]
        if not _type_fits(s["stop_type"], new):
            upd["stop_type"] = STATUS_TYPE.get(new)
    if "lat" in f or "lon" in f:
        upd["lat"] = _float(f.get("lat"), -90, 90, "Latitude")
        upd["lon"] = _float(f.get("lon"), -180, 180, "Longitude")
    if "arrive" in f or "depart" in f:
        a = parse_time(cfg, date, f["arrive"]) if "arrive" in f else s["arrive_utc"]
        d = parse_time(cfg, date, f["depart"]) if "depart" in f else s["depart_utc"]
        _check_window(conn, cfg, date, sid, a, d)
        upd["arrive_utc"], upd["depart_utc"] = a, d
        # only the side you actually changed is pinned: edit the arrival and the departure keeps growing while you are on site
        if a != s["arrive_utc"]:
            upd["arrive_set"] = 1
        if d != s["depart_utc"]:
            upd["depart_set"] = 1
            end_ts = day_marks(conn, cfg, date)["end_ts"]
            if end_ts and end_ts == s["depart_utc"] and s["status"] not in OFF_CLOCK:
                set_mark(conn, cfg, date, "end", ts=d)       # End Day was "here": it follows the new departure

    status = upd.get("status", s["status"])
    name = upd.get("business_name", s["business_name"] or "")
    if status == "Confirmed":
        if not name:
            raise EditError("Add a business name before confirming.")
        lat, lon = upd.get("lat", s["lat"]), upd.get("lon", s["lon"])
        if s["status"] != "Confirmed" and lat is not None:
            # confirming teaches the known-sites table (once, on the transition)
            upd["known_site_id"] = known.learn(
                conn, name, upd.get("address", s["address"] or ""), lat, lon,
                upd.get("category", s["category"] or ""), kind=upd.get("stop_type", s["stop_type"]))
        if s["status"] != "Confirmed" and not upd.get("work_category", s["work_category"]):
            hint = last_category(conn, s["id"], name, upd.get("known_site_id", s["known_site_id"]))
            if not hint:     # a vendor or office stop (parts pickup, office work) is internal unless you say otherwise
                site = conn.execute("SELECT kind FROM known_sites WHERE id=?",
                                    (upd.get("known_site_id", s["known_site_id"]),)).fetchone()
                if ((site and site["kind"] in ("vendor", "office"))
                        or upd.get("stop_type", s["stop_type"]) in ("vendor", "office")):
                    hint = "Internal operations"
            if hint:         # same business as before: start from the category used last time
                upd["work_category"] = hint
    upd["edited"] = 1
    if "known_site_id" in upd and upd["known_site_id"] != s["known_site_id"]:
        upd["hubspot_company_id"] = None      # a different place: its company ID is copied in by _finish
    sets = ", ".join(f"{k}=?" for k in upd)  # keys are whitelisted above
    conn.execute(f"UPDATE stops SET {sets} WHERE id=?", (*upd.values(), sid))
    _finish(conn, cfg, date)
    cur = _stop(conn, sid)
    if (status == "Personal" and s["status"] != "Personal" and name and cur["lat"] is not None
            and not cur["known_site_id"] and "home" in name.lower()):
        # a Personal stop named Home is saved as the Home place so it is pre-filled next time. Anything else (a
        # vendor, an office) is saved on purpose with "Save as place" in the card's More menu.
        save_place(conn, cfg, sid, {"kind": "home", "name": name})
    return date


def leave_now(conn, cfg, sid):
    """You are leaving this stop right now: set its departure to the current time (today only)."""
    s = _stop(conn, sid)
    now = int(time.time())
    lo, hi = day_range(s["date"], cfg.app_tz)
    if not lo <= now <= hi:
        raise EditError("Leaving now only works for today. Enter the departure time instead.")
    if now <= s["arrive_utc"] + 60:
        raise EditError("You arrived less than a minute ago.")
    return patch_stop(conn, cfg, sid, {"depart": fmt_time(cfg, now)})


def follow_gps(conn, cfg, sid):
    """Undo a typed departure (or Leaving now): the stop's "Left" follows the GPS again. The departure is set back to
    where detection puts it now, and keeps growing on sync while you are there."""
    s = _stop(conn, sid)
    if s["source"] != "detected":
        raise EditError("This stop was added by hand, so there is no GPS to follow.")
    if s["times_edited"]:
        raise EditError("This stop's times came from a split or merge; type the departure instead.")
    date = s["date"]
    conn.execute("UPDATE stops SET depart_set=0 WHERE id=?", (sid,))
    items, _ = detect.detect(kept_points(conn, cfg, date), cfg, now=now_if_today(cfg, date))
    best, best_o = None, 0
    for it in items:                               # the detected visit that overlaps this stop the most
        o = min(it["depart"], s["depart_utc"]) - max(it["arrive"], s["arrive_utc"])
        if o > best_o:
            best, best_o = it, o
    if best:
        depart = max(best["depart"], s["arrive_utc"] + 60)
        if depart != s["depart_utc"] and _free(conn, date, sid, s["arrive_utc"], depart):
            end_ts = day_marks(conn, cfg, date)["end_ts"]
            conn.execute("UPDATE stops SET depart_utc=? WHERE id=?", (depart, sid))
            if end_ts and end_ts == s["depart_utc"] and s["status"] not in OFF_CLOCK:
                set_mark(conn, cfg, date, "end", ts=depart)
    _finish(conn, cfg, date)
    return date


def last_notes(conn, sid, name, site_id):
    """The Work performed from the last finished visit to the same place (saved place, else same name): {date, text}."""
    r = conn.execute(
        "SELECT date, notes FROM stops WHERE id!=? AND status='Confirmed' AND COALESCE(trim(notes),'')!='' "
        "AND ((? IS NOT NULL AND known_site_id=?) OR (?!='' AND lower(business_name)=lower(?))) "
        "ORDER BY date DESC, arrive_utc DESC LIMIT 1", (sid, site_id, site_id, name or "", name or "")).fetchone()
    return {"date": r["date"], "text": r["notes"]} if r else None


TICKET_CHOICES = ("continue", "new", "unsure")


def hubspot_ticket_id(text):
    """A HubSpot ticket link or ID -> the ID (digits), or the text as typed when it is neither (e.g. an old "1042").
    Links: .../ticket/<id>, .../record/0-5/<id> (0-5 is HubSpot's ticket object), or any link ending in a long number."""
    import re
    t = (text or "").strip()
    if "hubspot.com" in t.lower() or t.lower().startswith("http"):
        m = re.search(r"/(?:tickets?|0-5)/(\d{3,20})", t) or re.search(r"(\d{5,20})(?:[/?#]|$)", t)
        return m.group(1) if m else t
    return t.lstrip("#").strip()


def previous_result(conn, sid, name, site_id, date):
    """The visit result of the last finished visit before this one to the same place (saved place, else same name)."""
    r = conn.execute(
        "SELECT visit_result FROM stops WHERE id!=? AND status='Confirmed' AND date<=? "
        "AND ((? IS NOT NULL AND known_site_id=?) OR (?!='' AND lower(business_name)=lower(?))) "
        "ORDER BY date DESC, arrive_utc DESC LIMIT 1", (sid, date, site_id, site_id, name or "", name or "")).fetchone()
    return visit_code(r["visit_result"]) if r else ""


def last_category(conn, sid, name, site_id):
    """The work category last used for this business (saved place, else same name), or ''."""
    r = conn.execute(
        "SELECT work_category FROM stops WHERE id!=? AND status='Confirmed' AND COALESCE(work_category,'')!='' "
        "AND ((? IS NOT NULL AND known_site_id=?) OR (?!='' AND lower(business_name)=lower(?))) "
        "ORDER BY date DESC, arrive_utc DESC LIMIT 1", (sid, site_id, site_id, name or "", name or "")).fetchone()
    return r["work_category"] if r else ""


def delete_stop(conn, cfg, sid):
    date = _stop(conn, sid)["date"]
    snapshot_day(conn, date, "Deleted a stop")
    parts.release_stops(conn, [sid])
    conn.execute("DELETE FROM follow_ups WHERE stop_id=?", (sid,))
    conn.execute("DELETE FROM fuel WHERE stop_id=?", (sid,))
    conn.execute("DELETE FROM stops WHERE id=?", (sid,))
    _finish(conn, cfg, date)
    return date


def add_manual(conn, cfg, date, f):
    a = parse_time(cfg, date, f.get("arrive", ""))
    d = parse_time(cfg, date, f.get("depart", ""))
    _check_window(conn, cfg, date, None, a, d)
    if _after_end(conn, cfg, date, a):
        raise EditError("The day has ended. Clear the End time (Day times…) to add a stop after it.")
    conn.execute(
        "INSERT INTO stops(date,arrive_utc,depart_utc,business_name,address,notes,"
        "kind,status,source,edited) VALUES (?,?,?,?,?,?,'stop','Draft','manual',1)",
        (date, a, d, str(f.get("business_name", "")).strip(),
         str(f.get("address", "")).strip(), str(f.get("notes", ""))))
    sid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    if f.get("stop_type"):
        patch_stop(conn, cfg, sid, {"stop_type": f["stop_type"]})
        return sid
    _finish(conn, cfg, date)
    return sid


def split_stop(conn, cfg, sid, at):
    s = _stop(conn, sid)
    date = s["date"]
    t = parse_time(cfg, date, at)
    if not s["arrive_utc"] < t < s["depart_utc"]:
        raise EditError("Split time must be between arrival and departure.")
    snapshot_day(conn, date, "Split a stop")

    def centre(lo, hi, fallback):
        pts = kept_points(conn, cfg, date, lo, hi)
        if not pts:
            return fallback
        return (sum(p["lat"] for p in pts) / len(pts), sum(p["lon"] for p in pts) / len(pts))

    fb = (s["lat"], s["lon"])
    c1 = centre(s["arrive_utc"], t, fb) if s["lat"] is not None else fb
    c2 = centre(t, s["depart_utc"], fb) if s["lat"] is not None else fb
    conn.execute("UPDATE stops SET depart_utc=?, lat=?, lon=?, edited=1, times_edited=1 WHERE id=?",
                 (t, c1[0], c1[1], sid))
    conn.execute(
        "INSERT INTO stops(date,lat,lon,arrive_utc,depart_utc,kind,status,source,edited,times_edited)"
        " VALUES (?,?,?,?,?,?,'Draft',?,1,1)",
        (date, c2[0], c2[1], t, s["depart_utc"], s["kind"], s["source"]))
    _finish(conn, cfg, date)
    return date


def merge_stops(conn, cfg, id_a, id_b):
    a, b = _stop(conn, id_a), _stop(conn, id_b)
    if a["date"] != b["date"]:
        raise EditError("Stops are on different days.")
    order = [r["id"] for r in _ordered(conn, a["date"])]
    if abs(order.index(a["id"]) - order.index(b["id"])) != 1:
        raise EditError("Only neighbouring stops can be merged.")
    if order.index(a["id"]) > order.index(b["id"]):
        a, b = b, a
    snapshot_day(conn, a["date"], "Merged two stops")
    first = a if (a["business_name"] or not b["business_name"]) else b
    la, lb = a["depart_utc"] - a["arrive_utc"], b["depart_utc"] - b["arrive_utc"]
    if a["lat"] is not None and b["lat"] is not None and (la + lb) > 0:
        w = max(la, 1) / (max(la, 1) + max(lb, 1))
        lat, lon = a["lat"] * w + b["lat"] * (1 - w), a["lon"] * w + b["lon"] * (1 - w)
    else:
        lat, lon = (a["lat"], a["lon"]) if a["lat"] is not None else (b["lat"], b["lon"])
    notes = "\n".join(n for n in (a["notes"], b["notes"]) if n)
    status = a["status"] if a["status"] == b["status"] else "Draft"
    kind = "stop" if "stop" in (a["kind"], b["kind"]) else "short"
    conn.execute(
        "UPDATE stops SET arrive_utc=?, depart_utc=?, lat=?, lon=?, business_name=?, "
        "address=?, category=?, known_site_id=?, notes=?, status=?, kind=?, work_category=?, ticket=?, qbo_estimate=?, ticket_action=?, "
        "visit_result=?, stop_type=?, calendar_uid=?, calendar_ticket=?, calendar_contact=?, edited=1, times_edited=1 WHERE id=?",
        (a["arrive_utc"], b["depart_utc"], lat, lon, first["business_name"],
         first["address"], first["category"], first["known_site_id"], notes, status,
         kind, a["work_category"] or b["work_category"], a["ticket"] or b["ticket"], a["qbo_estimate"] or b["qbo_estimate"], a["ticket_action"] or b["ticket_action"],
         b["visit_result"] or a["visit_result"],
         a["stop_type"] if a["stop_type"] == b["stop_type"] and _type_fits(a["stop_type"], status) else None,
         *(((a["calendar_uid"], a["calendar_ticket"], a["calendar_contact"]) if a["calendar_uid"]
            else (b["calendar_uid"], b["calendar_ticket"], b["calendar_contact"]))), a["id"]))
    conn.execute("UPDATE stop_parts SET stop_id=? WHERE stop_id=?", (a["id"], b["id"]))
    conn.execute("UPDATE follow_ups SET stop_id=? WHERE stop_id=?", (a["id"], b["id"]))
    conn.execute("UPDATE OR IGNORE fuel SET stop_id=? WHERE stop_id=?", (a["id"], b["id"]))
    conn.execute("UPDATE photos SET stop_id=? WHERE stop_id=?", (a["id"], b["id"]))
    conn.execute("UPDATE purchases SET stop_id=? WHERE stop_id=?", (a["id"], b["id"]))
    conn.execute("DELETE FROM fuel WHERE stop_id=?", (b["id"],))
    conn.execute("DELETE FROM stops WHERE id=?", (b["id"],))
    _finish(conn, cfg, a["date"])
    return a["date"]


def save_place(conn, cfg, sid, f):
    """Save a stop's location as a Home/Office/Vendor place and pre-fill the day's matching stops."""
    s = _stop(conn, sid)
    if s["lat"] is None:
        raise EditError("This stop has no location to save (it was added by hand).")
    kind = f.get("kind")
    if kind not in ("home", "office", "vendor"):
        raise EditError("Choose Home, Office or Vendor.")
    name = str(f.get("name") or "").strip() or s["business_name"] or known.KIND_LABEL[kind]
    site = {"name": name, "lat": s["lat"], "lon": s["lon"], "kind": kind,
            "address": s["address"] or str(f.get("address") or "")}
    if s["status"] == "Personal":
        site["default_status"] = "Personal"
    site_id = known.create_site(conn, site)
    conn.execute("UPDATE stops SET business_name=?, known_site_id=?, category=?, edited=1 WHERE id=?",
                 (name, site_id, f"place={kind}", sid))
    if kind in ("vendor", "office") and s["status"] in ("Draft", "Confirmed"):
        conn.execute("UPDATE stops SET stop_type=? WHERE id=?", (kind, sid))
    if kind in ("vendor", "office") and not s["work_category"]:
        conn.execute("UPDATE stops SET work_category='Internal operations' WHERE id=?", (sid,))
    apply_places(conn, s["date"])
    _finish(conn, cfg, s["date"])
    return s["date"]


# ---- parts used at a stop ------------------------------------------------
def add_stop_part(conn, cfg, stop_id, f):
    date = _stop(conn, stop_id)["date"]
    parts.add_to_stop(conn, stop_id, f)
    conn.execute("UPDATE stops SET edited=1 WHERE id=?", (stop_id,))
    conn.commit()
    return date


def patch_stop_part(conn, cfg, spid, f):
    stop_id = parts.patch_stop_part(conn, spid, f)
    conn.commit()
    return _stop(conn, stop_id)["date"]


def remove_stop_part(conn, cfg, spid):
    stop_id = parts.remove_from_stop(conn, spid)
    conn.commit()
    return _stop(conn, stop_id)["date"]


# ---- bought at a vendor stop -------------------------------------------------
def add_bought(conn, cfg, stop_id, f):
    s = _stop(conn, stop_id)
    parts.buy_at_stop(conn, s, f)
    conn.execute("UPDATE stops SET edited=1 WHERE id=?", (stop_id,))
    conn.commit()
    return s["date"]


def _purchase_date(conn, stop_id):
    if stop_id is None:
        raise EditError("That purchase is not on a stop.")
    return _stop(conn, stop_id)["date"]


def patch_bought(conn, cfg, puid, f):
    sid = parts.patch_purchase(conn, puid, f)
    if f.get("type"):
        rec = None
        if f["type"] == "tool" and sid is not None:   # the stop's receipt goes with each tool (only when there is one)
            ids = [r["id"] for r in conn.execute("SELECT id FROM photos WHERE stop_id=? AND kind='receipt'", (sid,))]
            rec = photo_store.get(conn, cfg.data_dir, ids[0]) if len(ids) == 1 else None
        sid = parts.set_purchase_type(conn, cfg.data_dir, puid, f["type"], rec)
    conn.commit()
    return _purchase_date(conn, sid)


def set_bought_for(conn, cfg, sid, f):
    """Vendor stop: what the purchases were for ("Systems Source est 1011, stock"), passed to the agent as text."""
    s = _stop(conn, sid)
    v = " ".join(str(f.get("bought_for") or "").split())
    if len(v) > 200:
        raise EditError("Bought for is too long (200 characters at most).")
    conn.execute("UPDATE stops SET bought_for=?, edited=1 WHERE id=?", (v or None, sid))
    conn.commit()
    return s["date"]


def remove_bought(conn, cfg, puid):
    sid = parts.remove_purchase(conn, puid, cfg.data_dir)
    conn.commit()
    return _purchase_date(conn, sid)


def stop_part_to_bought(conn, cfg, spid):
    r = conn.execute("SELECT stop_id FROM stop_parts WHERE id=?", (spid,)).fetchone()
    if not r:
        raise EditError("That part line no longer exists.")
    s = _stop(conn, r["stop_id"])
    parts.stop_part_to_bought(conn, spid, s)
    conn.commit()
    return s["date"]


# ---- follow-ups (what is still open, who owns it, when it is due) --------
def _followup_fields(f, full):
    out = {}
    if full or "text" in f:
        t = str(f.get("text") or "").strip()
        if not t:
            raise EditError("Say what the follow-up is.")
        if len(t) > 300:
            raise EditError("The follow-up is too long (300 characters at most).")
        out["text"] = t
    if full or "owner" in f:
        o = str(f.get("owner") or "").strip()
        if len(o) > 60:
            raise EditError("The owner is too long (60 characters at most).")
        out["owner"] = o
    if full or "due" in f:
        d = str(f.get("due") or "").strip()
        if d:
            try:
                datetime.strptime(d, "%Y-%m-%d")
            except ValueError:
                raise EditError("The due date looks like 2026-11-18.")
        out["due"] = d
    return out


def add_followup(conn, cfg, stop_id, f):
    date = _stop(conn, stop_id)["date"]
    v = _followup_fields(f, True)
    conn.execute("INSERT INTO follow_ups(stop_id,text,owner,due) VALUES (?,?,?,?)",
                 (stop_id, v["text"], v["owner"], v["due"]))
    conn.execute("UPDATE stops SET edited=1 WHERE id=?", (stop_id,))
    conn.commit()
    return date


def _followup(conn, fid):
    r = conn.execute("SELECT * FROM follow_ups WHERE id=?", (fid,)).fetchone()
    if not r:
        raise EditError("That follow-up no longer exists.")
    return r


def patch_followup(conn, cfg, fid, f):
    r = _followup(conn, fid)
    v = _followup_fields(f, False)
    if v:
        sets = ", ".join(f"{k}=?" for k in v)   # keys come from _followup_fields
        conn.execute(f"UPDATE follow_ups SET {sets} WHERE id=?", (*v.values(), fid))
        conn.commit()
    return _stop(conn, r["stop_id"])["date"]


def remove_followup(conn, cfg, fid):
    r = _followup(conn, fid)
    conn.execute("DELETE FROM follow_ups WHERE id=?", (fid,))
    conn.commit()
    return _stop(conn, r["stop_id"])["date"]


def followups_for_day(conn, date):
    out = {}
    for r in conn.execute("SELECT f.* FROM follow_ups f JOIN stops s ON s.id=f.stop_id WHERE s.date=? "
                          "ORDER BY f.id", (date,)):
        out.setdefault(r["stop_id"], []).append({"id": r["id"], "uid": r["uid"] or "", "text": r["text"],
                                                  "owner": r["owner"] or "", "due": r["due"] or ""})
    return out


# ---- drive operations --------------------------------------------------
def patch_drive(conn, cfg, did, f):
    d = conn.execute("SELECT * FROM drives WHERE id=?", (did,)).fetchone()
    if not d:
        raise EditError("That drive no longer exists.")
    date, upd = d["date"], {}
    if "notes" in f:
        upd["notes"] = str(f["notes"] or "")
    if "depart" in f or "arrive" in f:
        dep = parse_time(cfg, date, f["depart"]) if "depart" in f else d["depart_utc"]
        arr = parse_time(cfg, date, f["arrive"]) if "arrive" in f else d["arrive_utc"]
        lo, hi = day_range(date, cfg.app_tz)
        if not (lo <= dep <= hi and lo <= arr <= hi):
            raise EditError("Times must fall within this day.")
        if arr < dep:
            raise EditError("Arrival must not be before departure.")
        upd["depart_utc"], upd["arrive_utc"], upd["edited"] = dep, arr, 1
    if upd:
        sets = ", ".join(f"{k}=?" for k in upd)
        conn.execute(f"UPDATE drives SET {sets} WHERE id=?", (*upd.values(), did))
        _finish(conn, cfg, date)
    return date


# ---- read side ---------------------------------------------------------
START_SLACK_S = 120


END_SLACK_S = 120


SAME_SITE_M = 300


def same_site(a, b):
    """True when two stops are the same place (same saved place, or the same name within 300 m)."""
    if a.get("known_site_id") and a.get("known_site_id") == b.get("known_site_id"):
        return True
    na, nb = (a.get("business_name") or "").strip().lower(), (b.get("business_name") or "").strip().lower()
    if not na or na != nb:
        return False
    if a.get("lat") is None or b.get("lat") is None:
        return True
    return haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) <= SAME_SITE_M


def start_stop(stops, marks):
    """The stop the day started at: the one you were at when Start day was set (you left it then, or arrived at
    it then), else the first stop after it."""
    st = (marks or {}).get("start_ts")
    if not st:
        return None
    at = [s for s in stops if s["arrive_ts"] - START_SLACK_S <= st <= s["depart_ts"] + START_SLACK_S]
    if at:   # the stop whose start-day edge (left an off-clock stop, arrived at a work stop) is nearest
        return min(at, key=lambda s: abs((s["depart_ts"] if s["status"] in OFF_CLOCK else s["arrive_ts"]) - st))
    return next((s for s in stops if s["arrive_ts"] > st), None)


def unnamed(s):
    """A name for a stop with none, from its type: "Traffic (09:12)", "Short break (09:02)", "Stop (09:12)"."""
    t = s.get("stop_type") or ""
    label = {"traffic": "Traffic", "break": "Short break", "gas": "Fuel stop", "lunch": "Lunch",
             "personal": "Personal stop"}.get(t) or ("Traffic" if s.get("status") == "Traffic" else "Stop")
    return f"{label} ({s['arrive']})"


def work_stops(stops):
    """Stops that are work and need finishing: not Personal or Lunch, not Traffic / Short break (Gas is work),
    not a short stop left in Draft."""
    return [s for s in stops if s["kind"] == "stop" and s["status"] not in OFF_CLOCK
            and not (s["status"] == "Traffic" and s.get("stop_type") != "gas")]


def unfinished(s):
    return bool(s["needs"]) or (s.get("stop_type") != "gas" and s["status"] != "Confirmed")


def day_status(stops, marks):
    """Day complete: Start day and End day are set and every work stop between them is finished."""
    marks = marks or {}
    st, en = marks.get("start_ts"), marks.get("end_ts")
    inside = [s for s in work_stops(stops)
              if (not st or s["depart_ts"] > st + START_SLACK_S) and (not en or s["arrive_ts"] <= en + END_SLACK_S)]
    left = [s for s in inside if unfinished(s)]
    reasons = []
    if not st:
        reasons.append("no Start day")
    if not en:
        reasons.append("no End day")
    if left:
        reasons.append(f"{len(left)} stop{'s' if len(left) > 1 else ''} not finished")
    return {"complete": not reasons, "reasons": reasons, "next_id": left[0]["id"] if left else None,
            "stops": len(inside), "finished": len(inside) - len(left)}


def end_stop(stops, marks):
    """The stop the day ended at: the last one you had arrived at when End day was set."""
    end = (marks or {}).get("end_ts")
    if not end:
        return None
    here = [s for s in stops if s["arrive_ts"] <= end + END_SLACK_S]
    return here[-1] if here else None


def drive_counts(stops, drives, marks=None):
    """{drive id: counts toward work totals}. A drive counts unless one end is a Personal or Lunch stop.
    Exceptions, driven by the Start day / End day marks:
      * the day's first drive out of a Personal stop (home) counts if Start day was set before that drive
        ended (you started work before arriving at the first job), unless it was set on arrival;
      * the drive INTO the stop where the day ended counts when that stop is Personal (home, or an errand on
        the way home): work time ends on arriving there. Drives after it never count.
    Ending at a customer or vendor stops the clock when you leave, so the drive home is not counted (its miles
    are documented separately, see end_info). Mid-day Personal stops (errands) always stay excluded."""
    marks = marks or {}
    personal = {s["id"] for s in stops if s["status"] in OFF_CLOCK}
    lunch = {s["id"] for s in stops if s["status"] == "Lunch"}
    last = end_stop(stops, marks)
    idx = {s["id"]: k for k, s in enumerate(stops)}

    def lunch_between_jobs(lid):
        """Lunch between two different work stops is part of the trip: the drives before and after it count
        (together they are one drive). Lunch next to home, or a lunch trip back to the same site, does not."""
        k = idx[lid]
        a, b = k - 1, k + 1
        while a >= 0 and stops[a]["status"] == "Traffic":          # a fuel stop / short break next to lunch is on
            a -= 1                                                  # the road: look past it for the jobs
        while b < len(stops) and stops[b]["status"] == "Traffic":
            b += 1
        if a < 0 or b >= len(stops):
            return False
        x, y = stops[a], stops[b]
        return _counts_as_work(x) and _counts_as_work(y) and not same_site(x, y)

    st = marks.get("start_ts")
    first_after_start = next((i for i, d in enumerate(drives) if st and d["arrive_ts"] > st), 0) if st else 0
    out = {}
    for i, d in enumerate(drives):
        frm, to = d["from_stop_id"] in personal, d["to_stop_id"] in personal
        ok = not frm and not to
        if d["from_stop_id"] in lunch or d["to_stop_id"] in lunch:
            out[d["id"]] = lunch_between_jobs(d["from_stop_id"] if d["from_stop_id"] in lunch else d["to_stop_id"])
            continue
        # Start day tapped within START_SLACK_S of arriving means "started on arrival": no commute
        # the drive out of the Personal stop where the day started (home, breakfast) counts: Start day there is
        # when you left. Earlier drives (before the start) never count.
        if (frm and not to and marks.get("start_ts") and i == first_after_start
                and marks["start_ts"] < d["arrive_ts"] - START_SLACK_S):
            ok = True
        if (to and not frm and last is not None and d["to_stop_id"] == last["id"]
                and last["status"] == "Personal"):
            ok = True
        out[d["id"]] = ok
    return out


def _home_site(conn):
    return conn.execute("SELECT * FROM known_sites WHERE kind='home' AND lat IS NOT NULL ORDER BY id LIMIT 1").fetchone()


def _is_home_stop(s, home):
    return (home is not None and s["status"] == "Personal" and (
        s["known_site_id"] == home["id"]
        or (s["lat"] is not None and haversine_m(s["lat"], s["lon"], home["lat"], home["lon"]) <= 200)))


def _counts_as_work(s):
    return s["status"] not in OFF_CLOCK + ("Traffic",) and (s["kind"] == "stop" or s["status"] == "Confirmed")


def mileage(conn, cfg, stops, drives):
    """Billable mileage, always Home -> work stops in order -> Home. Personal and Lunch stops are left out:
    where one sat between two work stops (or an errand came before the drive home) the direct road distance
    is used instead of the detour. Traffic stops are on the road, so the real drives through them are summed.
    Legs touching Home use the real drive when the phone recorded it (Home stop right next to the work stop),
    otherwise the road distance. Returns None until a Home place is saved."""
    home = _home_site(conn)
    work = [i for i, s in enumerate(stops) if _counts_as_work(s)]
    if home is None or not work:
        return None
    by_from = {d["from_stop_id"]: d for d in drives}

    def chain(i, j):   # real drives from stop i to stop j
        return sum((by_from.get(stops[k]["id"]) or {}).get("distance_m", 0) for k in range(i, j))

    def how(i, j):     # recorded, unless the phone missed part of one of those drives (straight line x1.25)
        est = any((by_from.get(stops[k]["id"]) or {}).get("distance_estimated") for k in range(i, j))
        return "estimate" if est else "gps"

    def only_traffic(i, j):
        return all(stops[k]["status"] == "Traffic" for k in range(i + 1, j))

    def name(i):
        return stops[i]["business_name"] or unnamed(stops[i])

    def road(a_pt, b_pt, fallback):
        if a_pt[0] is None or b_pt[0] is None:
            return fallback, "gps"
        m, how = routing.route_m(conn, cfg, a_pt, b_pt)
        return m, how

    pt = lambda s: (s["lat"], s["lon"])
    hpt = (home["lat"], home["lon"])

    def short_gps(i, j):
        """The phone's distance is shorter than a straight line between the stops: points are missing."""
        a, b = stops[i], stops[j]
        if a["lat"] is None or b["lat"] is None:
            return a["lat"] is None or b["lat"] is None
        return chain(i, j) < haversine_m(a["lat"], a["lon"], b["lat"], b["lon"]) * SHORT_GPS_FACTOR
    legs = []

    uid_of = {x["id"]: (x["uid"] if "uid" in x.keys() else None) for x in stops}

    def add(a, b, m, how, to_id=None):
        # to_id is the internal row id (kept for compatibility); to_stop_uid matches stops[].stop_uid (None = Home)
        legs.append({"from": a, "to": b, "to_id": to_id, "to_stop_uid": uid_of.get(to_id),
                     "miles": round(m / 1609.344, 1), "method": how})

    first, last = work[0], work[-1]
    prev = next((k for k in range(first - 1, -1, -1) if stops[k]["status"] != "Traffic"), None)
    if prev is not None and _is_home_stop(stops[prev], home) and only_traffic(prev, first):
        add("Home", name(first), chain(prev, first), how(prev, first), stops[first]["id"])
    else:
        add("Home", name(first), *road(hpt, pt(stops[first]), 0), to_id=stops[first]["id"])
    for i, j in zip(work, work[1:]):
        if same_site(stops[i], stops[j]):
            continue      # back at the same site (e.g. after lunch): no miles between
        if only_traffic(i, j) and not short_gps(i, j):
            add(name(i), name(j), chain(i, j), how(i, j), stops[j]["id"])
        else:
            add(name(i), name(j), *road(pt(stops[i]), pt(stops[j]), chain(i, j)), to_id=stops[j]["id"])
    nxt = next((k for k in range(last + 1, len(stops)) if stops[k]["status"] != "Traffic"), None)
    if nxt is not None and _is_home_stop(stops[nxt], home) and only_traffic(last, nxt):
        add(name(last), "Home", chain(last, nxt), how(last, nxt))
    else:
        add(name(last), "Home", *road(pt(stops[last]), hpt, 0))
    return {"basis": "home-to-home", "total_miles": round(sum(l["miles"] for l in legs), 1), "legs": legs}


def end_info(conn, cfg, stops, marks, mil=None):
    """Where the day ended. The miles from the last work stop on to Home are part of the mileage either way;
    `counted` says whether the drive home also counts as work time (only when the day ended at home)."""
    last = end_stop(stops, marks)
    if last is None:
        return None
    home = _home_site(conn)
    at_home = _is_home_stop(last, home)
    kind = "home" if at_home else ("personal" if last["status"] == "Personal" else "job")
    out = {"time": marks["end"], "stop_id": last["id"], "kind": kind, "place": last["business_name"] or "",
           "miles_to_home": None, "method": "", "counted": at_home}
    if mil:
        leg = mil["legs"][-1]
        out["miles_to_home"], out["method"] = leg["miles"], leg["method"]
    return out


def totals(stops, drives, marks=None):
    def counts(s):
        return s["status"] not in OFF_CLOCK + ("Traffic",) and (s["kind"] == "stop" or s["status"] == "Confirmed")

    personal = {s["id"] for s in stops if s["status"] == "Personal"}
    traffic_s = sum(s["depart_ts"] - s["arrive_ts"] for s in stops if s["status"] == "Traffic")
    on_site = sum(s["depart_ts"] - s["arrive_ts"] for s in stops if counts(s))
    ok = drive_counts(stops, drives, marks)
    live = [d for d in drives if ok[d["id"]]]
    return {
        "on_site_s": on_site,
        "drive_s": sum(d["arrive_ts"] - d["depart_ts"] for d in live) + traffic_s,
        "traffic_s": traffic_s,
        "miles_approx": round(sum(d["distance_m"] for d in live) / 1609.344, 1),
        "confirmed": sum(1 for s in stops if s["status"] == "Confirmed"),
        "draft": sum(1 for s in stops if s["status"] == "Draft" and s["kind"] == "stop"),
        "draft_short": sum(1 for s in stops if s["status"] == "Draft" and s["kind"] == "short"),
        "personal": len(personal),
        "lunch": sum(1 for s in stops if s["status"] == "Lunch"),
        "traffic": sum(1 for s in stops if s["status"] == "Traffic"),
    }


VENDOR_SHOPS = {"hardware", "doityourself", "trade", "electrical", "electronics", "computer", "building_materials",
                "tool_hire", "plumbing", "paint", "car_parts", "wholesale"}


def _looks_like_vendor(stop, vendor_names):
    """Offer 'Save as Vendor' when the name matches a vendor used on parts or the place type is a supply shop."""
    name = (stop["business_name"] or "").strip().lower()
    if not name:
        return False
    if any(v and (v in name or name in v) for v in vendor_names):
        return True
    cat = stop["category"] or ""
    kind, _, val = cat.partition("=")
    return (kind == "shop" and val in VENDOR_SHOPS) or (
        kind == "google" and val in ("hardware_store", "home_improvement_store", "electronics_store"))


def day_payload(conn, cfg, date, include_path=False, fill=True):
    used = parts.for_day(conn, date)
    bought = parts.bought_for_day(conn, date)
    from . import invoice_request
    invoiced = invoice_request.sent_for_day(conn, date, cfg.app_tz)
    fups = followups_for_day(conn, date)
    fuel = fuel_for_day(conn, date)
    pics = photo_store.for_day(conn, date)
    site_kind = {r["id"]: r["kind"] for r in conn.execute("SELECT id, kind FROM known_sites")}
    vendor_names = {(r["vendor"] or "").strip().lower() for r in
                    conn.execute("SELECT DISTINCT vendor FROM parts WHERE vendor IS NOT NULL")} - {""}
    stops = [{
        "site_kind": site_kind.get(r["known_site_id"]) or "",
        "vendor_hint": site_kind.get(r["known_site_id"]) in (None, "client") and _looks_like_vendor(r, vendor_names),
        "parts": used.get(r["id"], []), "bought": bought.get(r["id"], []), "invoice_request": invoiced.get(r["uid"]), "follow_ups": fups.get(r["id"], []),
        "work_category": r["work_category"] or "", "ticket": r["ticket"] or "", "qbo_estimate": r["qbo_estimate"] or "",
        "ticket_action": r["ticket_action"] or "", "from_receipt": bool(r["from_receipt"]),
        "bought_for": r["bought_for"] or "",
        # a visit after one that ended "return visit" / "waiting" is most likely the same job
        "ticket_action_default": "" if r["ticket_action"] or r["ticket"] or r["status"] in OFF_CLOCK + ("Traffic",) else (
            "continue" if previous_result(conn, r["id"], r["business_name"], r["known_site_id"], r["date"])
            in OPEN_RESULTS else ""),
        "visit_result": visit_code(r["visit_result"]),
        "category_hint": "" if r["work_category"] else last_category(
            conn, r["id"], r["business_name"], r["known_site_id"]),
        "stop_type": stop_type(r, site_kind.get(r["known_site_id"]) or ""),
        "gas_hint": (r["category"] or "") in FUEL_CATEGORIES or r["fuel_check"] == 1,
        "fuel": fuel.get(r["id"]), "photos": pics.get(r["id"], []),
        "needs": stop_needs(r, stop_type(r, site_kind.get(r["known_site_id"]) or ""),
                            "" if r["work_category"] else last_category(conn, r["id"], r["business_name"], r["known_site_id"]),
                            fuel.get(r["id"])),
        "calendar_uid": r["calendar_uid"] or "", "calendar_ticket": r["calendar_ticket"] or "",
        "calendar_contact": r["calendar_contact"] or "",
        "id": r["id"], "uid": r["uid"], "seq": r["seq"], "kind": r["kind"] or "stop", "source": r["source"],
        "lat": r["lat"], "lon": r["lon"],
        "arrive": fmt_time(cfg, r["arrive_utc"]), "depart": fmt_time(cfg, r["depart_utc"]),
        "arrive_ts": r["arrive_utc"], "depart_ts": r["depart_utc"],
        "minutes": clock_minutes(r["arrive_utc"], r["depart_utc"]),
        "business_name": r["business_name"] or "", "address": r["address"] or "",
        "notes": r["notes"] or "", "category": r["category"] or "",
        "status": r["status"] or "Draft", "known_site_id": r["known_site_id"],
        "hubspot_company_id": r["hubspot_company_id"] or "",
        "edited": bool(r["edited"]), "suggest": suggestion(conn, r),
        "clients_here": [{"id": k["id"], "name": k["name"], "address": k["address"] or ""}
                         for k in client_choices(conn, r)[:4]],
        "depart_pinned": bool(r["depart_set"] or r["times_edited"]),
        "last_notes": None if (r["notes"] or "").strip() or r["status"] in OFF_CLOCK + ("Traffic",)
        else last_notes(conn, r["id"], r["business_name"], r["known_site_id"]),
        "can_follow_gps": r["source"] == "detected" and not r["times_edited"] and bool(r["depart_set"]),
        "usual": parts.usual_for(conn, r) if r["status"] not in OFF_CLOCK + ("Traffic",) else [],
    } for r in _ordered(conn, date)]
    for st, r in zip(stops, _ordered(conn, date)):     # no GPS of its own: placed at its saved place
        lat, lon, from_place = stop_pos(conn, cfg, date, r)
        st["pos_from_place"] = from_place
        if from_place:
            st["lat"], st["lon"] = lat, lon
    now = int(time.time())
    lo, hi = day_range(date, cfg.app_tz)
    pts = kept_points(conn, cfg, date) if lo <= now <= hi else []
    last_tst = pts[-1]["tst"] if pts else None
    # OwnTracks may send nothing while the phone sits still, so a quiet phone still counts as here (up to
    # detect.QUIET_MAX_S), like the Home page's live card; a departure you set (Leaving now) ends it
    fresh = bool(last_tst and now - last_tst <= detect.QUIET_MAX_S)
    for i, st in enumerate(stops):
        # still on site: the newest point sits inside this (the last) stop
        st["here_now"] = bool(fresh and i == len(stops) - 1 and st["depart_ts"] >= last_tst - 300
                              and st["arrive_ts"] <= last_tst
                              and not (st["depart_pinned"] and st["depart_ts"] < now - 120))
    drives = [{
        "id": r["id"], "from_stop_id": r["from_stop_id"], "to_stop_id": r["to_stop_id"],
        "depart": fmt_time(cfg, r["depart_utc"]), "arrive": fmt_time(cfg, r["arrive_utc"]),
        "depart_ts": r["depart_utc"], "arrive_ts": r["arrive_utc"],
        "minutes": clock_minutes(r["depart_utc"], r["arrive_utc"]),
        "miles_approx": round((r["distance_m"] or 0) / 1609.344, 1),
        "distance_m": r["distance_m"] or 0, "distance_estimated": bool(r["distance_est"]),
        "notes": r["notes"] or "", "edited": bool(r["edited"]),
    } for r in conn.execute("SELECT * FROM drives WHERE date=? ORDER BY seq", (date,))]
    by_id = {r["id"]: r for r in _ordered(conn, date)}
    for d in drives:
        a, b = by_id.get(d["from_stop_id"]), by_id.get(d["to_stop_id"])
        gap = (data_gap(conn, cfg, date, a["depart_utc"], b["arrive_utc"]) or quiet_gap(conn, cfg, date, a, b)) if a and b else None
        d["gap"] = {"from": fmt_time(cfg, gap[0]), "to": fmt_time(cfg, gap[1]),
                    "minutes": round((gap[1] - gap[0]) / 60)} if gap else None
        d["estimated"] = bool(gap and not d["edited"] and not _times_typed(a, b)
                              and not _hole_after_leaving(conn, cfg, date, a["depart_utc"], gap))
    marks = day_marks(conn, cfg, date)
    ok = drive_counts(stops, drives, marks)
    for d in drives:
        d["counts"] = ok[d["id"]]
    tot = totals(stops, drives, marks)
    mil = mileage(conn, cfg, stops, drives)
    if mil:
        tot["miles_approx"] = mil["total_miles"]
    out = {"date": date, "tz": cfg.app_tz, "auto_sync_min": cfg.auto_sync_min, "stops": stops, "drives": drives,
           "totals": tot, "undo": undo_available(conn, date),
           "marks": marks, "mileage": mil, "end_day": end_info(conn, cfg, stops, marks, mil),
           "start_stop_id": (start_stop(stops, marks) or {}).get("id"), "day_status": day_status(stops, marks),
           "followup_owners": [v[0] for v in _owners(cfg).values()]}
    out["off_work"] = offwork.for_day(conn, cfg, date)
    out["day_off"] = any(p["whole_day"] for p in out["off_work"])
    out["calendar"], out["calendar_error"] = calendar_for_day(cfg, date, stops, now)
    if out["calendar"] and not out["calendar_error"]:
        _keep_calendar(conn, stops, out["calendar"])
        # appointment details copied into a stop change what it needs, the totals and the badge: build the day again
        if fill and _fill_calendar(conn, stops, out["calendar"]):
            return day_payload(conn, cfg, date, include_path, fill=False)
    for st in stops:
        st["filled"] = _filled_text(by_id[st["id"]], st)
    if include_path:
        pts = kept_points(conn, cfg, date)
        out["path"] = [[p["lat"], p["lon"]] for p in pts]
        out["kept_count"] = len(pts)
    return out


# ---- fuel (Gas stops) ----------------------------------------------------
def _fuel_row(r):
    g, t = r["gallons"], r["total"]
    return {"gallons": g, "total": t, "odometer": r["odometer"],
            "price_per_gallon": round(t / g, 3) if g and t else None}


def fuel_for_day(conn, date):
    return {r["stop_id"]: _fuel_row(r) for r in conn.execute(
        "SELECT f.* FROM fuel f JOIN stops s ON s.id=f.stop_id WHERE s.date=?", (date,))}


def set_fuel(conn, cfg, sid, f):
    """Gallons, total paid and odometer for a Gas stop. Blank clears a field."""
    s = _stop(conn, sid)
    if stop_type(s) != "gas":
        raise EditError("Mark this stop as Gas first.")

    def num(key, hi, what, cast=float):
        v = f.get(key)
        if v in (None, ""):
            return None
        try:
            x = cast(float(str(v).replace(",", "").replace("$", "").strip()))
        except ValueError:
            raise EditError(f"{what} must be a number.")
        if not 0 < x <= hi:
            raise EditError(f"{what} is out of range.")
        return x

    cur = conn.execute("SELECT * FROM fuel WHERE stop_id=?", (sid,)).fetchone()
    vals = {k: (cur[k] if cur else None) for k in ("gallons", "total", "odometer")}
    if "gallons" in f:
        vals["gallons"] = num("gallons", 500, "Gallons")
    if "total" in f:
        vals["total"] = num("total", 10000, "Total")
        vals["total"] = None if vals["total"] is None else round(vals["total"], 2)
    if "odometer" in f:
        vals["odometer"] = num("odometer", 3_000_000, "Odometer", int)
    conn.execute("INSERT INTO fuel(stop_id,gallons,total,odometer) VALUES (?,?,?,?) "
                 "ON CONFLICT(stop_id) DO UPDATE SET gallons=excluded.gallons, total=excluded.total, "
                 "odometer=excluded.odometer", (sid, vals["gallons"], vals["total"], vals["odometer"]))
    conn.commit()
    return s["date"]


MPG_MAX_MILES = 1500   # odometer gaps larger than this (a missed fill-up, a typo) are not used for MPG


def fuel_log(conn, cfg, date_from=None, date_to=None):
    """Fill-ups (Gas stops) in time order, with MPG from the odometer change since the previous fill-up
    (full-tank method: the gallons at this fill-up replace what was burned since the last one)."""
    rows = conn.execute(
        "SELECT s.id, s.date, s.arrive_utc, s.business_name, f.gallons, f.total, f.odometer FROM fuel f "
        "JOIN stops s ON s.id=f.stop_id WHERE s.stop_type='gas' AND s.status='Traffic' "
        "ORDER BY s.date, s.arrive_utc").fetchall()
    out, prev_odo = [], None
    for r in rows:
        miles = mpg = None
        if r["odometer"] and prev_odo and 0 < r["odometer"] - prev_odo <= MPG_MAX_MILES:
            miles = r["odometer"] - prev_odo
            mpg = round(miles / r["gallons"], 1) if r["gallons"] else None
        if r["odometer"]:
            prev_odo = r["odometer"]
        if (date_from and r["date"] < date_from) or (date_to and r["date"] > date_to):
            continue
        out.append({"stop_id": r["id"], "date": r["date"], "time": fmt_time(cfg, r["arrive_utc"]),
                    "station": r["business_name"] or "", **_fuel_row(r), "miles": miles, "mpg": mpg})
    return out


def fuel_stats(conn, cfg, date_from=None, date_to=None):
    log = fuel_log(conn, cfg, date_from, date_to)
    gal = sum(x["gallons"] or 0 for x in log)
    tot = sum(x["total"] or 0 for x in log)
    both = [x for x in log if x["gallons"] and x["total"]]
    bg, bt = sum(x["gallons"] for x in both), sum(x["total"] for x in both)
    m = [x for x in log if x["mpg"]]
    mi, mg = sum(x["miles"] for x in m), sum(x["gallons"] for x in m)
    mc = sum(x["total"] or 0 for x in m)
    return {"fills": log[::-1],   # newest first
            "summary": {"fill_ups": len(log), "gallons": round(gal, 2), "total": round(tot, 2),
                        "avg_price_per_gallon": round(bt / bg, 3) if bg else None,
                        "miles": mi, "mpg": round(mi / mg, 1) if mg else None,
                        "cost_per_mile": round(mc / mi, 3) if mi and mc else None}}


# ---- finishing a stop ------------------------------------------------------
FOLLOW_UP_FOR = {"return": "Return visit", "waiting_parts": "Waiting on parts", "waiting_customer": "Waiting on customer"}


def stop_needs(row, stype, category_hint="", fuel=None):
    """What a stop still needs before it can be finished (shown on the card and the sheet, checked by Finish)."""
    if not stype:
        return ["stop type"]
    name = (row["business_name"] or "").strip()
    out = []
    if stype == "job":
        if not name:
            out.append("business name")
        if not row["work_category"] and not category_hint:
            out.append("category")
        if not (row["notes"] or "").strip():
            out.append("work performed")
        if not row["visit_result"]:
            out.append("visit result")
    elif stype in ("vendor", "office"):
        if not name:
            out.append("vendor name" if stype == "vendor" else "name")
    elif stype == "gas":
        if not (fuel and fuel.get("total")):
            out.append("total paid")
    return out


def finish_stop(conn, cfg, sid, f):
    """The end of a stop: check it has what its type needs, save the visit result (a return visit or waiting adds a
    follow-up for you), and confirm it. The departure is NOT set here: until you type it or tap Leaving now it keeps
    following the GPS, so finishing before you drive away is fine."""
    s = _stop(conn, sid)
    if "visit_result" in f:
        patch_stop(conn, cfg, sid, {"visit_result": f["visit_result"]})
        s = _stop(conn, sid)
    site = conn.execute("SELECT kind FROM known_sites WHERE id=?", (s["known_site_id"],)).fetchone() \
        if s["known_site_id"] else None
    stype = stop_type(s, site["kind"] if site else "")
    if stype in ("lunch", "personal", "traffic"):
        return s["date"]                      # nothing to finish: the type is the whole answer
    hint = "" if s["work_category"] else last_category(conn, sid, s["business_name"], s["known_site_id"])
    fuel = fuel_for_day(conn, s["date"]).get(sid)
    need = stop_needs(s, stype, hint, fuel)
    if need:
        raise EditError("Still needed: " + ", ".join(need) + ".")
    text = FOLLOW_UP_FOR.get(visit_code(s["visit_result"])) if stype == "job" else None
    if text and not conn.execute("SELECT 1 FROM follow_ups WHERE stop_id=? AND text=?", (sid, text)).fetchone():
        add_followup(conn, cfg, sid, {"text": text, "owner": "Me", "due": f.get("due") or ""})
    if stype != "gas" and s["status"] != "Confirmed":
        patch_stop(conn, cfg, sid, {"status": "Confirmed"})
    return s["date"]


def unfinish(conn, cfg, sid, f):
    """Undo of Finish: the status and visit result it had before, and the follow-up Finish added is removed."""
    s = _stop(conn, sid)
    status = f.get("status") or "Draft"
    if status not in ("Draft", "Confirmed") or s["status"] not in ("Draft", "Confirmed"):
        raise EditError("Only a finished job, vendor or office stop can be reopened.")
    if f.get("follow_up_id"):
        conn.execute("DELETE FROM follow_ups WHERE id=? AND stop_id=? AND text IN (%s)" % ",".join("?" * len(FOLLOW_UP_FOR)),
                     (int(f["follow_up_id"]), sid, *FOLLOW_UP_FOR.values()))
    return patch_stop(conn, cfg, sid, {"status": status, "visit_result": f.get("visit_result") or ""})


# ---- catching up without the page open, and stops left unfinished --------
_catch_up_lock = threading.Lock()     # the page's auto-sync and the alert thread never add the same stop twice


def catch_up(conn, client, cfg, date):
    """Fetch what is new on the Recorder for a day and add it (the page's auto-sync, and the alert thread's).
    Returns True when new points came in."""
    with _catch_up_lock:
        return _catch_up(conn, client, cfg, date)


def _catch_up(conn, client, cfg, date):
    if not is_processed(conn, date):
        point_store.load_day(conn, client, cfg, date)
        materialize(conn, cfg, date, kept_points(conn, cfg, date), cfg)
        return True
    last = client.last_tst()
    stored = conn.execute("SELECT MAX(tst_utc) FROM points WHERE device=?", (cfg.recorder_device,)).fetchone()[0] or 0
    if not (last and last > stored):
        return False
    point_store.load_day(conn, client, cfg, date, refresh=True, incremental=True)
    n = sync_new(conn, cfg, date, kept_points(conn, cfg, date), cfg)
    import logging
    lg = logging.getLogger("jobhub.sync")
    new = conn.execute("SELECT COUNT(*), MIN(tst_utc) FROM points WHERE device=? AND tst_utc>?",
                       (cfg.recorder_device, stored)).fetchone()
    lg.info("sync %s: %d new point%s up to %s, %d new stop%s", date, new[0], "" if new[0] == 1 else "s",
            fmt_time(cfg, last), n, "" if n == 1 else "s")
    lo, _ = day_range(date, cfg.app_tz)
    if stored >= lo and new[1] and new[1] - stored >= SYNC_GAP_LOG_S:
        # nothing between these two times: the phone was not recording or not sending (a stall here is visible)
        lg.warning("sync %s: no points from the phone between %s and %s (%d min)", date, fmt_time(cfg, stored),
                   fmt_time(cfg, new[1]), (new[1] - stored) // 60)
    return True


SYNC_GAP_LOG_S = 20 * 60    # a hole this long in today's points is logged when the points come back


LEFT_AFTER_S = 300        # gone from a stop this long (newer points elsewhere) = you drove away
LEFT_WINDOW_S = 4 * 3600  # only stops you left in the last few hours (no flood of old ones)


def left_unfinished(conn, cfg, date, now, since=None):
    """Work stops (Job, Vendor, Office, Gas, or no type yet) you have driven away from that are not finished.
    [(stop row, needs)]. Lunch, Personal and Traffic are never 'unfinished'."""
    pts = kept_points(conn, cfg, date)
    if not pts:
        return []
    last = pts[-1]["tst"]
    site_kind = {r["id"]: r["kind"] for r in conn.execute("SELECT id, kind FROM known_sites")}
    fuel = fuel_for_day(conn, date)
    out = []
    for r in _ordered(conn, date):
        if (r["kind"] or "stop") != "stop" or r["status"] in ("Personal", "Lunch") or \
                (r["status"] == "Traffic" and r["stop_type"] != "gas"):
            continue
        if since and r["arrive_utc"] < since:
            continue
        if last - r["depart_utc"] < LEFT_AFTER_S or now - r["depart_utc"] > LEFT_WINDOW_S:
            continue
        t = stop_type(r, site_kind.get(r["known_site_id"]) or "")
        hint = "" if r["work_category"] else last_category(conn, r["id"], r["business_name"], r["known_site_id"])
        needs = stop_needs(r, t, hint, fuel.get(r["id"]))
        if needs or (t != "gas" and r["status"] != "Confirmed"):
            out.append((r, needs or ["finish"]))
    return out


# ---- Places history: past visits to a place, and fill-ups per gas station ------------
SAME_NAME_NEAR_M = 300     # a stop with the place's name this close counts as a visit even if it was never linked


def _visit(conn, cfg, r, site_kind=""):
    t = stop_type(r, site_kind)
    notes = (r["notes"] or "").strip()
    first = notes.splitlines()[0] if notes else ""
    f = conn.execute("SELECT * FROM fuel WHERE stop_id=?", (r["id"],)).fetchone()
    return {"stop_id": r["id"], "date": r["date"], "arrive": fmt_time(cfg, r["arrive_utc"]),
            "depart": fmt_time(cfg, r["depart_utc"]), "minutes": clock_minutes(r["arrive_utc"], r["depart_utc"]),
            "stop_type": t, "type_label": STOP_TYPES.get(t, ""), "status": r["status"] or "Draft",
            "business_name": r["business_name"] or "",
            "work_category": r["work_category"] or "", "visit_result": VISIT_RESULTS.get(visit_code(r["visit_result"]), ""),
            "ticket": r["ticket"] or "",
            "summary": first[:140] + ("…" if len(first) > 140 or len(notes.splitlines()) > 1 else ""),
            "parts": conn.execute("SELECT COUNT(*) FROM stop_parts WHERE stop_id=? AND COALESCE(kind,'part')!='expense'",
                                  (r["id"],)).fetchone()[0],
            "photos": conn.execute("SELECT COUNT(*) FROM photos WHERE stop_id=?", (r["id"],)).fetchone()[0],
            "fuel": _fuel_row(f) if f else None,
            "url": f"/day/{r['date']}?stop={r['id']}"}


def _site_rows(conn, sites):
    """Stops at any of these saved places: linked ones, plus unlinked stops with the same name within 300 m."""
    ids = {x["id"] for x in sites}
    names = {(x["name"] or "").strip().lower() for x in sites}
    rows, seen = [], set()
    q = ("SELECT * FROM stops WHERE COALESCE(kind,'stop')='stop' AND (known_site_id IN (%s) OR "
         "lower(trim(COALESCE(business_name,''))) IN (%s)) ORDER BY date DESC, arrive_utc DESC"
         % (",".join("?" * len(ids)), ",".join("?" * len(names))))
    for r in conn.execute(q, (*ids, *names)):
        if r["id"] in seen:
            continue
        if r["known_site_id"] not in ids:
            if r["known_site_id"] or r["lat"] is None or not any(
                    x["lat"] is not None and haversine_m(r["lat"], r["lon"], x["lat"], x["lon"]) <= SAME_NAME_NEAR_M
                    for x in sites):
                continue
        seen.add(r["id"])
        rows.append(r)
    return rows


def _history(conn, cfg, sites, limit):
    by_id = {x["id"]: x for x in sites}
    rows = _site_rows(conn, sites)
    visits = []
    for r in rows[:limit]:
        site = by_id.get(r["known_site_id"])
        v = _visit(conn, cfg, r, (site["kind"] if site else sites[0]["kind"]) or "")
        v["address"] = (r["address"] or (site["address"] if site else "") or "").strip()
        visits.append(v)
    work = [v for v in visits if v["status"] == "Confirmed" or v["stop_type"] == "gas"]
    return visits, {"visits": len(rows), "finished": len(work), "minutes": sum(v["minutes"] for v in work),
                    "last": visits[0]["date"] if visits else None, "first": visits[-1]["date"] if visits else None}


def place_history(conn, cfg, site_id, limit=200):
    """Every stop at one saved place, newest first, with totals."""
    site = known.get_site(conn, site_id)
    visits, totals = _history(conn, cfg, [site], limit)
    return {"place": known.site_dict(site), "visits": visits, "totals": totals}


def group_history(conn, cfg, name="", group=None, limit=200):
    """All places in a group: linked places (`group` = their link_id: a customer's old and new address) or, without a
    link, places with the same name (a vendor's branches). Every visit, newest first, each with its address."""
    if group:
        sites = conn.execute("SELECT * FROM known_sites WHERE link_id=? ORDER BY COALESCE(old_address,0), id",
                             (int(group),)).fetchall()
    else:
        sites = conn.execute("SELECT * FROM known_sites WHERE lower(trim(name))=lower(trim(?)) ORDER BY "
                             "COALESCE(old_address,0), id", (name,)).fetchall()
    if not sites:
        raise EditError("No saved place has that name.")
    visits, totals = _history(conn, cfg, sites, limit)
    return {"name": sites[0]["name"], "places": [known.site_dict(x) for x in sites], "visits": visits, "totals": totals}


def _gas_rows(conn):
    return conn.execute("SELECT * FROM stops WHERE COALESCE(kind,'stop')='stop' AND "
                        "(stop_type='gas' OR id IN (SELECT stop_id FROM fuel)) ORDER BY date DESC, arrive_utc DESC")


def gas_stations(conn, cfg):
    """Stations from your fill-ups (gas stations are not saved places): name, address, fill-ups, spend, last visit."""
    out = {}
    for r in _gas_rows(conn):
        key = (r["business_name"] or "").strip().lower()
        st = out.setdefault(key, {"name": (r["business_name"] or "").strip() or "Unnamed station",
                                  "key": key, "address": r["address"] or "", "fills": 0, "total": 0.0,
                                  "gallons": 0.0, "last": r["date"]})
        f = conn.execute("SELECT * FROM fuel WHERE stop_id=?", (r["id"],)).fetchone()
        st["fills"] += 1
        if f:
            st["total"] = round(st["total"] + (f["total"] or 0), 2)
            st["gallons"] = round(st["gallons"] + (f["gallons"] or 0), 3)
        if not st["address"] and r["address"]:
            st["address"] = r["address"]
    return sorted(out.values(), key=lambda s: s["last"], reverse=True)


def station_history(conn, cfg, key, limit=200):
    key = (key or "").strip().lower()
    rows = [r for r in _gas_rows(conn) if (r["business_name"] or "").strip().lower() == key]
    visits = [_visit(conn, cfg, r) for r in rows[:limit]]
    fills = [v["fuel"] for v in visits if v["fuel"]]
    gal = sum(f["gallons"] or 0 for f in fills)
    tot = sum(f["total"] or 0 for f in fills)
    return {"name": rows[0]["business_name"] if rows and rows[0]["business_name"] else "Unnamed station",
            "visits": visits,
            "totals": {"visits": len(rows), "total": round(tot, 2), "gallons": round(gal, 3),
                       "avg_price_per_gallon": round(tot / gal, 3) if gal else None,
                       "last": visits[0]["date"] if visits else None}}


# ---- calendar: on-site appointments next to the stops ------------------------------
CAL_SLACK_S = 30 * 60      # a stop up to 30 min before or after an appointment still matches it
CAL_NAMED_SLACK_S = 2 * 3600   # ... up to 2 hours when the stop has the appointment's name or address
_CAL_FILLER = {"inc", "llc", "co", "corp", "company", "ltd", "the", "and", "of"}


def _cal_id(ev):
    return ev.get("uid") or f"{ev['name']}@{ev['start_ts']}"


def _cal_words(text):
    return [w for w in re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split() if w not in _CAL_FILLER]


def _cal_affinity(st, ev):
    """2 = the stop has the appointment's name, 1 = its name or street address appears in the appointment, 0 = none."""
    sn, en = _cal_words(st.get("business_name")), _cal_words(ev.get("name"))
    if sn and sn == en:
        return 2
    text = " " + " ".join(en + _cal_words(ev.get("location"))) + " "
    if sn and (f" {' '.join(sn)} " in text or (len(sn) >= 2 and len(" ".join(sn[:2])) >= 6
                                                 and f" {' '.join(sn[:2])} " in text)):
        return 1
    if en and len(" ".join(en)) >= 4 and f" {' '.join(en)} " in " " + " ".join(sn) + " ":
        return 1
    a = _cal_words(st.get("address"))
    if len(a) >= 2 and a[0].isdigit() and f" {a[0]} {a[1]} " in text:
        return 1
    return 0


def _keep_calendar(conn, stops, events):
    """Save on each stop the appointment it matches (uid, ticket, contact), so the reports keep the link after the
    published calendar has dropped that day. A stop whose saved appointment is still in the feed but now matches
    another stop (or none) is cleared; when the appointment is no longer in the feed at all, the saved one stays."""
    by_id = {st["id"]: st for st in stops}
    seen = {e.get("uid") for e in events}
    changed = False
    for e in events:
        st = by_id.get(e.get("stop_id"))
        if st is None:
            continue
        new = (e.get("uid") or "", e.get("ticket") or "", e.get("contact") or "")
        if (st["calendar_uid"], st["calendar_ticket"], st["calendar_contact"]) != new:
            conn.execute("UPDATE stops SET calendar_uid=?, calendar_ticket=?, calendar_contact=? WHERE id=?", (*new, st["id"]))
            st["calendar_uid"], st["calendar_ticket"], st["calendar_contact"] = new
            changed = True
    matched = {e.get("stop_id") for e in events if e.get("stop_id")}
    for st in stops:
        if st["calendar_uid"] and st["calendar_uid"] in seen and st["id"] not in matched:
            conn.execute("UPDATE stops SET calendar_uid=NULL, calendar_ticket=NULL, calendar_contact=NULL WHERE id=?",
                         (st["id"],))
            st["calendar_uid"] = st["calendar_ticket"] = st["calendar_contact"] = ""
            changed = True
    if changed:
        conn.commit()


def calendar_for_day(cfg, date, stops, now):
    """([events], error). Each event gets the stop it matches (most overlap, one event per stop) and a state:
    done (matched), here (matched, still on site), upcoming, missed (ended, no stop). A matched stop whose name is
    not the event's gets stop['calendar'] so the page can offer "Use calendar"."""
    if not cfg.calendar_url:
        return [], ""
    try:
        evs = calendar_feed.events_for_day(cfg, date)
    except calendar_feed.CalendarError as e:
        return [], str(e)
    except Exception as e:          # a calendar problem must never break the day page
        return [], f"Could not read the calendar ({type(e).__name__})."
    # Pair appointments and stops over the whole day, best pairs first: a stop with the appointment's name or address
    # beats one that only overlaps in time (Largo Concrete 8:30 must not go to the 9:24 stop next door in time just
    # because the overlap is longer). Each stop and each appointment is used once.
    pairs = []
    for i, ev in enumerate(evs):
        for st in stops:
            if st["kind"] != "stop" or st["status"] in ("Personal", "Lunch", "Traffic"):
                continue
            aff = _cal_affinity(st, ev)
            if not aff:
                # time alone never ties an on-site appointment to your office, a supplier or a fill-up
                if st.get("stop_type") in ("office", "vendor", "gas") or st.get("site_kind") in ("office", "vendor", "home"):
                    continue
                # a stop that ended before the appointment began is the job before it (leaving at 9:45 for 10:00)
                if st["depart_ts"] <= ev["start_ts"]:
                    continue
            slack = CAL_NAMED_SLACK_S if aff else CAL_SLACK_S
            o = min(st["depart_ts"], ev["end_ts"] + slack) - max(st["arrive_ts"], ev["start_ts"] - slack)
            if o > 0:
                pairs.append((aff, o, i, st))
    pairs.sort(key=lambda p: (-p[0], -p[1], p[2]))
    taken, chosen, named = set(), {}, {}
    for aff, o, i, st in pairs:
        if i not in chosen and st["id"] not in taken:
            chosen[i] = st
            named[i] = aff > 0
            taken.add(st["id"])
    out = []
    for i, ev in enumerate(evs):
        best = chosen.get(i)
        e = dict(ev, start=fmt_time(cfg, ev["start_ts"]), end=fmt_time(cfg, ev["end_ts"]),
                 stop_id=best["id"] if best else None)
        if best:
            e["state"] = "here" if best.get("here_now") else "done"
            cat = next((c for c in WORK_CATEGORIES if c.lower() == (ev.get("category") or "").strip().lower()), "")
            best["calendar"] = {"id": _cal_id(ev), "named": named[i],      # named: by name or address, not time alone
                                "uid": ev.get("uid") or "", "name": ev["name"], "location": ev["location"], "ticket": ev["ticket"],
                                "estimate": ev.get("estimate", ""),
                                "start": e["start"], "end": e["end"], "contact": ev.get("contact", ""),
                                "work": ev.get("work", ""), "category": cat,
                                # "Use calendar" is offered while the stop's name differs from the appointment's
                                # (on the card only when the stop is not at a saved place; the sheet always)
                                "offer": (best["business_name"] or "").strip().lower() != ev["name"].strip().lower()}
        else:
            e["state"] = "upcoming" if ev["end_ts"] > now else "missed"
        e["minutes_to_start"] = round((ev["start_ts"] - now) / 60)
        out.append(e)
    return out, ""


# ---- gas stations: is this short stop at a fuel station? -------------------------------
FUEL_CHECK_MAX_MIN = 30     # longer stops are not fill-ups
FUEL_NEAR_M = 60            # the stop's centre must be this close to a mapped gas station
FUEL_CHECKS_PER_CALL = 4    # each check may be a map lookup: keep page loads quick, the rest are done next time


_FUEL_SQL = ("SELECT * FROM stops WHERE date=? AND COALESCE(kind,'stop')='stop' AND fuel_check IS NULL AND lat IS NOT NULL "
             "AND COALESCE(stop_type,'')='' AND status='Draft' AND known_site_id IS NULL AND COALESCE(business_name,'')='' "
             "AND depart_utc - arrive_utc <= ? ORDER BY arrive_utc")


def fuel_checks_pending(conn, date):
    """Is there any stop on this day still waiting for a gas station check? (no network)"""
    return conn.execute(f"SELECT 1 FROM ({_FUEL_SQL}) LIMIT 1", (date, FUEL_CHECK_MAX_MIN * 60)).fetchone() is not None


def check_fuel_stops(conn, date, nearby):
    """Look up (once per stop) whether short, untyped, unnamed stops sit on a gas station, using `nearby(lat, lon,
    radius)` (the OSM provider). Sets stops.fuel_check 1/0; the page then asks "Gas fill-up, or a quick personal
    stop?". Never sets the type itself. Returns how many stops were checked."""
    rows = conn.execute(_FUEL_SQL, (date, FUEL_CHECK_MAX_MIN * 60)).fetchall()
    done = 0
    for r in rows[:FUEL_CHECKS_PER_CALL]:
        if (r["category"] or "") in FUEL_CATEGORIES:
            hit = True
        else:
            try:
                found = nearby(r["lat"], r["lon"], FUEL_NEAR_M)
            except Exception:
                break                   # map lookup down: try again next time
            hit = any(c.category in FUEL_CATEGORIES and haversine_m(r["lat"], r["lon"], c.lat, c.lon) <= FUEL_NEAR_M
                      for c in found)
        conn.execute("UPDATE stops SET fuel_check=? WHERE id=?", (1 if hit else 0, r["id"]))
        done += 1
    if done:
        conn.commit()
    return done

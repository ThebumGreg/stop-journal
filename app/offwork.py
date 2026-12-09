"""Off work: vacation, sick, holiday, personal time, or an Out of office event on the published calendar (the user's
ask, 2026-12-09). For a couple of hours or many days. While off:
  - no alerts (no location data, review stops, left a stop, running late, low stock) and no calendar invites,
    unless you tap Start day during the period (that turns them back on for the rest of it);
  - stops the phone records default to Personal (clocked out), so nothing asks to be confirmed;
  - the day page shows it, and reports list it (`off_work`, an added field in both formats).
Calendar periods keep only their times (never the event title or notes) and are refreshed from the feed."""
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .errors import EditError

log = logging.getLogger("jobhub.offwork")

REASONS = ("Vacation", "Sick", "Holiday", "Personal")
CALENDAR_REASON = "Out of office"
MAX_DAYS = 366
REFRESH_S = 600             # read the calendar's Out of office events at most every 10 minutes
AHEAD_DAYS = 60             # how far ahead calendar periods are kept
_last_refresh = {"t": 0}


def _tz(cfg):
    return ZoneInfo(cfg.app_tz)


def _hhmm(cfg, ts):
    return datetime.fromtimestamp(ts, _tz(cfg)).strftime("%H:%M")


def _when(cfg, ts):
    return datetime.fromtimestamp(ts, _tz(cfg)).strftime("%a %b %-d, %H:%M")


def _parse(cfg, text, end=False):
    """'2026-12-22T13:00' or '2026-12-22' (start of that day; with end=True the END of that day) -> epoch."""
    text = (text or "").strip()
    try:
        if "T" in text or " " in text:
            dt = datetime.fromisoformat(text.replace(" ", "T"))
        else:
            dt = datetime.fromisoformat(text)
            if end:
                dt += timedelta(days=1)
    except ValueError:
        raise EditError("Use a date like 2026-12-22, or a date and time like 2026-12-22T13:00.")
    return int(dt.replace(tzinfo=_tz(cfg)).timestamp())


def row_dict(cfg, r, now=None):
    """For the page. Whole days read as dates: 'Mon Dec 22' to 'Fri Jan 2' (the last day off, not the midnight after)."""
    now = now or int(time.time())
    a, b = (datetime.fromtimestamp(x, _tz(cfg)) for x in (r["start_utc"], r["end_utc"]))
    whole = a.hour == a.minute == b.hour == b.minute == 0
    start = a.strftime("%a %b %-d") if whole else _when(cfg, r["start_utc"])
    end = (b - timedelta(days=1)).strftime("%a %b %-d") if whole else _when(cfg, r["end_utc"])
    return {"id": r["id"], "start_ts": r["start_utc"], "end_ts": r["end_utc"], "reason": r["reason"],
            "note": r["note"] or "", "source": r["source"], "start": start, "end": end, "whole_days": whole,
            "now": r["start_utc"] <= now < r["end_utc"]}


def listing(conn, cfg, now=None):
    """Periods that have not ended yet, then the last few that did (for the Days off list)."""
    now = now or int(time.time())
    rows = conn.execute("SELECT * FROM off_work WHERE end_utc > ? ORDER BY start_utc", (now,)).fetchall()
    past = conn.execute("SELECT * FROM off_work WHERE end_utc <= ? ORDER BY end_utc DESC LIMIT 5", (now,)).fetchall()
    return {"upcoming": [row_dict(cfg, r, now) for r in rows], "past": [row_dict(cfg, r, now) for r in past],
            "reasons": list(REASONS)}


def add(conn, cfg, f, now=None):
    """f: {reason, note, start (optional: now), end} or {reason, hours} or {reason, until: 'today'}. Returns the id."""
    now = int(now or time.time())
    reason = str(f.get("reason") or "Personal").strip()
    if reason not in REASONS:
        raise EditError("Pick a reason: " + ", ".join(REASONS) + ".")
    start = _parse(cfg, f["start"]) if f.get("start") else now
    if f.get("hours") not in (None, ""):
        try:
            hours = float(f["hours"])
        except (TypeError, ValueError):
            raise EditError("Hours must be a number.")
        if not 0 < hours <= 24 * 14:
            raise EditError("Pick between a few minutes and two weeks.")
        end = start + int(hours * 3600)
    elif f.get("until") == "today":
        d = datetime.fromtimestamp(start, _tz(cfg)).date() + timedelta(days=1)
        end = int(datetime(d.year, d.month, d.day, tzinfo=_tz(cfg)).timestamp())
    elif f.get("end"):
        end = _parse(cfg, f["end"], end=True)
    else:
        raise EditError("Say when you are back (an end date or time).")
    if end <= start:
        raise EditError("The end must be after the start.")
    if end - start > MAX_DAYS * 86400:
        raise EditError(f"At most {MAX_DAYS} days at a time.")
    if end <= now:
        raise EditError("That time is already over.")
    note = str(f.get("note") or "").strip()[:200]
    cur = conn.execute("INSERT INTO off_work(start_utc,end_utc,reason,note,source) VALUES (?,?,?,?,'manual')",
                       (start, end, reason, note))
    _apply_to_days(conn, cfg, start, end)
    conn.commit()
    return cur.lastrowid


def _manual(conn, pid):
    r = conn.execute("SELECT * FROM off_work WHERE id=?", (pid,)).fetchone()
    if not r:
        raise EditError("That off-work period is gone.")
    if r["source"] != "manual":
        raise EditError("This one comes from your calendar: change it in Outlook.")
    return r


def delete(conn, pid):
    _manual(conn, pid)
    conn.execute("DELETE FROM off_work WHERE id=?", (pid,))
    conn.commit()


def back_now(conn, pid, now=None):
    """Back to work early: the period ends now (one that has not started yet is removed)."""
    now = int(now or time.time())
    r = _manual(conn, pid)
    if r["start_utc"] >= now:
        conn.execute("DELETE FROM off_work WHERE id=?", (pid,))
    else:
        conn.execute("UPDATE off_work SET end_utc=? WHERE id=?", (min(now, r["end_utc"]), pid))
    conn.commit()


def refresh_calendar(conn, cfg, now=None, force=False):
    """Copy the calendar's Out of office events (now-1 day to AHEAD_DAYS ahead) into off_work. Past periods stay, so
    reports of past days still show them. A calendar that cannot be read changes nothing."""
    from . import calendar_feed
    now = int(now or time.time())
    if not force and now - _last_refresh["t"] < REFRESH_S:
        return None
    _last_refresh["t"] = now
    if not calendar_feed.norm_url(cfg.calendar_url):
        return None
    lo, hi = now - 86400, now + AHEAD_DAYS * 86400
    try:
        evs = calendar_feed.out_of_office(cfg, lo, hi)
    except Exception as e:                        # CalendarError or a parse problem: keep what we had
        log.warning("out of office: can't read the calendar (%s)", type(e).__name__)
        return None
    old = {r["uid"]: r for r in conn.execute(
        "SELECT * FROM off_work WHERE source='calendar' AND end_utc > ? AND start_utc < ?", (lo, hi))}
    new = {e["uid"]: e for e in evs}
    for uid, r in old.items():
        e = new.get(uid)
        if e is None:
            conn.execute("DELETE FROM off_work WHERE id=?", (r["id"],))
        elif (e["start_ts"], e["end_ts"]) != (r["start_utc"], r["end_utc"]):
            conn.execute("UPDATE off_work SET start_utc=?, end_utc=? WHERE id=?", (e["start_ts"], e["end_ts"], r["id"]))
    for uid, e in new.items():
        if uid not in old:
            conn.execute("INSERT INTO off_work(start_utc,end_utc,reason,source,uid) VALUES (?,?,?,'calendar',?)",
                         (e["start_ts"], e["end_ts"], CALENDAR_REASON, uid))
            _apply_to_days(conn, cfg, e["start_ts"], e["end_ts"])
    conn.commit()
    return len(new)


def active(conn, now, marks=None):
    """The off-work period covering `now`, or None. Start day tapped during the period overrides it (you are working
    after all): alerts come back for the rest of it."""
    r = conn.execute("SELECT * FROM off_work WHERE start_utc <= ? AND end_utc > ? ORDER BY start_utc LIMIT 1",
                     (now, now)).fetchone()
    if r is None:
        return None
    st = (marks or {}).get("start")
    if st and r["start_utc"] <= st < r["end_utc"]:
        return None
    return r


def _day_bounds(cfg, date):
    d = datetime.fromisoformat(date).replace(tzinfo=_tz(cfg))
    return int(d.timestamp()), int((d + timedelta(days=1)).timestamp())


def _work_bounds(cfg, date):
    from .alerts import _t
    lo, _ = _day_bounds(cfg, date)
    try:
        a, b = _t(cfg.work_start), _t(cfg.work_end)
    except ValueError:
        a, b = 8 * 60, 17 * 60
    d = datetime.fromisoformat(date).replace(tzinfo=_tz(cfg))
    return int((d + timedelta(minutes=a)).timestamp()), int((d + timedelta(minutes=b)).timestamp())


def for_day(conn, cfg, date):
    """The off-work periods on a local date, cut to that day: [{from, to, reason, source, whole_day, start_ts, end_ts}].
    whole_day: it covers the day's work hours (Settings → Work hours)."""
    lo, hi = _day_bounds(cfg, date)
    ws, we = _work_bounds(cfg, date)
    out = []
    for r in conn.execute("SELECT * FROM off_work WHERE start_utc < ? AND end_utc > ? ORDER BY start_utc", (hi, lo)):
        a, b = max(r["start_utc"], lo), min(r["end_utc"], hi)
        out.append({"from": _hhmm(cfg, a), "to": "24:00" if b == hi else _hhmm(cfg, b), "reason": r["reason"],
                    "source": r["source"], "whole_day": a <= ws and b >= we, "start_ts": a, "end_ts": b})
    return out


def covers(periods, a, b):
    """True when the middle of a..b falls inside one of the periods (for_day dicts)."""
    mid = (a + b) // 2
    return any(p["start_ts"] <= mid < p["end_ts"] for p in periods)


def apply_to_stops(conn, cfg, date):
    """Untouched Draft stops whose middle falls in an off-work period become Personal (clocked out): nothing to
    confirm, no drive time counted. A stop you edited keeps what you chose."""
    periods = for_day(conn, cfg, date)
    if not periods:
        return
    for s in conn.execute("SELECT id, arrive_utc, depart_utc FROM stops WHERE date=? AND status='Draft' AND edited=0",
                          (date,)).fetchall():
        if covers(periods, s["arrive_utc"], s["depart_utc"]):
            conn.execute("UPDATE stops SET status='Personal' WHERE id=?", (s["id"],))


def _apply_to_days(conn, cfg, a, b):
    """A period added after the stops were found: apply it to the days already processed."""
    tz = _tz(cfg)
    d, last = datetime.fromtimestamp(a, tz).date(), datetime.fromtimestamp(b - 1, tz).date()
    while d <= last:
        if conn.execute("SELECT 1 FROM stops WHERE date=? LIMIT 1", (d.isoformat(),)).fetchone():
            apply_to_stops(conn, cfg, d.isoformat())
            from . import service
            service.rebuild_drives(conn, cfg, d.isoformat())
        d += timedelta(days=1)

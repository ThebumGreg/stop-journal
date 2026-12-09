"""Off work (the user's ask, 2026-12-09): vacation / sick / holiday / personal set by hand or an Out of office event on
the calendar, for a few hours or many days. No alerts while off (Start day overrides), stops default to Personal,
reports list it (`off_work`, `day_off`)."""
import io
import re
from dataclasses import replace
from datetime import datetime

import pytest
from pypdf import PdfReader

from app import alerts, calendar_feed, db, offwork, sample
from app.errors import EditError
from tests.test_alerts import WED_9, Rec, Sender, base, run, ts
from tests.test_calendar import TZ, ev, feed, ics  # noqa: F401  (pytest fixture)
from tests.test_detect import CFG
from tests.test_export import D, make

URL = "https://outlook.office365.com/owa/calendar/x/calendar.ics"


def text_of(data):
    return re.sub(r"\s+", " ", " ".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages))


def put(tmp_path, start, end, reason="Vacation", source="manual"):
    conn = db.connect(str(tmp_path))
    conn.execute("INSERT INTO off_work(start_utc,end_utc,reason,source) VALUES (?,?,?,?)", (start, end, reason, source))
    conn.commit()
    return conn


def test_no_alerts_while_off_and_start_day_turns_them_back_on(tmp_path):
    cfg, snd = base(tmp_path), Sender()
    rec = Rec(last=WED_9)
    conn = put(tmp_path, WED_9, WED_9 + 3 * 3600, "Personal")           # off 9:00 to 12:00
    run(cfg, rec, WED_9 + 65 * 60, snd)
    assert snd.calls == []                                               # would be "no location data" otherwise
    run(cfg, rec, WED_9 + 3 * 3600 + 120, snd)                           # back at 12:02, still nothing from the phone
    assert len(snd.calls) == 1 and "no location" in snd.calls[0][0].lower()
    # Start day tapped during an off period: alerts are on again
    conn.execute("INSERT INTO off_work(start_utc,end_utc,reason,source) VALUES (?,?,?,'manual')",
                 (WED_9 + 4 * 3600, WED_9 + 9 * 3600, "Sick"))
    conn.execute("INSERT INTO day_marks(date,start_utc) VALUES ('2026-11-18',?)", (WED_9 + 4 * 3600 + 60,))
    conn.commit()
    marks = alerts.today_marks(conn, cfg, WED_9 + 5 * 3600)
    assert offwork.active(conn, WED_9 + 5 * 3600, marks) is None
    assert offwork.active(conn, WED_9 + 5 * 3600, {}) is not None


def test_add_quick_and_planned_back_now_and_remove(tmp_path):
    c = make(tmp_path)
    r = c.post("/api/off-work", json={"hours": 2, "reason": "Personal"})
    assert r.status_code == 200, r.json
    a = r.json["active"]
    assert a and a["reason"] == "Personal" and a["source"] == "manual" and a["end_ts"] - a["start_ts"] == 7200
    r = c.post(f"/api/off-work/{a['id']}/back")
    assert r.json["active"] is None
    r = c.post("/api/off-work", json={"start": "2030-12-22", "end": "2031-01-02", "reason": "Vacation", "note": "Family"})
    up = r.json["upcoming"]
    assert len(up) == 1 and up[0]["reason"] == "Vacation" and up[0]["note"] == "Family"
    assert up[0]["end_ts"] - up[0]["start_ts"] == 12 * 86400                       # through the end of Jan 2
    r = c.post(f"/api/off-work/{up[0]['id']}", headers={"X-Method-Override": "DELETE"})
    assert r.json["upcoming"] == []
    for bad in ({"hours": 2, "reason": "Nap"}, {"end": "2020-01-01"}, {"start": "2030-01-05", "end": "2030-01-01"},
                {"reason": "Sick"}, {"hours": "x"}):
        assert c.post("/api/off-work", json=bad).status_code == 400, bad


def test_out_of_office_from_the_calendar(tmp_path, feed):  # noqa: F811
    feed["ics"] = ics(
        ev("o1", "20261118T130000", "20261118T150000", "Dentist", "", "", "X-MICROSOFT-CDO-BUSYSTATUS:OOF\n"),
        ev("o2", "20261119T090000", "20261119T100000", "PTO"),                                   # by its title
        "BEGIN:VEVENT\nUID:o3\nSUMMARY:Out of Office\nDTSTART;VALUE=DATE:20261123\nDTEND;VALUE=DATE:20261125\nEND:VEVENT",
        ev("n1", "20261118T100000", "20261118T110000", "Team call", "", "", "X-MICROSOFT-CDO-BUSYSTATUS:BUSY\n"),
        ev("n2", "20261118T160000", "20261118T170000", "Canceled: PTO"),
    )
    cfg = replace(CFG, data_dir=str(tmp_path), calendar_url=URL)
    evs = calendar_feed.out_of_office(cfg, ts(2026, 11, 17, 0), ts(2026, 11, 30, 0))
    assert [(datetime.fromtimestamp(e["start_ts"], TZ).strftime("%d %H:%M"),
             datetime.fromtimestamp(e["end_ts"], TZ).strftime("%d %H:%M")) for e in evs] == \
        [("18 13:00", "18 15:00"), ("19 09:00", "19 10:00"), ("23 00:00", "25 00:00")]
    conn = db.connect(str(tmp_path))
    assert offwork.refresh_calendar(conn, cfg, ts(2026, 11, 18, 8), force=True) == 3
    rows = conn.execute("SELECT reason, source FROM off_work").fetchall()
    assert {tuple(r) for r in rows} == {("Out of office", "calendar")}               # never the title
    feed["ics"] = ics(ev("o1", "20261118T140000", "20261118T150000", "Dentist", "", "",
                         "X-MICROSOFT-CDO-BUSYSTATUS:OOF\n"))
    calendar_feed.clear_cache()
    offwork.refresh_calendar(conn, cfg, ts(2026, 11, 18, 8), force=True)
    assert conn.execute("SELECT COUNT(*) FROM off_work").fetchone()[0] == 1          # moved / removed in Outlook
    # calendar periods cannot be removed in JobHub (change them in Outlook)
    pid = conn.execute("SELECT id FROM off_work").fetchone()[0]
    with pytest.raises(EditError, match="Outlook"):
        offwork.delete(conn, pid)


def test_stops_while_off_are_personal_and_reports_list_it(tmp_path):
    c = make(tmp_path, points=sample.normal_day(D) + sample.short_stop_day("2026-11-21"))
    stops = c.get(f"/api/day/{D}").json["stops"]
    s1 = stops[1]
    # off work over the middle of stop 2 on D (part of the day), and all of Nov 19 and 20 (vacation)
    conn = put(tmp_path, s1["arrive_ts"] - 60, s1["depart_ts"] + 60, "Personal")
    conn.execute("INSERT INTO off_work(start_utc,end_utc,reason,source) VALUES (?,?,'Vacation','manual')",
                 (ts(2026, 11, 19, 0), ts(2026, 11, 21, 0)))
    conn.commit()
    offwork._apply_to_days(conn, replace(CFG, data_dir=str(tmp_path)), s1["arrive_ts"] - 60, s1["depart_ts"] + 60)
    conn.commit()
    day = c.get(f"/api/day/{D}").json
    assert next(s for s in day["stops"] if s["id"] == s1["id"])["status"] == "Personal"
    assert day["off_work"][0]["reason"] == "Personal" and not day["day_off"]
    assert c.get("/api/day/2026-11-19").json["day_off"] is True
    for s in c.get(f"/api/day/{D}").json["stops"]:
        if s["status"] == "Draft":
            c.patch(f"/api/stops/{s['id']}", json={"status": "Confirmed", "business_name": "Acme",
                                                  "work_category": "Time & Material"})
    rng = "from=2026-11-18&to=2026-11-21"
    j1 = c.get(f"/api/export.json?{rng}&format=1").json["days"]
    assert j1[0]["off_work"][0]["reason"] == "Personal" and j1[0]["day_off"] is False
    assert any(r["type"] == "off_work" and not r["paid"] for r in j1[0]["timesheet"])
    assert j1[1]["day_off"] is True and j1[1]["off_work"][0]["whole_day"] is True
    j2 = c.get(f"/api/export.json?{rng}&format=2").json["days"]
    assert j2[1]["day_off"] is True and j2[1]["off_work"][0]["start"].startswith("2026-11-19T00:00")
    assert j2[0]["off_work"][0]["source"] == "manual"
    for fmt in ("1", "2"):
        t = text_of(c.get(f"/api/export.pdf?{rng}&format={fmt}").data)
        assert "Day off: Thu Nov 19 to Fri Nov 20 (Vacation)." in t, fmt
        assert "No stops: Thu Nov 19" not in t
        assert "Off work" in t and "(Personal), unpaid" in t

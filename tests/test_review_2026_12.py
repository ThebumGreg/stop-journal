"""The 2026-12-04 day and report review: day status, start/end tags, internal stops, billable split, same job."""
import importlib.util
import os

import pytest

from app import report

D = "2026-11-18"


@pytest.fixture
def c(tmp_path):
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "make_sample_report.py")
    spec = importlib.util.spec_from_file_location("mk", path)
    mk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mk)
    return mk.build(str(tmp_path))[0]


def test_day_status_and_start_end_tags(c):
    d = c.get(f"/api/day/{D}").json
    assert d["day_status"]["complete"] is True and d["day_status"]["reasons"] == []
    assert d["start_stop_id"] == d["stops"][0]["id"]                 # started when leaving home
    assert d["end_day"]["stop_id"] == d["stops"][-1]["id"]
    c.post(f"/api/day/{D}/mark", json={"which": "end", "clear": True})
    job = next(s for s in d["stops"] if s["business_name"] == "Sample Medical Clinic")
    c.patch(f"/api/stops/{job['id']}", json={"status": "Draft"})
    st = c.get(f"/api/day/{D}").json["day_status"]
    assert st["complete"] is False and st["reasons"] == ["no End day", "1 stop not finished"]
    assert st["next_id"] == job["id"]


def test_internal_stops_need_no_ticket_and_are_never_billable(c):
    vendor = next(s for s in c.get(f"/api/day/{D}").json["stops"] if s["stop_type"] == "vendor")
    c.patch(f"/api/stops/{vendor['id']}", json={"work_category": ""})
    r = c.get(f"/api/export.json?from={D}").json
    day = r["days"][0]
    v = next(s for s in day["stops"] if s["business_name"] == vendor["business_name"])
    assert v["category"] == "Internal operations" and v["ticket_action"] == "none"
    sm = day["summary"]
    assert sm["billable_on_site_minutes"] == sm["hourly_on_site_minutes"] + sm["project_on_site_minutes"]
    assert sm["hourly_on_site_minutes"] == 150 and sm["project_on_site_minutes"] == 140


def _o(n, name, cat, est="", ticket="", action="find"):
    return {"stop_number": n, "business_name": name, "category": cat, "qbo_estimate": est, "hubspot_ticket": ticket,
            "ticket_action": action, "same_job_as_stop": None}


def test_same_job_twice_in_a_day_gets_one_ticket():
    a, b = _o(1, "Systems Source", "Quoted project", "1011", action="create"), _o(4, "Systems Source", "Quoted project", "1011", action="continue")
    report._same_job([a, _o(2, "ComDirect", "Internal operations", action="none"), b])
    assert b["same_job_as_stop"] == 1 and b["ticket_action"] == "continue"
    t1, t2 = _o(1, "Acme", "Time & Material", ticket="111111111"), _o(2, "Acme", "Time & Material")
    report._same_job([t1, t2])
    assert t2["hubspot_ticket"] == "111111111" and t2["ticket_action"] == "find" and t2["same_job_as_stop"] == 1
    n1, n2 = _o(1, "Acme", "Time & Material"), _o(2, "Acme", "Time & Material", action="create")
    report._same_job([n1, n2])                                         # you said the second is a new job
    assert n2["same_job_as_stop"] is None

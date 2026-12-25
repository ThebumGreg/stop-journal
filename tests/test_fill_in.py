"""Saved clients and matching appointments are filled in on arrival, "Not here?" takes them back, Undo of Finish."""
from dataclasses import replace

import pytest

from app import calendar_feed, create_app, sample
from tests.test_detect import CFG

D = "2026-11-18"
HOME, JOB = sample.SITE_A, sample.SITE_B


@pytest.fixture
def events(monkeypatch):
    evs = []
    monkeypatch.setattr(calendar_feed, "events_for_day", lambda cfg, date: list(evs) if date == D else [])
    return evs


def appointment(day, name="Acme Dental", uid="a1", start=9, hours=1, **k):
    return {"uid": uid, "name": name, "title": name, "location": "", "ticket": "", "contact": "",
            "start_ts": day.at(start), "end_ts": day.at(start + hours), **k}


def make(tmp_path, *clients, kind="client"):
    """Home 7-8, the job 08:20-10:20, home again. Places are saved before the day is first opened."""
    d = sample.Day(D)
    t = d.dwell(*HOME, d.at(7), 60)
    t = d.drive(HOME, JOB, t, 20)
    t = d.dwell(*JOB, t, 120)
    t = d.drive(JOB, HOME, t, 20)
    d.dwell(*HOME, t, 60)
    cfg = replace(CFG, data_dir=str(tmp_path), calendar_url="https://calendar.example/x.ics")
    c = create_app(cfg, client=sample.ListRecorder(d.points())).test_client()
    for i, name in enumerate(clients):
        ll = sample.offset(*JOB, 10 * i, 0)
        assert c.post("/api/places", json={"name": name, "kind": kind, "lat": ll[0], "lon": ll[1],
                                           "address": "1 Main St"}).status_code in (200, 201)
    return c, d


def job(c):
    return c.get(f"/api/day/{D}").json["stops"][1]


def ok(r):
    assert r.status_code == 200, r.json
    return r.json["stops"][1]


def test_one_client_is_filled_in_as_a_draft_job(tmp_path, events):
    c, _ = make(tmp_path, "Acme Dental")
    s = job(c)
    assert (s["business_name"], s["address"], s["stop_type"], s["status"]) == ("Acme Dental", "1 Main St", "job", "Draft")
    assert s["filled"] == {"place": True, "calendar": ""} and s["suggest"] is None     # no one-tap confirm for a job
    assert "work performed" in s["needs"] and "business name" not in s["needs"]
    assert c.post(f"/api/stops/{s['id']}/confirm-known").status_code == 400


def test_two_clients_in_one_building_ask(tmp_path, events):
    c, _ = make(tmp_path, "Acme Dental", "Beta Law")
    s = job(c)
    assert s["business_name"] == "" and s["stop_type"] == "" and s["filled"] is None
    assert [x["name"] for x in s["clients_here"]] == ["Acme Dental", "Beta Law"]
    assert ok(c.patch(f"/api/stops/{s['id']}", json={"stop_type": "job"}))["business_name"] == ""


def test_old_address_is_not_filled_in(tmp_path, events):
    c, _ = make(tmp_path, "Acme Dental")
    pid = c.get("/api/places").json["places"][0]["id"]
    assert c.patch(f"/api/places/{pid}", json={"old_address": True}).status_code == 200
    assert job(c)["business_name"] == ""


def test_not_here_keeps_the_notes_and_stays_off(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    events.append(appointment(d, ticket="362600000002", category="Quoted project"))
    s = job(c)
    c.patch(f"/api/stops/{s['id']}", json={"notes": "Ran a drop."})
    s = ok(c.post(f"/api/stops/{s['id']}/not-here"))
    assert (s["business_name"], s["stop_type"], s["known_site_id"], s["ticket"], s["work_category"]) == ("", "", None, "", "")
    assert s["notes"] == "Ran a drop." and s["clients_here"] == []
    c.post(f"/api/day/{D}/sync")
    assert job(c)["business_name"] == ""
    assert ok(c.patch(f"/api/stops/{s['id']}", json={"stop_type": "job"}))["business_name"] == ""
    assert c.post(f"/api/stops/{s['id']}/not-here").status_code == 400


def test_lunch_beside_a_client_is_not_a_visit_and_job_brings_it_back(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    events.append(appointment(d, estimate="2210"))
    s = job(c)
    s = ok(c.patch(f"/api/stops/{s['id']}", json={"stop_type": "lunch"}))
    assert (s["business_name"], s["status"], s["qbo_estimate"]) == ("", "Lunch", "")
    s = ok(c.patch(f"/api/stops/{s['id']}", json={"stop_type": "job"}))
    assert (s["business_name"], s["status"], s["qbo_estimate"]) == ("Acme Dental", "Draft", "2210")


def test_a_typed_name_is_kept_when_the_type_changes(tmp_path, events):
    c, _ = make(tmp_path, "Acme Dental")
    s = job(c)
    c.patch(f"/api/stops/{s['id']}", json={"business_name": "Corner Deli", "known_site_id": None})
    assert ok(c.patch(f"/api/stops/{s['id']}", json={"stop_type": "lunch"}))["business_name"] == "Corner Deli"


def test_appointment_details_fill_empty_fields_once(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    events.append(appointment(d, ticket="362600000002", estimate="2210", category="Quoted project"))
    day = c.get(f"/api/day/{D}").json
    s = day["stops"][1]
    assert (s["ticket"], s["qbo_estimate"], s["work_category"]) == ("362600000002", "2210", "Quoted project")
    assert s["filled"]["calendar"] == "09:00" and s["needs"] == ["work performed", "visit result"]
    s = ok(c.patch(f"/api/stops/{s['id']}", json={"ticket": "", "work_category": "Training"}))
    assert (s["ticket"], s["work_category"]) == ("", "Training")          # what you changed stays
    assert (job(c)["ticket"], job(c)["work_category"]) == ("", "Training")


def test_an_appointment_matched_on_time_alone_is_only_offered(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    events.append(appointment(d, name="Somebody Else", ticket="362600000002"))
    s = job(c)
    assert s["calendar"]["offer"] and s["ticket"] == "" and s["filled"]["calendar"] == ""


def test_values_are_taken_back_when_the_appointment_is_another_stops(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    events.append(appointment(d, ticket="362600000002", estimate="2210"))
    s = job(c)
    c.patch(f"/api/stops/{s['id']}", json={"qbo_estimate": "9999"})
    s = ok(c.patch(f"/api/stops/{s['id']}", json={"business_name": "Zed Bakery", "address": "", "known_site_id": None}))
    assert s["ticket"] == "" and s["qbo_estimate"] == "9999"


def test_finished_stops_are_left_alone(tmp_path, events):
    c, d = make(tmp_path, "Acme Dental")
    s = job(c)
    c.patch(f"/api/stops/{s['id']}", json={"notes": "Done.", "work_category": "Training"})
    ok(c.post(f"/api/stops/{s['id']}/finish", json={"visit_result": "complete"}))
    events.append(appointment(d, ticket="362600000002"))
    assert job(c)["ticket"] == "" and job(c)["filled"] is None


def test_undo_of_finish(tmp_path, events):
    c, _ = make(tmp_path, "Acme Dental")
    s = job(c)
    c.patch(f"/api/stops/{s['id']}", json={"notes": "Half done.", "work_category": "Training"})
    c.post(f"/api/stops/{s['id']}/follow-ups", json={"text": "Order cords", "owner": "Me", "due": ""})
    s = ok(c.post(f"/api/stops/{s['id']}/finish", json={"visit_result": "return"}))
    assert s["status"] == "Confirmed" and [f["text"] for f in s["follow_ups"]] == ["Order cords", "Return visit"]
    own, auto = (f["id"] for f in s["follow_ups"])
    s = ok(c.post(f"/api/stops/{s['id']}/unfinish", json={"status": "Draft", "visit_result": "", "follow_up_id": own}))
    assert len(s["follow_ups"]) == 2                    # only the one Finish adds can be removed this way
    s = ok(c.post(f"/api/stops/{s['id']}/unfinish", json={"status": "Draft", "visit_result": "", "follow_up_id": auto}))
    assert (s["status"], s["visit_result"], s["notes"]) == ("Draft", "", "Half done.")
    assert [f["text"] for f in s["follow_ups"]] == ["Order cords"]
    assert c.post(f"/api/stops/{s['id']}/unfinish", json={"status": "Lunch"}).status_code == 400

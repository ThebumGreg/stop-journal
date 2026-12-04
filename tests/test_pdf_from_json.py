"""The PDF is drawn from the exported JSON (format 1 or 2, chosen on the Reports page), so it shows what the JSON holds
(asked 2026-12-04). Also the range report layout: no zero days, no zero split rows, a date row per day in Records."""
import io
import json
import re
import zipfile

from pypdf import PdfReader

from tests.test_export import make, pdf_text
from tests.test_message_v2 import D, attachment, sample  # noqa: F401  (pytest fixture)


def text_of(data):
    return re.sub(r"\s+", " ", "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(data)).pages))


def test_pdf_format_2_drawn_from_the_v2_json(sample):  # noqa: F811
    c, sent, data_dir = sample
    msg = c.get(f"/api/export.json?from={D}&format=2").json
    r = c.get(f"/api/export.pdf?from={D}&format=2")
    assert r.status_code == 200
    assert f"jobhub-daily-summary-{D}-r1.pdf" in r.headers["Content-Disposition"]
    text = text_of(r.data)
    assert "schema version 2" in text and "Message format 2 (daily_summary)" in text
    day = msg["days"][0]
    for s in day["stops"]:
        assert s["customer"]["business_name"] in text
        if s["customer"]["qbo_customer_id"]:
            assert s["customer"]["qbo_customer_id"] in text           # format 2 only
        for ln in s["lines"]:
            assert (ln["kind"] if ln["kind"] != "stock" else "bought: " + ln["bought_type"]) in text
    assert "Records to update" not in text                            # format 1 only: not in the v2 JSON
    assert f"{day['totals']['miles']} mi" in text
    # the format 1 PDF still says format 1, and has its Records table
    t1 = pdf_text(c.get(f"/api/export.pdf?from={D}&format=1"))
    assert "schema version 1" in t1 and "Records to update" in t1


def test_zip_and_email_follow_the_format(sample):  # noqa: F811
    c, sent, data_dir = sample
    z = zipfile.ZipFile(io.BytesIO(c.get(f"/api/export.zip?from={D}&format=2").data))
    names = z.namelist()
    js = next(n for n in names if n.endswith(".json"))
    msg = json.loads(z.read(js))
    assert msg["schema_version"] == "2" and any(n.endswith("-r1.pdf") for n in names)
    assert {p["attachment"] for p in msg["days"][0]["photos"]} <= set(names)
    assert "schema version 2" in text_of(z.read(next(n for n in names if n.endswith(".pdf"))))
    # email in format 2 with the PDF: the PDF is drawn from the attached JSON and lists which pictures went along
    c.post(f"/api/export/email?from={D}", json={"json": True, "pdf": True, "photos": True, "format": "2"})
    _, pdf_bytes = attachment(sent[0], ".pdf")
    t = text_of(pdf_bytes)
    assert "schema version 2" in t and "(attached to this email)" in t
    c.post(f"/api/export/email?from={D}", json={"pdf": True, "format": "1"})
    _, pdf1 = attachment(sent[1], ".pdf")
    assert "schema version 1" in text_of(pdf1)


def test_bad_format_refused(sample):  # noqa: F811
    c, _, _ = sample
    assert c.get(f"/api/export.pdf?from={D}&format=3").status_code == 400


def test_range_skips_empty_days_and_zero_rows(tmp_path):
    from app import sample as samples
    c = make(tmp_path, points=samples.normal_day("2026-11-18") + samples.short_stop_day("2026-11-21"))
    for d in ("2026-11-18", "2026-11-21"):
        st = c.get(f"/api/day/{d}").json["stops"][0]
        c.patch(f"/api/stops/{st['id']}", json={"status": "Confirmed", "business_name": f"Client {d[-2:]}",
                                                "work_category": "Time & Material"})
    for fmt in ("1", "2"):
        r = c.get(f"/api/export.pdf?from=2026-11-18&to=2026-11-21&format={fmt}")
        assert r.status_code == 200
        text = text_of(r.data)
        assert "No stops: Thu Nov 19, Fri Nov 20." in text
        assert "Day summary: Thursday" not in text and "Day summary: Friday" not in text
        assert "Day summary: Saturday, 2026-11-21" in text
        assert "Project time (on site)" not in text                    # 0 min: not shown


def test_nothing_outside_the_work_day_and_no_not_counted_list(tmp_path):
    """The user's ask (2026-12-04): no Not counted list, and nothing before Start day or after End day."""
    from tests.test_export import D as D1, scenario
    c = make(tmp_path)
    scenario(c)                                      # a draft "Phone job" 13:30 to 14:00
    full = c.get(f"/api/export.json?from={D1}").json["days"][0]
    assert any(r["type"] == "unconfirmed" and r["in"] == "13:30" for r in full["timesheet"])
    c.post(f"/api/day/{D1}/mark", json={"which": "end", "time": "12:00"})
    for fmt in ("1", "2"):
        day = c.get(f"/api/export.json?from={D1}&format={fmt}").json["days"][0]
        assert day["excluded"] == []
        sheet = day["timesheet"]
        assert sheet and not any(r["type"] == "unconfirmed" for r in sheet)      # the 13:30 draft is after End day
        text = text_of(c.get(f"/api/export.pdf?from={D1}&format={fmt}").data)
        assert "Not counted as stops" not in text and "How to read this report" not in text


def test_v2_summary_hides_zero_billable_time():
    from app import pdf_v2
    t = {"on_site_minutes": 60, "billable_on_site_minutes": 0, "lunch_minutes": 0, "lunch_paid": True,
         "drive_minutes": 30, "paid_minutes": 90, "miles": 12.0, "stops_confirmed": 1}
    labels = [r[0] for r in pdf_v2._summary({"totals": t, "day_start": "", "day_end": "", "end_day": None})]
    assert "Billable on-site time" not in labels and "On-site time" in labels
    t["billable_on_site_minutes"] = 45
    assert "Billable on-site time" in [r[0] for r in pdf_v2._summary({"totals": t, "day_start": "", "day_end": "",
                                                                       "end_day": None})]

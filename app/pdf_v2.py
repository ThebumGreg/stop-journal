"""The daily summary PDF drawn from a format 2 JSON message (app/message_v2.py), and nothing else: every value on the
page is read from that JSON, so the PDF shows exactly what the agent gets. Facts JobHub keeps that format 2 does not
carry (bought-item type, Bought for, the hourly/project split, stop numbers) are not on this PDF; the format 1 PDF
(app/pdf.py) is drawn from the format 1 JSON the same way.

Layout follows the format 1 PDF: day summary, stop blocks, fuel, mileage, timesheet, pictures, how to read."""
import io
from datetime import datetime

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from .report import OMIT_SECTIONS
from .pdf import (LABEL_W, MAX_ROW_H, _days_off_text, _dur, _fit, _fonts, _grid, _hm, _kv, _off_rows, _p,
                  _short_date, _styles)

BILLING = {"hourly": "billed hourly", "project": "tracked against the project", "non_billable": "non-billable"}
TICKET = {"use": "", "continue": "Not given: continuing an open job (find its ticket)",
          "new": "Not given: a new job (create a ticket)", "unsure": "Not given (use the one open ticket, else create one)",
          "find": "Not given (use the one open ticket, else create one)",
          "none": "None needed (internal: office or vendor stop)"}
VISIT = {"complete": "Complete", "return_visit": "Return visit needed", "waiting_parts": "Waiting on parts",
         "waiting_customer": "Waiting on the customer"}
END_KIND = {"home": "at home", "personal": "at a Personal stop", "job": "at {place}"}
MILES_METHOD = {"gps": "recorded", "routed": "road route", "estimate": "estimate"}

def _t(iso):
    """'2026-11-18T08:00:00-08:00' -> '08:00' ('' stays '')."""
    return datetime.fromisoformat(iso).strftime("%H:%M") if iso else ""


def _money(text):
    """Format 2 money is a decimal string ('63.00', a unit price up to '0.215'): shown as it is, with $ ('' stays '')."""
    if text in (None, ""):
        return ""
    whole, _, frac = str(text).partition(".")
    return f"${int(whole):,}" + (f".{frac}" if frac else "")


def _yes(v):
    return "yes" if v else "no"


def _drive(d):
    if not d:
        return "n/a"
    txt = f"{d['miles']} mi from {d['from_name'] or d['from_type'] or 'the previous stop'}"
    if d.get("miles_method"):
        txt += f" ({MILES_METHOD.get(d['miles_method'], d['miles_method'])})"
    if d.get("minutes") is not None:
        txt += f", {d['minutes']} min" + (" (estimated: no location data)" if d.get("minutes_estimated") else "")
    if d.get("notes"):
        txt += f". Drive notes: {d['notes']}"
    return txt


def _lines_table(lines, st):
    S = st["small"]
    rows = []
    for ln in lines:
        item = ln["name"] + "".join(f"\n{k}: {ln[f]}" for k, f in (("SKU", "sku"), ("QuickBooks item", "qbo_item_name"),
                                                                   ("Notes", "notes")) if ln.get(f))
        price = _money(ln["unit_price"])
        amount = _money(ln.get("amount_paid", "")) + " paid" if ln["kind"] == "stock" and ln.get("amount_paid") \
            else _money(ln["amount"])
        kind = ln["kind"] if ln["kind"] != "stock" else f"bought: {ln.get('bought_type') or 'part'}"
        rows.append([_p(kind, S), _p(item, S), _p(f"{ln['quantity']:g} {ln['unit']}" if isinstance(ln["quantity"], (int, float))
                                                       else f"{ln['quantity']} {ln['unit']}", S),
                     _p(price, S), _p(amount, S), _p(_money(ln["unit_cost"]), S), _p(_yes(ln["billable"]), S)])
    return _grid(["Kind", "Item", "Qty", "Unit price", "Amount", "Unit cost", "Billable"], rows,
                 [w * inch for w in (0.85, 2.45, 0.7, 0.75, 0.85, 0.75, 0.65)], st)


def _followups(items, st):
    rows = [[_p(f["what"], st["small"]), _p(f["owner"], st["small"]), _p(f["due"], st["small"])] for f in items]
    return _grid(["Follow-up", "Owner", "Due"], rows, [w * inch for w in (3.0, 0.85, 0.95)], st)


def _stop(n, s, st, num_of):
    c, j = s["customer"], s["job"]
    addr = c["service_address"]
    rows = [("Business name", c["business_name"]), ("Address", addr.get("formatted", "")), ("Place type", s["place_type"])]
    if addr.get("latitude") is not None:
        rows.append(("Latitude/Longitude", f"{addr['latitude']:.6f}, {addr['longitude']:.6f}"))
    rows += [("HubSpot company ID", c["hubspot_company_id"]), ("QuickBooks customer ID", c["qbo_customer_id"])]
    if c.get("site_contact"):
        rows.append(("Site contact", c["site_contact"]))
    if s.get("calendar_event_uid"):
        rows.append(("Calendar appointment", "Matched to your calendar"))
    rows += [("Arrival", _t(s["arrival"])), ("Departure", _t(s["departure"])),
             ("Time on site", _hm(s["time_on_site_minutes"]) + (" (breaks not included)" if s["breaks"] else ""))]
    for b in s["breaks"]:
        rows.append(("Lunch" if b["kind"] == "lunch" else "Personal break",
                     f"{_t(b['start'])} to {_t(b['end'])}, {b['minutes']} min, {'paid' if b['paid'] else 'unpaid'}"))
    ticket = j["hubspot_ticket_id"] or TICKET.get(j["ticket_action"], j["ticket_action"])
    same = j.get("same_job_as_stop_uid")
    if same:
        ticket += f" (same job as stop {num_of.get(same, '?')}: one ticket for both)"
    rows += [("Drive from previous stop", _drive(s["drive_from_previous"])),
             ("Category", j["category"] + (f" ({BILLING[j['billing']]})" if j["category"] and j["billing"] in BILLING else
                                           " (billing decided per job)" if j["category"] else "")),
             ("HubSpot ticket", ticket), ("QuickBooks estimate #", j["qbo_estimate_number"])]
    if j.get("tech_typed_reference"):
        rows.append(("Reference typed", j["tech_typed_reference"]))
    rows.append(("Visit result", VISIT.get(s["visit_result"], s["visit_result"])))
    for i, piece in enumerate(_fit(s["work_performed"], st["base"], 7 * inch - LABEL_W - 12, MAX_ROW_H)):
        rows.append(("Work performed" if i == 0 else "Work performed (continued)", piece))
    if not s["lines"]:
        rows.append(("Lines", "None"))
    if s["follow_ups"]:
        rows.append(("Follow-ups", _followups(s["follow_ups"], st)))
    if s["photo_uids"]:
        rows.append(("Photos", f"{len(s['photo_uids'])} (see Receipts and photos)"))
    inv = s.get("invoice_request")
    if inv:
        rows.append(("Invoice request sent", f"revision {inv['revision']}, {_t(inv['sent_at'])}, billed through "
                                             f"{_t(inv['billed_through'])}, {_hm(inv['time_on_site_minutes'])}"))
    out = [Paragraph(f"Stop {n}", st["h2"]), _kv(rows, st, label_w=LABEL_W)]
    if s["lines"]:                   # full width: seven columns do not fit beside the labels
        out += [Spacer(1, 4), Paragraph("Lines (parts, consumables and expenses used here; items bought here)", st["label"]),
                _lines_table(s["lines"], st)]
    return out


def _summary(day):
    t = day["totals"]
    rows = [("On-site time", _hm(t["on_site_minutes"]))]
    if t["billable_on_site_minutes"]:                # 0 min is not shown (as in format 1)
        rows.append(("Billable on-site time", _hm(t["billable_on_site_minutes"])))
    if t["lunch_minutes"]:
        rows.append(("Lunch (paid, not billed)" if t["lunch_paid"] else "Lunch (unpaid)", _hm(t["lunch_minutes"])))
    rows.append(("Drive time", _hm(t["drive_minutes"])))
    for k, label in (("fuel_stop_minutes", "Fuel stops (in drive time)"),
                     ("short_break_minutes", "Short breaks"), ("unpaid_break_minutes", "Personal breaks (unpaid)")):
        if t.get(k):
            rows.append((label, _hm(t[k])))
    rows += [("Total paid time", _hm(t["paid_minutes"])), ("Approximate miles", f"{t['miles']} mi (approximate)"),
             ("Stops confirmed", str(t["stops_confirmed"]))]
    if t.get("stops_excluded"):
        rows.append(("Not counted as stops", str(t["stops_excluded"])))
    for k, label in (("expenses_total", "Expenses"), ("fuel_total", "Fuel"), ("stock_bought_total", "Bought at vendors")):
        if t.get(k) and float(t[k]):
            rows.append((label, _money(t[k])))
    if day["day_start"] or day["day_end"]:
        rows.append(("Work day", f"{_t(day['day_start']) or '—'} to {_t(day['day_end']) or '—'}"))
    rows += _off_rows(_off_items(day))
    e = day.get("end_day")
    if e:
        rows.append(("End Day", f"{_t(e['time'])}, " + END_KIND.get(e["kind"], "{place}").format(place=e["place"] or "the last stop")))
        if not e["drive_home_counted"]:
            rows.append(("Drive home", "not counted as work time (miles are in the mileage)"))
    return rows


def _off_items(day):
    """The day's format 2 off_work list as the summary rows want it (times cut to the day; midnight after = 24:00)."""
    out = []
    for p in day.get("off_work") or []:
        end = datetime.fromisoformat(p["end"])
        to = "24:00" if end.date().isoformat() > day["date"] else end.strftime("%H:%M")
        out.append({"from": _t(p["start"]), "to": to, "reason": p["reason"], "source": p["source"],
                    "whole_day": p["whole_day"]})
    return out


def _categories(day, st):
    rows = day["totals"]["by_category"]
    if not rows:
        return []
    body = [[_p(r["category"], st["base"]), _p(BILLING.get(r["billing"], "decided per job").capitalize(), st["base"]),
             _p(_hm(r["on_site_minutes"]), st["right"])] for r in rows]
    return [Spacer(1, 6), Paragraph("Hours by category (on-site time)", st["h2"]),
            _grid(["Category", "Billing", "On-site time"], body, [2.4 * inch, 2.6 * inch, 2.0 * inch], st)]


def _removed(day, st, num_of):
    bits = []
    if day.get("removed_stops"):
        bits.append(f"{len(day['removed_stops'])} stop(s) sent before are no longer in the report")
    if day.get("removed_line_uids"):
        bits.append(f"{len(day['removed_line_uids'])} line(s) removed")
    if day.get("removed_follow_up_uids"):
        bits.append(f"{len(day['removed_follow_up_uids'])} follow-up(s) removed")
    return [_p("Since the last send: " + "; ".join(bits) + " (removed_* in the JSON).", st["base"])] if bits else []


def _excluded(day, st, multi):
    ex = day["excluded"]
    if not ex:
        return []
    rows = [[_p(_t(x["start"]), st["small"]), _p(_t(x["end"]), st["small"]), _p(x["reason"], st["small"])] for x in ex]
    return [Paragraph("Not counted as stops" + (f": {day['date']}" if multi else ""), st["h2"]),
            _grid(["From", "To", "Reason"], rows, [0.8 * inch, 0.8 * inch, 5.4 * inch], st)]


def _fuel(day, st, multi):
    fl = day["fuel"]
    if not fl:
        return []
    S, R = st["small"], ParagraphStyle("rs", parent=st["small"], alignment=2)
    rows = [[_p(_t(f["start"]), S), _p(f["station"] or "Fuel stop", S), _p("" if f["gallons"] is None else f"{f['gallons']:.3f}", R),
             _p(_money(f["total"]), R), _p(_money(f["price_per_gallon"]), R),
             _p("" if f["odometer"] is None else str(f["odometer"]), R)] for f in fl]
    return [Paragraph("Fuel" + (f": {day['date']}" if multi else ""), st["h1"]),
            _grid(["Time", "Station", "Gallons", "Total", "Price / gal", "Odometer"], rows,
                  [0.7 * inch, 2.6 * inch, 0.8 * inch, 0.9 * inch, 0.9 * inch, 1.1 * inch], st)]


def _mileage(day, st, multi):
    m = day.get("mileage")
    if not m:
        return []
    rows = [[_p(str(i), st["base"]), _p(lg["from_name"], st["base"]), _p(lg["to_name"], st["base"]),
             _p(MILES_METHOD.get(lg["method"], lg["method"]), st["base"]), _p(f"{lg['miles']:.1f}", st["right"])]
            for i, lg in enumerate(m["legs"], 1)]
    rows.append([_p("", st["base"]), Paragraph("Total mileage", st["label"]), _p("", st["base"]), _p("", st["base"]),
                 Paragraph(f"{m['total_miles']:.1f}", st["right_bold"])])
    t = _grid(["#", "From", "To", "Method", "Miles"], rows, [0.4 * inch, 2.5 * inch, 2.5 * inch, 0.9 * inch, 0.7 * inch], st)
    t.setStyle(TableStyle([("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
                           ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f6f6f6"))]))
    return [Paragraph("Mileage (Home to Home, miles)" + (f": {day['date']}" if multi else ""), st["h1"]), t]


def _timesheet(day, st, multi):
    sheet = day["timesheet"]
    if not sheet:
        return []
    B = st["base"]
    rows = [[_p(_t(r["start"]), B), _p(_t(r["end"]), B), _p(r["description"], B),
             _p(_dur(r["minutes"]) if r["paid"] else f"({_dur(r['minutes'])})", st["right"])] for r in sheet]
    paid = sum(r["minutes"] for r in sheet if r["paid"])
    rows.append([_p("", B), _p("", B), Paragraph("Paid time in this list", st["label"]), Paragraph(_dur(paid), st["right_bold"])])
    t = _grid(["In", "Out", "Activity", "Time"], rows, [0.7 * inch, 0.7 * inch, 4.2 * inch, 1.4 * inch], st)
    t.setStyle(TableStyle([("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
                           ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f6f6f6"))]))
    return [KeepTogether([Paragraph("Day recap (timesheet)" + (f": {day['date']}" if multi else ""), st["h1"]), t])]


def _pictures(msg, st, load):
    return _picture_list([p for d in msg["days"] for p in d["photos"]], st, load)


def _picture_list(items, st, load):
    if not items:
        return []
    out = [Paragraph("Receipts and photos", st["h1"])]
    for p in items:
        data = load(p["attachment"]) if load else None
        head = [_p(p["label"], st["label"]),
                _p(f"File: {p['attachment']}" + (" (attached to this email)" if p["attached"] else ""), st["small"])]
        if not data:
            out.append(KeepTogether(head + [Spacer(1, 6)]))
            continue
        img = Image(io.BytesIO(data))
        k = min(7 * inch / img.imageWidth, 4.2 * inch / img.imageHeight, 1.0)
        img.drawWidth, img.drawHeight = img.imageWidth * k, img.imageHeight * k
        img.hAlign = "LEFT"
        out.append(KeepTogether(head + [Spacer(1, 3), img, Spacer(1, 10)]))
    return out


def render(msg, load_attachment=None):
    """msg: a format 2 daily summary (message_v2.daily_summary). load_attachment(name) -> JPEG bytes or None."""
    _fonts()
    st = _styles()
    multi = msg["date_from"] != msg["date_to"]
    buf = io.BytesIO()

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("JH", 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawString(0.75 * inch, 0.5 * inch, f"JobHub daily summary, schema version {msg['schema_version']}, "
                                                   f"revision {msg['revision']}")
        canvas.drawRightString(letter[0] - 0.75 * inch, 0.5 * inch, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.75 * inch, rightMargin=0.75 * inch, topMargin=0.7 * inch,
                            bottomMargin=0.8 * inch, title="JobHub daily summary", author="JobHub")
    story = [Paragraph("JobHub Daily Summary", st["title"]), Spacer(1, 6)]
    period = (f"{msg['date_from']} to {msg['date_to']}" if multi else
              datetime.fromisoformat(msg["date_from"]).strftime("%A, %Y-%m-%d"))
    head = [("Period" if multi else "Date", period), ("Message format", f"{msg['schema_version']} ({msg['type']})"),
            ("Times", f"24-hour local time ({msg['timezone']})"),
            ("Revision", str(msg["revision"]) + ("" if not msg["supersedes"] else " (replaces the earlier send)"))]
    tech = msg.get("technician") or {}
    if tech.get("name") or tech.get("email"):
        head.append(("Technician", " ".join(x for x in (tech.get("name"), f"({tech['email']})" if tech.get("email") else "") if x)))
    if msg.get("omitted"):
        head.append(("Left out on purpose", ", ".join(OMIT_SECTIONS.get(k, k) for k in msg["omitted"])
                     + " (not missing data)"))
    empty = [d for d in msg["days"] if multi and not d["stops"]]
    off = [d for d in empty if d.get("day_off")]                       # days off are their own line (2026-12-09)
    if not multi:
        day = msg["days"][0]
        story.append(_kv(head + _summary(day), st, label_w=2.2 * inch))
        story.extend(_categories(day, st))
    else:
        story.append(_kv(head, st, label_w=2.2 * inch))
        quiet = [d for d in empty if d not in off]
        if quiet:
            story += [Spacer(1, 4), _p("No stops: " + ", ".join(_short_date(d["date"]) for d in quiet) + ".", st["base"])]
        if off:
            story += [Spacer(1, 4), _p(_days_off_text([(d["date"], next(p["reason"] for p in d["off_work"] if p["whole_day"]))
                                                       for d in off]), st["base"])]
    for day in msg["days"]:
        if day in empty:
            continue
        num_of = {s["stop_uid"]: i for i, s in enumerate(day["stops"], 1)}
        if multi:
            story.append(Paragraph(f"Day summary: {datetime.fromisoformat(day['date']).strftime('%A, %Y-%m-%d')}", st["h1"]))
            story.append(_kv(_summary(day), st, label_w=2.2 * inch))
            story.extend(_categories(day, st))
        story.extend(_removed(day, st, num_of))
        if not day["stops"]:
            story += [Spacer(1, 4), _p("No confirmed stops.", st["base"])]
        for n, s in enumerate(day["stops"], 1):
            story.extend(_stop(n, s, st, num_of))
        story.extend(_excluded(day, st, False))
        story.extend(_fuel(day, st, False))          # the day's fuel, mileage and timesheet close its own section
        story.extend(_mileage(day, st, False))
        story.extend(_timesheet(day, st, False))
    story.extend(_pictures(msg, st, load_attachment))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def render_invoice_request(msg, load_attachment=None):
    """msg: a format 2 invoice request (invoice_request.build_v2), after its photos' `attached` flags are set.
    Every value is read from that JSON, as for the daily summary. Pictures are drawn only when attached to the email."""
    _fonts()
    st = _styles()
    buf = io.BytesIO()
    s = msg["stop"]

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("JH", 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawString(0.75 * inch, 0.5 * inch, f"JobHub invoice request, schema version {msg['schema_version']}, "
                                                   f"revision {msg['revision']}")
        canvas.drawRightString(letter[0] - 0.75 * inch, 0.5 * inch, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=0.75 * inch, rightMargin=0.75 * inch, topMargin=0.7 * inch,
                            bottomMargin=0.8 * inch, title="JobHub invoice request", author="JobHub")
    head = [("Date", datetime.fromisoformat(s["date"]).strftime("%A, %Y-%m-%d")),
            ("Message format", f"{msg['schema_version']} ({msg['type']})"),
            ("Times", f"24-hour local time ({msg['timezone']})"),
            ("Revision", str(msg["revision"]) + ("" if not msg["supersedes"] else " (replaces the earlier request for this stop)")),
            ("Sent", _t(msg["sent_at"]))]
    tech = msg.get("technician") or {}
    if tech.get("name") or tech.get("email"):
        head.append(("Technician", " ".join(x for x in (tech.get("name"), f"({tech['email']})" if tech.get("email") else "") if x)))
    head += [("Labor billed through", _t(msg["billed_through"]) + (", still on site when sent" if msg["still_on_site"] else "")),
             ("Customer billing email", msg["invoice_to_email"] or "not given")]
    story = [Paragraph("JobHub Invoice Request", st["title"]), Spacer(1, 6), _kv(head, st, label_w=2.2 * inch)]
    story.extend(_stop(1, s, st, {})[1:])          # the stop block without its "Stop 1" heading
    if msg.get("removed_line_uids"):
        story += [Spacer(1, 6), _p("Lines on the earlier request that are no longer on this stop (remove them): "
                                   + ", ".join(msg["removed_line_uids"]), st["small"])]
    story += [Spacer(1, 8), _p("Labor is documented as time on site; apply the company's labor rates and rules. A later "
                               "daily summary lists this stop again with invoice_request set: do not invoice it twice.",
                               st["small"])]
    attached = [p for p in msg["photos"] if p["attached"]]
    story.extend(_picture_list(msg["photos"], st, lambda name: load_attachment(name) if load_attachment and
                               name in {p["attachment"] for p in attached} else None))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()

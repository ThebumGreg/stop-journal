# JobHub (repo: stop-journal): personal job-site and travel logger

A self-hosted web app for one field technician (the owner). It turns OwnTracks location data into a daily log of stops
and drives. The owner fixes each day on the phone and emails reports to a separate **work AI agent**, which updates
HubSpot and QuickBooks. JobHub never calls HubSpot or QuickBooks itself; the agent is the bridge, by email.

**How each feature works, and why, is in `docs/FEATURES.md`.** Read the relevant section before changing a feature,
and add or update a section there when you build something. This file holds only the rules, the code map and the plan.

## The user and the setup
- One user ("Greg"), testing on an iPhone Home Screen app and on desktop Firefox on Windows. Both home and office use
  UniFi routers.
- The app runs in Docker on Unraid as the container "JobHub": gunicorn, 1 worker, 8 threads, port 8000, server
  192.168.128.245. Remote access: Cloudflare tunnel + Cloudflare Access + JobHub login (built 2026-11-25); the VPN
  stays as a backup. At home, split DNS sends the same hostname to NPM (https) → JobHub; the tunnel goes to JobHub
  directly. OwnTracks goes through the tunnel to NPM (basic auth); JobHub reads the Recorder on the LAN.
- The user deploys with `git pull`, rebuilds and restarts the container, reloads the browser and reopens the phone app.
  So when a change is done and tested: commit and push it (on main), then tell the user it needs that update.
- `docs/SETUP-CHECKLIST.md` is the user's setup and test list; `docs/sample-report/` is what the agent was given
  (regenerate it with `python scripts/make_sample_report.py` after any change to the report, the invoice request or the
  late notice).

## Working agreements
- Ask the user before choosing Google Places over OSM, and before anything that costs money.
- Keep dependencies few and pinned (`requirements.txt`; the dev venv must match it: `pip install -r requirements.txt -r
  requirements-dev.txt`). Keep the README current (features, settings table, security section).
- Never hardcode credentials or the user's addresses in the repo. User data (their parts CSV, real days, logs) stays
  out of the repo: use the scratchpad.
- Settings are environment variables with Settings-page overrides (`app/config.py`, `app/settings.py`: SPEC = field
  definitions, LAYOUT = where each sits). Put every new setting in LAYOUT: under "My settings" if it belongs to the
  person (it would move to per-user storage if technicians are ever added: `USER_KEYS`), else under "App settings".
  Secrets are write-only (`settings.SECRETS`).
- Every PDF of a report is drawn from the JSON it goes with (`export_data` / `export_pdf_bytes`): put a new report
  fact in the JSON first, never only in the PDF.
- Agent JSON comes in two formats: "1" (report, invoice request, late notice) and "2" (`app/message_v2.py`, the agent's
  spec, chosen by Settings → Email → Message format). Within a format only ever ADD fields, never rename or remove
  (the agent depends on them). Format 1 is removed only after the user confirms the agent runs on 2.
- The database column for "Work performed" is `stops.notes`; user-facing text and the JSON key say Work performed /
  `work_performed`.

## Privacy and security (hard rules)
- Location data stays on the server. Outbound calls are only: place lookups (coordinates and search text to the chosen
  provider, cached), map tiles, road routing (coordinates rounded to ~100 m), the published calendar link, the
  optional Google Vision / Claude / LanguageTool calls (only the receipt photo or the note text), Pushover, Web Push
  (to the push service of each phone/browser the user turned on: Apple, Google, Mozilla, Microsoft only), and Gmail.
- Notification text (Pushover and Web Push alike, all through `notify.send`) must never contain coordinates,
  addresses, business names or ticket numbers: it passes through a third party. Use generic text ("your 10:00 appointment", "the stop you arrived at 9:12").
- Emails to the user's work address (all user-approved 2026-11-23), never sent automatically except invites:
  - Email report (full report): only when the user taps Email report.
  - Send for invoice (one stop) and Tell the customer (late notice): only on that tap, after a confirm.
  - Calendar invites (when turned on): each stop's type, customer, address, ticket, times. Never notes, parts or prices.
- Never put coordinates, search text or names in a web address (proxies log them): POST them in a JSON body.
- Logs: path only, never the query string; every line passes `logs.scrub` (numbers with 4+ decimals are blanked).
  Never log coordinates, customer names or places. No analytics or telemetry.
- Public access is a Cloudflare tunnel with Cloudflare Access in front AND JobHub's own login (`app/auth.py`). Every new
  route needs the login (only `OPEN_ENDPOINTS` skip it); new changes must be POST from our own pages (Origin check).
  One user-approved exception (2026-11-28): `/healthz` (open, ok/down only) and `/api/status` (its own `STATUS_TOKEN`,
  read-only, counts and times only: never names, places or addresses), both in `app/status.py`.
  Never add a Cloudflare bypass for JobHub paths. Password reset emails go only to the account's own email.
- Outside text (OpenStreetMap, calendar, receipts, CSV) is shown as text, never HTML (Leaflet popups get an element,
  not a string). Pages run no inline script (the Content-Security-Policy blocks it): put it in `app/static/`. An outside
  script needs an `integrity` hash and a place in `CSP` (`app/__init__.py`). CSV exports guard formulas (`_safe`).
- A download token (`/api/file-token`) opens one file with the choices it was made for; links into the app from email
  never use an untrusted Host.
- Technicians other than the owner would need written consent and work-hours-only tracking: do not build it.

## Hard-won gotchas (keep these)
- **No HTTP DELETE or PUT on the wire.** The user's UniFi intrusion prevention blocks the sending device for minutes
  after a DELETE (found 2026-11-23). Pages send DELETE/PUT as POST + `X-Method-Override` (`wireMethod`/`overrideHeader`
  in each page script); a WSGI wrapper in `create_app` restores the method. Any new page or fetch must do the same.
- **iPhone Home Screen app**: iOS shows only page 1 of a PDF and window.open stays in the app, so PDFs open in
  `/api/export.view` (pages rendered by `pypdfium2`). Web Share (Share / Save to Files) works only on https (the tunnel
  address); on the http home address the fallback is "Copy link for Safari" (10-minute token). share.js picks by
  whether `navigator.canShare` exists.
- **Part search** picks on pointerup (finger-up), then `swallowNextClick(rect)` eats the browser's following click only
  inside where the list was (else it lands on a link underneath, or eats a quick tap on Add).
- OpenStreetMap tiles need a Referer (else every tile is "Access blocked", found 2026-11-25). The page-wide
  `Referrer-Policy: same-origin` strips it, so the tile layer sets `referrerPolicy: 'strict-origin-when-cross-origin'`.
  Any new map must do the same.
- Static files are served with no-cache (`SEND_FILE_MAX_AGE_DEFAULT=0`) so phones pick up new scripts at once.
- `.btn` is a LINK style: `.btn:not([href])` has pointer-events off. Use `<button class="primary">` for buttons.
- New per-stop tables must be handled by merge, re-detect (re-attach by the old stop's middle time, like photos and
  purchases), delete and Undo (`service.snapshot_day` / `undo_last`).
- `email_log` counts report versions ("(update n)"): log other emails in their own tables (late_notices,
  invoice_requests).
- The Settings form and pages are plain same-origin POSTs; a "came from another website" 403 means the Origin host is
  not the request host / X-Forwarded-Host / App address (check the tunnel's Host header and Settings → App address).
- Calendar matching: name or street address beats time overlap; on time alone, offices, suppliers, gas and saved Home
  never match, nor does a stop that ended before the appointment began.
- Don't `pkill -f`/`pgrep -f` with a pattern that also matches your own shell command (it kills that shell): stop a
  test server in a separate command from the one that started it, with a pattern like `"[g]unicorn --bind 127..."`.

## Code map
- `app/__init__.py`: Flask app factory and every route (`with_conn`, `mutate` = run + return the day payload,
  `catalog` = run + JSON); method override wrapper; request logging; error handler with a reference code.
- `app/service.py`: the day (detect/sync/apply places, stop edits, finish, merge/split/undo, drives and time rules,
  calendar matching, day payload). `app/detect.py`, `points.py`, `recorder.py`, `live.py`: GPS to stops.
- `app/report.py` (JSON report format 1, warnings, omit; `build_day(keep_src=True)` feeds format 2),
  `app/message_v2.py` (format 2: envelope, Customer/Job/Stop/Line/Photo, all three messages), `app/address.py` (US
  address split/join), `app/version.py`, `app/pdf.py` (ReportLab PDFs; the daily one from the format 1 JSON), `app/pdf_v2.py` (the daily PDF from the format 2 JSON), `app/pdfview.py` (PDF pages as images),
  `app/mailer.py` (Gmail, report email, signature), `app/invoice_request.py`, `app/late.py`, `app/calendar_out.py`
  (invites), `app/calendar_feed.py` (Outlook ICS in), `app/summary.py` (Home page, shared ETA `summary.eta`), `app/status.py`
  (`/healthz`, `/api/status` for the dashboard and uptime monitor).
- `app/parts.py` (catalog, stock, purchases, Bought here, CSV and QuickBooks import), `kits.py`, `vendors.py`,
  `equipment.py` (tools), `receipts.py` + `ai.py` (receipt reading, Polish notes), `receipt_inbox.py` (Truck → Receipts),
  `photos.py`.
- `app/places/` (known sites, OSM/Google providers, ranking, cache), `routing.py` (OSRM), `grammar.py` (LanguageTool).
- `app/auth.py`: accounts, sign-in throttle, password reset tokens, console (`python -m app.auth`).
- `app/alerts.py` (background thread, every 60 s: alerts, invites, weekly `housekeeping.maybe_prune`; `offwork.py`
  pauses them while off work),
  `notify.py` (sends to iPhone and/or Pushover), `webpush.py` (native notifications: keys, devices, sending;
  `static/sw.js` shows them, `static/account.js` turns them on), `logs.py` (logging, watchdog, freeze detector), `backup.py`, `db.py` (schema + MIGRATIONS).
- Pages: `app/templates/*.html` and `app/static/{day,truck,places,tools,home}.js` (vanilla JS, each with its own copy of
  the helpers: see plan E), `clientlog.js` (page errors to `/api/client-log`), `share.js`.

## Testing
- `pytest -q` (about 450 tests; fixture days in `tests/`; `scripts/make_sample_report.py` builds the full sample day
  used by several tests).
- Browser checks: run the app with gunicorn on 127.0.0.1 (DATA_DIR in the scratchpad) and Playwright from
  `podman run --rm --network host mcr.microsoft.com/playwright/python:v1.49.0-noble` (`pip install playwright==1.49.0`
  inside), Firefox desktop and the iPhone 13 WebKit profile. Do this for any change to page scripts.

## Action plan (updated 2026-12-24)
QuickBooks makes estimates and invoices; a HubSpot service ticket holds the job. Match on the HubSpot ticket number
(calendar `Ticket:` line, then the stop's ticket); the QuickBooks estimate number is info.

A. User status: deployed through the router fix; test invite works; Anthropic key loaded; the agent ran 4 real days.
   Testing next: calendar invites over a work day, Outlook appointments, the phone app, Bought here, running late, Send
   for invoice (checklist 7, 7b, 7c). User to do: parts clean-up, HubSpot company IDs CSV, QuickBooks parts import.

B. Built 2026-12-24 (stop screen review, phase 1): saved clients and matching appointments filled in on arrival (Not here?),
   finish bar with Undo, types on the card and Home page, Hide map. User to test: checklist 20. Next, only after the user
   has used it for about a week and says so: phase 2 (shorter sheet) and phase 3 (dictate, AI sorts the notes).
   Built 2026-12-04 (round 3, user approved changing format 2 content, keys kept): no Not counted list in exports,
   timesheet only Start to End day, traffic joined into drives, format 2 `bought_type`, each day's fuel/mileage/recap
   in its own section, no How to read. User to test: checklist 16.
   Built 2026-12-04 (later): the PDF is drawn from the exported JSON, format 1 or 2 picked on the Reports page (formats
   unchanged); range reports skip days with no stops, a date row per day in Records, wider ticket and Part # columns.
   User to test: checklist 15. Built 2026-12-04 (later): a data hole later in a drive keeps the departure (Nov 25 now
   11:18, was 11:26), stop drive minutes include traffic, miles method estimate on a half-recorded drive,
   minutes follow the clock, V2 hides 0 billable. User to test: checklist 17.
   Built 2026-12-07: Send for invoice has a format picker (2 unless picked) and its PDF is drawn from the JSON sent
   (`pdf_v2.render_invoice_request`). User to test: checklist 18.
   Built 2026-12-09: Off work (`app/offwork.py`): calendar Out of office + Home page Off work card; no alerts or
   invites while off (Start day overrides), stops default to Personal, `off_work`/`day_off` in reports. Checklist 19.
   Built 2026-12-04 (the user's review of the day page and six reports): quiet-phone stops, Start day at an off-clock
   stop = when you left, Start/End tags on stops, Day complete badge, office stops Internal operations with no ticket,
   billable split hourly/project, same job twice a day, Site survey category, Bought here Part/Consumable/Tool and Bought
   for, positions from the saved place, PDF layout and $ (docs/FEATURES.md, last section). User to test: checklist 14.
   Built 2026-12-02 (from the 2026-12-01 log): the day page no longer waits on Overpass (gas-station checks run in the
   background; a failed mirror is skipped 10 min), and the log names a sync stall (phone quiet vs Recorder down, holes in
   the points, slow background checks). User to test: the update, then the day page on the phone.
   Built 2026-11-26 to 28: hardening for the tunnel plus split DNS, status API for Homepage / Uptime Kuma (checklist
   12), security review fixes and package updates (checklist 13). User to test: the update, then checklist 10 (new items
   first), 12, 11 and 13.
   Built 2026-11-25: login + Cloudflare tunnel readiness (checklist 10), iPhone Share/Save on https, native
   notifications (checklist 11; Pushover off after a week on both), Settings page My/App layout (USER_KEYS for
   per-user storage later; a Users page only when technicians are added). User to do: sections 10 and 11.
   Built 2026-11-24: message format 2 (agent's spec; setting, test send, samples in docs/sample-report/v2/), stable
   uids on lines/follow-ups/photos/purchases, address parts + QuickBooks customer ID + billing email on places,
   Waiting split into parts/customer, billing email on Send for invoice. Next: user tests (checklist 7d), agent checks
   a real format 2 day, user switches the setting; remove format 1 a week later when the user says so.
   Built 2026-11-23: Bought here, delete parts permanently, running late, Send for invoice (Time & Material only;
   labor documented as minutes, the agent prices it and handles invoice, payment and trip charges), clean-up
   (dead code, README, this file split, weekly trim).

C. Next, when the user is ready (they will review first):
   1. Estimates: sample estimate email for the agent (`JobHub Estimate <ticket>`: ticket, QuickBooks estimate #,
      customer, quoted hours, quoted parts); JobHub reads the Gmail inbox (IMAP, same App password, that subject and
      allowed senders only) and stores it per ticket; stop sheet Estimate box with **Add quoted parts** (never
      automatic); report quoted vs actual per job (all visits with the same ticket).
   2. The agent's reply to an invoice request ("Invoiced #1234, $480") shown on the stop (needs the same Gmail reading).
   3. Send for invoice for quoted projects (from the QuickBooks estimate), if the user wants it.
   4. The offline app shell (https now comes from the tunnel).
   5. Walk-through estimate stop type (planned 2026-11-25, on hold by the user): details box, proposed parts kept out of
      stock, floor plan file, a format 2 "JobHub Estimate Request" so the agent drafts the QuickBooks estimate. Open
      questions: which floor plan app, eighth work category or not.

D. Suggested, not chosen: weekly/monthly summary; yearly mileage log and year-end package; arrival prompt; missing-receipt
   reminders; ask for the password again before a backup download or a change of email / server settings (review
   2026-11-28, not chosen); an independent penetration test (only self-checks so far). Parked: reading HubSpot directly (read-only token), Microsoft
   Graph instead of invites (IT approval), Auris / QuickBooks time cross-check, off-site photo backup (costs money:
   ask), cleanup of photos from deleted stops (the user keeps them). Later, only if technicians are added: Users page
   (admin role, invite by email) and per-user settings storage (consent rule above still applies). Optional: badge
   count on the Home Screen icon.

E. Refactor for a quiet day (no behaviour change; test every page in Firefox and iPhone WebKit afterwards):
   1. One shared `app/static/common.js` for the helpers each page script copies today: `el`, `api`/`post` with the
      DELETE/PUT override, `liveSearch` + `rankParts` + `partLabel`, `swallowNextClick`, `jl` logging. Load it in
      `_head.html` before the page script. Removes 5 copies of the router workaround.
   2. Split the biggest files by area: `app/__init__.py` (~70 KB of routes) into Flask blueprints (day, parts/truck,
      places, reports/email, settings); `app/service.py` (~90 KB) into day/time rules, stop edits, calendar matching;
      `app/static/day.js` (~110 KB) into the stop sheet, the card and the day list.

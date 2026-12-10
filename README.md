# Zscaler Update Sender (web app)

Web app that emails each managed-service customer one daily digest from https://trust.zscaler.com,
filtered by that customer's **policy** (clouds, regions, countries, cities / data centers).
Sends through classic Outlook now; SMTP backend is built in for hosting later.

## Start
```powershell
python -m pip install --user -r requirements.txt
python web.py                      # listens on the network: http://<server-ip>:8443 (use --host 127.0.0.1 for this PC only)
```
First visit shows a one-time setup page (works only from this PC) to create the admin. Then log in.
Optional: `powershell -ExecutionPolicy Bypass -File .\install_task.ps1` starts the app at every logon.
`python web.py --create-user NAME --role viewer` adds a user from the command line.

On first start the app imports `data.xlsx`, `config.json` and `state\state.json` into `data\app.db`
(once, only when no customers exist). After that the web app is the source of truth.

## What each customer receives
| Module | Rule |
|---|---|
| Maintenance, Incidents | By location in the **post title**: data centers/cities, airport codes (BOM6, FRA6), region words (APAC/EMEA/Americas/AMER). A post naming no location is **global** and goes to everyone on that cloud. |
| Cloud Status | Core services: everyone. Data center status: only the customer's locations. Email only when the impacted set changes. |
| Advisories | All customers on a cloud the post names |
| URL Categories, Privacy | All customers |
| Cloud Apps | Per cloud |

**A post is sent only if it matches every filled-in policy box** (regions AND countries AND cities/DCs). Example: APAC + India = India only; contradictory boxes (EMEA + India) are rejected on save.

Policy fields (Customers → edit): **regions**, **countries** (India = Mumbai, Chennai, Hyderabad, New Delhi, Kolkata…),
**cities / DCs** (`Mumbai` = all Mumbai DCs, `Mumbai VII` = one). All empty = every location.
"Also send region-wide notices" gives an India customer APAC-wide posts. Fail-open rules: unknown country but known
region goes to that region; unknown DC name goes to everyone. Matching reads titles only; generic titles
("Urgent Maintenance") that name DCs only in the body are treated as global.
Preview page lists every post with included/excluded and the reason.

A digest goes out only when something is new for that customer (new post, status change, cloud-status change).

**Maintenance, incidents, URL categories, privacy and cloud apps follow a lifecycle:** mailed once while **In Progress** (also Monitoring / Investigating),
mailed once more when they finish (Completed / Resolved / Cancelled), then never again. Upcoming or already-finished
posts that were never mailed are not sent.

## Pages
- **Dashboard**: last run, next run, Run now.
- **Customers**: clouds, stakeholders, CC, policy, modules; Excel import/export; preview and test send.
- **Schedule & Run**: Run now, and the 24x7 watcher (see below).
- **History**: every email as sent; **Settings**: company logo, Outlook/SMTP (only the chosen backend's fields show), signature; **Users**: admin/viewer roles.
- Dark theme by default, light theme via the button in the header. Every option has an (i) icon that explains it.

## Scheduling
Schedule & Run → Watcher checks Zscaler Trust every N minutes (5 to 1440, default 10) for as long as the app is running,
until you switch it off. A customer is mailed only when something new applies to them; checks with nothing to send leave no history row.
Company logo (Settings): shown on the login page and top right of every mail (sent as an inline attachment, so Outlook displays it).
Do not also run the old `zscaler_digest.py` on a schedule.

## Hosting later (SMTP)
Set backend to SMTP in Settings (host, port, security, user, password, from). Run behind HTTPS
(`python web.py --host 0.0.0.0` only behind a TLS reverse proxy); set environment variable `ZSDIGEST_HTTPS=1` so the session cookie is HTTPS-only.
The SMTP password is stored in `data/app.db`: protect it. Outlook drafts are not available over SMTP.
Behind a reverse proxy every request looks local: create the admin before exposing the app, and add proper client-IP handling
(the `/setup` localhost check and the login lockout both use the connecting address).

## Files
`web.py` app · `engine.py` filtering/state/runs/scheduler · `matcher.py` location rules · `db.py` SQLite ·
`senders.py` Outlook worker + SMTP · `templates/`, `static/` · `zscaler_digest.py` shared feed/render code
(also the old CLI: do not schedule it, it would send twice; `config.json`, `data.xlsx`, `state/` are only read once at first start) · `data/app.db` · `logs/web.log`.

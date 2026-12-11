"""Zscaler digest web app.  Run:  python web.py   (listens on all network addresses, port 8443)  |  python web.py --create-user NAME --role admin"""

from __future__ import annotations

import argparse
import base64
import getpass
import io
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import uuid
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import db
import engine
import logoproc
import matcher as m
import senders
from errors import friendly
import zscaler_digest as z

BASE = Path(__file__).resolve().parent
log = logging.getLogger("web")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MODULE_LABELS = {k: v[0] for k, v in z.SECTIONS.items()}


@asynccontextmanager
async def lifespan(_app):
    db.init()
    msg = db.migrate_legacy()
    log.info("legacy migration: %s", msg)
    st = db.get_settings()
    if st.get("logo_b64") and st.get("logo_dark") == "":   # logo uploaded before background removal existed
        try:
            png, pmime, dark = logoproc.process(base64.b64decode(st["logo_b64"]))
            db.set_settings({"logo_b64": base64.b64encode(png).decode(), "logo_mime": pmime, "logo_dark": "1" if dark else "0"})
        except Exception:  # noqa: BLE001
            log.exception("logo reprocess failed")
            db.set_settings({"logo_dark": "0"})
    engine.start_scheduler()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=db.secret_key(), same_site="lax", https_only=os.environ.get("ZSDIGEST_HTTPS") == "1", max_age=8 * 3600)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def _local(value, fmt="%d %b %Y %H:%M"):
    if not value:
        return ""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    tz = ZoneInfo(db.get_settings().get("display_timezone", "UTC"))
    return dt.astimezone(tz).strftime(fmt)


templates.env.filters["local"] = _local


# ------------------------------------------------------------------ auth helpers
class NeedLogin(Exception):
    pass


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    msgs = {400: "The request was not valid.", 403: "You do not have permission for this.", 404: "That page does not exist.",
            405: "That action is not allowed here.", 429: "Too many requests. Wait a moment."}
    text = msgs.get(exc.status_code, "The request could not be completed.")
    detail = exc.detail if isinstance(exc.detail, str) and exc.detail not in ("Not Found", "Forbidden", "Bad Request") else ""
    return render(request, "error.html", None, exc.status_code, code=exc.status_code, text=text, detail=detail, ref="")


@app.exception_handler(Exception)
async def _server_error(request: Request, exc: Exception):
    ref = uuid.uuid4().hex[:8]
    log.error("unhandled error ref=%s %s %s", ref, request.method, request.url.path, exc_info=exc)
    return render(request, "error.html", None, 500, code=500, text="Something went wrong on the server.", detail="", ref=ref)


@app.exception_handler(NeedLogin)
async def _need_login(request: Request, _exc: NeedLogin):
    return RedirectResponse("/login", status_code=303)


def current_user(request: Request) -> dict:
    uid = request.session.get("uid")
    if not uid:
        raise NeedLogin()
    with db.conn() as c:
        r = c.execute("SELECT id,username,role FROM users WHERE id=?", (uid,)).fetchone()
    if not r:
        request.session.clear()
        raise NeedLogin()
    return dict(r)


def admin_user(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Admin only")
    return user


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(24)
    return request.session["csrf"]


def check_csrf(request: Request, token: str) -> None:
    if not token or not secrets.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(400, "Bad or missing CSRF token. Reload the page and try again.")


def flash(request: Request, msg: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append([kind, msg])


def render(request: Request, name: str, user: dict | None = None, status: int = 200, **ctx):
    ctx.update(user=user, csrf=csrf_token(request), flashes=request.session.pop("flash", []),
               settings=db.get_settings(), module_labels=MODULE_LABELS, running=engine.run_status["running"])
    ctx["secret_alert"] = engine.secret_banner(ctx["settings"])
    bad = db.last_send_failure() if user else None
    ctx["send_alert"] = (f"The last send ({bad['customer_name']}{', test' if bad['is_test'] else ''}, {bad['sent_at'][:16].replace('T', ' ')} UTC) "
                         f"failed: {bad['error'][:260]}") if bad else ""
    return templates.TemplateResponse(request, name, ctx, status_code=status)


_fails: dict[str, list[float]] = {}


def _too_many_fails(ip: str) -> bool:
    now = time.time()
    _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 300]
    return len(_fails[ip]) >= 5


# ------------------------------------------------------------------ login / setup
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if db.user_count() == 0 and request.client and request.client.host in ("127.0.0.1", "::1"):
        return RedirectResponse("/setup", status_code=303)
    return render(request, "login.html")


@app.post("/login")
def login(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form("")):
    check_csrf(request, csrf)
    ip = request.client.host if request.client else "?"
    if _too_many_fails(ip):
        return render(request, "login.html", status=429, error="Too many failed attempts. Wait 5 minutes.")
    u = db.get_user(username)
    if not u or not db.verify_password(password, u["pw_hash"]):
        _fails.setdefault(ip, []).append(time.time())
        time.sleep(0.5)
        return render(request, "login.html", status=401, error="Wrong username or password.")
    request.session.clear()
    request.session["uid"] = u["id"]
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form("")):
    check_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if db.user_count() or not (request.client and request.client.host in ("127.0.0.1", "::1")):
        raise HTTPException(404)
    return render(request, "setup.html")


@app.post("/setup")
def setup(request: Request, username: str = Form(""), password: str = Form(""), password2: str = Form(""), csrf: str = Form("")):
    check_csrf(request, csrf)
    if db.user_count() or not (request.client and request.client.host in ("127.0.0.1", "::1")):
        raise HTTPException(404)
    err = _pw_error(password, password2)
    if not username.strip():
        err = "Username required."
    if err:
        return render(request, "setup.html", status=400, error=err)
    db.create_user(username, password, "admin")
    flash(request, "Admin created. Log in.")
    return RedirectResponse("/login", status_code=303)


def _pw_error(p1: str, p2: str) -> str | None:
    if len(p1) < 10:
        return "Password must be at least 10 characters."
    if p1 != p2:
        return "Passwords do not match."
    return None


# ------------------------------------------------------------------ dashboard / run
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, user: dict = Depends(current_user)):
    s = db.get_settings()
    custs = db.list_customers()
    nxt = engine.next_any(s)
    return render(request, "dashboard.html", user, customers=custs, enabled=sum(c["enabled"] for c in custs),
                  runs=db.recent_runs(8), sent=db.recent_sent(12), next_run=nxt)


@app.get("/schedule", response_class=HTMLResponse)
def schedule_page(request: Request, user: dict = Depends(current_user)):
    s = db.get_settings()
    return render(request, "schedule.html", user, next_run=engine.next_run(s), interval=engine.interval_min(s),
                  last_check=s.get("last_check_at"), runs=db.recent_runs(15),
                  times=", ".join(f"{h:02d}:{m:02d}" for h, m in engine.daily_times(s)), days=engine.daily_days(s),
                  tzname=s.get("display_timezone", "UTC"), last_daily=s.get("last_daily_run", ""),
                  cust_rows=[{"c": c, "next": engine.next_daily(engine.cust_sched_view(s, c)) if c["sched"]["mode"] == "daily" else None}
                             for c in db.list_customers()])


@app.post("/schedule/save")
def schedule_save(request: Request, schedule_enabled: str = Form(""), schedule_kind: str = Form("interval"),
                  interval: str = Form("10"), times: str = Form("09:00"), days: list[str] = Form([]), csrf: str = Form(""),
                  user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    old = db.get_settings()
    on = "1" if schedule_enabled == "on" else "0"
    kind = "daily" if schedule_kind == "daily" else "interval"
    vals = {"schedule_enabled": on, "schedule_kind": kind}
    if kind == "daily":
        parts = [p.strip() for p in times.replace(";", ",").split(",") if p.strip()]
        if not parts or not all(re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", p) for p in parts):
            flash(request, "Times must look like 09:00 (24-hour), separated by commas.", "err")
            return RedirectResponse("/schedule", status_code=303)
        dset = sorted({d for d in days if d in "0123456" and d})
        if not dset:
            flash(request, "Pick at least one day.", "err")
            return RedirectResponse("/schedule", status_code=303)
        vals["schedule_times"] = ", ".join(f"{int(p.split(':')[0]):02d}:{p.split(':')[1]}" for p in sorted(set(parts), key=lambda x: (int(x.split(':')[0]), x)))
        vals["schedule_days"] = ",".join(dset)
        changed = (on != old.get("schedule_enabled") or old.get("schedule_kind") != "daily"
                   or vals["schedule_times"] != old.get("schedule_times") or vals["schedule_days"] != old.get("schedule_days"))
        if on == "1" and changed:   # do not fire for a slot that already passed before this save
            slot = engine.latest_slot({**old, **vals})
            vals["last_daily_run"] = f"{slot:%Y-%m-%d %H:%M}" if slot else ""
        msg = (f"Daily schedule is on: {vals['schedule_times']} ({old.get('display_timezone', 'UTC')}), "
               f"next run {engine.next_daily({**old, **vals}):%a %d %b %H:%M}." if on == "1" else "Schedule is off.")
    else:
        try:
            n = int(interval)
            if not 5 <= n <= 1440:
                raise ValueError
        except ValueError:
            flash(request, "Check interval must be 5 to 1440 minutes.", "err")
            return RedirectResponse("/schedule", status_code=303)
        vals["schedule_interval_min"] = str(n)
        if on == "1" and (old.get("schedule_enabled") != "1" or old.get("schedule_kind") == "daily"):
            vals["last_check_at"] = ""   # first check right away
        msg = f"Watcher is on: checking every {n} min." if on == "1" else "Watcher is off."
    db.set_settings(vals)
    flash(request, msg)
    return RedirectResponse("/schedule", status_code=303)


@app.post("/run")
def run_now(request: Request, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    if engine.run_status["running"]:
        flash(request, "A run is already in progress.", "warn")
    else:
        threading.Thread(target=engine.run_all, args=("manual",), daemon=True).start()
        flash(request, "Run started.")
    return RedirectResponse("/schedule", status_code=303)


@app.get("/api/status")
def api_status(user: dict = Depends(current_user)):
    return JSONResponse(engine.run_status)


@app.get("/runs/{rid}", response_class=HTMLResponse)
def run_view(request: Request, rid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        r = c.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
    if not r:
        raise HTTPException(404)
    return render(request, "run.html", user, run=r)


# ------------------------------------------------------------------ customers
def _lines(text: str) -> list[str]:
    return [x for x in (p.strip() for p in re.split(r"[\n,;]+", text or "")) if x]


def _validate_policy(countries_raw: list[str], locations_raw: list[str]) -> tuple[dict, list[str]]:
    """Validate countries and cities/DCs against known names. A typo would silently drop updates, so reject it."""
    known = engine.known_locations()
    countries = {x.lower(): x for x in known["countries"]}
    cities = {x.lower(): x for x in known["cities"]}
    dcs = {x.lower(): x for x in known["dcs"]}
    out, errs = {"countries": [], "locations": []}, []
    for raw in countries_raw:
        if raw.lower() in countries:
            out["countries"].append(countries[raw.lower()])
        else:
            errs.append(f"Unknown country: {raw}. A typo would silently drop updates. Pick from the suggestions.")
    for raw in locations_raw:
        k = raw.lower()
        if k in dcs:
            out["locations"].append(dcs[k])
        elif k in cities:
            out["locations"].append(cities[k])
        else:
            errs.append(f"Unknown location: {raw}. Use a city (Mumbai) or DC name (Mumbai VII).")
    return out, errs


def _form_to_customer(form, cid: int | None) -> tuple[dict, list[str]]:
    errs: list[str] = []
    info = engine.cloud_info()
    c = db.blank_customer()
    c["id"], c["name"] = cid, (form.get("name") or "").strip()
    c["enabled"] = form.get("enabled") == "on"
    c["include_regional"] = form.get("include_regional") == "on"
    c["clouds"] = [x.lower() for x in form.getlist("clouds")]
    c["modules"] = {k: (k in form.getlist("modules")) for k in db.MODULES}
    c["regions"] = [r for r in form.getlist("regions") if r in m.REGIONS]
    emails = _lines(form.get("emails", ""))
    for e in emails:
        if not EMAIL_RE.match(e):
            errs.append(f"Invalid stakeholder email: {e}")
    c["emails"] = list(dict.fromkeys(e.lower() for e in emails if EMAIL_RE.match(e)))
    cc = _lines(form.get("cc", ""))
    for e in cc:
        if not EMAIL_RE.match(e):
            errs.append(f"Invalid CC email: {e}")
    c["cc"] = list(dict.fromkeys(e.lower() for e in cc if EMAIL_RE.match(e)))
    if not c["name"]:
        errs.append("Customer name required.")
    if not c["clouds"]:
        errs.append("Pick at least one cloud.")
    for cl in c["clouds"]:
        if cl not in info:
            errs.append(f"Unknown cloud: {cl}")
    sm = form.get("sched_mode", "global")
    sm = sm if sm in ("global", "daily", "manual") else "global"
    st = ", ".join(p.strip() for p in (form.get("sched_times") or "09:00").replace(";", ",").split(",") if p.strip())
    if sm == "daily" and not all(re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", p.strip()) for p in st.split(",")):
        errs.append("Schedule times must look like 09:00 (24-hour), separated by commas.")
        st = "09:00"
    sd = ",".join(sorted({d for d in form.getlist("sched_days") if d in list("0123456")}))
    if sm == "daily" and not sd:
        errs.append("Pick at least one schedule day.")
    c["sched"] = {"mode": sm, "times": st or "09:00", "days": sd or "0,1,2,3,4,5,6", "last": ""}
    pol, perrs = _validate_policy(_lines(form.get("countries", "")), _lines(form.get("locations", "")))
    c["countries"], c["locations"] = pol["countries"], pol["locations"]
    errs += perrs
    if not perrs:
        errs += m.conflicts(m.Policy(c["regions"], c["countries"], c["locations"], c.get("include_regional", True)))
    return c, errs


def _form_ctx(request, user, cust, errors=None):
    info = engine.cloud_info()
    groups: dict[str, list] = {}
    for dom, i in sorted(info.items()):
        groups.setdefault(i["type"].upper() or "OTHER", []).append(dom)
    return render(request, "customer_form.html", user, status=400 if errors else 200, cust=cust, errors=errors or [],
                  cloud_groups=groups, regions=m.REGIONS, known=engine.known_locations())


@app.get("/customers", response_class=HTMLResponse)
def customers(request: Request, user: dict = Depends(current_user)):
    return render(request, "customers.html", user, customers=db.list_customers())


@app.get("/customers/new", response_class=HTMLResponse)
def customer_new(request: Request, user: dict = Depends(admin_user)):
    return _form_ctx(request, user, db.blank_customer())


@app.get("/customers/{cid}", response_class=HTMLResponse)
def customer_edit(request: Request, cid: int, user: dict = Depends(current_user)):
    c = db.get_customer(cid)
    if not c:
        raise HTTPException(404)
    return _form_ctx(request, user, c)


@app.post("/customers/save")
async def customer_save(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf", ""))
    cid = int(form["id"]) if form.get("id") else None
    cust, errs = _form_to_customer(form, cid)
    if not errs:
        with db.conn() as c:
            dup = c.execute("SELECT id FROM customers WHERE name=? COLLATE NOCASE AND id IS NOT ?", (cust["name"], cid)).fetchone()
        if dup:
            errs.append("A customer with this name already exists.")
    if errs:
        return _form_ctx(request, user, cust, errs)
    old = db.get_customer(cid) if cid else None
    s = db.get_settings()
    cust["sched"]["last"] = (old or {}).get("sched", {}).get("last", "")
    changed = (not old or any(old["sched"][k] != cust["sched"][k] for k in ("mode", "times", "days")))
    if cust["sched"]["mode"] == "daily" and changed:   # do not fire for a slot that passed before this save
        slot = engine.latest_slot(engine.cust_sched_view(s, cust))
        cust["sched"]["last"] = f"{slot:%Y-%m-%d %H:%M}" if slot else ""
    new_id = db.save_customer(cust)
    db.baseline_cloud_state(new_id)  # a policy/cloud change must not look like a Zscaler status change
    flash(request, f"Saved {cust['name']}.")
    return RedirectResponse(f"/customers/{new_id}", status_code=303)


@app.post("/customers/{cid}/delete")
def customer_delete(request: Request, cid: int, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    c = db.get_customer(cid)
    if c:
        db.delete_customer(cid)
        flash(request, f"Deleted {c['name']}.")
    return RedirectResponse("/customers", status_code=303)


@app.post("/customers/{cid}/reset-state")
def customer_reset(request: Request, cid: int, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    db.reset_state(cid)
    flash(request, "State cleared. The next run sends the last 24 hours of updates.", "warn")
    return RedirectResponse(f"/customers/{cid}", status_code=303)


@app.get("/customers/{cid}/preview", response_class=HTMLResponse)
def customer_preview(request: Request, cid: int, mode: str = "next", user: dict = Depends(current_user)):
    cust = db.get_customer(cid)
    if not cust:
        raise HTTPException(404)
    s = db.get_settings()
    d = engine.build(cust, s, ignore_state=(mode == "window"))
    body = engine.render(d, s, show_reasons=True, attached=engine.attach_name(d))
    rows = engine.explain(cust)
    return render(request, "preview.html", user, cust=cust, digest=d, body=_srcdoc(body), rows=rows, mode=mode,
                  attach=_srcdoc(engine.render(d, s, show_reasons=True, web=True)), attach_name=engine.attach_name(d),
                  subject=engine.subject_of(d, s))


@app.post("/customers/{cid}/test")
def customer_test(request: Request, cid: int, to: str = Form(""), csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    cust = db.get_customer(cid)
    to = to.strip() or db.get_settings().get("test_recipient", "")
    if not cust or not EMAIL_RE.match(to):
        flash(request, "Enter a valid test address.", "err")
        return RedirectResponse(f"/customers/{cid}/preview", status_code=303)
    try:
        flash(request, engine.send_test(cust, to, db.get_settings()))
    except Exception as e:  # noqa: BLE001
        flash(request, f"Test failed: {friendly(e)}", "err")
    return RedirectResponse(f"/customers/{cid}/preview", status_code=303)


@app.post("/customers/{cid}/run")
def customer_run(request: Request, cid: int, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    if engine.run_status["running"]:
        flash(request, "A run is already in progress.", "warn")
    else:
        threading.Thread(target=engine.run_all, args=("manual", [cid]), daemon=True).start()
        flash(request, "Run started for this customer.")
    return RedirectResponse("/", status_code=303)


@app.post("/customers/import")
def customers_import(request: Request, csrf: str = Form(""), file: UploadFile = File(...), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    data = file.file.read(5_000_000)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "import.xlsx"
        p.write_bytes(data)
        try:
            rows = z.load_customers(p, None)
        except Exception as e:  # noqa: BLE001
            flash(request, f"Could not read the Excel file: {e}", "err")
            return RedirectResponse("/customers", status_code=303)
    info = engine.cloud_info()
    policy_cols = _read_policy_columns(data)
    added = updated = 0
    for lc in rows:
        clouds = [x for x in re.split(r"[,;\s]+", lc.tenant) if x]
        bad = [x for x in clouds if x not in info]
        if bad:
            flash(request, f"{lc.name}: unknown cloud {', '.join(bad)} (skipped)", "err")
            continue
        with db.conn() as c:
            r = c.execute("SELECT id FROM customers WHERE name=? COLLATE NOCASE", (lc.name,)).fetchone()
        cust = db.get_customer(r["id"]) if r else db.blank_customer()
        cust.update(name=cust["name"] or lc.name, clouds=clouds, emails=[e.lower() for e in lc.emails])
        pc = policy_cols.get(lc.name)
        if pc is not None:  # file has policy columns: validate like the form does, then replace
            pol, perrs = _validate_policy(pc["countries"], pc["locations"])
            bad_regions = [x for x in pc["regions"] if x not in m.REGIONS]
            if perrs or bad_regions:
                flash(request, f"{lc.name}: " + "; ".join(perrs + [f"Unknown region: {x}" for x in bad_regions]) + " (skipped)", "err")
                continue
            cust.update(regions=pc["regions"], countries=pol["countries"], locations=pol["locations"])
        db.save_customer(cust)
        if r:
            db.baseline_cloud_state(cust["id"])
        updated, added = (updated + 1, added) if r else (updated, added + 1)
    flash(request, f"Import done: {added} added, {updated} updated. Policies were not changed; review them.")
    return RedirectResponse("/customers", status_code=303)


def _read_policy_columns(data: bytes) -> dict[str, dict]:
    """Regions / Countries / Locations columns of an uploaded sheet, keyed by customer name. {} if no such columns."""
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    wb.close()
    for i, r in enumerate(rows):
        heads = [str(c or "").strip().lower() for c in r]
        cols = {k: next((j for j, h in enumerate(heads) if key in h), None)
                for k, key in (("name", "customer"), ("regions", "region"), ("countries", "countr"), ("locations", "location"))}
        if cols["name"] is not None and any(cols[k] is not None for k in ("regions", "countries", "locations")):
            out, name = {}, None
            for row in rows[i + 1:]:
                cell = lambda k: str(row[cols[k]] or "") if cols[k] is not None and cols[k] < len(row) else ""
                if cell("name").strip():
                    name = cell("name").strip()
                    out[name] = {k: _lines(cell(k)) for k in ("regions", "countries", "locations")}
            return out
    return {}


@app.get("/customers.xlsx")
def customers_export(user: dict = Depends(current_user)):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customers"
    ws.append(["SL No", "Managed Service Customers", "Zscaler Tenant", "Stakeholders Mail ID", "Regions", "Countries", "Locations"])
    for n, c in enumerate(db.list_customers(), 1):
        for i, e in enumerate(c["emails"] or [""]):
            ws.append([n if i == 0 else None, c["name"] if i == 0 else None, ", ".join(c["clouds"]) if i == 0 else None, e,
                       ", ".join(c["regions"]) if i == 0 else None, ", ".join(c["countries"]) if i == 0 else None,
                       ", ".join(c["locations"]) if i == 0 else None])
    for col, w in zip("ABCDEFG", (7, 28, 30, 36, 18, 22, 30)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="customers.xlsx"'})


# ------------------------------------------------------------------ history
def _sniff_image(data: bytes) -> str:
    if data[:8] == bytes([137, 80, 78, 71, 13, 10, 26, 10]):
        return "image/png"
    if data[:3] == bytes([255, 216, 255]):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


@app.get("/logo")
def logo():
    lg = engine.logo_of(db.get_settings())
    if not lg:
        raise HTTPException(404)
    return Response(lg[0], media_type=lg[1], headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache"})


def _srcdoc(html_body: str) -> str:
    """Email HTML for a sandboxed srcdoc iframe (no scripts; links open in a new tab)."""
    lg = db.get_settings()
    if lg.get("logo_b64") and "cid:zslogo" in html_body:   # mails carry the logo as an attachment; show it inline here
        html_body = html_body.replace("cid:zslogo", f"data:{lg['logo_mime']};base64,{lg['logo_b64']}")
    return html_body.replace("<head>", '<head><base href="about:srcdoc">', 1)


@app.get("/history", response_class=HTMLResponse)
def history(request: Request, customer: int | None = None, user: dict = Depends(current_user)):
    return render(request, "history.html", user, rows=db.recent_sent(300, customer), customers=db.list_customers(), customer=customer)


@app.get("/history/{sid}", response_class=HTMLResponse)
def history_view(request: Request, sid: int, view: str = "browser", user: dict = Depends(current_user)):
    r = db.get_sent(sid)
    if not r:
        raise HTTPException(404)
    use_web = view != "email" and bool(r["html_web"])
    return render(request, "history_view.html", user, r=r, mail=_srcdoc(r["html_web"] if use_web else r["html"]),
                  view="browser" if use_web else "email", has_web=bool(r["html_web"]))


# ------------------------------------------------------------------ settings
SETTING_FIELDS = ["send_mode", "backend", "send_from_account", "smtp_host", "smtp_port", "smtp_security", "smtp_user",
                  "smtp_from", "graph_tenant_id", "graph_client_id", "graph_sender", "graph_secret_expires", "alert_email", "test_recipient", "display_timezone", "first_run_lookback_hours", "subject_prefix",
                  "team_signature", "mail_title", "mail_greeting", "mail_intro", "mail_regards", "global_cc"]


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, user: dict = Depends(admin_user)):
    s = db.get_settings()
    s["smtp_password"] = ""  # never sent back to the browser
    s["graph_client_secret"] = ""
    return render(request, "settings.html", user, s=s, timezones=["UTC", "Asia/Kolkata", "Europe/London", "America/New_York", "Asia/Singapore", "Australia/Sydney"])


@app.post("/settings")
async def settings_save(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    check_csrf(request, form.get("csrf", ""))
    vals = {k: str(form.get(k, "")).strip() for k in SETTING_FIELDS}
    vals["send_if_no_updates"] = "1" if form.get("send_if_no_updates") == "on" else "0"
    if form.get("smtp_password"):
        vals["smtp_password"] = str(form["smtp_password"])
    if form.get("graph_client_secret"):
        vals["graph_client_secret"] = str(form["graph_client_secret"]).strip()
        vals["graph_secret_failed"] = "0"   # a new secret: clear the expired warning
    if vals["graph_secret_expires"]:
        try:
            datetime.strptime(vals["graph_secret_expires"], "%Y-%m-%d")
        except ValueError:
            errs_pre = "Secret expiry date must be a valid date."
        else:
            errs_pre = ""
        if vals["graph_secret_expires"] != db.get_settings().get("graph_secret_expires"):
            vals["secret_alert_last"] = ""   # new date: reminders start again
    errs = [errs_pre] if vals["graph_secret_expires"] and errs_pre else []
    if vals["backend"] not in ("outlook", "smtp", "graph"):
        errs.append("Bad backend.")
    if vals["send_mode"] not in ("send", "draft"):
        errs.append("Bad send mode.")
    if vals["backend"] in ("smtp", "graph") and vals["send_mode"] == "draft":
        errs.append("SMTP and Graph cannot save drafts. Use send mode, or use the Outlook backend.")
    try:
        ZoneInfo(vals["display_timezone"])
        int(vals["first_run_lookback_hours"])
        int(vals["smtp_port"] or 0)
    except Exception:  # noqa: BLE001
        errs.append("Check time zone, lookback hours and SMTP port.")
    if errs:
        for e in errs:
            flash(request, e, "err")
        return RedirectResponse("/settings", status_code=303)
    up = form.get("logo")
    if form.get("remove_logo") == "on":
        vals["logo_b64"] = vals["logo_mime"] = vals["logo_dark"] = ""
    elif up is not None and hasattr(up, "read") and getattr(up, "filename", ""):
        data = await up.read()
        mime = _sniff_image(data)
        if len(data) > 400_000:
            flash(request, "Logo is larger than 400 KB.", "err")
        elif not mime:
            flash(request, "Logo must be a PNG, JPEG, GIF or WebP image.", "err")
        else:
            png, pmime, dark = logoproc.process(data)
            vals["logo_b64"], vals["logo_mime"], vals["logo_dark"] = base64.b64encode(png).decode(), pmime, "1" if dark else "0"
    db.set_settings(vals)
    flash(request, "Settings saved.")
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/test-send")
def settings_test_send(request: Request, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    s = db.get_settings()
    to = s.get("test_recipient", "")
    if not EMAIL_RE.match(to):
        flash(request, "Set a valid test recipient first and save.", "err")
    else:
        try:
            senders.make_sender(s).send([to], [], "Zscaler digest: sender test",
                                        "<html><body><p>Sender test from the Zscaler digest web app.</p></body></html>",
                                        s.get("send_mode", "draft"))
            flash(request, f"Sender test accepted by the mail service for {to}. Accepted is not delivered: if it does not "
                           "arrive, check Junk and the message trace." if s.get("send_mode") == "send" else f"Sender test drafted for {to}.")
        except Exception as e:  # noqa: BLE001
            flash(request, f"Sender test failed: {friendly(e)}", "err")
    return RedirectResponse("/settings", status_code=303)


# ------------------------------------------------------------------ users
@app.get("/users", response_class=HTMLResponse)
def users_page(request: Request, user: dict = Depends(admin_user)):
    return render(request, "users.html", user, users=db.list_users())


@app.post("/users/add")
def users_add(request: Request, username: str = Form(""), password: str = Form(""), role: str = Form("viewer"),
              csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    err = _pw_error(password, password) or (None if username.strip() and role in ("admin", "viewer") else "Username and role required.")
    if not err and db.get_user(username):
        err = "Username already exists."
    if err:
        flash(request, err, "err")
    else:
        db.create_user(username, password, role)
        flash(request, f"User {username} created.")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/delete")
def users_delete(request: Request, uid: int, csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    with db.conn() as c:
        target = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        admins = c.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]
        if not target:
            pass
        elif target["id"] == user["id"]:
            flash(request, "You cannot delete yourself.", "err")
        elif target["role"] == "admin" and admins <= 1:
            flash(request, "Cannot delete the last admin.", "err")
        else:
            c.execute("DELETE FROM users WHERE id=?", (uid,))
            flash(request, f"Deleted {target['username']}.")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/role")
def users_role(request: Request, uid: int, role: str = Form(""), csrf: str = Form(""), user: dict = Depends(admin_user)):
    check_csrf(request, csrf)
    with db.conn() as c:
        admins = c.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]
        t = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if t and role in ("admin", "viewer"):
            if t["role"] == "admin" and role == "viewer" and admins <= 1:
                flash(request, "Cannot demote the last admin.", "err")
            else:
                c.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
                flash(request, "Role updated.")
    return RedirectResponse("/users", status_code=303)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request, user: dict = Depends(current_user)):
    return render(request, "account.html", user)


@app.post("/account/password")
def account_password(request: Request, current: str = Form(""), password: str = Form(""), password2: str = Form(""),
                     csrf: str = Form(""), user: dict = Depends(current_user)):
    check_csrf(request, csrf)
    u = db.get_user(user["username"])
    err = None if db.verify_password(current, u["pw_hash"]) else "Current password is wrong."
    err = err or _pw_error(password, password2)
    if err:
        flash(request, err, "err")
    else:
        with db.conn() as c:
            c.execute("UPDATE users SET pw_hash=? WHERE id=?", (db.hash_password(password), user["id"]))
        flash(request, "Password changed.")
    return RedirectResponse("/account", status_code=303)


# ------------------------------------------------------------------ entry point
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("ZSDIGEST_HOST", "0.0.0.0"),
                    help="address to listen on (default 0.0.0.0 = whole network; use 127.0.0.1 for this PC only)")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--create-user")
    ap.add_argument("--reset-password", metavar="NAME", help="set a new password for an existing user")
    ap.add_argument("--role", default="admin", choices=["admin", "viewer"])
    a = ap.parse_args()
    db.init()
    if a.reset_password:
        pw = getpass.getpass("New password (min 10 chars): ")
        err = _pw_error(pw, getpass.getpass("Repeat: "))
        if err:
            sys.exit(err)
        with db.conn() as c:
            n = c.execute("UPDATE users SET pw_hash=? WHERE username=?", (db.hash_password(pw), a.reset_password)).rowcount
        print("password changed" if n else f"no user named {a.reset_password}")
        return
    if a.create_user:
        pw = getpass.getpass("Password (min 10 chars): ")
        err = _pw_error(pw, getpass.getpass("Repeat: "))
        if err:
            sys.exit(err)
        db.create_user(a.create_user, pw, a.role)
        print("created")
        return
    (BASE / "logs").mkdir(exist_ok=True)
    if sys.stdout is None or sys.stderr is None:  # pythonw.exe (started at logon) has no console streams
        out = open(BASE / "logs" / "web.out.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or out
        sys.stderr = sys.stderr or out
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[logging.FileHandler(BASE / "logs" / "web.log", encoding="utf-8"), logging.StreamHandler()])
    import socket
    import uvicorn

    if a.host in ("0.0.0.0", "::"):
        try:
            ips = sorted({i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET) if not i[4][0].startswith("127.")})
        except OSError:
            ips = []
        for ip in ips or ["<server-ip>"]:
            log.info("Open http://%s:%s from the network (first-time setup: http://127.0.0.1:%s on this PC)", ip, a.port, a.port)
    uvicorn.run(app, host=a.host, port=a.port, log_level="info", log_config=None)


if __name__ == "__main__":
    main()

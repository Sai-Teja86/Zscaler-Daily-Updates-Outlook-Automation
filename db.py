"""SQLite storage for the web app: customers + policies, users, settings, sent history, per-customer state."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("ZSDIGEST_DATA") or BASE / "data")
DB_PATH = DATA / "app.db"

MODULES = ["cloud_status", "maintenance", "incidents", "advisories", "url_categories", "privacy", "cloud_apps"]

DEFAULT_SETTINGS = {
    "send_mode": "draft",            # draft | send   (draft is the safe default for a fresh install)
    "backend": "outlook",            # outlook | smtp | graph
    "send_from_account": "",
    "smtp_host": "", "smtp_port": "587", "smtp_security": "starttls",  # starttls | ssl | none
    "smtp_user": "", "smtp_password": "", "smtp_from": "",
    "graph_tenant_id": "", "graph_client_id": "", "graph_client_secret": "", "graph_sender": "",
    "graph_secret_expires": "", "alert_email": "", "secret_alert_last": "", "graph_secret_failed": "0",
    "test_recipient": "",
    "display_timezone": "Asia/Kolkata",
    "first_run_lookback_hours": "24",
    "send_if_no_updates": "0",
    "subject_prefix": "Zscaler Daily Update",
    "team_signature": "Managed Security Services Team",
    "mail_title": "Zscaler Daily Update",
    "mail_greeting": "Dear {customer} team,",
    "mail_intro": "Here is your daily summary from the Zscaler Trust portal for {clouds}. {summary}. {hint}",
    "mail_regards": "Regards,",
    "global_cc": "",
    "schedule_enabled": "0",
    "schedule_time": "09:00",          # legacy, unused
    "last_schedule_date": "",          # legacy, unused
    "schedule_kind": "interval",       # interval (watcher) | daily (fixed times)
    "schedule_times": "09:00",         # daily: HH:MM list, comma separated, in the display timezone
    "schedule_days": "0,1,2,3,4,5,6",  # daily: weekdays, 0 = Monday
    "last_daily_run": "",
    "schedule_interval_min": "10",     # watcher: check the source every N minutes while schedule is on
    "last_check_at": "",
    "logo_b64": "", "logo_mime": "", "logo_dark": "",   # company logo of the site admin (login page + email, top right)
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('admin','viewer')), created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
  clouds TEXT NOT NULL DEFAULT '[]', emails TEXT NOT NULL DEFAULT '[]', cc TEXT NOT NULL DEFAULT '[]',
  policy TEXT NOT NULL DEFAULT '{}', modules TEXT NOT NULL DEFAULT '{}',
  created TEXT NOT NULL, updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seen(
  customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
  item_key TEXT NOT NULL, status TEXT NOT NULL DEFAULT '', PRIMARY KEY(customer_id, item_key));
CREATE TABLE IF NOT EXISTS cloud_state(
  customer_id INTEGER PRIMARY KEY REFERENCES customers(id) ON DELETE CASCADE,
  impacted TEXT NOT NULL DEFAULT '[]', initialized INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, trigger TEXT NOT NULL,
  status TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0, log TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS sent_log(
  id INTEGER PRIMARY KEY, run_id INTEGER, customer_id INTEGER, customer_name TEXT NOT NULL,
  sent_at TEXT NOT NULL, subject TEXT NOT NULL, to_addrs TEXT NOT NULL, cc_addrs TEXT NOT NULL DEFAULT '',
  mode TEXT NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
  n_updates INTEGER NOT NULL DEFAULT 0, is_test INTEGER NOT NULL DEFAULT 0, html TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_sent_at ON sent_log(sent_at DESC);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def conn():
    DATA.mkdir(exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def init() -> None:
    DATA.mkdir(exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(sent_log)")}
        if "html_web" not in cols:  # browser-view copy of each email (pinned tiles, in-page jumps)
            c.execute("ALTER TABLE sent_log ADD COLUMN html_web TEXT NOT NULL DEFAULT ''")
        ccols = {r["name"] for r in c.execute("PRAGMA table_info(customers)")}
        if "sched" not in ccols:  # per-customer schedule: {"mode": global|daily|manual, "times", "days", "last"}
            c.execute("ALTER TABLE customers ADD COLUMN sched TEXT NOT NULL DEFAULT '{}'")
        for k, v in DEFAULT_SETTINGS.items():
            c.execute("INSERT OR IGNORE INTO settings(k,v) VALUES(?,?)", (k, v))


# ---------------------------------------------------------------- settings
def get_settings() -> dict[str, str]:
    with conn() as c:
        return {r["k"]: r["v"] for r in c.execute("SELECT k,v FROM settings")}


def set_settings(values: dict[str, str]) -> None:
    with conn() as c:
        for k, v in values.items():
            if k in DEFAULT_SETTINGS:
                c.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ---------------------------------------------------------------- passwords / users
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), h)
    except Exception:  # noqa: BLE001
        return False


def user_count() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def create_user(username: str, password: str, role: str) -> None:
    with conn() as c:
        c.execute("INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)",
                  (username.strip(), hash_password(password), role, now_iso()))


def get_user(username: str):
    with conn() as c:
        return c.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username.strip(),)).fetchone()


def list_users():
    with conn() as c:
        return c.execute("SELECT id,username,role,created FROM users ORDER BY username").fetchall()


def secret_key() -> str:
    p = DATA / "secret.key"
    if not p.exists():
        DATA.mkdir(exist_ok=True)
        p.write_text(secrets.token_hex(32))
    return p.read_text().strip()


# ---------------------------------------------------------------- customers
DEFAULT_SCHED = {"mode": "daily", "times": "09:00", "days": "0,1,2,3,4,5,6", "interval": "10", "last": ""}


def _row_to_customer(r: sqlite3.Row) -> dict:
    pol = json.loads(r["policy"] or "{}")
    mods = json.loads(r["modules"] or "{}")
    return {
        "id": r["id"], "name": r["name"], "enabled": bool(r["enabled"]),
        "clouds": json.loads(r["clouds"]), "emails": json.loads(r["emails"]), "cc": json.loads(r["cc"]),
        "regions": pol.get("regions", []), "countries": pol.get("countries", []),
        "locations": pol.get("locations", []), "include_regional": pol.get("include_regional", True),
        "modules": {m: bool(mods.get(m, True)) for m in MODULES},
        "sched": {**DEFAULT_SCHED, **json.loads(r["sched"] or "{}")},
    }


def list_customers() -> list[dict]:
    with conn() as c:
        return [_row_to_customer(r) for r in c.execute("SELECT * FROM customers ORDER BY name COLLATE NOCASE")]


def get_customer(cid: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        return _row_to_customer(r) if r else None


def save_customer(cust: dict) -> int:
    pol = json.dumps({"regions": cust["regions"], "countries": cust["countries"],
                      "locations": cust["locations"], "include_regional": cust["include_regional"]})
    vals = (cust["name"], int(cust["enabled"]), json.dumps(cust["clouds"]), json.dumps(cust["emails"]),
            json.dumps(cust["cc"]), pol, json.dumps(cust["modules"]), json.dumps(cust.get("sched") or DEFAULT_SCHED), now_iso())
    with conn() as c:
        if cust.get("id"):
            c.execute("UPDATE customers SET name=?,enabled=?,clouds=?,emails=?,cc=?,policy=?,modules=?,sched=?,updated=? WHERE id=?",
                      vals + (cust["id"],))
            return cust["id"]
        cur = c.execute("INSERT INTO customers(name,enabled,clouds,emails,cc,policy,modules,sched,created,updated) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)", vals[:-1] + (now_iso(), now_iso()))
        return cur.lastrowid


def set_customer_last_run(cid: int, key: str) -> None:
    with conn() as c:
        r = c.execute("SELECT sched FROM customers WHERE id=?", (cid,)).fetchone()
        if r:
            s = {**DEFAULT_SCHED, **json.loads(r["sched"] or "{}"), "last": key}
            c.execute("UPDATE customers SET sched=? WHERE id=?", (json.dumps(s), cid))


def delete_customer(cid: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM customers WHERE id=?", (cid,))


def blank_customer() -> dict:
    return {"id": None, "name": "", "enabled": True, "clouds": [], "emails": [], "cc": [], "regions": [],
            "countries": [], "locations": [], "include_regional": True, "modules": {m: True for m in MODULES},
            "sched": dict(DEFAULT_SCHED)}


# ---------------------------------------------------------------- state
def get_seen(cid: int) -> dict[str, str] | None:
    """None = customer never ran (first-run lookback applies)."""
    with conn() as c:
        rows = c.execute("SELECT item_key,status FROM seen WHERE customer_id=?", (cid,)).fetchall()
        init_ = c.execute("SELECT 1 FROM cloud_state WHERE customer_id=?", (cid,)).fetchone()
    if not rows and not init_:
        return None
    return {r["item_key"]: r["status"] for r in rows}


def save_seen(cid: int, seen: dict[str, str]) -> None:
    with conn() as c:
        c.executemany("INSERT INTO seen(customer_id,item_key,status) VALUES(?,?,?) "
                      "ON CONFLICT(customer_id,item_key) DO UPDATE SET status=excluded.status",
                      [(cid, k, v) for k, v in seen.items()])


def get_cloud_state(cid: int) -> tuple[list[list[str]], bool] | None:
    with conn() as c:
        r = c.execute("SELECT impacted,initialized FROM cloud_state WHERE customer_id=?", (cid,)).fetchone()
    return (json.loads(r["impacted"]), bool(r["initialized"])) if r else None


def save_cloud_state(cid: int, impacted: list[list[str]]) -> None:
    with conn() as c:
        c.execute("INSERT INTO cloud_state(customer_id,impacted,initialized) VALUES(?,?,1) "
                  "ON CONFLICT(customer_id) DO UPDATE SET impacted=excluded.impacted, initialized=1",
                  (cid, json.dumps(impacted)))


def baseline_cloud_state(cid: int) -> None:
    """Next run records the current cloud status without emailing it (after a policy or cloud edit)."""
    with conn() as c:
        c.execute("UPDATE cloud_state SET initialized=0 WHERE customer_id=?", (cid,))


def reset_state(cid: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM seen WHERE customer_id=?", (cid,))
        c.execute("DELETE FROM cloud_state WHERE customer_id=?", (cid,))


# ---------------------------------------------------------------- runs / history
def start_run(trigger: str) -> int:
    with conn() as c:
        return c.execute("INSERT INTO runs(started,trigger,status) VALUES(?,?,'running')", (now_iso(), trigger)).lastrowid


def delete_run(run_id: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM runs WHERE id=?", (run_id,))


def finish_run(run_id: int, status: str, sent: int, failed: int, skipped: int, log: str) -> None:
    with conn() as c:
        c.execute("UPDATE runs SET finished=?,status=?,sent=?,failed=?,skipped=?,log=? WHERE id=?",
                  (now_iso(), status, sent, failed, skipped, log[-20000:], run_id))


def log_sent(run_id, cust: dict, subject, to, cc, mode, status, error, n_updates, is_test, html_body, html_web: str = "") -> int:
    with conn() as c:
        return c.execute(
            "INSERT INTO sent_log(run_id,customer_id,customer_name,sent_at,subject,to_addrs,cc_addrs,mode,status,error,"
            "n_updates,is_test,html,html_web) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, cust["id"], cust["name"], now_iso(), subject, "; ".join(to), "; ".join(cc), mode, status,
             error, n_updates, int(is_test), html_body, html_web)).lastrowid


def last_send_failure() -> dict | None:
    """The newest send attempt, if it failed (a later success clears it)."""
    with conn() as c:
        r = c.execute("SELECT customer_name, sent_at, error, is_test FROM sent_log ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r and r["error"] else None


def recent_sent(limit=200, customer_id: int | None = None):
    with conn() as c:
        if customer_id:
            return c.execute("SELECT id,customer_name,sent_at,subject,to_addrs,mode,status,error,n_updates,is_test "
                             "FROM sent_log WHERE customer_id=? ORDER BY id DESC LIMIT ?", (customer_id, limit)).fetchall()
        return c.execute("SELECT id,customer_name,sent_at,subject,to_addrs,mode,status,error,n_updates,is_test "
                         "FROM sent_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def get_sent(sid: int):
    with conn() as c:
        return c.execute("SELECT * FROM sent_log WHERE id=?", (sid,)).fetchone()


def recent_runs(limit=10):
    with conn() as c:
        return c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# ---------------------------------------------------------------- legacy migration
def migrate_legacy() -> str:
    """Import data.xlsx, state/state.json and config.json once, when the customers table is empty."""
    import zscaler_digest as z

    with conn() as c:
        if c.execute("SELECT COUNT(*) FROM customers").fetchone()[0]:
            return "skipped (customers already exist)"
    msgs = []
    cfg_p = BASE / "config.json"
    cfg = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
    mapping = {"display_timezone": "display_timezone", "first_run_lookback_hours": "first_run_lookback_hours",
               "subject_prefix": "subject_prefix", "team_signature": "team_signature",
               "test_recipient": "test_recipient", "send_from_account": "send_from_account", "send_mode": "send_mode"}
    set_settings({v: str(cfg[k]) for k, v in mapping.items() if k in cfg})
    if cfg.get("cc"):
        set_settings({"global_cc": ", ".join(cfg["cc"])})
    set_settings({"send_if_no_updates": "1" if cfg.get("send_if_no_updates") else "0"})
    modules = {m: bool(cfg.get("sections", {}).get(m, True)) for m in MODULES}

    xlsx = BASE / cfg.get("customers_excel", "data.xlsx")
    if not xlsx.exists():
        return "no data.xlsx found"
    state_p = BASE / "state" / "state.json"
    legacy_state = json.loads(state_p.read_text(encoding="utf-8")).get("customers", {}) if state_p.exists() else {}
    for lc in z.load_customers(xlsx, cfg.get("customers_sheet")):
        cust = blank_customer()
        cust.update(name=lc.name, clouds=[lc.tenant], emails=lc.emails, modules=dict(modules))
        cid = save_customer(cust)
        st = legacy_state.get(lc.name)
        if st:
            save_seen(cid, st.get("seen", {}))
            with conn() as c:  # baseline cloud status on first run instead of mailing a "change"
                c.execute("INSERT OR REPLACE INTO cloud_state(customer_id,impacted,initialized) VALUES(?,?,0)", (cid, "[]"))
        msgs.append(f"{lc.name} ({lc.tenant}, {len(lc.emails)} emails{', state kept' if st else ''})")
    return "imported: " + "; ".join(msgs)

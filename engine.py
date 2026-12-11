"""Per-customer digest engine for the web app: fetch (cached), filter by policy, track state, render, send."""

from __future__ import annotations

import base64
import dataclasses
import html
import io
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import db
import matcher as m
import senders
from errors import friendly
import zscaler_digest as z

log = logging.getLogger("engine")

# posts that carry a status: mailed once while In Progress, once more when finished, then never
LIFECYCLE = ("maintenance", "incidents", "url_categories", "privacy", "cloud_apps")
ADVISORY_ACTIVE_DAYS = 30   # advisories have no status on Zscaler Trust: treated as active for this long
IN_PROGRESS = {"in progress", "monitoring", "investigating"}
MARK = "sent|"

# ----------------------------------------------------------------------------- cached fetches
_cache: dict = {}
_cache_lock = threading.Lock()


def cached(key, ttl: float, fn):
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _cache_lock:
        _cache[key] = (time.time(), val)
    return val


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def cloud_info() -> dict[str, dict]:
    """domain -> {machine, type, title}, from trust.zscaler.com/api/global."""
    def f():
        return {c["domain"].lower(): {"machine": c["machine_name"], "type": c.get("type", ""), "title": c["title"]}
                for c in z.http_json("/api/global")["data"]["clouds"]}
    return cached("clouds", 3600, f)


def _rss():
    return cached("rss", 300, z.fetch_rss_items)


def _notes(kind: str, section: str):
    return cached(("notes", kind), 300, lambda: z.fetch_notifications(kind, section))


def _apps(domain: str, machine: str):
    return cached(("apps", machine), 300, lambda: z.fetch_notifications("cloud_app", "cloud_apps", machine, domain))


def _dcs(machine: str) -> list[tuple[str, str]]:
    def f():
        d = z.http_json(f"/api/dc_map/{machine}")["data"]["datacenters"]
        dcs = [(x["name"], x["region"]) for x in d]
        m.learn_dcs(dcs)
        return dcs
    return cached(("dcs", machine), 3600, f)


def _cloud_status(machine: str):
    return cached(("cs", machine), 120, lambda: z.fetch_cloud_status(machine))


def known_locations() -> dict:
    """For the policy form: DC names (from the live DC maps), countries and cities."""
    names: set[str] = set()
    try:
        for _dom, i in cloud_info().items():
            if i["type"] == "zia":
                names |= {n for n, _r in _dcs(i["machine"])}
    except Exception:  # noqa: BLE001
        log.exception("could not load DC maps")
    countries = sorted({c for c, _r in m.CITIES.values() if c} | set(m.EXTRA_COUNTRIES))
    return {"dcs": sorted(names), "countries": countries, "cities": sorted(m.CITIES)}


# ----------------------------------------------------------------------------- digest build
@dataclass
class Digest:
    cust: dict
    updates: dict = field(default_factory=dict)       # section -> [(Item, note)]
    active: list = field(default_factory=list)
    cloud: dict | None = None                         # {"impacted": [(group, name)], "checked": n}
    total: int = 0
    cloud_changed: bool = False
    rest_seen: dict = field(default_factory=dict)     # recorded right away
    picked_seen: dict = field(default_factory=dict)   # recorded after the mail goes out
    cur_imp: list = field(default_factory=list)       # [[cloud, group, name], ...]
    cloud_ok: bool = True
    warnings: list = field(default_factory=list)

    @property
    def should_send(self) -> bool:
        return bool(self.total or self.cloud_changed)


def policy_of(cust: dict) -> m.Policy:
    return m.Policy(cust["regions"], cust["countries"], cust["locations"], cust["include_regional"])


def candidates(cust: dict, warnings: list | None = None) -> list[tuple[z.Item, bool]]:
    """Every post that applies to the customer's clouds, with the policy decision. Item.reason says why."""
    warnings = warnings if warnings is not None else []
    mods, pol = cust["modules"], policy_of(cust)
    cl = {c.lower() for c in cust["clouds"]}
    info = cloud_info()
    out: list[tuple[z.Item, bool]] = []

    def add(it: z.Item, ok: bool, reason: str):
        out.append((dataclasses.replace(it, reason=reason), ok))

    try:
        for it in _rss():
            if not mods.get(it.section) or not (not it.clouds or cl & set(it.clouds)):
                continue
            if it.section in ("maintenance", "incidents"):
                for c in cl:  # make sure unknown DC names from this cloud are learned
                    if info.get(c, {}).get("type") == "zia":
                        _dcs(info[c]["machine"])
                ok, reason = m.matches(m.classify(it.title), pol)
                add(it, ok, reason)
            else:
                add(it, True, "advisory: all customers on this cloud")
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Zscaler feed failed: {e}")
    for kind, section, label in (("url_change_notification", "url_categories", "URL category change: all customers"),
                                 ("sub_processor", "privacy", "privacy notice: all customers")):
        if mods.get(section):
            try:
                for it in _notes(kind, section):
                    add(it, True, label)
            except Exception as e:  # noqa: BLE001
                warnings.append(f"{section} failed: {e}")
    if mods.get("cloud_apps"):
        for dom in cust["clouds"]:
            i = info.get(dom.lower())
            if i and i["type"] == "zia":
                try:
                    for it in _apps(dom.lower(), i["machine"]):
                        add(it, True, f"cloud apps update for {dom}")
                except Exception as e:  # noqa: BLE001
                    warnings.append(f"cloud apps for {dom} failed: {e}")
    uniq: dict[str, tuple[z.Item, bool]] = {}
    for it, ok in out:  # the same notification can come back for several clouds
        uniq.setdefault(it.key, (it, ok))
    return list(uniq.values())


def _cloud_view(cust: dict, warnings: list):
    """Impacted components for the customer's clouds, DC ones filtered by policy. Core services go to everyone."""
    pol, info = policy_of(cust), cloud_info()
    impacted, checked, ok_any = [], 0, False
    multi = len(cust["clouds"]) > 1
    for dom in cust["clouds"]:
        i = info.get(dom.lower())
        if not i:
            warnings.append(f"cloud {dom} not found on trust.zscaler.com")
            continue
        try:
            res = _cloud_status(i["machine"])
            if i["type"] == "zia":
                _dcs(i["machine"])
        except Exception as e:  # noqa: BLE001
            warnings.append(f"cloud status for {dom} failed: {e}")
            continue
        ok_any = True
        checked += res["checked"]
        for group, name in res["impacted"]:
            if group.startswith("Data Center"):
                region = group.split(" - ", 1)[1] if " - " in group else None
                base = m._base_city(name)
                country = m.CITIES[base][0] if base else None
                loc = m.Loc(base or name, name, country or None, region)
                if not m.matches(m.Scope("dc", [loc]), pol)[0]:
                    continue
            impacted.append((dom.lower(), group, name))
    shown = [((f"{d} · {g}" if multi else g), n) for d, g, n in impacted]
    return ({"impacted": shown, "checked": checked} if ok_any else None), sorted(impacted), ok_any


def build(cust: dict, settings: dict, now: datetime | None = None, ignore_state: bool = False) -> Digest:
    now = now or datetime.now(timezone.utc)
    d = Digest(cust)
    cands = candidates(cust, d.warnings)
    included = {it.key for it, ok in cands if ok}

    seen = None if ignore_state else db.get_seen(cust["id"])
    initialised = seen is not None
    seen_map = dict(seen or {})
    cutoff = now - timedelta(hours=int(settings.get("first_run_lookback_hours") or 24))
    picked = []
    for it, ok in cands:
        prev = seen_map.get(it.key)
        if it.section in LIFECYCLE:
            # Maintenance/incident lifecycle: mail once while In Progress, once more when it is over, then never.
            # Marker keys "sent|<key>" hold "sent" or "done". Plain rows (older versions) count as already mailed.
            if ok:
                marker = seen_map.get(MARK + it.key)
                if marker is None and prev is not None:   # row from an older version: it recorded every post, mailed or not
                    pl = prev.lower()
                    marker = "sent" if pl in IN_PROGRESS else ("done" if pl not in z.ACTIVE_STATUSES else None)
                st = it.status.lower()
                if marker is None and st in IN_PROGRESS:
                    picked.append((it, "New"))
                    d.picked_seen[MARK + it.key] = "sent"
                elif marker == "sent" and st not in z.ACTIVE_STATUSES:
                    picked.append((it, f"Update: now {html.escape(it.status or 'closed')}"))
                    d.picked_seen[MARK + it.key] = "done"
            continue
        if ok:
            if prev is None and (initialised or (it.published and it.published >= cutoff)):
                picked.append((it, "New"))
            elif prev is not None and prev != it.status:
                picked.append((it, f"Status changed: {prev or 'n/a'} &rarr; {it.status or 'n/a'}"))
        d.rest_seen[it.key] = it.status
    for it, _n in picked:
        if it.section not in LIFECYCLE:
            d.picked_seen[it.key] = it.status
            d.rest_seen.pop(it.key, None)
    for it, note in sorted(picked, key=lambda p: p[0].published or now, reverse=True):
        d.updates.setdefault(it.section, []).append((it, note))
    d.total = len(picked)

    adv_cut = now - timedelta(days=ADVISORY_ACTIVE_DAYS)
    d.active = sorted((it for it, ok in cands if ok and (
                          (it.section in LIFECYCLE and it.status.lower() in IN_PROGRESS)
                          or (it.section == "advisories" and it.published and it.published >= adv_cut))),
                      key=lambda i: i.start or i.published or now)

    if cust["modules"].get("cloud_status"):
        d.cloud, cur, d.cloud_ok = _cloud_view(cust, d.warnings)
        d.cur_imp = [list(x) for x in cur]
        if d.cloud_ok:
            st = None if ignore_state else db.get_cloud_state(cust["id"])
            prev = sorted(tuple(x) for x in st[0]) if st else []
            baseline = bool(st) and not st[1]
            d.cloud_changed = (not baseline) and (cur != prev) and not ignore_state
            if ignore_state:  # test/preview of "everything": show current problems as a change
                d.cloud_changed = bool(cur)
    return d


def explain(cust: dict) -> list[dict]:
    rows = []
    for it, ok in candidates(cust):
        sc = m.classify(it.title) if it.section in ("maintenance", "incidents") else None
        reason = it.reason
        if ok and it.section in LIFECYCLE and it.status.lower() not in IN_PROGRESS:
            ok, reason = False, f"{it.status or 'not started'}: only In Progress posts are sent (plus one closing mail for a post that was sent)"
        rows.append({"section": it.section, "title": it.title, "status": it.status, "published": it.published,
                     "included": ok, "reason": reason, "scope": sc.kind if sc else "all", "link": it.link})
    rows.sort(key=lambda r: r["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return rows


# ----------------------------------------------------------------------------- render / send
def primary_cloud(cust: dict) -> str:
    info = cloud_info()
    for c in cust["clouds"]:
        if info.get(c.lower(), {}).get("type") == "zia":
            return c
    return cust["clouds"][0] if cust["clouds"] else "zscaler.net"


def logo_of(settings: dict) -> tuple[bytes, str] | None:
    try:
        if settings.get("logo_b64") and settings.get("logo_mime"):
            return base64.b64decode(settings["logo_b64"]), settings["logo_mime"]
    except Exception:  # noqa: BLE001
        log.warning("bad stored logo")
    return None


def logo_size(settings: dict, max_w: int = 120, max_h: int = 36) -> tuple[int, int]:
    """Display size of the logo in the mail header, keeping its proportions."""
    lg = logo_of(settings)
    if lg:
        try:
            from PIL import Image
            w, h = Image.open(io.BytesIO(lg[0])).size
            k = min(max_w / w, max_h / h, 1)
            return max(1, round(w * k)), max(1, round(h * k))
        except Exception:  # noqa: BLE001
            log.warning("could not read logo size")
    return max_w, 0


def mail_images(settings: dict) -> dict:
    lg = logo_of(settings)
    return {"zslogo": lg} if lg else {}


def render(d: Digest, settings: dict, now: datetime | None = None, show_reasons: bool = False, web: bool = False,
           attached: str = "") -> str:
    now = now or datetime.now(timezone.utc)
    cust = d.cust
    shim = z.Customer(cust["name"], primary_cloud(cust), cust["emails"])
    enabled = [k for k in z.SECTIONS if cust["modules"].get(k)]
    cfg = {k: settings.get(k, "") for k in ("team_signature", "mail_title", "mail_greeting", "mail_intro", "mail_regards")}
    return z.render_digest(shim, now, ZoneInfo(settings.get("display_timezone", "UTC")), d.updates, d.active, d.cloud,
                           enabled, cfg, tenant_label=", ".join(cust["clouds"]), show_reasons=show_reasons, web=web,
                           logo_src=(f"data:{settings['logo_mime']};base64,{settings['logo_b64']}" if web else "cid:zslogo") if logo_of(settings) else "",
                           logo_dark=settings.get("logo_dark") == "1", clouds=cust["clouds"], logo_size=logo_size(settings), attached=attached)


def attach_name(d: Digest) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", d.cust["name"]).strip("-") or "customer"
    return f"Zscaler-Update-{slug}-{datetime.now():%Y-%m-%d}.html"


def compose(d: Digest, settings: dict) -> tuple[str, dict]:
    """Mail body (summary) plus the attached tabbed page with all the details."""
    name = attach_name(d)
    page = render(d, settings, web=True)
    return render(d, settings, attached=name), {name: page.encode("utf-8")}


def subject_of(d: Digest, settings: dict, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    day = now.astimezone(ZoneInfo(settings.get("display_timezone", "UTC"))).strftime("%d %b %Y")
    s = (f"{settings.get('subject_prefix', 'Zscaler Daily Update')} | {d.cust['name']} | "
         f"{', '.join(d.cust['clouds'])} | {day} | {d.total} update{'s' if d.total != 1 else ''}")
    return "[ACTION] " + s if d.cloud and d.cloud["impacted"] else s


def _addrs(text: str) -> list[str]:
    return [a for a in (x.strip() for x in text.replace(";", ",").split(",")) if a]


def send_test(cust: dict, to: str, settings: dict) -> str:
    """Send the customer's digest (last N hours, ignoring state) to one test address. Does not touch state."""
    sender = senders.make_sender(settings)
    d = build(cust, settings, ignore_state=True)
    (body, files), subject = compose(d, settings), "[TEST] " + subject_of(d, settings)
    mode = settings.get("send_mode", "draft")
    try:
        sender.send([to], [], subject, body, mode, mail_images(settings), files)
        db.log_sent(None, cust, subject, [to], [], mode, "ok", "", d.total, True, body, render(d, settings, web=True))
        note_send_result(None)
    except Exception as e:  # noqa: BLE001
        db.log_sent(None, cust, subject, [to], [], mode, "failed", friendly(e), d.total, True, body, render(d, settings, web=True))
        note_send_result(e)
        raise
    if mode != "send":
        return f"Drafted test for {to} ({d.total} updates)"
    return (f"Test accepted by the mail service for {to} ({d.total} updates). Accepted is not the same as delivered: "
            "if it does not arrive, check Junk and the mail service's message trace.")


# ----------------------------------------------------------------------------- run orchestration
_run_lock = threading.Lock()
run_status: dict = {"running": False, "trigger": "", "current": "", "run_id": None}


def run_all(trigger: str = "manual", only_ids: list[int] | None = None) -> int | None:
    if not _run_lock.acquire(blocking=False):
        return None
    run_id = db.start_run(trigger)
    run_status.update(running=True, trigger=trigger, current="", run_id=run_id)
    lines: list[str] = []
    sent = failed = skipped = 0

    def note(msg: str):
        log.info(msg)
        lines.append(f"{datetime.now():%H:%M:%S} {msg}")

    try:
        settings = db.get_settings()
        clear_cache()
        mode = settings.get("send_mode", "draft")
        customers = [c for c in db.list_customers() if c["enabled"] and (not only_ids or c["id"] in only_ids)]
        note(f"run start: {len(customers)} customer(s), backend={settings.get('backend')}, mode={mode}")
        sender = None
        for cust in customers:
            run_status["current"] = cust["name"]
            try:
                if not cust["emails"] or not cust["clouds"]:
                    note(f"{cust['name']}: skipped (no stakeholders or no clouds)")
                    skipped += 1
                    continue
                d = build(cust, settings)
                for w in d.warnings:
                    note(f"{cust['name']}: warning: {w}")
                if not d.should_send and (trigger == "schedule" or settings.get("send_if_no_updates") != "1"):
                    db.save_seen(cust["id"], {**d.rest_seen, **d.picked_seen})
                    if d.cloud_ok and cust["modules"].get("cloud_status"):
                        db.save_cloud_state(cust["id"], d.cur_imp)
                    note(f"{cust['name']}: no updates, nothing sent")
                    skipped += 1
                    continue
                (body, files), subject = compose(d, settings), subject_of(d, settings)
                to = cust["emails"]
                cc = list(dict.fromkeys(cust["cc"] + _addrs(settings.get("global_cc", ""))))
                if sender is None:
                    sender = senders.make_sender(settings)
                try:
                    sender.send(to, cc, subject, body, mode, mail_images(settings), files)
                    note_send_result(None)
                except Exception as e:  # noqa: BLE001
                    note_send_result(e)
                    db.log_sent(run_id, cust, subject, to, cc, mode, "failed", friendly(e), d.total, False, body, render(d, settings, web=True))
                    db.save_seen(cust["id"], d.rest_seen)  # picked items stay unseen: retried next run
                    failed += 1
                    note(f"{cust['name']}: SEND FAILED: {friendly(e)}")
                    continue
                db.log_sent(run_id, cust, subject, to, cc, mode, "ok", "", d.total, False, body, render(d, settings, web=True))
                db.save_seen(cust["id"], {**d.rest_seen, **d.picked_seen})
                if d.cloud_ok and cust["modules"].get("cloud_status"):
                    db.save_cloud_state(cust["id"], d.cur_imp)
                sent += 1
                note(f"{cust['name']}: {'sent' if mode == 'send' else 'drafted'} to {len(to)} recipient(s), {d.total} update(s)")
            except Exception as e:  # noqa: BLE001
                failed += 1
                log.exception("customer %s failed", cust["name"])
                note(f"{cust['name']}: ERROR {friendly(e)}")
        status = "failed" if failed and not sent else ("partial" if failed else "ok")
        note(f"run end: sent={sent} failed={failed} skipped={skipped}")
    except Exception as e:  # noqa: BLE001
        log.exception("run crashed")
        status = "failed"
        note(f"run crashed: {e}")
    finally:
        if trigger == "schedule" and not sent and not failed and status == "ok":
            db.delete_run(run_id)   # watcher ticks with nothing to send are not worth a history row
        else:
            db.finish_run(run_id, status, sent, failed, skipped, "\n".join(lines))
        run_status.update(running=False, current="")
        _run_lock.release()
    return run_id


# ----------------------------------------------------------------------------- scheduler (24x7 watcher)
def interval_min(settings: dict) -> int:
    try:
        return max(5, min(1440, int(settings.get("schedule_interval_min") or 10)))
    except ValueError:
        return 10


def _last_check(settings: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(settings["last_check_at"]) if settings.get("last_check_at") else None
    except ValueError:
        return None


def _tz(settings: dict) -> ZoneInfo:
    try:
        return ZoneInfo(settings.get("display_timezone") or "UTC")
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


def daily_times(settings: dict) -> list[tuple[int, int]]:
    out = set()
    for part in (settings.get("schedule_times") or "09:00").replace(";", ",").split(","):
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", part)
        if m and int(m[1]) < 24 and int(m[2]) < 60:
            out.add((int(m[1]), int(m[2])))
    return sorted(out) or [(9, 0)]


def daily_days(settings: dict) -> set[int]:
    d = {int(x) for x in (settings.get("schedule_days") or "").split(",") if x.strip() in "0123456" and x.strip()}
    return d or set(range(7))


def latest_slot(settings: dict, now: datetime | None = None) -> datetime | None:
    """Most recent scheduled time that has already passed (local timezone), or None."""
    tz = _tz(settings)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    days, times = daily_days(settings), daily_times(settings)
    for back in range(8):
        day = now.date() - timedelta(days=back)
        if day.weekday() not in days:
            continue
        for h, m in reversed(times):
            slot = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if slot <= now:
                return slot
    return None


def daily_due(settings: dict, now: datetime | None = None) -> str | None:
    """Key of a scheduled slot that has passed and not been run yet (catches up after downtime within the same day)."""
    slot = latest_slot(settings, now)
    if slot is None:
        return None
    tz = _tz(settings)
    now_l = (now or datetime.now(timezone.utc)).astimezone(tz)
    if slot.date() != now_l.date():
        return None   # a slot missed on an earlier day is not replayed
    key = f"{slot:%Y-%m-%d %H:%M}"
    return key if key > (settings.get("last_daily_run") or "") else None


def next_daily(settings: dict, now: datetime | None = None) -> datetime:
    tz = _tz(settings)
    now_l = (now or datetime.now(timezone.utc)).astimezone(tz)
    days, times = daily_days(settings), daily_times(settings)
    for ahead in range(8):
        day = now_l.date() + timedelta(days=ahead)
        if day.weekday() not in days:
            continue
        for h, m in times:
            slot = datetime(day.year, day.month, day.day, h, m, tzinfo=tz)
            if slot > now_l:
                return slot
    return now_l


def cust_sched_view(settings: dict, cust: dict) -> dict:
    """Settings-shaped view of a customer's own daily schedule, so the daily helpers can be reused."""
    s = cust.get("sched") or {}
    return {"display_timezone": settings.get("display_timezone", "UTC"), "schedule_times": s.get("times", "09:00"),
            "schedule_days": s.get("days", ""), "last_daily_run": s.get("last", "")}


def watch_minutes(cust: dict) -> int:
    try:
        return max(5, min(1440, int(cust["sched"].get("interval") or 10)))
    except ValueError:
        return 10


def watch_due(cust: dict, now: datetime | None = None) -> bool:
    return watch_next(cust) <= (now or datetime.now(timezone.utc))


def watch_next(cust: dict) -> datetime:
    """Next check of a 24x7 customer: interval after the last check, right away if never checked."""
    try:
        last = datetime.fromisoformat(cust["sched"].get("last") or "")
    except ValueError:
        return datetime.now(timezone.utc)
    return last + timedelta(minutes=watch_minutes(cust))


def next_any(settings: dict) -> datetime | None:
    """Earliest next automatic run over every customer's own schedule."""
    cands = []
    for c in db.list_customers():
        if c["enabled"] and c["sched"]["mode"] == "daily":
            cands.append(next_daily(cust_sched_view(settings, c)))
        elif c["enabled"] and c["sched"]["mode"] == "watch":
            cands.append(watch_next(c))
    return min(cands) if cands else None


def next_run(settings: dict) -> datetime | None:
    """Next scheduled run, or None when the schedule is off."""
    if settings.get("schedule_enabled") != "1":
        return None
    if settings.get("schedule_kind") == "daily":
        return next_daily(settings)
    last = _last_check(settings)
    now = datetime.now(timezone.utc)
    return now if last is None else max(now, last + timedelta(minutes=interval_min(settings)))


# ----------------------------------------------------------------------------- client secret expiry alerts
SECRET_ALERT_DAYS = (30, 14, 7, 3, 1, 0)


def secret_status(settings: dict) -> dict | None:
    """Days left on the Graph client secret (date entered in Settings); None when not applicable."""
    if settings.get("backend") != "graph":
        return None
    failed = settings.get("graph_secret_failed") == "1"
    try:
        exp = date.fromisoformat(settings.get("graph_secret_expires", "").strip())
    except ValueError:
        return {"expires": None, "days": None, "expired": failed} if failed else None
    today = datetime.now(ZoneInfo(settings.get("display_timezone", "UTC"))).date()
    left = (exp - today).days
    return {"expires": exp, "days": left, "expired": failed or left < 0}


def secret_banner(settings: dict) -> str:
    """Text for the warning shown on every page, or empty."""
    st = secret_status(settings)
    if not st:
        return ""
    if st["expired"]:
        return ("The Microsoft 365 client secret has EXPIRED, so no mail can be sent. Create a new secret in Entra "
                "(App registrations > Certificates & secrets) and enter it in Settings.")
    if st["days"] is not None and st["days"] <= SECRET_ALERT_DAYS[0]:
        return (f"The Microsoft 365 client secret expires on {st['expires']:%d %b %Y} ({st['days']} day(s) left). "
                "Create a new secret in Entra (App registrations > Certificates & secrets) and enter it in Settings before then.")
    return ""


def check_secret_expiry(settings: dict | None = None) -> None:
    """Mail the helpdesk at 30/14/7/3/1/0 days before the secret expires (once per step)."""
    s = settings or db.get_settings()
    st = secret_status(s)
    to = _addrs(s.get("alert_email", ""))
    if not st or st["days"] is None or st["days"] < 0 or st["days"] > SECRET_ALERT_DAYS[0] or not to:
        return
    step = min(t for t in SECRET_ALERT_DAYS if st["days"] <= t)
    key = f"{st['expires']}|{step}"
    if s.get("secret_alert_last") == key:
        return
    d, left = f"{st['expires']:%d %b %Y}", st["days"]
    subject = f"[ACTION] Zscaler digest: Microsoft 365 client secret expires in {left} day(s) ({d})"
    body = (f"<html><body style='font-family:Segoe UI,Arial,sans-serif;font-size:13px;'>"
            f"<p>The client secret the Zscaler digest application uses to send mail through Microsoft 365 expires on <b>{d}</b> "
            f"({left} day(s) left). After that date <b>no digests will be sent</b>.</p>"
            f"<p><b>To renew:</b></p><ol><li>Entra admin center &gt; App registrations &gt; the Zscaler mail app &gt; "
            f"Certificates &amp; secrets &gt; New client secret. Copy the <b>Value</b>.</li>"
            f"<li>In the Zscaler digest application open Settings, paste it into <b>Client secret</b>, enter the new "
            f"<b>Secret expiry date</b>, and Save.</li><li>Click Send a test, then delete the old secret in Entra.</li></ol>"
            f"<p>This is an automated reminder.</p></body></html>")
    try:
        senders.make_sender(s).send(to, [], subject, body, "send")
    except Exception as ex:  # noqa: BLE001
        log.warning("secret expiry mail failed: %s", ex)
        return
    db.set_settings({"secret_alert_last": key})
    log.info("secret expiry mail sent (%s days left)", left)


def note_send_result(error: Exception | None) -> None:
    """Remember whether Microsoft rejected the secret as expired, so the banner shows it."""
    s = db.get_settings()
    if s.get("backend") != "graph":
        return
    if error is not None and "AADSTS7000222" in str(error):
        if s.get("graph_secret_failed") != "1":
            db.set_settings({"graph_secret_failed": "1"})
    elif error is None and s.get("graph_secret_failed") == "1":
        db.set_settings({"graph_secret_failed": "0"})


def _scheduler_loop() -> None:
    while True:
        try:
            s = db.get_settings()
            custs = [c for c in db.list_customers() if c["enabled"]]
            # every customer runs at its own daily times; "manual" customers never run by themselves
            due_own = []
            for c in custs:
                if c["sched"]["mode"] == "daily":
                    key = daily_due(cust_sched_view(s, c))
                    if key:
                        db.set_customer_last_run(c["id"], key)  # first: no double fire
                        due_own.append(c["id"])
            if due_own:
                log.info("customer schedule due: %s", due_own)
                run_all("daily", only_ids=due_own)
            due_watch = []
            for c in custs:   # 24x7: check the portal every N minutes, mail only when something new applies
                if c["sched"]["mode"] == "watch" and watch_due(c):
                    db.set_customer_last_run(c["id"], datetime.now(timezone.utc).isoformat())  # first: no double fire
                    due_watch.append(c["id"])
            if due_watch:
                log.info("watcher check: %s", due_watch)
                run_all("schedule", only_ids=due_watch)
        except Exception:  # noqa: BLE001
            log.exception("scheduler error")
        try:
            check_secret_expiry()
        except Exception:  # noqa: BLE001
            log.exception("secret expiry check error")
        time.sleep(20)


_sched_started = False


def start_scheduler() -> None:
    global _sched_started
    if not _sched_started:
        _sched_started = True
        threading.Thread(target=_scheduler_loop, name="scheduler", daemon=True).start()


def migrate_schedules() -> None:
    """One time: customers still on the removed 'global' schedule take over what the global schedule did."""
    s = db.get_settings()
    now = datetime.now(timezone.utc)
    with db.conn() as cx:
        raw = {r["id"]: json.loads(r["sched"] or "{}") for r in cx.execute("SELECT id, sched FROM customers")}
    for c in db.list_customers():
        if raw.get(c["id"], {}).get("mode") in ("daily", "manual"):
            continue
        on = s.get("schedule_enabled") == "1"
        if on and s.get("schedule_kind") == "daily":
            new = {"mode": "daily", "times": s.get("schedule_times", "09:00"), "days": s.get("schedule_days", "0,1,2,3,4,5,6")}
        elif on:   # the old every-few-minutes watcher becomes a daily 09:00 run
            new = {"mode": "daily", "times": "09:00", "days": "0,1,2,3,4,5,6"}
        else:
            new = {"mode": "manual", "times": "09:00", "days": "0,1,2,3,4,5,6"}
        slot = latest_slot({**s, "schedule_times": new["times"], "schedule_days": new["days"]}, now)
        new["last"] = f"{slot:%Y-%m-%d %H:%M}" if slot else ""   # no catch-up run right after the change
        c["sched"] = new
        db.save_customer(c)
        log.info("schedule of %s migrated to %s", c["name"], new["mode"])

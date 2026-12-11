"""
Zscaler Trust daily digest -> Outlook (sent only when there are updates).

Pulls updates from https://trust.zscaler.com (Cloud Status, Maintenance,
Incidents, Advisories, Notifications: URL Categories / Privacy / Cloud Apps),
filters them per customer's Zscaler tenant cloud, and sends one HTML digest
per customer through classic Outlook. The digest has a clickable navigation
bar so readers can jump between modules inside the mail.

Only items that are new (or whose status changed) since the last digest sent
to that customer are listed. State lives in state/state.json.

Usage:
    python zscaler_digest.py                 # normal run (uses config.json)
    python zscaler_digest.py --dry-run       # build HTML previews only, send nothing
    python zscaler_digest.py --mode draft    # save to Outlook Drafts instead of sending
    python zscaler_digest.py --customer "Org 1" --test-to me@company.com
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
TRUST = "https://trust.zscaler.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ZscalerDigest/1.0"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Section key -> (display name, accent colour)
SECTIONS = {
    "cloud_status": ("Cloud Status", "#2E7D32"),
    "maintenance": ("Maintenance", "#1565C0"),
    "incidents": ("Incidents", "#C62828"),
    "advisories": ("Advisories", "#6A1B9A"),
    "url_categories": ("URL Categories", "#00838F"),
    "privacy": ("Privacy", "#5D4037"),
    "cloud_apps": ("Cloud Apps", "#EF6C00"),
}
RSS_CATEGORY_TO_SECTION = {
    "scheduled maintenance": "maintenance",
    "recent incident": "incidents",
    "advisory": "advisories",
}
# Section key -> trust.zscaler.com page ({t} = tenant domain). Tiles open these.
SECTION_PAGES = {
    "cloud_status": "/{t}/cloud-status",
    "maintenance": "/{t}/maintenance",
    "incidents": "/{t}/incidents",
    "advisories": "/{t}/security-advisories",
    "url_categories": "/notifications/url-change-notification",
    "privacy": "/notifications/sub-processor",
    "cloud_apps": "/{t}/notifications/cloud-app",
}


def section_url(key: str, tenant: str) -> str:
    return TRUST + SECTION_PAGES[key].format(t=tenant)


ACTIVE_STATUSES = {"upcoming", "in progress", "monitoring", "postponed", "investigating"}

log = logging.getLogger("zscaler_digest")


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Item:
    section: str
    id: str
    title: str
    link: str
    body_html: str
    status: str = ""
    published: datetime | None = None
    start: datetime | None = None
    end: datetime | None = None
    clouds: list[str] = field(default_factory=list)  # empty = all clouds
    reason: str = ""  # why a customer's policy included this item (web app)

    @property
    def key(self) -> str:
        return f"{self.section}:{self.id}"

    def applies_to(self, tenant: str) -> bool:
        return not self.clouds or tenant.lower() in self.clouds


@dataclass
class Customer:
    name: str
    tenant: str
    emails: list[str]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def http_get(url: str, retries: int = 3) -> bytes:
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            log.warning("GET %s failed (attempt %d/%d): %s", url, attempt, retries, e)
            time.sleep(3 * attempt)
    raise RuntimeError(f"Could not fetch {url}: {last}")


def http_json(path: str) -> dict:
    return json.loads(http_get(f"{TRUST}{path}"))


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value.strip())
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def clean_body(raw: str) -> str:
    """Make Zscaler post HTML safe and Outlook-friendly."""
    s = raw or ""
    s = re.sub(r"(?is)<(script|style|iframe|object|embed|form)[^>]*>.*?</\1>", "", s)
    s = re.sub(r"(?is)<(script|style|iframe|object|embed|form|input|button)[^>]*/?>", "", s)
    s = re.sub(r'(?i)\son\w+\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)', "", s)
    s = re.sub(r"(?i)javascript:", "", s)
    s = re.sub(r"(?i)<table\b", '<table border="1" cellpadding="5" cellspacing="0" '
               'style="border-collapse:collapse;border-color:#d0d7de;font-size:12px;margin:6px 0;"', s)
    s = re.sub(r"(?i)<td\b", '<td style="border:1px solid #d0d7de;padding:4px 8px;vertical-align:top;"', s)
    s = re.sub(r"(?i)<p\b", '<p style="margin:4px 0;"', s)
    # Relative links -> absolute
    s = re.sub(r'(?i)href="/(?!/)', f'href="{TRUST}/', s)
    return s


# --------------------------------------------------------------------------- #
# Customers (Excel)
# --------------------------------------------------------------------------- #
def load_customers(xlsx: Path, sheet: str | None) -> list[Customer]:
    import openpyxl

    # Copy first: the workbook may be open in Excel / locked by OneDrive.
    tmp = Path(tempfile.gettempdir()) / f"zscaler_customers_{int(time.time())}.xlsx"
    try:
        shutil.copyfile(xlsx, tmp)
    except PermissionError:
        # Excel holds the file open: read it with full share flags instead.
        import win32file

        h = win32file.CreateFile(
            str(xlsx), win32file.GENERIC_READ,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE,
            None, win32file.OPEN_EXISTING, 0, None)
        try:
            chunks = []
            while True:
                _, data = win32file.ReadFile(h, 1 << 20)
                if not data:
                    break
                chunks.append(bytes(data))
        finally:
            h.Close()
        tmp.write_bytes(b"".join(chunks))
    try:
        wb = openpyxl.load_workbook(tmp, read_only=True, data_only=True)
        ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.worksheets[0]
        rows = [[(c if c is not None else "") for c in r] for r in ws.iter_rows(values_only=True)]
        wb.close()
    finally:
        tmp.unlink(missing_ok=True)

    header_idx, cols = None, {}
    for i, r in enumerate(rows):
        lowered = [str(c).strip().lower() for c in r]
        for j, h in enumerate(lowered):
            if "customer" in h:
                cols["name"] = j
            elif "tenant" in h or "cloud" in h:
                cols["tenant"] = j
            elif "mail" in h:
                cols["email"] = j
        if {"name", "tenant", "email"} <= cols.keys():
            header_idx = i
            break
        cols = {}
    if header_idx is None:
        raise ValueError("Excel must have columns for Customer, Zscaler Tenant and Mail ID")

    customers: dict[str, Customer] = {}
    current: Customer | None = None
    for r in rows[header_idx + 1:]:
        name = str(r[cols["name"]]).strip()
        tenant = str(r[cols["tenant"]]).strip().lower()
        email = str(r[cols["email"]]).strip()
        if name:  # new customer row (merged cells -> fill down)
            current = customers.setdefault(name, Customer(name, tenant, []))
            if tenant:
                current.tenant = tenant
        if current and email:
            for e in re.split(r"[;,\s]+", email):
                if not e:
                    continue
                if EMAIL_RE.match(e):
                    if e.lower() not in (x.lower() for x in current.emails):
                        current.emails.append(e)
                else:
                    log.warning("Customer %s: skipping invalid email %r", current.name, e)
    out = [c for c in customers.values() if c.tenant and c.emails]
    for c in customers.values():
        if c not in out:
            log.warning("Customer %s skipped (missing tenant or emails)", c.name)
    return out


# --------------------------------------------------------------------------- #
# Zscaler Trust collectors
# --------------------------------------------------------------------------- #
def fetch_cloud_map() -> dict[str, str]:
    """domain -> machine_name (e.g. zscalerthree.net -> zs3)."""
    data = http_json("/api/global")["data"]["clouds"]
    return {c["domain"].lower(): c["machine_name"] for c in data}


def fetch_rss_items() -> list[Item]:
    root = ET.fromstring(http_get(f"{TRUST}/rss-feed"))
    items = []
    for it in root.iter("item"):
        section = RSS_CATEGORY_TO_SECTION.get((it.findtext("category") or "").strip().lower())
        if not section:
            continue
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or "").split(" ")[0] or link
        clouds = []
        if " - " in title:
            tail = title.rsplit(" - ", 1)[1]
            cand = [c.strip().lower() for c in tail.split(",")]
            if all("." in c for c in cand):
                clouds = cand
        if not clouds:
            m = re.match(r"https?://trust\.zscaler\.com/([^/]+)/", link)
            if m:
                clouds = [m.group(1).lower()]
        items.append(Item(
            section=section, id=guid, title=title, link=link,
            body_html=it.findtext("description") or "",
            status=(it.findtext("Status") or "").strip(),
            published=parse_dt(it.findtext("pubDate")),
            start=parse_dt(it.findtext("startTime")),
            end=parse_dt(it.findtext("endTime")),
            clouds=clouds,
        ))
    return items


def fetch_notifications(ntype: str, section: str, cloud_machine: str | None = None,
                        cloud_domain: str | None = None, pages: int = 2) -> list[Item]:
    out = []
    for page in range(pages):
        q = f"/api/notifications?notification_type={ntype}&page={page}"
        if cloud_machine:
            q += f"&cloud={cloud_machine}"
        data = http_json(q).get("data", {})
        recs = data.get("records") or []
        for r in recs:
            alias = r.get("alias") or f"/notification/{r['id']}"
            link = f"{TRUST}/{cloud_domain}{alias}" if cloud_domain else f"{TRUST}{alias}"
            body = r.get("body") or ""
            if r.get("cancel_note"):
                body = f"<p><b>Cancellation note:</b> {html.escape(r['cancel_note'])}</p>" + body
            out.append(Item(
                section=section, id=str(r["id"]), title=r.get("title", ""), link=link,
                body_html=body, status=r.get("status") or "",
                published=parse_dt(r.get("created")),
                clouds=[cloud_domain] if cloud_domain else [],
            ))
        if page + 1 >= (data.get("totalPages") or 0) or not recs:
            break
    return out


def fetch_cloud_status(machine: str) -> dict:
    """Return {'impacted': [(group, name)], 'checked': n}."""
    impacted, checked = [], 0
    for rtype in ("core_cloud_services", "datacenter"):
        data = http_json(f"/api/cloud-status?cloud={machine}&requestType={rtype}&dateOffset=0")["data"]
        for cat in data.get("category", []):
            group = "Core Cloud Services" if cat.get("title") == "all" else f"Data Center - {cat.get('title')}"
            for sub in cat.get("subCategory", []):
                checked += 1
                if sub.get("status") is not True:
                    impacted.append((group, sub.get("name", "?")))
    return {"impacted": impacted, "checked": checked}


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"customers": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def select_updates(items: list[Item], cust_state: dict | None, lookback_h: int,
                   now: datetime) -> tuple[list[tuple[Item, str]], dict]:
    """Return ([(item, change_note)], new_seen_map)."""
    initialised = cust_state is not None
    seen = dict((cust_state or {}).get("seen", {}))
    cutoff = now - timedelta(hours=lookback_h)
    picked = []
    for it in items:
        prev = seen.get(it.key)
        if prev is None:
            if initialised or (it.published and it.published >= cutoff):
                picked.append((it, "New"))
        elif prev != it.status:
            picked.append((it, f"Status changed: {prev or 'n/a'} &rarr; {it.status or 'n/a'}"))
        seen[it.key] = it.status
    return picked, seen


# --------------------------------------------------------------------------- #
# HTML rendering (Outlook-safe: tables + inline styles + named anchors)
# --------------------------------------------------------------------------- #
def fmt_dt(dt: datetime | None, tz: ZoneInfo) -> str:
    if not dt:
        return ""
    local = dt.astimezone(tz)
    return f"{local:%d %b %Y %H:%M} {local.tzname()} ({dt.astimezone(timezone.utc):%H:%M} UTC)"


def status_badge(status: str) -> str:
    s = status.lower()
    colour = {"upcoming": "#1565C0", "in progress": "#EF6C00", "completed": "#2E7D32",
              "resolved": "#2E7D32", "cancelled": "#757575", "postponed": "#8D6E63",
              "monitoring": "#F9A825"}.get(s, "#546E7A")
    if not status:
        return ""
    return (f'<span style="background:{colour};color:#ffffff;font-size:11px;font-weight:bold;'
            f'padding:2px 8px;border-radius:10px;">{html.escape(status)}</span>')


def render_digest(cust: Customer, now: datetime, tz: ZoneInfo, updates: dict[str, list],
                  active: list[Item], cloud: dict | None, enabled: list[str], cfg: dict,
                  tenant_label: str | None = None, show_reasons: bool = False, web: bool = False,
                  logo_src: str = "", logo_dark: bool = False, clouds: list[str] | None = None,
                  logo_size: tuple[int, int] = (120, 0), attached: str = "") -> str:
    """web=True: browser view. Tiles scroll to their section and stay pinned while scrolling.
    Outlook cannot do either, so the email (web=False) opens the Zscaler Trust pages instead."""
    tlabel = tenant_label or cust.tenant
    font = "font-family:Segoe UI,Arial,sans-serif;"
    date_str = now.astimezone(tz).strftime("%A, %d %B %Y")
    total = sum(len(v) for v in updates.values())

    # a dark logo cannot be read on the blue header, so the header turns light; the logo background is made transparent on upload
    light = bool(logo_src and logo_dark)
    hdr_bg, hdr_fg = ("#ffffff", "#0B3D91") if light else ("#0B3D91", "#ffffff")
    hdr_border = "border-bottom:4px solid #0B3D91;" if light else ""
    # Outlook ignores CSS max-width/max-height on images, so the size is set with width/height attributes
    logo_wh = f'width="{logo_size[0]}"' + (f' height="{logo_size[1]}"' if logo_size[1] else "")
    logo_td = (f'<td align="right" valign="middle" width="140" style="padding-left:12px;"><img src="{html.escape(logo_src, quote=True)}" '
               f'alt="" {logo_wh} style="border:0;display:block;margin-left:auto;"></td>') if logo_src else ""
    hdr = (f'<table width="100%" cellpadding="0" cellspacing="0"><tr><td valign="middle" style="{font}color:{hdr_fg};">'
           f'<div style="font-size:20px;font-weight:bold;">{html.escape(cfg.get("mail_title") or "Zscaler Daily Update")}</div>'
           f'<div style="font-size:13px;margin-top:4px;">{html.escape(cust.name)} &nbsp;|&nbsp; Tenant: <b>{html.escape(tlabel)}</b>'
           f' &nbsp;|&nbsp; {date_str}</div></td>{logo_td}</tr></table>')

    cl_all = [c.lower() for c in (clouds or [])]
    active_html = ""   # in-progress posts are listed inside their own module section
    multi = len(cl_all) > 1
    mod_ix = {k: n for n, k in enumerate(enabled)}
    printed: dict[str, str] = {}

    def view(updates, active, cloud, cl_order, pid, margin_top):
        active_by: dict[str, list] = {}
        for a in active:
            active_by.setdefault(a.section, []).append(a)

        # --- navigation tiles (each opens that module on trust.zscaler.com) ---
        tiles = []
        for key in enabled:
            name, colour = SECTIONS[key]
            if key == "cloud_status":
                n_imp = len(cloud["impacted"]) if cloud else 0
                label = "All OK" if cloud and not n_imp else (f"{n_imp} impacted" if cloud else "n/a")
                tile_colour = colour if not n_imp else "#C62828"
            else:
                cnt = len(updates.get(key, []))
                ongoing = len(active_by.get(key, []))
                label = f"{cnt} new" if cnt else (f"{ongoing} in progress" if ongoing else "No updates")
                tile_colour = colour if (cnt or ongoing) else "#9E9E9E"
            if web:
                tiles.append(
                    f'<td align="center" bgcolor="{tile_colour}" style="padding:7px 4px;border:2px solid #ffffff;">'
                    f'<label for="mk{mod_ix[key]}" style="color:#ffffff;cursor:pointer;display:block;{font}">'
                    f'<span style="font-size:12px;font-weight:bold;">{name}</span><br>'
                    f'<span style="font-size:10px;">{label}</span></label></td>')
            else:
                tiles.append(
                    f'<td width="33%" valign="top" style="padding:4px;">'
                    f'<table width="100%" cellpadding="0" cellspacing="0" bgcolor="#F7F8FC" style="border-radius:8px;overflow:hidden;"><tr>'
                    f'<td width="4" bgcolor="{colour}" style="font-size:1px;line-height:1px;">&nbsp;</td>'
                    f'<td style="padding:10px 12px;border:1px solid #E1E5EE;border-left:none;{font}">'
                    + f'<a href="#sec{key.replace("_", "")}{pid}" style="text-decoration:none;{font}">' +
                    f'<span style="font-size:12px;color:#5B6478;">{name}</span><br>'
                    f'<span style="font-size:16px;font-weight:bold;color:{tile_colour if tile_colour != "#9E9E9E" else "#8A94A6"};">{label}</span>'
                    + "</a>" +
                    f'</td></tr></table></td>')
        # mail: one compact row; browser view: a vertical menu on the left
        per_row = 1 if web else 3
        if not web:   # pad the last row so the three columns stay equal
            tiles += ['<td width="33%">&nbsp;</td>'] * (-len(tiles) % 3)
        tile_rows = "".join("<tr>" + "".join(tiles[i:i + per_row]) + "</tr>" for i in range(0, len(tiles), per_row))


        def cloud_groups(rows, item_of):
            """Customers on several clouds: split a module's posts by cloud, so it is clear where each one applies."""
            if len(cl_order) < 2:
                return [("", rows)]
            groups: dict[tuple, list] = {}
            for r in rows:
                tags = tuple(c for c in cl_order if c in [x.lower() for x in item_of(r).clouds])
                groups.setdefault(tags, []).append(r)
            order = sorted(groups, key=lambda t: (len(t) == 0, len(t) > 1, [cl_order.index(c) for c in t]))
            return [(" + ".join(t) if 0 < len(t) < len(cl_order) else ("All your clouds" if t else "All clouds"), groups[t]) for t in order]

        def cloud_bar(label: str, n: int) -> str:
            if not label:
                return ""
            return (f'<div style="margin:16px 0 2px;{font}"><span style="background:#37474F;color:#ffffff;font-size:12px;'
                    f'font-weight:bold;padding:3px 10px;">&#9729; {html.escape(label)}</span>'
                    f' <span style="font-size:11px;color:#777;">{n} item{"s" if n != 1 else ""}</span></div>')

        def card(it, note, colour):
            mark = ""
            if not web:
                if it.key in printed:
                    return (f'<div style="margin:10px 0;padding:8px 12px;border:1px solid #e0e0e0;border-left:4px solid {colour};'
                            f'{font}font-size:12px;"><b>{html.escape(it.title)}</b><br>Same notice as shown for another cloud above. '
                            f'<a href="#{printed[it.key]}" style="color:#1565C0;">Read it</a></div>')
                printed[it.key] = f"post{len(printed)}"
                mark = f'<a name="{printed[it.key]}" id="{printed[it.key]}"></a>'
            when = []
            if it.start:
                when.append(f"<b>Start:</b> {fmt_dt(it.start, tz)}")
            if it.end:
                when.append(f"<b>End:</b> {fmt_dt(it.end, tz)}")
            if it.published:
                when.append(f"<b>Posted:</b> {fmt_dt(it.published, tz)}")
            # nothing in the digest leads outside: links in the post text become plain text
            body_c = re.sub(r"(?is)<a\b[^>]*>(.*?)</a>", r"\1", clean_body(it.body_html))
            title_h = html.escape(it.title)
            return mark + (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:12px 0;border:1px solid #e0e0e0;'
                    f'border-left:4px solid {colour};"><tr><td style="padding:10px 12px;{font}font-size:13px;">'
                    f'<div style="font-size:14px;font-weight:bold;margin-bottom:4px;color:#212121;">{title_h}</div>'
                    f'<div style="margin-bottom:6px;">{status_badge(it.status)} '
                    f'<span style="font-size:11px;color:#C62828;font-weight:bold;">{note}</span></div>'
                    f'<div style="font-size:11px;color:#555;margin-bottom:8px;">{" &nbsp;|&nbsp; ".join(when)}</div>'
                    + (f'<div style="font-size:11px;color:#7B1FA2;margin-bottom:6px;">Why you received this: {html.escape(it.reason)}</div>'
                       if show_reasons and it.reason else '') +
                    f'<div style="font-size:12px;color:#333;">{body_c}</div></td></tr></table>')

        def ongoing_block(key: str) -> str:
            new_keys = {it.key for it, _n in updates.get(key, [])}
            items = [a for a in active_by.get(key, []) if a.key not in new_keys]
            if not items:
                return ""
            title = ("Advisories of the last 30 days (already reported)" if key == "advisories"
                     else "Still in progress (already reported)")
            out = f'<p style="font-size:12px;font-weight:bold;margin:14px 0 4px;">{title}</p>'
            for label, grp in cloud_groups(items, lambda a: a):
                out += cloud_bar(label, len(grp)) + "".join(card(a, "Already reported", SECTIONS[key][1]) for a in grp)
            return out

        # --- sections ---
        sec_html = []
        for key in enabled:
            name, colour = SECTIONS[key]
            right = "" if web else (f'<a href="{"#cl" + pid if multi and pid != "" else "#top"}" style="background:#ffffff;color:{colour};font-size:11px;font-weight:bold;{font}text-decoration:none;'
                                    f'padding:3px 8px;border:1px solid #ffffff;">&#9650; Go to top</a>')
            head = (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin-top:{4 if web else 22}px;"><tr>'
                    f'<td bgcolor="{colour}" style="padding:8px 12px;{font}color:#ffffff;font-size:15px;font-weight:bold;">{name}</td>'
                    f'<td bgcolor="{colour}" align="right" style="padding:8px 12px;">{right}</td>'
                    f'</tr></table>')
            if web:
                head = f'<div id="sec-{key}{pid}" class="sec s-{key}">{head}'  # closed after the body below
            else:
                head = f'<a name="sec{key.replace("_", "")}{pid}" id="sec{key.replace("_", "")}{pid}"></a>{head}'
            if key == "cloud_status":
                if cloud is None:
                    body = '<p style="color:#666;">Cloud status could not be retrieved this run.</p>'
                elif not cloud["impacted"]:
                    body = (f'<p style="color:#2E7D32;font-weight:bold;">&#10004; All Zscaler services for '
                            f'{html.escape(tlabel)} are operational ({cloud["checked"]} components checked).</p>')
                else:
                    lis = "".join(f"<li><b>{html.escape(g)}</b>: {html.escape(n)}</li>" for g, n in cloud["impacted"])
                    body = (f'<p style="color:#C62828;font-weight:bold;">&#9888; {len(cloud["impacted"])} component(s) '
                            f'currently reporting an issue on {html.escape(tlabel)}:</p><ul>{lis}</ul>')
            else:
                entries = updates.get(key, [])
                if not entries:
                    body = '<p style="color:#888;font-style:italic;">No new updates since the last digest.</p>'
                else:
                    body = ""
                    for glabel, gentries in cloud_groups(entries, lambda e: e[0]):
                        body += cloud_bar(glabel, len(gentries)) + "".join(card(it, note, colour) for it, note in gentries)
            if key != "cloud_status":
                body += ongoing_block(key)
            sec_html.append(f'{head}<div style="{font}font-size:13px;padding:4px 2px;">{body}</div>' + ('</div>' if web else ''))
        return tile_rows, "".join(sec_html)

    def only(sel):
        """The digest restricted to one cloud: posts naming it, plus posts that name no cloud (global)."""
        def hit(it):
            return not it.clouds or sel in [x.lower() for x in it.clouds]
        u = {k: [(it, n) for it, n in v if hit(it)] for k, v in updates.items()}
        act = [x for x in active if hit(x)]
        cl = None
        if cloud is not None:
            imp = [(g.split(" · ", 1)[1] if " · " in g else g, n) for g, n in cloud["impacted"]
                   if " · " not in g or g.startswith(sel + " · ")]
            cl = {"impacted": imp, "checked": cloud["checked"]}
        return u, act, cl

    web_css = ""
    mod_radios = "".join(f'<input type="radio" name="mk" id="mk{i}" class="clr"{" checked" if i == 0 else ""}>' for i in range(len(enabled)))
    mod_rules = [f'#mk{i}:checked~.bar td:has(>label[for="mk{i}"]){{border-color:#FFB300!important}}' for i in range(len(enabled))]
    base_css = (".clr{position:absolute;opacity:0;pointer-events:none}.pane,.sec{display:none}"
                ".wrap{display:grid;grid-template-columns:220px minmax(0,1fr);align-items:start}"
                ".bar{position:sticky;top:0;max-height:100vh;overflow:auto;box-sizing:border-box;padding:10px;background:#f7f9fc;"
                "border-right:1px solid #e0e0e0}.content{padding:6px 24px 16px;min-width:0;overflow-x:auto}"
                "@media(max-width:640px){.wrap{display:block}.bar{position:static;max-height:none}}"
                ".clb{display:block;margin:0 0 5px;padding:6px 10px;border:1px solid #90A4AE;border-radius:6px;word-break:break-all;"
                "font:600 12px Segoe UI,Arial,sans-serif;color:#37474F;background:#ffffff;cursor:pointer}.clb:hover{border-color:#0B3D91}")
    if web and multi:
        names = list(clouds)
        radios, labels, bars, bodies, rules = [], [], [], [], []
        for i, nm in enumerate(names):
            u, act, cl = only(cl_all[i])
            tr, sc = view(u, act, cl, [cl_all[i]], f"-c{i}", 0)
            radios.append(f'<input type="radio" name="cl" id="cl{i}" class="clr"{" checked" if i == 0 else ""}>')
            labels.append(f'<label for="cl{i}" class="clb">{html.escape(nm)}</label>')
            bars.append(f'<div class="pane p{i}"><table width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">{tr}</table></div>')
            bodies.append(f'<div class="pane p{i}">{sc}</div>')
            rules.append(f"#cl{i}:checked~.bar .p{i},#cl{i}:checked~.content .p{i}{{display:block}}"
                         f"#cl{i}:checked~.bar label[for=cl{i}]{{background:#0B3D91;color:#ffffff;border-color:#0B3D91;box-shadow:0 0 0 2px #FFB300}}")
            rules += [f"#cl{i}:checked~#mk{m}:checked~.content .p{i} .s-{k}{{display:block}}" for m, k in enumerate(enabled)]
        web_css = base_css + "".join(rules) + "".join(mod_rules)
        web_mid = (f'<div class="wrap">{"".join(radios)}{mod_radios}'
                   f'<div class="bar">'
                   f'<div style="margin-bottom:4px;font:11px Segoe UI,Arial,sans-serif;color:#607D8B;">&#9729; Cloud, then module</div>'
                   f'<div style="margin-bottom:8px;">{"".join(labels)}</div>{"".join(bars)}</div>'
                   f'<div class="content">{"".join(bodies)}</div></div>')
        tile_rows = ""
    else:
        tile_rows, sec_joined = view(updates, active, cloud, cl_all, "", 0)
        if web:
            web_css = base_css + "".join(f"#mk{m}:checked~.content .s-{k}{{display:block}}" for m, k in enumerate(enabled)) + "".join(mod_rules)
            web_mid = (f'<div class="wrap">{mod_radios}<div class="bar">'
                       f'<table width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">{tile_rows}</table></div>'
                       f'<div class="content">{sec_joined}</div></div>')
    mail_mid = ""
    if not web:
        def tile_table(rows):
            return f'<table width="100%" cellpadding="0" cellspacing="0" style="table-layout:fixed;">{rows}</table>'

        def pills(current):
            out = []
            for n, nm in enumerate(clouds):
                on = n == current
                out.append(f'<td bgcolor="{"#1B2A6E" if on else "#ffffff"}" style="padding:7px 16px;border:1px solid '
                           f'{"#1B2A6E" if on else "#D5DAE3"};border-radius:8px;{font}font-size:13px;font-weight:bold;">'
                           f'<a href="#cl{n}" style="color:{"#ffffff" if on else "#37474F"};text-decoration:none;">'
                           f'{html.escape(nm)}</a></td><td width="6">&nbsp;</td>')
            return f'<table cellpadding="0" cellspacing="0"><tr>{"".join(out)}</tr></table>'

        if multi:
            printed.clear()   # the single-cloud pass above already marked posts as printed
            summ, det = [], []
            for i, nm in enumerate(clouds):
                u, act, cl = only(cl_all[i])
                tr, sc = view(u, act, cl, [cl_all[i]], str(i), 0)
                # summary: every cloud's module cards stay visible at the top; a card jumps to its details below
                summ.append(f'<a name="cl{i}" id="cl{i}"></a>'
                            f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:{20 if i else 6}px 0 0;"><tr>'
                            f'<td bgcolor="#37474F" style="padding:7px 12px;border-radius:8px;{font}color:#ffffff;font-size:14px;font-weight:bold;">'
                            f'&#9729; {html.escape(nm)}</td></tr></table><div style="height:6px;"></div>{tile_table(tr)}')
                # details: one block per cloud; its module "Go to top" returns to that cloud's cards, the cloud bar to the very top
                det.append(f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:{30 if i else 24}px 0 0;"><tr>'
                           f'<td bgcolor="#37474F" style="padding:7px 12px;border-radius:8px 0 0 8px;{font}color:#ffffff;font-size:14px;font-weight:bold;">'
                           f'&#9729; {html.escape(nm)} &ndash; details</td>'
                           f'<td bgcolor="#37474F" align="right" style="padding:7px 12px;border-radius:0 8px 8px 0;{font}">'
                           f'<a href="#top" style="background:#ffffff;color:#37474F;font-size:11px;font-weight:bold;{font}text-decoration:none;'
                           f'padding:3px 8px;border:1px solid #ffffff;">&#9650; Go to top</a></td></tr></table>{sc}')
            blocks = summ + det
            body_mail = (f'<div style="{font}font-size:12px;color:#5B6478;margin:6px 0 6px;">Choose a cloud</div>'
                         f'{pills(0)}<div style="height:8px;"></div>' + "".join(blocks))
        else:
            body_mail = tile_table(tile_rows) + sec_joined
        note = (f'<p style="{font}font-size:12px;background:#FFF8E1;border:1px solid #FFB300;padding:8px 12px;margin:0 0 10px;">'
                f'&#128206; For the tabbed view, open the attached file <b>{html.escape(attached)}</b> in your browser.</p>') if False else ""
        mail_mid = f'<tr><td style="padding:4px 20px 12px;">{note}{body_mail}</td></tr>'

    summary = (f"{total} new update{'s' if total != 1 else ''} since the last digest"
               if total else "No new updates since the last digest")
    sig = html.escape(cfg.get("team_signature", ""))
    click_hint = ("Click a module tab to read its updates here." if web else
                  f"Click a card to jump to its details below. The tabbed version is attached as <b>{html.escape(attached)}</b>." if attached else
                  "Select a cloud, then a module, to jump to it.")
    greeting_html = html.escape(cfg.get("mail_greeting") or "Dear {customer} team,").replace("{customer}", html.escape(cust.name))
    intro_html = (html.escape(cfg.get("mail_intro") or "Here is your daily summary from the Zscaler Trust portal for {clouds}. {summary}. {hint}")
                  .replace("{clouds}", f"<b>{html.escape(tlabel)}</b>").replace("{summary}", f"<b>{summary}</b>")
                  .replace("{hint}", click_hint).replace("{customer}", html.escape(cust.name)))
    regards = html.escape(cfg.get("mail_regards") or "Regards,")
    # mail: the summary callout already shows the count and the click hint, so they are left out of the intro text
    intro_mail = re.sub(r"\s*\.\s*\.", ".", re.sub(r"\s{2,}", " ", intro_html.replace(f"<b>{summary}</b>", "").replace(click_hint, ""))).strip()
    n_txt = f"new update{'s' if total != 1 else ''} since the last digest"
    logo_mail = (f'<td align="right" valign="middle" width="170"><table cellpadding="0" cellspacing="0" align="right"><tr>'
                 f'<td bgcolor="#ffffff" style="padding:8px 14px;border-radius:8px;"><img src="{html.escape(logo_src, quote=True)}" alt="" {logo_wh} '
                 f'style="border:0;display:block;"></td></tr></table></td>') if logo_src else ""
    hdr_mail = (f'<table width="100%" cellpadding="0" cellspacing="0"><tr><td valign="middle" style="{font}color:#ffffff;">'
                f'<div style="font-size:26px;font-weight:bold;">{html.escape(cfg.get("mail_title") or "Zscaler Daily Update")}</div>'
                f'<div style="font-size:13px;margin-top:6px;color:#DDE3F5;">{html.escape(cust.name)} &middot; {date_str}</div>'
                f'<div style="font-size:13px;margin-top:2px;color:#DDE3F5;">{html.escape(tlabel)}</div></td>{logo_mail}</tr></table>')
    callout = (f'<table width="100%" cellpadding="0" cellspacing="0" bgcolor="#FFF1E6" style="border-radius:8px;overflow:hidden;"><tr>'
               f'<td width="4" bgcolor="#F26B21" style="font-size:1px;line-height:1px;">&nbsp;</td>'
               f'<td width="64" align="center" style="padding:10px 6px;border:1px solid #F8D5BC;border-right:none;border-left:none;{font}font-size:30px;font-weight:bold;color:#F26B21;">{total}</td>'
               f'<td style="padding:10px 12px;border:1px solid #F8D5BC;border-left:none;{font}font-size:13px;color:#222;">{n_txt}<br>'
               f'<span style="font-size:12px;color:#5B6478;">{click_hint}</span></td></tr></table>')
    if web:
        return f"""<html><head><meta charset="utf-8"><style>html{{scroll-behavior:smooth}}{web_css}</style></head>
<body style="margin:0;padding:0;background:#ffffff;">
<a name="top" id="top"></a>
<div style="background:#ffffff;">
<div style="background:{hdr_bg};{hdr_border}padding:18px 20px;{font}color:{hdr_fg};">
  {hdr}
</div>
<div style="padding:16px 20px 4px;{font}font-size:13px;color:#333;">
  <p style="margin:0 0 8px;">{greeting_html}</p>
  <p style="margin:0 0 10px;">{intro_html}</p>
</div>
{web_mid}
<div style="background:#fafafa;padding:14px 20px;{font}font-size:11px;color:#777;border-top:1px solid #e0e0e0;">
  {regards}<br><b>{sig}</b><br><br>
  Source: trust.zscaler.com/{html.escape(tlabel)}.
  Times shown in {tz.key} with UTC in brackets.
</div>
</div></body></html>"""
    return f"""<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background:#f4f6f8;">
<a name="top" id="top"></a>
<table width="100%" cellpadding="0" cellspacing="0" bgcolor="#f4f6f8"><tr><td align="center" style="padding:16px 8px;">
<table width="760" cellpadding="0" cellspacing="0" bgcolor="#ffffff" style="max-width:760px;border:1px solid #e0e0e0;border-radius:14px;overflow:hidden;">
<tr><td bgcolor="#1B2A6E" style="border-bottom:4px solid #F26B21;padding:22px 24px;{font}color:#ffffff;">
  {hdr_mail}
</td></tr>
<tr><td style="padding:18px 24px 6px;{font}font-size:14px;color:#222;">
  <p style="margin:0 0 10px;">{greeting_html} {intro_mail}</p>
  {callout}
</td></tr>
{mail_mid}
<tr><td bgcolor="#fafafa" style="padding:14px 20px;{font}font-size:11px;color:#777;border-top:1px solid #e0e0e0;">
  {regards}<br><b>{sig}</b><br><br>
  Source: Zscaler Trust portal.
  Times shown in {tz.key} with UTC in brackets. This is an automated digest; reply to this mail for questions.
</td></tr>
</table></td></tr></table></body></html>"""


# --------------------------------------------------------------------------- #
# Outlook
# --------------------------------------------------------------------------- #
class Outlook:
    def __init__(self, from_account: str = ""):
        import win32com.client  # pywin32

        self.app = win32com.client.Dispatch("Outlook.Application")
        self.account = None
        if from_account:
            for acc in self.app.Session.Accounts:
                if acc.SmtpAddress.lower() == from_account.lower() or acc.DisplayName.lower() == from_account.lower():
                    self.account = acc
                    break
            if self.account is None:
                raise RuntimeError(f"Outlook account '{from_account}' not found")

    def deliver(self, to: list[str], cc: list[str], subject: str, html_body: str, mode: str) -> None:
        mail = self.app.CreateItem(0)  # olMailItem
        if self.account is not None:
            mail._oleobj_.Invoke(*(64209, 0, 8, 0, self.account))  # SendUsingAccount
        mail.To = "; ".join(to)
        if cc:
            mail.CC = "; ".join(cc)
        mail.Subject = subject
        mail.HTMLBody = html_body
        if mode == "send":
            mail.Send()
        else:
            mail.Save()


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Send Zscaler Trust daily digests via Outlook")
    ap.add_argument("--config", default=str(BASE / "config.json"))
    ap.add_argument("--dry-run", action="store_true", help="write HTML previews only; no mail, no state change")
    ap.add_argument("--mode", choices=["send", "draft"], help="override config send_mode")
    ap.add_argument("--customer", action="append", help="only process this customer (repeatable)")
    ap.add_argument("--test-to", help="send every digest to this address instead of the stakeholders")
    args = ap.parse_args()

    (BASE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(BASE / "logs" / "digest.log", encoding="utf-8"),
                  logging.StreamHandler(sys.stdout)])

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg.get("display_timezone", "UTC"))
    mode = args.mode or cfg.get("send_mode", "draft")
    test_to = args.test_to or cfg.get("test_recipient") or ""
    enabled = [k for k in SECTIONS if cfg.get("sections", {}).get(k, True)]
    now = datetime.now(timezone.utc)
    state_path = BASE / "state" / "state.json"
    state = load_state(state_path)

    xlsx = Path(cfg["customers_excel"])
    customers = load_customers(xlsx if xlsx.is_absolute() else BASE / xlsx, cfg.get("customers_sheet"))
    if args.customer:
        wanted = {c.lower() for c in args.customer}
        customers = [c for c in customers if c.name.lower() in wanted]
    log.info("Run start: %d customer(s), mode=%s%s%s", len(customers), mode,
             " DRY-RUN" if args.dry_run else "", f" test_to={test_to}" if test_to else "")
    if not customers:
        log.error("No customers to process")
        return 1

    # ---- collect once, reuse per tenant ----
    cloud_map = fetch_cloud_map()
    rss = fetch_rss_items() if {"maintenance", "incidents", "advisories"} & set(enabled) else []
    global_notes = []
    if "url_categories" in enabled:
        global_notes += fetch_notifications("url_change_notification", "url_categories")
    if "privacy" in enabled:
        global_notes += fetch_notifications("sub_processor", "privacy")
    per_tenant: dict[str, dict] = {}
    for tenant in sorted({c.tenant for c in customers}):
        machine = cloud_map.get(tenant)
        if not machine:
            log.error("Tenant %s not found on trust.zscaler.com (known: %s)", tenant, ", ".join(cloud_map))
        apps, cloud = [], None
        if machine and "cloud_apps" in enabled:
            apps = fetch_notifications("cloud_app", "cloud_apps", machine, tenant)
        if machine and "cloud_status" in enabled:
            try:
                cloud = fetch_cloud_status(machine)
            except Exception as e:  # noqa: BLE001
                log.error("Cloud status for %s failed: %s", tenant, e)
        items = [i for i in rss if i.applies_to(tenant) and i.section in enabled] + \
                [i for i in global_notes if i.section in enabled] + apps
        per_tenant[tenant] = {"items": items, "cloud": cloud}
        log.info("Tenant %s: %d items collected", tenant, len(items))

    outlook = None
    if not args.dry_run:
        outlook = Outlook(cfg.get("send_from_account", ""))
    preview_dir = BASE / "previews" / now.astimezone(tz).strftime("%Y-%m-%d")
    failures = 0

    for cust in customers:
        try:
            data = per_tenant.get(cust.tenant)
            if data is None:
                continue
            cstate = state["customers"].get(cust.name)
            picked, seen = select_updates(data["items"], cstate, int(cfg.get("first_run_lookback_hours", 24)), now)
            updates: dict[str, list] = {}
            for it, note in sorted(picked, key=lambda p: p[0].published or now, reverse=True):
                updates.setdefault(it.section, []).append((it, note))
            # Zscaler leaves some old posts as "Upcoming"; only show ones not yet finished.
            fresh_after = now - timedelta(hours=12)
            active = sorted(
                (i for i in data["items"] if i.section in ("maintenance", "incidents")
                 and i.status.lower() in ACTIVE_STATUSES
                 and (i.end or i.start or i.published or now) >= fresh_after),
                key=lambda i: i.start or i.published or now)
            total = len(picked)

            # Cloud status counts as an update only when the impacted set changes.
            prev_imp = sorted(tuple(x) for x in (cstate or {}).get("cloud_impacted", []))
            cur_imp = prev_imp if data["cloud"] is None else sorted(tuple(x) for x in data["cloud"]["impacted"])
            cloud_changed = cur_imp != prev_imp
            new_entry = {"seen": seen, "last_run": now.isoformat(),
                         "cloud_impacted": [list(x) for x in cur_imp]}
            if cstate and cstate.get("last_sent"):
                new_entry["last_sent"] = cstate["last_sent"]

            if not total and not cloud_changed and not cfg.get("send_if_no_updates", False):
                log.info("%s: no updates, nothing sent", cust.name)
                if not args.dry_run and not test_to:
                    state["customers"][cust.name] = new_entry
                continue

            body = render_digest(cust, now, tz, updates, active, data["cloud"], enabled, cfg)
            day = now.astimezone(tz).strftime("%d %b %Y")
            subject = (f"{cfg.get('subject_prefix', 'Zscaler Daily Update')} | {cust.name} | {cust.tenant} | {day}"
                       f" | {total} update{'s' if total != 1 else ''}")
            if data["cloud"] and data["cloud"]["impacted"]:
                subject = "[ACTION] " + subject

            if args.dry_run:
                preview_dir.mkdir(parents=True, exist_ok=True)
                fn = preview_dir / (re.sub(r"[^\w.-]+", "_", cust.name) + ".html")
                fn.write_text(body, encoding="utf-8")
                log.info("%s: %d update(s) -> preview %s", cust.name, total, fn)
                continue

            to = [test_to] if test_to else cust.emails
            cc = [] if test_to else list(cfg.get("cc", []))
            outlook.deliver(to, cc, subject, body, mode)
            log.info("%s: %s to %s (%d updates)", cust.name, "sent" if mode == "send" else "drafted",
                     "; ".join(to), total)
            # Test sends must not consume updates for the real stakeholders.
            if not test_to:
                new_entry["last_sent"] = now.isoformat()
                state["customers"][cust.name] = new_entry
                save_state(state_path, state)
        except Exception:  # noqa: BLE001
            failures += 1
            log.exception("%s: failed", cust.name)

    if not args.dry_run:
        save_state(state_path, state)
    log.info("Run end: %d failure(s)", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

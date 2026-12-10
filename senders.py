"""Mail senders. Same interface: send(to, cc, subject, html, mode) -> None, raises on failure.

OutlookSender runs every COM call on ONE dedicated thread (COM needs CoInitialize per thread and
Outlook is not thread safe). SmtpSender is the drop-in for a hosted deployment.
"""

from __future__ import annotations

import os
import queue
import re
import smtplib
import ssl
import tempfile
import threading
from concurrent.futures import Future
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


class OutlookSender:
    name = "outlook"

    def __init__(self, from_account: str = ""):
        self.from_account = from_account
        self._q: queue.Queue = queue.Queue()
        self._t = threading.Thread(target=self._worker, name="outlook-sender", daemon=True)
        self._t.start()

    def _worker(self) -> None:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        app = None
        account = None
        while True:
            fut, args = self._q.get()
            try:
                if app is None:
                    app = win32com.client.Dispatch("Outlook.Application")
                    if self.from_account:
                        for acc in app.Session.Accounts:
                            if self.from_account.lower() in (acc.SmtpAddress.lower(), acc.DisplayName.lower()):
                                account = acc
                                break
                        else:
                            raise RuntimeError(f"Outlook account '{self.from_account}' not found")
                to, cc, subject, html_body, mode, images, files = args
                mail = app.CreateItem(0)
                if account is not None:
                    mail._oleobj_.Invoke(*(64209, 0, 8, 0, account))  # SendUsingAccount
                mail.To = "; ".join(to)
                if cc:
                    mail.CC = "; ".join(cc)
                mail.Subject = subject
                mail.HTMLBody = html_body
                for cid, (data, mime) in (images or {}).items():
                    path = os.path.join(tempfile.gettempdir(), f"zsdigest_{cid}." + mime.split("/")[-1].replace("jpeg", "jpg"))
                    with open(path, "wb") as fh:
                        fh.write(data)
                    att = mail.Attachments.Add(path)
                    att.PropertyAccessor.SetProperty("http://schemas.microsoft.com/mapi/proptag/0x3712001F", cid)
                    att.PropertyAccessor.SetProperty("http://schemas.microsoft.com/mapi/proptag/0x7FFE000B", True)  # hidden attachment
                for fname, data in (files or {}).items():
                    path = os.path.join(tempfile.mkdtemp(prefix="zsdigest_"), os.path.basename(fname))
                    with open(path, "wb") as fh:
                        fh.write(data)
                    mail.Attachments.Add(path)
                mail.Send() if mode == "send" else mail.Save()
                fut.set_result(None)
            except Exception as e:  # noqa: BLE001
                app = None  # re-dispatch next time (Outlook may have been closed)
                fut.set_exception(e)

    def send(self, to: list[str], cc: list[str], subject: str, html_body: str, mode: str = "send",
             images: dict | None = None, files: dict | None = None) -> None:
        """files: {filename: bytes} attached to the mail. images: {content_id: (bytes, mime)} referenced in the html as src="cid:content_id"."""
        fut: Future = Future()
        self._q.put((fut, (to, cc, subject, html_body, mode, images, files)))
        fut.result(timeout=180)


class SmtpSender:
    name = "smtp"

    def __init__(self, host: str, port: int, security: str, user: str, password: str, from_addr: str):
        if not host or not from_addr:
            raise RuntimeError("SMTP host and from address are required")
        self.host, self.port, self.security = host, port, security
        self.user, self.password, self.from_addr = user, password, from_addr

    def send(self, to: list[str], cc: list[str], subject: str, html_body: str, mode: str = "send",
             images: dict | None = None, files: dict | None = None) -> None:
        if mode != "send":
            raise RuntimeError("SMTP backend cannot save drafts; use send mode")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.from_addr, ", ".join(to), subject
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
        text = re.sub(r"\s+", " ", re.sub(r"(?is)<(style|script).*?</\1>|<[^>]+>", " ", html_body)).strip()
        msg.set_content(text)
        msg.add_alternative(html_body, subtype="html")
        for cid, (data, mime) in (images or {}).items():
            maintype, subtype = mime.split("/")
            msg.get_payload()[1].add_related(data, maintype, subtype, cid=f"<{cid}>")
        for fname, data in (files or {}).items():
            msg.add_attachment(data, maintype="text", subtype="html", filename=fname)
        ctx = ssl.create_default_context()
        if self.security == "ssl":
            s = smtplib.SMTP_SSL(self.host, self.port, context=ctx, timeout=60)
        else:
            s = smtplib.SMTP(self.host, self.port, timeout=60)
        with s:
            if self.security == "starttls":
                s.starttls(context=ctx)
            if self.user:
                s.login(self.user, self.password)
            s.send_message(msg, to_addrs=list(dict.fromkeys(to + cc)))


class GraphSender:
    """Microsoft 365 over HTTPS (Graph sendMail, app-only OAuth). No user password, no MFA prompt."""
    name = "graph"

    def __init__(self, tenant: str, client_id: str, secret: str, sender: str):
        if not (tenant and client_id and secret and sender):
            raise RuntimeError("Graph needs tenant ID, client ID, client secret and sender mailbox")
        self.tenant, self.client_id, self.secret, self.sender = tenant, client_id, secret, sender
        self._tok, self._exp = "", 0.0

    def _token(self) -> str:
        import time
        import httpx
        if self._tok and time.time() < self._exp - 60:
            return self._tok
        r = httpx.post(f"https://login.microsoftonline.com/{self.tenant}/oauth2/v2.0/token", timeout=30, data={
            "client_id": self.client_id, "client_secret": self.secret,
            "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"})
        if r.status_code != 200:
            try:
                msg = r.json().get("error_description", r.text)
            except Exception:  # noqa: BLE001
                msg = r.text
            raise RuntimeError(f"Graph sign-in failed ({r.status_code}): {msg.splitlines()[0][:300]}")
        j = r.json()
        self._tok, self._exp = j["access_token"], time.time() + int(j.get("expires_in", 3600))
        return self._tok

    def send(self, to: list[str], cc: list[str], subject: str, html_body: str, mode: str = "send",
             images: dict | None = None, files: dict | None = None) -> None:
        import base64
        import httpx
        if mode != "send":
            raise RuntimeError("Graph backend cannot save drafts; use send mode")
        atts = []
        for cid, (data, mime) in (images or {}).items():
            atts.append({"@odata.type": "#microsoft.graph.fileAttachment", "name": f"{cid}.{mime.split('/')[-1]}",
                         "contentType": mime, "contentBytes": base64.b64encode(data).decode(),
                         "isInline": True, "contentId": cid})
        for fname, data in (files or {}).items():
            atts.append({"@odata.type": "#microsoft.graph.fileAttachment", "name": fname, "contentType": "text/html",
                         "contentBytes": base64.b64encode(data).decode()})
        rcpt = lambda xs: [{"emailAddress": {"address": a}} for a in xs]  # noqa: E731
        msg = {"subject": subject, "body": {"contentType": "HTML", "content": html_body},
               "toRecipients": rcpt(to), "ccRecipients": rcpt(cc), "attachments": atts}
        r = httpx.post(f"https://graph.microsoft.com/v1.0/users/{self.sender}/sendMail", timeout=120,
                       headers={"Authorization": f"Bearer {self._token()}"},
                       json={"message": msg, "saveToSentItems": True})
        if r.status_code != 202:
            try:
                e = r.json()["error"]; detail = f"{e.get('code')}: {e.get('message')}"
            except Exception:  # noqa: BLE001
                detail = r.text[:300]
            raise RuntimeError(f"Graph sendMail failed ({r.status_code}): {detail}")


_outlook: OutlookSender | None = None
_outlook_account = ""


def make_sender(settings: dict[str, str]):
    global _outlook, _outlook_account
    if settings.get("backend") == "graph":
        return GraphSender(settings.get("graph_tenant_id", ""), settings.get("graph_client_id", ""),
                           settings.get("graph_client_secret", ""), settings.get("graph_sender", ""))
    if settings.get("backend") == "smtp":
        return SmtpSender(settings["smtp_host"], int(settings.get("smtp_port") or 587), settings.get("smtp_security", "starttls"),
                          settings.get("smtp_user", ""), settings.get("smtp_password", ""), settings.get("smtp_from", ""))
    acct = settings.get("send_from_account", "")
    if _outlook is None or acct != _outlook_account:
        _outlook, _outlook_account = OutlookSender(acct), acct
    return _outlook

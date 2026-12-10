"""Turn raw sender errors into a plain cause and fix. friendly(e) keeps the original text at the end."""

from __future__ import annotations

import re

# (regex on the raw error text, cause and what to do). First match wins.
_RULES: list[tuple[str, str]] = [
    (r"AADSTS7000215", "Microsoft rejected the client secret. Copy the secret VALUE (not the Secret ID) from Entra > App registrations > Certificates & secrets and save it in Settings."),
    (r"AADSTS7000222", "The Microsoft 365 client secret has expired. Create a new secret in Entra > Certificates & secrets, then enter it and its expiry date in Settings."),
    (r"AADSTS700016|AADSTS700027", "Microsoft does not know this Client ID in this tenant. Check Tenant ID and Client ID in Settings against the app registration Overview page."),
    (r"AADSTS90002|AADSTS900023|AADSTS50034|tenant .* not found", "Tenant ID is wrong. Use the Directory (tenant) ID from the app registration Overview page."),
    (r"AADSTS65001|AADSTS500011", "Admin consent is missing. In Entra > API permissions grant admin consent for Mail.Send."),
    (r"AADSTS53003|AADSTS530\d+|ConditionalAccess", "A Conditional Access policy blocked the sign-in. Ask the Microsoft 365 admin to exclude this app or allow the server's IP."),
    (r"ErrorAccessDenied|Access is denied|Forbidden|\(403\)", "Microsoft refused to send as this mailbox. Check that Mail.Send has admin consent, and that the application access policy (if set) includes this mailbox. A new policy can take 30 minutes."),
    (r"ErrorInvalidUser|MailboxNotEnabledForRESTAPI|MailboxNotFound|ResourceNotFound|\(404\)|inactive, soft-deleted", "The sender mailbox was not found. Check the Send as address, that it is a real Exchange Online mailbox (licensed user or shared mailbox), and wait 15 minutes if it is new."),
    (r"InvalidAuthenticationToken|\(401\)", "Microsoft did not accept the sign-in token. Check Tenant ID, Client ID and secret in Settings."),
    (r"ErrorQuotaExceeded|ErrorSendQuotaExceeded|ErrorMessageSizeExceeded|\(413\)", "Microsoft refused the message because of a size or sending limit. Try again later or reduce the content."),
    (r"\(429\)|TooManyRequests|ApplicationThrottled", "Microsoft is throttling sends. The tool already retried. Try again in a few minutes."),
    (r"\(50[0234]\)|ServiceUnavailable|MailboxConcurrency", "Microsoft 365 had a temporary problem. The tool already retried. Try again in a few minutes."),
    (r"5\.7\.139", "Microsoft blocked the password login (security defaults, Conditional Access, MFA or SMTP AUTH off). Use the Microsoft 365 Graph API backend, or ask the admin to allow SMTP AUTH for this mailbox."),
    (r"5\.7\.3\b|535.*Authentication unsuccessful|535 5\.7\.8|Username and Password not accepted|BadCredentials", "The mail server rejected the user name or password. Check them in Settings. Gmail needs an app password."),
    (r"5\.7\.60|SendAsDenied|not allowed to send as|Sender address rejected", "The server does not allow sending from this From address. Use the same address as the SMTP user, or an address the mailbox may send as."),
    (r"5\.7\.1\b.*(relay|Relay)|Relay access denied|5\.7\.54", "The mail server refused to relay. The sending IP or account is not allowed to send to this address."),
    (r"5\.7\.64|TenantAttribution", "The connector does not trust this server's IP. Check the connector's IP list in Exchange admin center."),
    (r"SMTPRecipientsRefused|User unknown|550 5\.1\.1|Recipient address rejected", "A recipient address was refused. Check the stakeholder addresses on this customer."),
    (r"CERTIFICATE_VERIFY_FAILED|SSLError|WRONG_VERSION_NUMBER", "The secure connection failed. Check the SMTP port and security setting (587 with starttls, or 465 with ssl)."),
    (r"timed out|TimeoutError|ConnectTimeout|ReadTimeout", "The mail service did not answer in time. Check that this server can reach it (firewall, proxy) and try again."),
    (r"Connection refused|Errno 111|WinError 10061|Name or service not known|getaddrinfo failed|Errno 11001|ConnectError|Network is unreachable", "Could not connect to the mail service. Check the host name, the port, and that the firewall allows outbound traffic."),
    (r"SMTPServerDisconnected|Connection unexpectedly closed", "The mail server closed the connection. Check host, port and security setting, then try again."),
    (r"pywintypes|com_error|Outlook\.Application|Operation unavailable|RPC server", "Classic Outlook is not available. Start Outlook on this PC, sign in, and try again, or switch the backend in Settings."),
]


def friendly(e: BaseException | str, limit: int = 300) -> str:
    raw = " ".join(str(e).split())
    for pat, msg in _RULES:
        if re.search(pat, raw, re.I):
            return f"{msg} [Details: {raw[:limit]}]"
    return raw[:limit * 2] or e.__class__.__name__

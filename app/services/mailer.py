"""Send personal emails from Stijn's own mailbox (Hostnet), not through an email platform.

SMTP sends the message; IMAP then files a copy in the mailbox's Sent folder, so booking emails
show up in Stijn's sent mail like any email he writes himself. Env:
  MAILBOX_USER       stijn@sparksmetrics.com
  MAILBOX_PASSWORD   mailbox password (same for SMTP and IMAP)
  MAILBOX_SMTP_HOST  default smtp.hostnet.nl (port 587, STARTTLS)
  MAILBOX_IMAP_HOST  default imap.hostnet.nl
  MAILBOX_FROM_NAME  default "Stijn Wollerich"
  MAILBOX_TRANSPORT  "smtp" (default) or "brevo"

DigitalOcean blocks outgoing SMTP ports on droplets until support lifts it. Until then set
MAILBOX_TRANSPORT=brevo: the same email goes out through Brevo's API as stijn@sparksmetrics.com,
plain text only (no open pixel, no rewritten links), and the copy still lands in Sent over IMAP.
If SMTP fails for any reason, Brevo is tried as a fallback when BREVO_API_KEY is set.
"""
from __future__ import annotations

import base64
import imaplib
import logging
import os
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

log = logging.getLogger(__name__)


def _cfg(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def configured() -> bool:
    return bool(_cfg("MAILBOX_USER") and _cfg("MAILBOX_PASSWORD"))


def _sent_folder(imap: imaplib.IMAP4_SSL) -> str:
    """Find the folder flagged \\Sent; fall back to common Hostnet names."""
    try:
        typ, boxes = imap.list()
        if typ == "OK":
            for raw in boxes or []:
                line = raw.decode(errors="replace")
                if "\\Sent" in line:
                    name = line.rsplit(' "', 1)[-1].rstrip('"') if ' "' in line else line.split()[-1]
                    return name.strip('"')
            names = [b.decode(errors="replace").rsplit(" ", 1)[-1].strip('"') for b in boxes or []]
            for cand in ("INBOX/Sent", "INBOX.Sent", "Sent", "Sent Items", "Verzonden items"):
                if cand in names:
                    return cand
    except Exception:
        pass
    return "INBOX/Sent"


def send_personal_email(
    *,
    to_email: str,
    to_name: str = "",
    subject: str,
    text: str,
    html: str | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
) -> bool:
    """Send from Stijn's mailbox and file a copy in Sent. Returns True when sent. Never raises."""
    if not configured():
        log.warning("mailer: MAILBOX_USER/MAILBOX_PASSWORD not set, email to %s not sent", to_email)
        return False
    user = _cfg("MAILBOX_USER")
    msg = EmailMessage()
    msg["From"] = formataddr((_cfg("MAILBOX_FROM_NAME", "Stijn Wollerich"), user))
    msg["To"] = formataddr((to_name, to_email)) if to_name else to_email
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=user.split("@")[-1])
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    for filename, mime, data in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)
    sent = False
    if _cfg("MAILBOX_TRANSPORT", "smtp").lower() != "brevo":
        try:
            with smtplib.SMTP(_cfg("MAILBOX_SMTP_HOST", "smtp.hostnet.nl"), int(_cfg("MAILBOX_SMTP_PORT", "587")), timeout=20) as smtp:
                smtp.starttls(context=ssl.create_default_context())
                smtp.login(user, _cfg("MAILBOX_PASSWORD"))
                smtp.send_message(msg)
            sent = True
        except Exception as e:
            log.error("mailer: SMTP send to %s failed: %s", to_email, e)
    if not sent:
        sent = _send_via_brevo(user, to_email, to_name, subject, text, attachments)
    if not sent:
        return False
    try:
        imap = imaplib.IMAP4_SSL(_cfg("MAILBOX_IMAP_HOST", "imap.hostnet.nl"), timeout=20)
        imap.login(user, _cfg("MAILBOX_PASSWORD"))
        imap.append(_sent_folder(imap), "\\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        imap.logout()
    except Exception as e:  # the email went out; only the Sent copy failed
        log.warning("mailer: copy to Sent failed for %s: %s", to_email, e)
    return True


def _send_via_brevo(user: str, to_email: str, to_name: str, subject: str, text: str, attachments) -> bool:
    """Brevo transactional API, plain text only so it reads (and tracks) like a normal email."""
    key = _cfg("BREVO_API_KEY")
    if not key:
        return False
    import requests

    payload = {
        "sender": {"name": _cfg("MAILBOX_FROM_NAME", "Stijn Wollerich"), "email": user},
        "to": [{"email": to_email, **({"name": to_name} if to_name else {})}],
        "replyTo": {"email": user},
        "subject": subject,
        "textContent": text,
    }
    if attachments:
        payload["attachment"] = [{"name": fn, "content": base64.b64encode(data).decode()} for fn, _mime, data in attachments]
    try:
        r = requests.post("https://api.brevo.com/v3/smtp/email", headers={"api-key": key, "Content-Type": "application/json"}, json=payload, timeout=30)
        if r.status_code >= 400:
            log.error("mailer: Brevo send to %s failed: %s %s", to_email, r.status_code, r.text[:300])
            return False
        return True
    except Exception as e:
        log.error("mailer: Brevo send to %s failed: %s", to_email, e)
        return False

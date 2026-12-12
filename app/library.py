"""The free Sparksmetrics Library: one login (by email link) that unlocks the Winners Library
(/ab-tests) and the scorecards / prompt packs on every video page.

No passwords and no database: the login link is a signed token (valid 3 days), and a member is a
signed cookie (valid a year). Both are signed with SECRET_KEY, so nobody can forge them. The email
address is the lead: every login request goes to Spark as submission_type "library".
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from flask import current_app, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

COOKIE = "sm_member"
COOKIE_DAYS = 365
LINK_SECONDS = 3 * 24 * 3600
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _signer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=salt)


def login_token(email: str, fname: str, next_path: str) -> str:
    return _signer("library-login").dumps({"e": email, "f": fname, "n": next_path})


def read_login_token(token: str) -> dict | None:
    try:
        return _signer("library-login").loads(token, max_age=LINK_SECONDS)
    except (BadSignature, SignatureExpired):
        return None


def member_cookie_value(email: str, fname: str) -> str:
    return _signer("library-member").dumps({"e": email, "f": fname})


def current_member() -> dict | None:
    """{"email", "fname"} for a logged-in visitor, else None."""
    raw = request.cookies.get(COOKIE)
    if not raw:
        return None
    try:
        data = _signer("library-member").loads(raw, max_age=COOKIE_DAYS * 24 * 3600)
    except (BadSignature, SignatureExpired):
        return None
    return {"email": data.get("e", ""), "fname": data.get("f", "")}


def safe_next(path: str | None, default: str = "/ab-tests") -> str:
    """Only same-site paths, so the login link can't send people elsewhere."""
    path = (path or "").strip()
    p = urlparse(path)
    if not path.startswith("/") or path.startswith("//") or p.scheme or p.netloc:
        return default
    return path


def send_login_email(email: str, fname: str, link: str) -> bool:
    """Plain-text login email from stijn@ through Brevo (no copy in Stijn's Sent folder)."""
    from app.services.mailer import _cfg, _send_via_brevo

    hi = f"Hi {fname}," if fname else "Hi,"
    text = (
        f"{hi}\n\n"
        "Here's your link to the Sparksmetrics Library:\n\n"
        f"{link}\n\n"
        "It logs you in on this device for a year and works for 3 days. Inside: every winning A/B test we can "
        "publish (before/after, the lift, why it worked) and the scorecard or prompt pack from each video.\n\n"
        "Questions about your own store? Just reply to this email.\n\n"
        "Stijn"
    )
    subject = "Your Sparksmetrics Library login"
    if _send_via_brevo(_cfg("MAILBOX_USER", "stijn@sparksmetrics.com"), email, fname, subject, text, None):
        return True
    from app.services.mailer import send_personal_email

    return send_personal_email(to_email=email, to_name=fname, subject=subject, text=text)

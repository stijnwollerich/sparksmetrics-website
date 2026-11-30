"""Personal booking emails (confirmation, reminders, moved). Written like Stijn's own short emails:
plain text first, a bare HTML copy so links are clickable, no branding or buttons."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from app.services import mailer

SIGN_OFF_TEXT = "Stijn\n\nStijn Wollerich\nSparksmetrics"


def _first_name(name: str) -> str:
    n = (name or "").strip().split(" ")[0]
    return n[:1].upper() + n[1:] if n else "there"


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz or "Europe/Amsterdam")
    except Exception:
        return ZoneInfo("Europe/Amsterdam")


def _uses_12h(tz: str) -> bool:
    return (tz or "").startswith(("America/", "US/", "Canada/", "Australia/", "Pacific/Auckland", "Asia/Manila", "Asia/Kolkata"))


def _clock(dt: datetime, tz: str) -> str:
    local = dt.astimezone(_zone(tz))
    if _uses_12h(tz):
        return local.strftime("%I:%M %p").lstrip("0")
    return local.strftime("%H:%M")


def _day(dt: datetime, tz: str) -> str:
    local = dt.astimezone(_zone(tz))
    return f"{local.strftime('%A')} {local.day} {local.strftime('%B')}"


def _tz_label(tz: str) -> str:
    city = (tz or "Europe/Amsterdam").split("/")[-1].replace("_", " ")
    return f"{city} time"


def when_text(dt: datetime, tz: str) -> str:
    """'Tuesday 1 December at 3:00 PM (New York time)'"""
    return f"{_day(dt, tz)} at {_clock(dt, tz)} ({_tz_label(tz)})"


def _html(paragraphs: list[str]) -> str:
    body = "".join(f"<p style=\"margin:0 0 14px\">{p}</p>" for p in paragraphs)
    return (
        "<div style=\"font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#222\">"
        f"{body}<p style=\"margin:0\">Stijn</p>"
        "<p style=\"margin:14px 0 0;color:#777;font-size:13px\">Stijn Wollerich<br>Sparksmetrics</p></div>"
    )


def _link(url: str, label: str | None = None) -> str:
    return f"<a href=\"{escape(url)}\">{escape(label or url)}</a>"


def ics_file(*, event_id: str, start: datetime, minutes: int, title: str, meet_link: str | None, manage_url: str) -> bytes:
    fmt = "%Y%m%dT%H%M%SZ"
    s = start.astimezone(timezone.utc)
    e = s + timedelta(minutes=minutes)
    desc = (f"Join: {meet_link}\\n" if meet_link else "") + f"Reschedule or cancel: {manage_url}"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Sparksmetrics//Booking//EN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{event_id}@sparksmetrics.com",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime(fmt)}",
        f"DTSTART:{s.strftime(fmt)}", f"DTEND:{e.strftime(fmt)}",
        f"SUMMARY:{title}",
        f"LOCATION:{meet_link or 'Google Meet'}",
        f"DESCRIPTION:{desc}",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode()


def _site_label(url: str) -> str:
    u = (url or "").strip()
    for pre in ("https://", "http://", "www."):
        if u.startswith(pre):
            u = u[len(pre):]
    return u.rstrip("/")


def _type_line(b: dict) -> str:
    """One line that fits why this person booked. Only says what we can stand behind."""
    t = b.get("type") or "call"
    site = _site_label(b.get("website", ""))
    if t == "walkthrough":
        page = f"for {site} " if site else ""
        return f"On the call I'll walk you through the redesign of your product page {page}and why each change should sell more. Nothing to prepare, just bring your questions."
    if t == "audit":
        return f"Before we talk I'll go through {site or 'your store'}, so we can spend the 30 minutes on what I find and what to fix first."
    if t == "strategy":
        return "I'll have your answers in front of me, so we can skip the intro questions and go straight to your store."
    return "If there's anything specific you'd like to cover, just reply to this email."


def _what(t: str) -> str:
    return {"walkthrough": "your redesign walkthrough", "audit": "your audit call"}.get(t, "a call")


def send_confirmation(b: dict) -> bool:
    """b: name, email, start (aware dt), tz, type, meet_link, manage_url, event_id, duration."""
    first, tz, start = _first_name(b["name"]), b.get("tz") or "Europe/Amsterdam", b["start"]
    when = when_text(start, tz)
    what = _what(b.get("type") or "call")
    meet = b.get("meet_link")
    subject = f"Our call on {_day(start, tz)}, {_clock(start, tz)}"
    text = "\n\n".join(filter(None, [
        f"Hi {first},",
        f"Thanks for booking {what}. We're set for {when}.",
        f"Here's the link to join: {meet}" if meet else "I'll send the call link before we talk.",
        _type_line(b),
        "The calendar invite is attached, so you can add it to any calendar.",
        f"If the time doesn't work any more, you can move or cancel it here: {b['manage_url']}",
        "Talk soon,",
    ])) + "\n" + SIGN_OFF_TEXT
    html = _html([
        f"Hi {escape(first)},",
        f"Thanks for booking {what}. We're set for <b>{escape(when)}</b>.",
        f"Here's the link to join: {_link(meet)}" if meet else "I'll send the call link before we talk.",
        escape(_type_line(b)),
        "The calendar invite is attached, so you can add it to any calendar.",
        f"If the time doesn't work any more, you can {_link(b['manage_url'], 'move or cancel it here')}.",
        "Talk soon,",
    ])
    ics = ics_file(
        event_id=b.get("event_id") or "booking", start=start, minutes=b.get("duration", 30),
        title="Call with Stijn Wollerich (Sparksmetrics)", meet_link=meet, manage_url=b["manage_url"],
    )
    return mailer.send_personal_email(
        to_email=b["email"], to_name=b["name"], subject=subject, text=text, html=html,
        attachments=[("invite.ics", "text/calendar", ics)],
    )


def send_moved(b: dict) -> bool:
    first, tz, start = _first_name(b["name"]), b.get("tz") or "Europe/Amsterdam", b["start"]
    when = when_text(start, tz)
    meet = b.get("meet_link")
    text = "\n\n".join(filter(None, [
        f"Hi {first},",
        f"Got it, our call is moved to {when}.",
        f"Same link to join: {meet}" if meet else None,
        f"Need to change it again? {b['manage_url']}",
        "See you then,",
    ])) + "\n" + SIGN_OFF_TEXT
    html = _html(list(filter(None, [
        f"Hi {escape(first)},",
        f"Got it, our call is moved to <b>{escape(when)}</b>.",
        f"Same link to join: {_link(meet)}" if meet else None,
        f"Need to change it again? {_link(b['manage_url'], 'Move or cancel it here')}.",
        "See you then,",
    ])))
    return mailer.send_personal_email(to_email=b["email"], to_name=b["name"], subject=f"Moved: our call on {_day(start, tz)}, {_clock(start, tz)}", text=text, html=html)


def send_reminder(b: dict, which: str) -> bool:
    """which: 'rem24' (day before) or 'rem1' (an hour before)."""
    first, tz, start = _first_name(b["name"]), b.get("tz") or "Europe/Amsterdam", b["start"]
    meet = b.get("meet_link")
    manage = b.get("manage_url")
    if which == "rem24":
        subject = f"Tomorrow at {_clock(start, tz)}: our call"
        lines_text = [
            f"Hi {first},",
            f"Quick reminder that we're talking tomorrow, {when_text(start, tz)}.",
            f"Here's the link to join: {meet}" if meet else None,
            f"Something came up? You can move it here: {manage}" if manage else None,
            "See you then,",
        ]
        lines_html = [
            f"Hi {escape(first)},",
            f"Quick reminder that we're talking tomorrow, <b>{escape(when_text(start, tz))}</b>.",
            f"Here's the link to join: {_link(meet)}" if meet else None,
            f"Something came up? You can {_link(manage, 'move it here')}." if manage else None,
            "See you then,",
        ]
    else:
        subject = "See you in an hour"
        lines_text = [
            f"Hi {first},",
            f"We're on in an hour, at {_clock(start, tz)} ({_tz_label(tz)}).",
            f"Here's the link: {meet}" if meet else None,
            "Talk soon,",
        ]
        lines_html = [
            f"Hi {escape(first)},",
            f"We're on in an hour, at <b>{escape(_clock(start, tz))}</b> ({escape(_tz_label(tz))}).",
            f"Here's the link: {_link(meet)}" if meet else None,
            "Talk soon,",
        ]
    text = "\n\n".join(filter(None, lines_text)) + "\n" + SIGN_OFF_TEXT
    return mailer.send_personal_email(to_email=b["email"], to_name=b["name"], subject=subject, text=text, html=_html(list(filter(None, lines_html))))

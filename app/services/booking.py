"""Own booking system (replaces Calendly): availability from Google Calendar, events with Meet links.

Opening hours, call types and the calendars that block time live here. Google access is an
OAuth refresh token for stijn@sparksmetrics.com (env GOOGLE_CALENDAR_CLIENT_ID /
GOOGLE_CALENDAR_CLIENT_SECRET / GOOGLE_CALENDAR_REFRESH_TOKEN, created with
scripts/setup/get_google_calendar_token.py in the Claude workspace).

Without those env vars (local preview) slots come from the opening hours only and bookings
are dry runs, so nothing is written to the calendar.
"""
from __future__ import annotations

import logging
import os
import secrets
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)

TZ = ZoneInfo("Europe/Amsterdam")
BOOKING_CALENDAR = "stijn@sparksmetrics.com"
# Calendars that block booking times. The full list (incl. private calendars) lives in the server
# .env as BOOKING_BUSY_CALENDARS (comma-separated) because this repo is public.
DEFAULT_BUSY_CALENDARS = ["stijn@sparksmetrics.com"]

# Weekday (Mon=0) -> (start hour, end hour) in HOURS_TZ, the time zone Stijn is working from.
# 2026-12-16: Stijn in Mexico, 06:00-14:00 Mexico City (was 15:00-22:00 Amsterdam).
HOURS_TZ = ZoneInfo("America/Mexico_City")
OPENING_HOURS = {0: (6, 14), 1: (6, 14), 3: (6, 14), 4: (6, 14)}
SLOT_STEP_MIN = 30
MAX_DAYS_AHEAD = 60

# One entry per kind of booking. "call" is the generic one (menu, /book, header modal); the others
# are used where we already know why the person books, so the emails can say something relevant.
_BASE = {"duration": 30, "min_notice_hours": 12, "min_workdays": 0}
CALL_TYPES = {
    "call": {
        **_BASE,
        "title": "Free 30-minute call",
        "short": "Call",
        "question": "What would you like to talk about? (optional)",
    },
    "audit": {
        **_BASE,
        "title": "Free CRO audit call",
        "short": "Audit call",
        "question": "Anything specific you want me to look at? (optional)",
    },
    "strategy": {
        **_BASE,
        "title": "Free 30-minute strategy call",
        "short": "Strategy call",
        "question": "Anything else I should know before we talk? (optional)",
    },
    "walkthrough": {
        **_BASE,
        "min_workdays": 5,
        "title": "Free redesign walkthrough",
        "short": "Redesign walkthrough",
        "question": "Anything we should know about your product page? (optional)",
    },
}


class BookingError(Exception):
    """Shown to the visitor as-is."""


def call_type(key: str | None) -> tuple[str, dict]:
    k = (key or "").strip().lower()
    if k not in CALL_TYPES:
        k = "call"
    return k, CALL_TYPES[k]


# ---------------------------------------------------------------- Google auth

_token_lock = threading.Lock()
_token: dict = {"value": None, "exp": 0.0}


def _creds() -> tuple[str, str, str] | None:
    cid = (os.environ.get("GOOGLE_CALENDAR_CLIENT_ID") or "").strip()
    sec = (os.environ.get("GOOGLE_CALENDAR_CLIENT_SECRET") or "").strip()
    rt = (os.environ.get("GOOGLE_CALENDAR_REFRESH_TOKEN") or "").strip()
    return (cid, sec, rt) if cid and sec and rt else None


def configured() -> bool:
    return _creds() is not None


def _access_token() -> str:
    creds = _creds()
    if not creds:
        raise BookingError("Booking is not set up yet.")
    with _token_lock:
        if _token["value"] and time.time() < _token["exp"] - 60:
            return _token["value"]
        cid, sec, rt = creds
        r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={"client_id": cid, "client_secret": sec, "refresh_token": rt, "grant_type": "refresh_token"},
            timeout=10,
        )
        if r.status_code != 200:
            log.error("Google token refresh failed: %s %s", r.status_code, r.text[:300])
            raise BookingError("The calendar is not reachable right now. Please try again in a minute.")
        data = r.json()
        _token["value"] = data["access_token"]
        _token["exp"] = time.time() + int(data.get("expires_in", 3600))
        return _token["value"]


def _api(method: str, path: str, **kw) -> requests.Response:
    headers = kw.pop("headers", {})
    headers["Authorization"] = f"Bearer {_access_token()}"
    return requests.request(method, f"https://www.googleapis.com/calendar/v3{path}", headers=headers, timeout=15, **kw)


def busy_calendars() -> list[str]:
    raw = (os.environ.get("BOOKING_BUSY_CALENDARS") or "").strip()
    return [c.strip() for c in raw.split(",") if c.strip()] if raw else list(DEFAULT_BUSY_CALENDARS)


# ---------------------------------------------------------------- availability

_busy_cache: dict = {}


def _busy(start: datetime, end: datetime, use_cache: bool = True) -> list[tuple[datetime, datetime]]:
    """Busy intervals (UTC) across all blocking calendars."""
    if not configured():
        return []
    key = (start.isoformat(), end.isoformat())
    hit = _busy_cache.get(key)
    if use_cache and hit and time.time() - hit[0] < 60:
        return hit[1]
    r = _api(
        "POST",
        "/freeBusy",
        json={
            "timeMin": start.astimezone(timezone.utc).isoformat(),
            "timeMax": end.astimezone(timezone.utc).isoformat(),
            "timeZone": "UTC",
            "items": [{"id": c} for c in busy_calendars()],
        },
    )
    if r.status_code != 200:
        log.error("Google freeBusy failed: %s %s", r.status_code, r.text[:300])
        raise BookingError("The calendar is not reachable right now. Please try again in a minute.")
    out: list[tuple[datetime, datetime]] = []
    for cal_id, cal in (r.json().get("calendars") or {}).items():
        if cal.get("errors"):
            # Calendar not shared with stijn@sparksmetrics.com: it can't block time. Log loudly.
            log.warning("freeBusy: calendar %s not readable: %s", cal_id, cal["errors"])
        for b in cal.get("busy") or []:
            out.append((_parse(b["start"]), _parse(b["end"])))
    _busy_cache.clear()
    _busy_cache[key] = (time.time(), out)
    return out


def _parse(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def add_workdays(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def _candidate_starts(ct: dict, now: datetime):
    today = now.astimezone(HOURS_TZ).date()
    earliest_day = add_workdays(today, ct["min_workdays"]) if ct["min_workdays"] else today
    earliest = now + timedelta(hours=ct["min_notice_hours"])
    for i in range(MAX_DAYS_AHEAD + 1):
        day = today + timedelta(days=i)
        if day < earliest_day or day.weekday() not in OPENING_HOURS:
            continue
        h0, h1 = OPENING_HOURS[day.weekday()]
        t = datetime(day.year, day.month, day.day, h0, 0, tzinfo=HOURS_TZ)
        end_of_day = datetime(day.year, day.month, day.day, h1, 0, tzinfo=HOURS_TZ)
        while t + timedelta(minutes=ct["duration"]) <= end_of_day:
            if t >= earliest:
                yield t
            t += timedelta(minutes=SLOT_STEP_MIN)


def _overlaps(s: datetime, e: datetime, busy) -> bool:
    return any(s < be and e > bs for bs, be in busy)


def available_slots(type_key: str | None, now: datetime | None = None) -> dict:
    """{'days': {'YYYY-MM-DD' (Amsterdam): [ISO UTC start, ...]}, 'duration': 30, ...}"""
    key, ct = call_type(type_key)
    now = now or datetime.now(timezone.utc)
    starts = list(_candidate_starts(ct, now))
    days: dict[str, list[str]] = {}
    if starts:
        busy = _busy(starts[0], starts[-1] + timedelta(minutes=ct["duration"]))
        for s in starts:
            e = s + timedelta(minutes=ct["duration"])
            if _overlaps(s, e, busy):
                continue
            days.setdefault(s.date().isoformat(), []).append(s.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))
    return {
        "type": key,
        "title": ct["title"],
        "duration": ct["duration"],
        "timezone": "Europe/Amsterdam",
        "days": days,
        "live": configured(),
    }


def _check_slot(ct: dict, start: datetime, ignore_event_id: str | None = None) -> None:
    now = datetime.now(timezone.utc)
    valid = {s for s in _candidate_starts(ct, now)}
    if start.astimezone(TZ) not in {v.astimezone(TZ) for v in valid}:
        raise BookingError("That time isn't available any more. Please pick another one.")
    end = start + timedelta(minutes=ct["duration"])
    busy = _busy(start, end, use_cache=False)
    if ignore_event_id:
        own = _event_times(ignore_event_id)
        if own:
            busy = [b for b in busy if not (b[0] == own[0] and b[1] == own[1])]
    if _overlaps(start, end, busy):
        raise BookingError("Someone just took that time. Please pick another one.")


# ---------------------------------------------------------------- events

def _event_times(event_id: str):
    r = _api("GET", f"/calendars/{BOOKING_CALENDAR}/events/{event_id}")
    if r.status_code != 200:
        return None
    ev = r.json()
    return _parse(ev["start"]["dateTime"]), _parse(ev["end"]["dateTime"])


def _description(ct: dict, *, name: str, email: str, website: str, note: str, source: str, manage_url: str) -> str:
    lines = [
        f"{ct['title']} with Stijn Wollerich (Sparksmetrics).",
        "",
        f"Name: {name}",
        f"Email: {email}",
    ]
    if website:
        lines.append(f"Store: {website}")
    if note:
        lines += ["", "Notes:", note]
    lines += ["", f"Need to reschedule or cancel? {manage_url}"]
    if source:
        lines += ["", f"Booked from: {source}"]
    return "\n".join(lines)


def create_booking(
    *,
    type_key: str | None,
    start_iso: str,
    name: str,
    email: str,
    website: str = "",
    note: str = "",
    source: str = "",
    tz: str = "",
    manage_base_url: str,
) -> dict:
    key, ct = call_type(type_key)
    try:
        start = _parse(start_iso)
    except Exception:
        raise BookingError("Please pick a time.")
    token = secrets.token_urlsafe(18)
    manage_url = f"{manage_base_url.rstrip('/')}/{token}"
    end = start + timedelta(minutes=ct["duration"])
    if not configured():
        return {"dry_run": True, "token": token, "manage_url": manage_url, "start": start_iso, "meet_link": None, "type": key}
    _check_slot(ct, start)
    who = name + (f" ({website})" if website else "")
    body = {
        "summary": f"{ct['short']}: {who} x Sparksmetrics",
        "description": _description(ct, name=name, email=email, website=website, note=note, source=source, manage_url=manage_url),
        "start": {"dateTime": start.astimezone(TZ).isoformat(), "timeZone": "Europe/Amsterdam"},
        "end": {"dateTime": end.astimezone(TZ).isoformat(), "timeZone": "Europe/Amsterdam"},
        "attendees": [{"email": email, "displayName": name}],
        "conferenceData": {"createRequest": {"requestId": uuid.uuid4().hex, "conferenceSolutionKey": {"type": "hangoutsMeet"}}},
        "extendedProperties": {"private": {"sm_booking_token": token, "sm_type": key, "sm_source": source[:200], "sm_tz": _clean_tz(tz), "sm_site": website[:300]}},
        "reminders": {"useDefault": True},
        "guestsCanModify": False,
    }
    r = _api("POST", f"/calendars/{BOOKING_CALENDAR}/events", params={"conferenceDataVersion": 1, "sendUpdates": "all"}, json=body)
    if r.status_code not in (200, 201):
        log.error("Google event insert failed: %s %s", r.status_code, r.text[:500])
        raise BookingError("Booking failed on our side. Please try again, or email stijn@sparksmetrics.com.")
    ev = r.json()
    return {
        "dry_run": False,
        "token": token,
        "manage_url": manage_url,
        "event_id": ev.get("id"),
        "start": start_iso,
        "meet_link": ev.get("hangoutLink"),
        "type": key,
        "tz": _clean_tz(tz),
    }


def _clean_tz(tz: str | None) -> str:
    tz = (tz or "").strip()[:64]
    try:
        ZoneInfo(tz)
        return tz
    except Exception:
        return "Europe/Amsterdam"


def find_booking(token: str) -> dict | None:
    if not token or not configured():
        return None
    r = _api(
        "GET",
        f"/calendars/{BOOKING_CALENDAR}/events",
        params={
            "privateExtendedProperty": f"sm_booking_token={token}",
            "singleEvents": "true",
            "timeMin": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
            "maxResults": 5,
        },
    )
    if r.status_code != 200:
        log.error("Google events list failed: %s %s", r.status_code, r.text[:300])
        return None
    items = [e for e in r.json().get("items", []) if e.get("status") != "cancelled"]
    if not items:
        return None
    return _booking_from_event(items[0], token)


def _booking_from_event(ev: dict, token: str | None = None) -> dict:
    props = (ev.get("extendedProperties") or {}).get("private") or {}
    attendee = next((a for a in ev.get("attendees") or [] if not a.get("self")), {})
    return {
        "token": token or props.get("sm_booking_token"),
        "tz": props.get("sm_tz") or "Europe/Amsterdam",
        "rem24": props.get("sm_rem24") == "1",
        "rem1": props.get("sm_rem1") == "1",
        "created": _parse(ev["created"]) if ev.get("created") else None,
        "event_id": ev["id"],
        "type": props.get("sm_type") or "call",
        "website": props.get("sm_site") or "",
        "declined": attendee.get("responseStatus") == "declined",
        "decline_noted": props.get("sm_declnote") == "1",
        "start": _parse(ev["start"]["dateTime"]),
        "end": _parse(ev["end"]["dateTime"]),
        "meet_link": ev.get("hangoutLink"),
        "name": attendee.get("displayName") or "",
        "email": attendee.get("email") or "",
    }


def cancel_booking(token: str) -> dict:
    b = find_booking(token)
    if not b:
        raise BookingError("We couldn't find this booking. It may already be cancelled.")
    r = _api("DELETE", f"/calendars/{BOOKING_CALENDAR}/events/{b['event_id']}", params={"sendUpdates": "all"})
    if r.status_code not in (200, 204):
        log.error("Google event delete failed: %s %s", r.status_code, r.text[:300])
        raise BookingError("Cancelling failed on our side. Please email stijn@sparksmetrics.com.")
    return b


def reschedule_booking(token: str, start_iso: str) -> dict:
    b = find_booking(token)
    if not b:
        raise BookingError("We couldn't find this booking. It may already be cancelled.")
    _, ct = call_type(b["type"])
    start = _parse(start_iso)
    _check_slot(ct, start, ignore_event_id=b["event_id"])
    end = start + timedelta(minutes=ct["duration"])
    r = _api(
        "PATCH",
        f"/calendars/{BOOKING_CALENDAR}/events/{b['event_id']}",
        params={"sendUpdates": "all"},
        json={
            "start": {"dateTime": start.astimezone(TZ).isoformat(), "timeZone": "Europe/Amsterdam"},
            "end": {"dateTime": end.astimezone(TZ).isoformat(), "timeZone": "Europe/Amsterdam"},
            # New time: reminders go out again.
            "extendedProperties": {"private": _merged_props(b["event_id"], {"sm_rem24": "0", "sm_rem1": "0"})},
        },
    )
    if r.status_code != 200:
        log.error("Google event patch failed: %s %s", r.status_code, r.text[:300])
        raise BookingError("Rescheduling failed on our side. Please email stijn@sparksmetrics.com.")
    b["start"], b["end"] = start, end
    return b


# ---------------------------------------------------------------- reminders

def upcoming_bookings(hours_ahead: int = 26) -> list[dict]:
    """Booked calls (made by this widget) starting in the next `hours_ahead` hours."""
    if not configured():
        return []
    now = datetime.now(timezone.utc)
    r = _api(
        "GET",
        f"/calendars/{BOOKING_CALENDAR}/events",
        params={
            "singleEvents": "true",
            "orderBy": "startTime",
            "timeMin": now.isoformat(),
            "timeMax": (now + timedelta(hours=hours_ahead)).isoformat(),
            "maxResults": 100,
        },
    )
    if r.status_code != 200:
        log.error("Google events list (reminders) failed: %s %s", r.status_code, r.text[:300])
        raise BookingError("calendar not reachable")
    out = []
    for ev in r.json().get("items", []):
        props = (ev.get("extendedProperties") or {}).get("private") or {}
        if ev.get("status") == "cancelled" or not props.get("sm_booking_token") or "dateTime" not in (ev.get("start") or {}):
            continue
        out.append(_booking_from_event(ev))
    return out


def _merged_props(event_id: str, updates: dict) -> dict:
    """Current private properties + updates (PATCH could otherwise drop the booking token)."""
    r = _api("GET", f"/calendars/{BOOKING_CALENDAR}/events/{event_id}")
    props = ((r.json().get("extendedProperties") or {}).get("private") or {}) if r.status_code == 200 else {}
    props.update(updates)
    return props


def mark_reminder_sent(event_id: str, which: str) -> None:
    """which: 'rem24' or 'rem1'. Stored on the calendar event, so no database is needed."""
    _api(
        "PATCH",
        f"/calendars/{BOOKING_CALENDAR}/events/{event_id}",
        params={"sendUpdates": "none"},
        json={"extendedProperties": {"private": _merged_props(event_id, {f"sm_{which}": "1"})}},
    )

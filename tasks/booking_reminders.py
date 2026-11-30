"""Send booking reminder emails (24 hours and 1 hour before a call) from Stijn's mailbox.

Runs every 10 minutes (deploy/sparksmetrics-booking-reminders.timer). State lives on the
Google Calendar event (sm_rem24 / sm_rem1), so a run that is skipped or repeated never
double-sends. Usage: python tasks/booking_reminders.py [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except Exception:
    pass

from app.services import booking, booking_emails  # noqa: E402

log = logging.getLogger("booking_reminders")
SITE = os.environ.get("SITE_BASE_URL", "https://sparksmetrics.com").rstrip("/")


def due(b: dict, now: datetime) -> str | None:
    start, created = b["start"], b.get("created") or (b["start"] - timedelta(days=2))
    mins = (start - now).total_seconds() / 60
    lead = (start - created).total_seconds() / 3600  # how far ahead it was booked, in hours
    if not b["rem1"] and 0 < mins <= 65 and lead > 3:
        return "rem1"
    # Day-before reminder: only for calls booked more than a day ahead, sent ~24h before.
    if not b["rem24"] and not b["rem1"] and 240 < mins <= 24 * 60 + 5 and lead > 26:
        return "rem24"
    return None


def _slack(text: str) -> None:
    url = (os.environ.get("SLACK_WEBHOOK_URL") or "").strip()
    if not url:
        return
    try:
        import requests

        requests.post(url, json={"text": text}, timeout=10)
    except Exception as e:
        log.warning("slack notify failed: %s", e)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not booking.configured():
        log.info("Google Calendar not configured, nothing to do")
        return 0
    now = datetime.now(timezone.utc)
    sent = 0
    for b in booking.upcoming_bookings(26):
        if b.get("declined"):
            # Declined in the calendar invite instead of using our cancel link: no reminders, tell Stijn once.
            if not b.get("decline_noted") and not args.dry_run:
                _slack(f":no_entry_sign: *{b['name'] or b['email']}* declined the invite for {b['start'].astimezone(booking.TZ).strftime('%a %d %b %H:%M')} (Amsterdam). The call is still in your calendar: cancel it there if it's off.")
                booking.mark_reminder_sent(b["event_id"], "declnote")
            continue
        which = due(b, now)
        if not which:
            continue
        b["manage_url"] = f"{SITE}/booking/{b['token']}"
        log.info("%s %s for %s at %s", "WOULD SEND" if args.dry_run else "sending", which, b["email"], b["start"].isoformat())
        if args.dry_run:
            continue
        if booking_emails.send_reminder(b, which):
            booking.mark_reminder_sent(b["event_id"], which)
            sent += 1
        else:
            log.warning("reminder %s to %s not sent", which, b["email"])
    log.info("done, %d reminder(s) sent", sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())

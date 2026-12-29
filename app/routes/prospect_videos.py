"""Personal outreach videos: /v/<code>

One page per prospect, made by the outreach tooling in the Sparksmetrics workspace
(scripts/outreach/prospect_video/). Nothing about prospects lives in git: every page is
a JSON file plus media in instance/prospect_videos/ (gitignored), copied to the server
by the publish script.

    instance/prospect_videos/<code>.json      {"code", "first_name", "company", "created", "duration"}
    instance/prospect_videos/media/<code>.mp4 the video
    instance/prospect_videos/media/<code>.jpg poster frame
    instance/prospect_videos/media/<code>.gif email preview
    instance/prospect_videos/events.jsonl     what viewers did (open, play, 25/50/75/100 %, cta)

Pages are noindex, not in the sitemap, and the code in the URL says nothing about the
prospect. Unknown codes 404.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from flask import Blueprint, abort, jsonify, render_template, request, send_from_directory

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "instance" / "prospect_videos"
MEDIA_DIR = DATA_DIR / "media"
EVENTS_FILE = DATA_DIR / "events.jsonl"

CODE_RE = re.compile(r"^[a-z0-9]{6,16}$")
EVENTS = {"open", "play", "pause", "seek", "p25", "p50", "p75", "p100", "scroll25", "scroll50", "scroll75", "scroll100", "click",
          "cta", "reply", "popup_open", "form_start", "field_edit", "submit_error", "request", "pick_time", "skip_call", "popup_close",
          "booked", "leave", "chapter"}

prospect_videos_bp = Blueprint("prospect_videos", __name__)

_recent: dict[str, float] = {}


def _load(code: str) -> dict:
    if not CODE_RE.match(code or ""):
        abort(404)
    path = DATA_DIR / f"{code}.json"
    if not path.is_file():
        abort(404)
    try:
        page = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        abort(404)
    if not (MEDIA_DIR / f"{code}.mp4").is_file():
        abort(404)
    return page


def _noindex(resp):
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@prospect_videos_bp.route("/v/<code>")
@prospect_videos_bp.route("/v/<code>/")
def video_page(code):
    page = _load(code)
    resp = render_template("prospect_video.html", page=page, code=code)
    from flask import make_response

    return _noindex(make_response(resp))


def _write_event(row: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with EVENTS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass


def _mail_client(ua: str) -> str:
    """Which mail client's image loader asked for the email GIF (a rough guide, not proof of a human open)."""
    u = ua.lower()
    if "googleimageproxy" in u:
        return "gmail"
    if "yahoo" in u:
        return "yahoo"
    if "outlook" in u or "microsoft" in u or "ms-office" in u:
        return "outlook"
    if "applemail" in u or "macintosh" in u and "safari" in u and "chrome" not in u:
        return "apple"
    return "other"


@prospect_videos_bp.route("/v/<code>/<kind>")
def video_media(code, kind):
    ext = {"video.mp4": ".mp4", "poster.jpg": ".jpg", "preview.gif": ".gif", "loop.gif": "-loop.gif"}.get(kind)
    if not ext:
        abort(404)
    _load(code)
    if kind == "preview.gif" and request.method == "GET":
        # the GIF in the outreach email: a request for it means a mail client loaded the message (an open signal)
        ip = request.headers.get("X-Real-IP") or request.remote_addr or ""
        ua = request.user_agent.string
        visitor = hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()[:12]
        key, now = f"{code}|{visitor}|mail_open", time.time()
        if now - _recent.get(key, 0) > 60:   # one line per minute per client, range and retry requests don't pile up
            _recent[key] = now
            _write_event({"ts": int(now), "code": code, "t": "mail_open", "v": visitor, "s": 0, "x": "client=" + _mail_client(ua), "ua": ua[:120]})
        resp = send_from_directory(MEDIA_DIR, f"{code}{ext}", conditional=True, max_age=0)
        resp.headers["Cache-Control"] = "no-cache, max-age=0"
        return _noindex(resp)
    resp = send_from_directory(MEDIA_DIR, f"{code}{ext}", conditional=True, max_age=86400)
    return _noindex(resp)


@prospect_videos_bp.route("/v/<code>/e", methods=["POST"])
def video_event(code):
    if not CODE_RE.match(code or "") or not (DATA_DIR / f"{code}.json").is_file():
        return jsonify(ok=False), 404
    data = request.get_json(silent=True) or {}
    event = str(data.get("t", ""))[:16]
    if event not in EVENTS:
        return jsonify(ok=False), 400
    ip = request.headers.get("X-Real-IP") or request.remote_addr or ""
    visitor = hashlib.sha256(f"{ip}|{request.user_agent.string}".encode()).hexdigest()[:12]
    key = f"{code}|{visitor}|{event}"
    now = time.time()
    if now - _recent.get(key, 0) < (0.3 if event in ('click', 'field_edit', 'submit_error') else 5):  # same visitor, same event: once per 5 s
        return jsonify(ok=True)
    _recent[key] = now
    if len(_recent) > 5000:
        _recent.clear()
    row = {
        "ts": int(now),
        "code": code,
        "t": event,
        "v": visitor,
        "s": int(data.get("s", 0) or 0) if str(data.get("s", "0")).isdigit() else 0,
        "x": re.sub(r"[^\w .@=:/%-]", "", str(data.get("x", "")))[:80],
        "ua": request.user_agent.string[:120],
    }
    _write_event(row)
    return jsonify(ok=True)


@prospect_videos_bp.route("/v/<code>/prefill")
def video_prefill(code):
    """Name, email and page for the booking form, fetched when the page loads so the popup can open instantly.
    No side effects (the request itself is recorded by POST /request)."""
    if not CODE_RE.match(code or "") or not (DATA_DIR / f"{code}.json").is_file():
        return jsonify(ok=False), 404
    try:
        page = json.loads((DATA_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return jsonify(ok=False), 404
    resp = jsonify(first_name=page.get("first_name", ""), email=page.get("email", ""), url=page.get("url", ""))
    resp.headers["Cache-Control"] = "no-store"
    return _noindex(resp)


EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


@prospect_videos_bp.route("/v/<code>/request", methods=["POST"])
def video_request(code):
    """'Yes, redesign it for me' in the popup on the video page. The form comes prefilled from the outreach data
    (name, email, product page) and they can change it and add a note; this records the request, tells Stijn in
    Slack and saves the lead. A click on the button alone is only tracked as 'cta'."""
    from flask import current_app

    if not CODE_RE.match(code or "") or not (DATA_DIR / f"{code}.json").is_file():
        return jsonify(ok=False), 404
    from app.routes.main import _notify_slack_lead, _rate_limited, _save_lead, _too_many_requests

    if _rate_limited("prospect_video_request", per_ip=10):
        return _too_many_requests()
    try:
        page = json.loads((DATA_DIR / f"{code}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return jsonify(ok=False), 404
    data = request.get_json(silent=True) or {}
    clean = lambda k, n: re.sub(r"\s+", " ", str(data.get(k) or "")).strip()[:n]
    first = clean("name", 80) or page.get("first_name", "")
    email = clean("email", 120).lower()
    if not EMAIL_RE.match(email):
        email = page.get("email", "")
    url = clean("url", 300) or page.get("url", "")
    if url and not re.match(r"^https?://", url):
        url = "https://" + url
    note = str(data.get("note") or "").strip()[:600]
    company = page.get("company", "")
    other_page = bool(url and page.get("url") and url.rstrip("/") != page.get("url", "").rstrip("/"))
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with EVENTS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": int(time.time()), "code": code, "t": "request", "v": "", "s": 0,
                                 "note": bool(note), "other_page": other_page,
                                 "ua": request.user_agent.string[:120]}) + "\n")
    except OSError:
        pass
    host = (request.host or "").split(":")[0]
    if email and host not in ("localhost", "127.0.0.1"):
        offer = "free A/B test" if page.get("offer") == "abtest" else "free redesign"
        stage = (f"qualified: yes (outreach) | {offer} requested from the video page | company: {company} | "
                 f"page to redesign: {url}" + (" (changed from the one in the video)" if other_page else "") +
                 f" | video: {code}" + (f" | their note: {note}" if note else ""))
        try:
            _save_lead(first, email, "free_redesign_application", website_url=url or None,
                       form_page_url=request.referrer, business_stage=stage,
                       skip_background_cro_scan=True, enroll_nurture_override=False)
            _notify_slack_lead(first, email, "free_redesign_application", business_stage=stage, website_url=url or None,
                               slack_headline=f"*{offer.capitalize()} REQUESTED from the video page: {company}* ({first})",
                               form_id="prospect-video", form_name="Prospect video page", lead_type="free_redesign_qualified")
        except Exception:
            current_app.logger.exception("prospect video request: saving the lead failed")
    return jsonify(ok=True, first_name=first, company=company, email=email, url=url)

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
EVENTS = {"open", "play", "p25", "p50", "p75", "p100", "cta", "reply", "booked", "leave"}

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


@prospect_videos_bp.route("/v/<code>/<kind>")
def video_media(code, kind):
    ext = {"video.mp4": "mp4", "poster.jpg": "jpg", "preview.gif": "gif"}.get(kind)
    if not ext:
        abort(404)
    _load(code)
    resp = send_from_directory(MEDIA_DIR, f"{code}.{ext}", conditional=True, max_age=86400)
    return _noindex(resp)


@prospect_videos_bp.route("/v/<code>/e", methods=["POST"])
def video_event(code):
    if not CODE_RE.match(code or "") or not (DATA_DIR / f"{code}.json").is_file():
        return jsonify(ok=False), 404
    data = request.get_json(silent=True) or {}
    event = str(data.get("t", ""))[:10]
    if event not in EVENTS:
        return jsonify(ok=False), 400
    ip = request.headers.get("X-Real-IP") or request.remote_addr or ""
    visitor = hashlib.sha256(f"{ip}|{request.user_agent.string}".encode()).hexdigest()[:12]
    key = f"{code}|{visitor}|{event}"
    now = time.time()
    if now - _recent.get(key, 0) < 5:  # same visitor, same event: once per 5 s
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
        "ua": request.user_agent.string[:120],
    }
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with EVENTS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    except OSError:
        pass
    return jsonify(ok=True)

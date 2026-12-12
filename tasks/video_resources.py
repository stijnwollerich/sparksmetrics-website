"""Write the free scorecard or prompt pack for each video page (the 1c lead magnet on /videos/<slug>).

For every video page without one, Claude reads the page (summary, takeaways, article, transcript) and
writes either a scorecard (checks a store owner runs on their own store) or, for AI videos, a prompt pack
(the prompts from the video, ready to paste). Saved as instance/video_resources/<youtube_id>.json
(gitignored, server) or --out <dir>. The page shows 2 items to everyone, the rest after the free Library login.

Usage:
  python tasks/video_resources.py              # all pages without a resource
  python tasks/video_resources.py --video ID   # one video (add --force to rewrite)
  python tasks/video_resources.py --dry-run
Called by tasks/video_autopilot.py right after a new page is written.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
try:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from app.video_pages import RES_AUTO_DIR, RES_SEED_DIR, load_video_pages  # noqa: E402

log = logging.getLogger("video_resources")


def _s():
    return {"type": "string"}


SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "title", "intro", "items"],
    "properties": {
        "kind": {"type": "string", "enum": ["scorecard", "prompt_pack"]},
        "title": _s(),
        "intro": _s(),
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "detail", "pass", "prompt"],
                "properties": {"title": _s(), "detail": _s(), "pass": _s(), "prompt": _s()},
            },
        },
    },
}

SYSTEM = """You turn one YouTube video by Stijn Wollerich (founder of Sparksmetrics, a CRO agency for Shopify brands, 200+ brands, A/B tests end to end) into a free lead magnet that sits on the video's page. Readers are Shopify brand owners and ecommerce managers. It must be good enough that people would pay for it: specific, usable on their own store today, and complete for the narrow problem the video covers.

Pick the kind:
- "prompt_pack" only when the video shows or describes prompts / AI workflows people can reuse (e.g. using Claude or ChatGPT to find test ideas). Each item is one prompt.
- otherwise "scorecard": a checklist a store owner runs on their own store to see where they stand on what the video teaches. Each item is one check.

Fields:
- title: named by the outcome, max ~60 chars, e.g. "The Checkout Leak Scorecard" or "The AI Test Idea Prompt Pack". Never the word "Ultimate".
- intro: 1-2 sentences: what it is and how to use it (e.g. "Open your product page next to this list. Every check you fail is a test idea.").
- items: 6-12 items.
  Scorecard item: title = the check as a short imperative or question; detail = 1-3 sentences on what to look at and why it matters, with the number from the video when there is one; pass = one line, what passing looks like (concrete, checkable); prompt = "".
  Prompt pack item: title = what the prompt does; detail = 1 sentence on when to use it and what to paste in; pass = ""; prompt = the full prompt, ready to paste, with [BRACKETED] placeholders for their data. Base the prompts on what the video shows; you may complete them so they work on their own, but do not invent features of tools.

Hard rules: everything comes from the video's content, never invent results, client names or numbers. No em dash character (use commas, colons or full stops). No hype words (unlock, elevate, game-changer, supercharge). Plain words, Stijn's direct voice. Use **double asterisks** for at most one key phrase per detail."""


def _page_text(page: dict) -> str:
    parts = [f"Title: {page['title']}", f"Summary: {page.get('summary', '')}", "Key takeaways:"]
    parts += [f"- {t}" for t in page.get("key_takeaways") or []]
    for s in page.get("sections") or []:
        parts.append(f"\n## {s['heading']}")
        for b in s.get("blocks") or []:
            if b.get("text"):
                parts.append(b["text"])
            parts += [f"- {i}" for i in b.get("items") or []]
    transcript = " ".join(t["text"] for t in page.get("transcript") or [])
    parts.append(f"\nFull transcript:\n{transcript[:60000]}")
    return "\n".join(parts)


def _clean(value):
    if isinstance(value, str):
        return re.sub(r"\s*—\s*", ", ", value).replace("–", "-").strip()
    if isinstance(value, list):
        return [_clean(v) for v in value]
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    return value


def generate(page: dict) -> dict:
    import anthropic

    client = anthropic.Anthropic()
    with client.beta.messages.stream(
        model=os.environ.get("VIDEO_AUTOPILOT_MODEL", "claude-opus-5-5"),
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": _page_text(page)}],
    ) as stream:
        message = stream.get_final_message()
    if message.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"{page['youtube_id']}: stop_reason {message.stop_reason}")
    text = next((b.text for b in message.content if b.type == "text"), "")
    data = _clean(json.loads(text))
    items = [i for i in data.get("items") or [] if i.get("title")]
    if data["kind"] == "prompt_pack":
        items = [i for i in items if i.get("prompt")]
    if len(items) < 5 or not data.get("title") or not data.get("intro"):
        raise RuntimeError(f"{page['youtube_id']}: resource too thin ({len(items)} items)")
    data["items"] = items
    data["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return data


def build(page: dict, out_dir: Path = RES_AUTO_DIR) -> dict:
    data = generate(page)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{page['youtube_id']}.json"
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    log.info("Wrote %s (%s, %d items): %s", path, data["kind"], len(data["items"]), data["title"])
    return data


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--video")
    ap.add_argument("--out")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    out_dir = Path(args.out).resolve() if args.out else RES_AUTO_DIR
    have = {p.stem for d in (RES_SEED_DIR, RES_AUTO_DIR, out_dir) if d.is_dir() for p in d.glob("*.json")}
    pages = load_video_pages(fresh=True)
    if args.video:
        pages = [p for p in pages if p["youtube_id"] == args.video]
    todo = [p for p in pages if args.force or p["youtube_id"] not in have]
    failed = 0
    for page in todo:
        if args.dry_run:
            log.info("Would build %s %s", page["youtube_id"], page["title"])
            continue
        try:
            build(page, out_dir)
        except Exception:
            failed += 1
            log.exception("Failed %s", page["youtube_id"])
    log.info("Done: %d to do, %d failed", len(todo), failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

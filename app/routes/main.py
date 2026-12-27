"""Main (public) routes."""
import html
import json
import math
import os
import re
from typing import Any
from pathlib import Path
from datetime import datetime, timezone
from flask import abort, Blueprint, current_app, jsonify, make_response, redirect, render_template, request, Response, url_for, send_file

from app.models import Lead, CroScanReport, db
from app import spark_backend

BREVO_CONTACTS_URL = "https://api.brevo.com/v3/contacts"

main_bp = Blueprint("main", __name__)


# --- Security helpers ---------------------------------------------------------------------------

def _slack_escape(value) -> str:
    """Escape user input for Slack mrkdwn so form fields can't inject <!channel>, @mentions or fake links."""
    return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# Funnel/session ids from the browser (mss_…, qq-…, qq_…). Also used in file names, so keep them plain.
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _client_ip() -> str:
    """Visitor IP: nginx sets X-Real-IP (gunicorn only listens on 127.0.0.1)."""
    return (request.headers.get("X-Real-IP") or request.remote_addr or "").strip()


_rate_hits: dict[str, list[float]] = {}


def _rate_limited(bucket: str, per_ip: int, window: int = 3600, global_limit: int | None = None) -> bool:
    """Simple in-process sliding-window limiter (per gunicorn worker). True when the request should be refused."""
    import time

    now = time.time()
    keys = [(f"{bucket}|{_client_ip()}", per_ip)]
    if global_limit:
        keys.append((f"{bucket}|*", global_limit))
    if len(_rate_hits) > 20000:
        _rate_hits.clear()
    limited = False
    for key, limit in keys:
        hits = [t for t in _rate_hits.get(key, []) if now - t < window]
        _rate_hits[key] = hits
        if len(hits) >= limit:
            limited = True
    if not limited:
        for key, _ in keys:
            _rate_hits[key].append(now)
    return limited


def _too_many_requests():
    return jsonify({"success": False, "error": "Too many requests. Please try again later."}), 429


def _is_public_store_url(url: str | None) -> bool:
    """Only let public http(s) hostnames through to Spark fetches/screenshots (no localhost, IPs, ports, internal names).

    Spark fetches these URLs from the same droplet, so this blocks SSRF to local services. Hostnames are
    resolved and every address must be public.
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    try:
        p = urlparse((url or "").strip())
        host = (p.hostname or "").rstrip(".").lower()
        port = p.port
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not host or p.username or p.password:
        return False
    if port not in (None, 80, 443):
        return False
    labels = host.split(".")
    if len(labels) < 2 or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".arpa")):
        return False
    tld = labels[-1]
    if tld.isdigit() or tld.startswith("0x"):
        return False  # IPv4 literal in any notation (127.0.0.1, 127.1, 0x7f.1)
    try:
        ipaddress.ip_address(host)
        return False  # IP literal
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return bool(infos)


# Central redirects: (from_paths, target_view_name, status_code). Add new redirects here.
REDIRECTS = [
    (["/cro"], "main.cro", 301),
    (["/case-studies"], "main.results", 301),
    (
        ["/how-we-improve-conversions/", "/how-we-improve-conversions"],
        "main.free_cro_audit_landing",
        301,
    ),
    (["/quiz/", "/quiz"], "main.do_i_qualify", 301),
    (["/quiz/book/", "/quiz/book"], "main.do_i_qualify", 301),
    (["/do-i-qualify/book/", "/do-i-qualify/book"], "main.do_i_qualify", 301),
    (["/terms", "/terms-and-conditions"], "main.terms_of_service", 301),
]


def _make_redirect_view(target_view: str, code: int):
    """Return a view function that redirects to the given target view with the given status code."""
    def _view():
        return redirect(url_for(target_view), code=code)
    return _view


def _register_redirects():
    """Register all REDIRECTS as URL rules."""
    for paths, target, code in REDIRECTS:
        view = _make_redirect_view(target, code)
        for path in paths:
            endpoint = "redirect_" + path.strip("/").replace("/", "_").replace("-", "_") or "redirect_root"
            main_bp.add_url_rule(path, endpoint=endpoint, view_func=view, methods=["GET"])


_register_redirects()

# Individual case study data (slug -> case dict for case_study.html)
CASE_STUDIES = {
    "global-restaurant-bookings": {
        "meta_title": "62% Increase in Booking Conversions | Sparksmetrics",
        "result_headline": "62% Increase in Booking Conversions",
        "subtitle": "Redesigning key pages turned more visitors into paying guests.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Industry", "Entertainment"),
            ("Product Type", "Physical Service (Fine-Dining Experience)"),
            ("Website Type", "Custom-Built"),
            ("Testing Platform", "Convert.com"),
            ("Goal", "Increase bookings"),
            ("Duration", "5 months"),
            ("Traffic Volume", "~1M visitors per month"),
        ],
        "challenge": [
            "This global entertainment brand offers immersive fine-dining shows that blend food, theater, and technology. Despite massive social buzz and strong traffic from paid and organic channels, their site wasn't converting as it should.",
            "Visitors loved the concept but were confused by the offer. The value proposition wasn't clear, the booking flow was cluttered with too many options, and social proof—one of the brand's strongest assets—was buried.",
            "The result: high interest, low bookings, and wasted ad spend.",
        ],
        "approach": [
            "We started with data. Session recordings, heatmaps, and analytics revealed where users hesitated and why. Three priorities emerged: simplify the message, remove friction, and make trust visible.",
            "We redesigned the location page around a single promise: an unforgettable dining experience worth sharing. We clarified what the event is, who it's for, and what to expect—backed by social proof and strong CTAs. Next, we restructured the checkout to guide users step by step. Essential elements stayed visible; optional extras were moved deeper into the flow to reduce overwhelm.",
            "Finally, we revamped the homepage, filling it with real guest photos, press mentions, and reviews—emotional proof that built trust before users ever clicked \"Book Now.\"",
        ],
        "tests": [
            "Each change was validated through controlled A/B testing. The redesigned location page was tested against the original version using a 50/50 traffic split, with clear primary goals: booking start and completed transactions.",
            "The checkout improvements were tested separately to measure drop-off reduction, and the homepage enhancements were validated through behavior metrics—engagement rate, time on page, and click-through to booking. All experiments ran until full statistical confidence was reached, ensuring the uplift wasn't by chance.",
        ],
        "result_metric": "+62.48% booking start conversions (100% statistical confidence)",
        "result": [
            "The redesigned location page achieved a +62.48% increase in booking start conversions, with 100% statistical confidence.",
            "Checkout completion rates improved significantly, and bounce rates on the homepage dropped.",
            "No new traffic. No extra ad spend. Just a refined user journey that helped people say \"yes\" faster.",
            "By clarifying the offer and removing hesitation points, the brand turned existing visitors into paying guests—unlocking more revenue from the traffic they already had.",
        ],
        "card_title": "Global Dining & Entertainment Brand",
        "card_metrics": [{"value": "8.53x", "label": "Return on Investment"}, {"value": "+63%", "label": "Conversion Rate"}],
        "main_image": "images/location-page.jpg",
        "results_image": "images/test-results.png",
        "gallery_images": [
            {"src": "images/location-page-figma.jpg", "caption": "Location page — Figma design"},
            {"src": "images/screenshot-15-29.png", "caption": "Test setup"},
            {"src": "images/screenshot-15-43.png", "caption": "Test results detail"},
        ],
    },
    "shopify-premium-home-wellness-brand": {
        "meta_title": "+22% Conversion Rate: Shopify Wellness Brand Case Study",
        "result_headline": "22% Lift in Conversion Rate for a Shopify Premium Home-Wellness Brand",
        "subtitle": "Data-backed PDP experiments improved revenue per visitor.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Industry", "Home wellness brand"),
            ("Product Type", "Physical product"),
            ("Website Type", "Shopify"),
            ("Testing Platform", "Visually"),
            ("Goal", "Increase revenue per session"),
            ("Duration", "6 months"),
            ("Traffic Volume", "~1M visitors per month"),
        ],
        "challenge": [
            "The site was well-designed and functioned smoothly, but performance had plateaued. The low-hanging fruit was already gone.",
            "To move the needle, we needed to understand why visitors hesitated, what details mattered most to them, and how to guide them toward higher-value behaviors—not just a single purchase, but ongoing subscription engagement.",
            "Our challenge was twofold: (1) Identify micro-optimizations that could make a measurable difference on a mature site. (2) Ensure every improvement supported higher LTV, not just AOV or CR.",
        ],
        "approach": [
            "We collaborated closely with the brand's designer and developer to plan and execute a series of high-impact A/B tests using Visually.io. Our process combined data analysis, UX research, and customer insight to form clear hypotheses for each test.",
            "We mapped the entire user journey—from browsing to checkout—and identified opportunities to: strengthen the visual hierarchy of subscription options; simplify decision-making on the PDP; bring trust and social proof closer to conversion moments; improve content flow above and below the fold.",
            "Every idea was implemented with design precision and technical accuracy, ensuring visual consistency while maintaining site speed and stability.",
        ],
        "tests": [
            "Over several months, we tested multiple sections of the site: Collection Page (clarified product positioning and improved filter hierarchy); Product Pages above and below the fold (refined messaging, restructured variants, repositioned testimonials); Add-to-Cart options (simplified subscriptions, made recurring benefits more prominent); Checkout testimonials (added persuasive elements to reduce last-minute drop-offs).",
            "Not every variant won—that's exactly how we validated what truly influenced conversions and retention. The most successful tests showed +22.5% to +10% lifts in conversion rate, with corresponding increases in revenue per visitor and subscription adoption.",
        ],
        "result_metric": "+10% to +22.5% conversion lift on product pages",
        "result": [
            "The experiments confirmed a strong return on testing investment: +10%–+22.5% conversion lift on the product pages; increased subscription selection and retention rates across tested products.",
            "By focusing on behavior-driven design and LTV-oriented testing, we helped the brand convert more visitors and create longer-lasting customer relationships—without increasing ad spend.",
        ],
        "card_title": "Shopify Subscription-Based Wellness Brand",
        "card_metrics": [{"value": "+6%", "label": "Subscriptions"}, {"value": "+22%", "label": "Conversion Rate"}, {"value": "+5%", "label": "Average Order Value"}],
        "main_image": "images/wellness-main.jpg",
        "results_images": [
            {"src": "images/wellness-results-1.png", "caption": "A/B test results"},
            {"src": "images/wellness-results-2.png", "caption": "Test results detail"},
        ],
        "gallery_images": [
            {"src": "images/wellness-figma.jpg", "caption": "Figma design"},
            {"src": "images/wellness-screenshot-1.png", "caption": "Test setup"},
            {"src": "images/wellness-screenshot-2.png", "caption": "Screenshot"},
            {"src": "images/wellness-screenshot-3.png", "caption": "Screenshot"},
        ],
    },
    "ai-brand-redesign": {
        "meta_title": "AI Brand Redesign for Credibility and Leads: Case Study",
        "result_headline": "Redesigning an AI Brand for Higher Credibility and Lead Growth",
        "subtitle": "Elevated trust, clarity, and conversions.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Client", "AI technology company"),
            ("Website Type", "WordPress"),
            ("Goal", "Generate more qualified leads"),
        ],
        "challenge": [
            "The existing website faced two main challenges: perception and structure.",
            "From a visual standpoint, the design felt dated and failed to convey the sophistication of the company's technology. Structurally, the site lacked a logical flow from problem to solution to proof, making it difficult for visitors to understand the value proposition and take action.",
            "As a result, potential clients were leaving without engaging further—not because of low-quality traffic, but because the experience did not inspire confidence.",
        ],
        "approach": [
            "We focused on three key pillars: clarity, credibility, and conversion intent.",
            "The new structure guided visitors through a clear and persuasive journey: a focused value proposition above the fold (outcomes rather than features); content reorganized to present the problem, the solution, and the evidence that builds trust; a refined visual language, cohesive typography, and modern layout that convey confidence and professionalism.",
            "Every design and copy element worked together to build trust and encourage meaningful conversions.",
        ],
        "tests": [
            "Full redesign and launch—no A/B tests; the new site replaced the existing experience.",
        ],
        "result_metric": "Higher credibility, stronger engagement, increased lead generation",
        "result": [
            "The redesign fundamentally changed how the brand is perceived online. The new website presents a modern, credible, and trustworthy image aligned with the company's position in the AI sector.",
            "Through improved storytelling, structure, and visual execution, the site now drives stronger engagement, increased lead generation, and a higher level of confidence among prospective clients.",
        ],
        "card_title": "AI Brand Redesign for Lead Growth",
        "card_metrics": [],
        "main_image": "images/ai-main.jpg",
        "gallery_images": [
            {"src": "images/ai-figma-1.jpg", "caption": "Figma design"},
            {"src": "images/ai-figma-2.jpg", "caption": "Figma design"},
            {"src": "images/ai-figma-3.jpg", "caption": "Figma design"},
            {"src": "images/ai-figma-4.jpg", "caption": "Figma design"},
        ],
    },
    "shopify-bidet-brand": {
        "meta_title": "+20% Conversion Rate: Shopify Home Brand Case Study",
        "result_headline": "20% Increase in Conversion Rate for a Shopify Home-Essentials Brand",
        "subtitle": "Redesigning the product page and homepage to improve engagement.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Client", "Shopify home-essentials brand (bidet products)"),
            ("Website Type", "Shopify"),
            ("Testing Platform", "Visually.io"),
            ("Goal", "Increase add-to-cart rate and product discovery"),
        ],
        "challenge": [
            "The original website was functional and visually appealing but underperforming in two areas: user engagement and conversion clarity. The homepage did not effectively drive visitors toward products, and the product detail page lacked focus above the fold—forcing users to scroll before understanding why the product was worth purchasing.",
            "Our challenge was to improve how quickly visitors understood the value proposition and how easily they could act on it.",
        ],
        "approach": [
            "We focused on two high-impact areas: the homepage and the product detail page (PDP).",
            "On the homepage, we restructured content to prioritize product discovery—surfacing key categories earlier and aligning the visual hierarchy around the main call-to-action. On the PDP, we redesigned the above-the-fold section to communicate trust and utility faster: simplified messaging, highlighted top differentiators (universal fit, savings, DIY installation), and improved the visual balance between product imagery, reviews, and purchase options.",
            "All tests were implemented and measured on Shopify using Visually.io in close collaboration with the brand's design and development teams.",
        ],
        "tests": [
            "A/B tests on the redesigned PDP and homepage—measured for conversion rate, add-to-cart rate, and revenue per visitor.",
        ],
        "result_metric": "+20% conversion rate (99% confidence); revenue per visitor and add-to-cart up",
        "result": [
            "The redesigned PDP achieved a +20% increase in conversion rate, with a 99% confidence level. Revenue per visitor and add-to-cart rates followed a similar upward trend.",
            "By combining design clarity with data-driven experimentation, we helped the brand turn more visitors into buyers—improving efficiency and revenue without additional ad spend.",
        ],
        "card_title": "Leading Shopify Home-Essentials Brand",
        "card_metrics": [{"value": "+20%", "label": "Conversion Rate"}, {"value": "+15%", "label": "Per Session Value"}],
        "main_image": "images/bidet-main.jpg",
        "gallery_images": [
            {"src": "images/bidet-gallery.jpg", "caption": "Product page design"},
        ],
    },
    "global-tour-brand": {
        "meta_title": "Booking UX Redesign for a Global Tour Brand | Sparksmetrics",
        "result_headline": "Improving Booking Experience for a Global Tour Brand",
        "subtitle": "A custom-built redesign focused on clarity, simplicity, and user confidence.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Client", "Global tour operator (travel & culinary experiences)"),
            ("Website Type", "Custom-built booking platform"),
            ("Goal", "Increase booking rate; make process intuitive, fast, trustworthy"),
        ],
        "challenge": [
            "While the platform was technically robust, the user journey was complex. Visitors struggled to understand key booking details—tour availability, pricing options, and what to expect at each step.",
            "The design lacked visual hierarchy, and the booking widget felt heavy, creating friction that discouraged users from completing reservations. We needed to create a flow that reduced decision fatigue and built confidence in booking directly through the site.",
        ],
        "approach": [
            "We began by mapping the full user journey from discovery to confirmation, identifying where users hesitated or dropped off. Our approach focused on three principles: Clarity (simplified information architecture so visitors immediately understood the offer, inclusions, and next steps); Trust (highlighted social proof—reviews, partner logos, booking guarantees—near action points); Ease of Use (redesigned the PDP booking module for better flow on desktop and mobile, making date, guest, and location selection frictionless).",
            "Every design decision was guided by data from prior analytics and user behavior insights, ensuring we addressed genuine pain points rather than assumptions.",
        ],
        "tests": [
            "Redesign and launch of the PDP booking experience—no A/B test metrics specified; focus on clarity, trust, and ease of use.",
        ],
        "result_metric": "Cleaner, more confident booking experience aligned with global reputation",
        "result": [
            "The new design delivers a cleaner, more confident booking experience that aligns with the brand's global reputation.",
            "By improving clarity, reducing friction, and reinforcing trust at every step, the new PDPs are set to convert a higher share of visitors into paying guests—particularly on high-intent traffic from search and retargeting campaigns.",
        ],
        "card_title": "Global Food Tour Brand",
        "card_metrics": [],
        "main_image": "images/tour-main.jpg",
        "gallery_images": [
            {"src": "images/tour-gallery-1.jpg", "caption": "Booking experience"},
            {"src": "images/tour-gallery-2.jpg", "caption": "PDP design"},
        ],
    },
    "national-fitness-franchise": {
        "meta_title": "Kids Fitness Franchise Product Pages: Case Study",
        "result_headline": "Designing High-Conversion Product Pages for a National Kids Fitness Franchise",
        "subtitle": "A custom-built solution to showcase safety, trust, and fun.",
        "updated_date": "13 October 2025",
        "project_items": [
            ("Client", "U.S. franchise — children's fitness and movement programs"),
            ("Scope", "Design and custom development of product pages"),
            ("Goal", "Drive class bookings; convert parents into trial sign-ups"),
        ],
        "challenge": [
            "The existing site successfully explained the concept but did not effectively convert visitors into bookings. Parents wanted reassurance that classes were safe, structured, and taught by professionals—but the original content hierarchy buried unique benefits and left key questions unanswered.",
            "Our challenge was to redesign the experience to clearly highlight the program's USPs: certified instructors, small class sizes, expert safety standards, and developmental benefits—all while keeping the layout engaging and easy to navigate.",
        ],
        "approach": [
            "We focused on clarity, credibility, and emotional appeal. Each new product page was designed to mirror the excitement of the in-person experience while addressing parents' core concerns: a clear above-the-fold section with strong visuals, age group targeting, and direct CTAs; content structured around benefit-driven storytelling (safety, learning, fun); visual proof points such as ratings, parent testimonials, and instructor credentials; a warm, energetic color palette and photography consistent with the brand's family-oriented image.",
            "The pages were fully custom-built, optimized for scalability, and integrated with the franchise's booking system to streamline sign-ups.",
        ],
        "tests": [
            "Custom design and build; pages launched to support trial sign-ups and franchise replication.",
        ],
        "result_metric": "Trusted national leader in kids' fitness; stronger engagement, more trial requests",
        "result": [
            "The new design positions the brand as a trusted national leader in kids' fitness, balancing professionalism with playfulness.",
            "Parents now understand what makes the program unique within seconds—leading to stronger engagement, more trial requests, and higher conversion potential across all franchise locations.",
        ],
        "card_title": "USA National Kids Fitness Franchise",
        "card_metrics": [],
        "main_image": "images/fitness-main.jpg",
        "gallery_images": [
            {"src": "images/fitness-gallery-1.jpg", "caption": "Product page design"},
            {"src": "images/fitness-gallery-2.jpg", "caption": "Figma design"},
            {"src": "images/fitness-gallery-3.jpg", "caption": "Figma design"},
        ],
    },
}

# Display order for case study cards (homepage + results). Add new slugs here to show everywhere.
CASE_STUDY_ORDER = [
    "global-restaurant-bookings",
    "shopify-premium-home-wellness-brand",
    "shopify-bidet-brand",
    "ai-brand-redesign",
    "global-tour-brand",
    "national-fitness-franchise",
]

def _load_blog_posts() -> list[dict]:
    """Load blog posts metadata from app/blog_posts.json (cron-friendly)."""
    path = Path(__file__).resolve().parents[1] / "blog_posts.json"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        posts = data.get("posts") if isinstance(data, dict) else data
        return list(posts or [])
    except Exception:
        return []


def _scan_blog_templates() -> list[dict]:
    """Scan app/templates/blog/ for templates and build a lightweight posts list.
    This allows the blog index to reflect files in the templates/blog folder automatically.
    """
    tmpl_dir = Path(__file__).resolve().parents[1] / "templates" / "blog"
    if not tmpl_dir.exists():
        return []
    posts: list[dict] = []
    # Load any existing metadata from app/blog_posts.json so we can prefer explicit titles/descriptions
    metadata_by_slug = {}
    try:
        for p in _load_blog_posts():
            if isinstance(p, dict) and p.get("slug"):
                metadata_by_slug[p["slug"]] = p
    except Exception:
        metadata_by_slug = {}
    metadata_by_template = {Path(p.get("template") or "").name: p for p in metadata_by_slug.values() if p.get("template")}
    # Build a reverse map from known video_id -> slug so templates can be renamed
    video_id_to_slug = {
        p.get("video_id"): slug for slug, p in metadata_by_slug.items() if p.get("video_id")
    }
    for f in sorted(tmpl_dir.glob("*.html"), key=lambda p: p.name, reverse=True):
        name = f.name
        # Derive slug: remove leading blog_ if present, and extension
        slug = name
        if slug.startswith("blog_"):
            slug = slug[len("blog_") :]
        slug = slug.rsplit(".html", 1)[0]

        text = f.read_text(encoding="utf-8", errors="ignore")
        # If the template contains an embedded YouTube ID that matches metadata, map this file to that slug.
        m_vid = re.search(r"(?:youtube\\.com/embed/|youtu\\.be/)([A-Za-z0-9_-]{5,20})", text)
        if m_vid:
            found_vid = m_vid.group(1)
            mapped = video_id_to_slug.get(found_vid)
            if mapped:
                # Use the canonical slug from blog_posts.json so URLs remain stable
                slug = mapped
        # Metadata from blog_posts.json: by slug, else by template file (slugs in the JSON use hyphens, some files underscores)
        meta = metadata_by_slug.get(slug) or metadata_by_template.get(name) or {}
        # Try to extract a sensible title: first <h1> or <h2>, else filename
        m = re.search(r"<h1[^>]*>(.*?)</h1>", text, flags=re.I | re.S)
        if not m:
            m = re.search(r"<h2[^>]*>(.*?)</h2>", text, flags=re.I | re.S)
        raw_title = re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else ""
        # If the extracted title looks like a template variable, treat it as missing
        extracted_title = None if (not raw_title or re.search(r"\{\{\s*post\.|\{\{|\{%\s", raw_title)) else raw_title
        # Prefer explicit metadata from blog_posts.json when available, otherwise use extracted title or filename
        title = (
            meta.get("title")
            or extracted_title
            or slug.replace("-", " ").replace("_", " ").title()
        )
        # Extract first paragraph as description, but avoid template placeholders
        m2 = re.search(r"<p[^>]*>(.*?)</p>", text, flags=re.I | re.S)
        description_raw = re.sub(r"<[^>]+>", " ", (m2.group(1) or "")).strip() if m2 else ""
        extracted_description = None if (not description_raw or re.search(r"\{\{|\{%\s", description_raw)) else description_raw
        description = meta.get("description") or extracted_description or (title + " — insights and examples.")
        # published date from file mtime
        try:
            mtime = f.stat().st_mtime
            published = datetime.fromtimestamp(mtime).strftime("%d %b %Y")
        except Exception:
            published = datetime.now(timezone.utc).strftime("%d %b %Y")
        # simple reading time estimate (200 wpm)
        words = len(re.findall(r"\w+", re.sub(r"<[^>]+>", " ", text)))
        minutes = max(1, int(round(words / 200.0)))
        reading_time = f"{minutes} min read"

        post = {
            "slug": slug,
            "title": title,
            "description": description[:200],
            "published_date": published,
            "updated_date": published,
            "reading_time": reading_time,
            "category": "CRO",
            "template": f"blog/{name}",
            # include any explicit video_id or youtube_url from metadata so templates can use them
            **({"video_id": meta["video_id"]} if meta.get("video_id") else {}),
            **({"youtube_url": meta["youtube_url"]} if meta.get("youtube_url") else {}),
            **({"thumbnail": meta["thumbnail"]} if meta.get("thumbnail") else {}),
        }
        posts.append(post)
    return posts


# Blog posts (no DB): one HTML template per post. Metadata lives in app/blog_posts.json.
BLOG_POSTS: list[dict] = _load_blog_posts()


@main_bp.route("/")
def index():
    """Home page — CRO landing (light theme)."""
    from app.services.spark_experiments import get_website_experiments
    return render_template(
        "landing_pages/landing_alt.html",
        spark_experiments=get_website_experiments(),
    )


@main_bp.route("/favicon.ico")
def favicon():
    """Redirect to SVG favicon so browsers that request .ico get the icon."""
    return redirect(url_for("static", filename="favicon.svg"))


@main_bp.route("/conversion-rate-optimization")
def cro():
    """CRO (Conversion Rate Optimization) service landing."""
    from app.services.spark_experiments import get_website_experiments
    return render_template("cro.html", spark_experiments=get_website_experiments())


@main_bp.route("/13-actionable-conversion-rate-optimization-strategies-ebook/")
def cro_ebook():
    """CRO ebook / free report landing page."""
    return render_template("cro_ebook.html")


@main_bp.route("/free-cro-video/")
@main_bp.route("/free-cro-video")
def cro_vsl_gated():
    """Gated VSL landing — lead form redirects to /free-cro-audit/ (video plays there)."""
    return render_template(
        "cro_ebook_vsl_gated.html",
        page_updated_days_ago=3,
    )


@main_bp.route("/schedule-a-call/")
def schedule_a_call():
    """Schedule a call / booking page."""
    return render_template("schedule_a_call.html")


# Personal email domains we do not accept for CRO scan (company/work email only).
PERSONAL_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "outlook.com",
    "hotmail.com", "hotmail.co.uk", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "aol.com", "protonmail.com", "proton.me", "mail.com", "zoho.com", "gmx.com", "gmx.net",
    "yandex.com", "inbox.com", "mail.ru", "tutanota.com", "fastmail.com", "hey.com",
})


def _is_personal_email_domain(email: str) -> bool:
    """Return True if email is from a known personal/free provider (not company)."""
    if not email or "@" not in email:
        return False
    domain = email.split("@", 1)[1].strip().lower()
    return domain in PERSONAL_EMAIL_DOMAINS


@main_bp.route("/thank-you/")
@main_bp.route("/thank-you")
def thank_you():
    """Thank you / VSL page after form submit — no header/footer, Calendly + social proof."""
    from_param = request.args.get("from", "").strip()
    return render_template("thank_you.html", from_param=from_param)


# --- CRO Scan (lead gen, noindex) ---
def _normalize_shopify_url(raw: str) -> str | None:
    """Extract and normalize a store URL for validation. Returns None if unparseable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    raw = raw.replace(" ", "")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        from urllib.parse import urlparse
        p = urlparse(raw)
        if not p.netloc or not p.scheme:
            return None
        # Allow both custom domains and myshopify.com
        return f"{p.scheme}://{p.netloc.lower()}"
    except Exception:
        return None


@main_bp.route("/cro-scan/", methods=["GET"])
@main_bp.route("/cro-scan", methods=["GET"])
def cro_scan_landing():
    """CRO scan lead-gen landing (noindex). Single field: Shopify store URL."""
    submissions_today = _cro_scan_submissions_today()
    return render_template("landing_pages/cro_scan_landing.html", submissions_today=submissions_today)


def _normalize_locale_number_string(raw: str) -> str:
    """Allow `2.5` or `2,5` (decimal comma); `250.000` / `250,000` thousands; strip `$`."""
    s = (raw or "").strip().replace("$", "").replace("\u00a0", "")
    if not s:
        return ""
    s = re.sub(r"\s+", "", s)
    if re.fullmatch(r"\d+,\d{1,2}", s):
        return s.replace(",", ".")
    if re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        return s.replace(".", "")
    if re.fullmatch(r"\d{1,3}(,\d{3})+", s):
        return s.replace(",", "")
    return s.replace(",", "")


def _parse_usd_amount(raw) -> float | None:
    """Parse a user-supplied dollar amount; returns None if missing or invalid."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        if isinstance(raw, bool):
            return None
        v = float(raw)
        return v if math.isfinite(v) and v >= 0 else None
    s = _normalize_locale_number_string(str(raw))
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v) or v < 0:
        return None
    return v


def _parse_positive_int(raw) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0:
            return None
        return int(round(raw))
    s = _normalize_locale_number_string(str(raw))
    if not s:
        return None
    try:
        v = int(float(s))
    except ValueError:
        return None
    return v if v > 0 else None


def _parse_cvr_percent(raw) -> float | None:
    """Parse conversion rate as percent (e.g. 2.5 or 2,5 for 2.5%)."""
    v = _parse_usd_amount(raw)
    if v is None or v <= 0 or v > 100:
        return None
    return float(v)


def _cro_plan_for_monthly_orders(transactions_pm: int) -> dict[str, Any]:
    """Published CRO program tier by monthly order volume (Sparksmetrics pricing)."""
    t = int(transactions_pm)
    if t < 3000:
        return {
            "slug": "standard",
            "name": "Standard",
            "price_usd": 3_280.0,
            "roi_guarantee_label": "1x",
            "orders_band": "<3,000 orders/mo",
            "features": [
                "Fix biggest leaks",
                "Limited funnel coverage",
                "Slower testing speed",
                "Design, development, and copywriting",
                "Low parallel testing",
            ],
        }
    if t <= 8_000:
        return {
            "slug": "growth",
            "name": "Growth",
            "price_usd": 4_520.0,
            "roi_guarantee_label": "2x",
            "orders_band": "3,000–8,000 orders/mo",
            "features": [
                "Optimize key funnel stages",
                "More test coverage",
                "Faster testing speed",
                "Design, development, and copywriting",
                "Medium parallel testing",
            ],
        }
    return {
        "slug": "full_stack",
        "name": "Full-Stack",
        "price_usd": 6_880.0,
        "roi_guarantee_label": "3x",
        "orders_band": ">8,000 orders/mo",
        "features": [
            "Optimize entire customer journey",
            "Maximum test coverage",
            "Highest testing speed",
            "Design, development, and copywriting",
            "High parallel testing",
        ],
    }


def _compute_cro_cost_roi_snapshot(monthly_revenue_usd: float, transactions_pm: int) -> dict[str, Any]:
    """
    Illustrative planning numbers for paid-ad landing pages (not a quote).
    Uplift: internal illustration from revenue (not shown as a fixed % on-page).
    Program fee: published tier from monthly order volume.
    """
    r = max(0.0, float(monthly_revenue_usd))
    monthly_uplift = r * 0.15
    annual_uplift = monthly_uplift * 12.0
    plan = _cro_plan_for_monthly_orders(int(transactions_pm))
    fee = float(plan["price_usd"])
    roi_monthly = (monthly_uplift / fee) if fee else 0.0
    return {
        "monthly_revenue_usd": r,
        "monthly_uplift_usd": monthly_uplift,
        "annual_uplift_usd": annual_uplift,
        "retainer_low_usd": fee,
        "retainer_high_usd": fee,
        "retainer_mid_usd": fee,
        "roi_monthly": roi_monthly,
        "plan_slug": plan["slug"],
        "plan_name": plan["name"],
        "plan_roi_guarantee_label": plan["roi_guarantee_label"],
        "plan_orders_band": plan["orders_band"],
    }


def _cro_cost_roi_business_stage_line(
    *,
    monthly_revenue_usd: float,
    monthly_ad_spend_usd: float | None,
    snap: dict[str, Any],
    transactions_pm: int | None = None,
    cvr_percent: float | None = None,
    aov_usd: float | None = None,
) -> str:
    """Compact snapshot for Lead.business_stage (max 120 chars in DB)."""

    def k(x: float) -> str:
        ax = abs(x)
        if ax >= 1_000_000:
            return f"{x / 1_000_000:.1f}M".replace(".0M", "M")
        if ax >= 1_000:
            return f"{round(x / 1_000)}k"
        return str(int(round(x)))

    parts: list[str] = []
    if transactions_pm is not None and transactions_pm > 0:
        parts.append(f"ord/mo~{transactions_pm}")
    if cvr_percent is not None and cvr_percent > 0:
        cvr_s = f"{cvr_percent:.2f}".rstrip("0").rstrip(".")
        parts.append(f"cvr{cvr_s}%")
    if aov_usd is not None and aov_usd > 0:
        parts.append(f"aov${k(aov_usd)}")
    fee_i = int(round(float(snap.get("retainer_mid_usd") or 0)))
    slug = (snap.get("plan_slug") or "")[:12]
    guar = snap.get("plan_roi_guarantee_label") or ""
    parts.extend(
        [
            f"rev~${k(monthly_revenue_usd)}",
            f"illust≈${k(snap['monthly_uplift_usd'])}/mo",
            f"{slug}|${fee_i}|{guar}",
            f"ROI~{snap['roi_monthly']:.1f}x",
        ]
    )
    if monthly_ad_spend_usd and monthly_ad_spend_usd > 0:
        parts.append(f"ads${k(monthly_ad_spend_usd)}")
    s = " | ".join(parts)
    return s[:120]


def _send_cro_cost_roi_results_email(
    *,
    to_email: str,
    fname: str,
    monthly_revenue_usd: float,
    transactions_pm: int,
    cvr_percent: float,
    website_url: str,
    snap: dict[str, Any],
) -> None:
    """Send calculator follow-up via Brevo transactional API. No-op if BREVO_SENDER_EMAIL unset."""
    sender = (current_app.config.get("BREVO_SENDER_EMAIL") or "").strip()
    sender_name = (current_app.config.get("BREVO_SENDER_NAME") or "Sparksmetrics").strip()
    if not sender:
        current_app.logger.info("CRO cost ROI email skipped: BREVO_SENDER_EMAIL not set")
        return

    from app.cro_nurture.services.brevo_send import send_transactional_html
    from app.cro_nurture.services.dispatch import (
        _closing_and_signature_html,
        _signature_links_row_html,
    )

    plan_name = str(snap.get("plan_name") or "")
    fee = float(snap.get("retainer_mid_usd") or 0.0)
    lift = float(snap.get("monthly_uplift_usd") or 0.0)
    guar = str(snap.get("plan_roi_guarantee_label") or "")
    roi_m = float(snap.get("roi_monthly") or 0.0)
    if roi_m < 0.1:
        roi_disp = "<0.1×"
    else:
        s_roi = f"{roi_m:.1f}"
        if s_roi.endswith(".0"):
            s_roi = s_roi[:-2]
        roi_disp = s_roi + "×"

    safe_fname = html.escape(fname)
    safe_url = html.escape(website_url)
    esc_plan = html.escape(plan_name)
    esc_roi = html.escape(roi_disp)
    # Absolute links from SITE_URL, not the request Host header (attacker-controlled; this email goes to any address).
    site = (current_app.config.get("SITE_URL") or "https://sparksmetrics.com").rstrip("/")
    results_url = site + url_for("main.results")
    schedule_url = site + url_for("main.schedule_a_call")
    esc_results = html.escape(results_url, quote=True)
    esc_schedule = html.escape(schedule_url, quote=True)

    guar_plain = guar.strip() or "published by tier (I can spell out what applies on a call)"
    text_body = "\n".join(
        [
            f"Hi {fname},",
            "",
            "Thanks for running our CRO cost vs ROI calculator. I pulled together the snapshot from what you entered so you have it in one place.",
            "",
            f"You shared {website_url}, about ${monthly_revenue_usd:,.0f} in monthly revenue, roughly {transactions_pm:,} orders per month, and about {cvr_percent:g}% CVR.",
            "",
            f"Framed the same way as on the calculator: with a monthly investment of about ${fee:,.0f} on the {plan_name} tier, the illustration implies about ${lift:,.0f} in monthly revenue uplift "
            f"(a planning figure from the model, not a promise). That works out to roughly {roi_disp} ROI against that monthly fee on those same assumptions.",
            f"Our guarantee on qualifying work for this tier is {guar_plain} as we publish it—happy to explain what that covers in plain language.",
            "",
            "When we work with a store, the programme covers analytics, design, and development together so we can go from insight to shipped experiments without hand-offs stalling the work.",
            "",
            "If you want a second pair of eyes on whether this kind of programme is a fit, the clearest next step is a free strategy session. No pitch deck—just your site, your goals, and a practical look at where we would start.",
            "",
            f"Schedule a free strategy session: {schedule_url}",
            "",
            f"If you would rather browse first, here is our results page with case studies: {results_url}",
            "",
            "Reply to this email if something in the snapshot does not line up with how you think about the business—we are happy to sanity-check it.",
            "",
            "If there's anything I can help with, let me know.",
            "",
            "Thanks,",
            "Stijn Wollerich",
            "sparksmetrics.com · Book a call: https://sparksmetrics.com/schedule-a-call/",
        ]
    )

    esc_guar_body = html.escape(guar_plain)
    html_core = f"""<!DOCTYPE html><html><body style="font-family:system-ui,-apple-system,sans-serif;line-height:1.6;color:#111;max-width:36rem;">
<p>Hi {safe_fname},</p>
<p>Thanks for running our CRO cost vs ROI calculator. I pulled together the snapshot from what you entered so you have it in one place.</p>
<p>You shared <a href="{safe_url}">{safe_url}</a>, about <strong>${monthly_revenue_usd:,.0f}</strong> in monthly revenue, roughly <strong>{transactions_pm:,}</strong> orders per month, and about <strong>{cvr_percent:g}%</strong> CVR.</p>
<p>Framed the same way as on the calculator: with a <strong>monthly investment</strong> of about <strong>${fee:,.0f}</strong> on the <strong>{esc_plan}</strong> tier, the illustration implies about <strong>${lift:,.0f}</strong> in <strong>monthly revenue uplift</strong> (a planning figure from the model, not a promise). That works out to roughly <strong>{esc_roi} ROI</strong> against that monthly fee on those same assumptions.</p>
<p>Our <strong>guarantee</strong> on qualifying work for this tier is <strong>{esc_guar_body}</strong> as we publish it—happy to explain what that covers in plain language.</p>
<p>When we work with a store, the programme covers <strong>analytics, design, and development</strong> together so we can go from insight to shipped experiments without hand-offs stalling the work.</p>
<p>If you want a second pair of eyes on whether this kind of programme is a fit, the clearest next step is a free strategy session. No pitch deck—just your site, your goals, and a practical look at where we would start.</p>
<p><a href="{esc_schedule}">Schedule a free strategy session</a> — pick a time that works for you.</p>
<p>If you would rather browse first, here is our <a href="{esc_results}">results page with case studies</a>.</p>
<p>Reply to this email if something in the snapshot does not line up with how you think about the business—we are happy to sanity-check it.</p>
"""

    html_body = html_core + _closing_and_signature_html() + _signature_links_row_html(None) + "</body></html>"

    send_transactional_html(
        to_email=to_email,
        subject="Your CRO calculator snapshot",
        html_content=html_body,
        text_content=text_body,
        sender_name=sender_name,
        sender_email=sender,
        tags=["cro_cost_roi", "calculator_breakdown"],
    )


@main_bp.route("/cro-cost-roi/", methods=["GET"])
@main_bp.route("/cro-cost-roi", methods=["GET"])
def cro_cost_roi_landing():
    """Paid-ad landing: CRO cost vs ROI calculator (noindex)."""
    return render_template("landing_pages/cro_cost_roi_landing.html")


@main_bp.route("/cro-cost-roi/submit", methods=["POST"])
def cro_cost_roi_submit():
    """Persist calculator lead; recomputes model server-side from revenue."""
    if _rate_limited("cro_cost_roi_submit", per_ip=5, global_limit=150):
        return _too_many_requests()
    data = request.get_json(silent=True) or request.form or {}
    fname = (data.get("fname") or "").strip()[:80]
    email = (data.get("email") or "").strip()
    website_raw = (data.get("website_url") or data.get("url") or "").strip()
    rev = _parse_usd_amount(data.get("monthly_revenue_usd"))
    ad_spend = _parse_usd_amount(data.get("monthly_ad_spend_usd"))
    txns = _parse_positive_int(data.get("transactions_per_month"))
    cvr = _parse_cvr_percent(data.get("cvr_percent"))
    aov = _parse_usd_amount(data.get("aov_usd"))

    if not fname:
        return jsonify({"success": False, "error": "Please enter your first name."}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please enter a valid work email."}), 400
    if _is_personal_email_domain(email):
        return jsonify(
            {
                "success": False,
                "error": "Please use your company or work email. We don't accept personal email addresses.",
            }
        ), 400
    if not website_raw:
        return jsonify({"success": False, "error": "Please enter your store URL."}), 400
    website_url = _normalize_shopify_url(website_raw) or website_raw
    if rev is None or rev < 50_000:
        return jsonify({"success": False, "error": "Invalid revenue. Run the calculator with at least $50k/month."}), 400
    if rev > 50_000_000:
        return jsonify({"success": False, "error": "Revenue out of range for this form—please email us instead."}), 400
    if txns is None or txns < 10:
        return jsonify({"success": False, "error": "Invalid calculator inputs (orders)."}), 400
    if cvr is None or cvr < 0.05 or cvr > 50:
        return jsonify({"success": False, "error": "Invalid calculator inputs (CVR)."}), 400
    if aov is not None and (aov < 1 or aov > 500_000):
        return jsonify({"success": False, "error": "Invalid calculator inputs (AOV)."}), 400

    snap = _compute_cro_cost_roi_snapshot(rev, txns)
    business_stage = _cro_cost_roi_business_stage_line(
        monthly_revenue_usd=rev,
        monthly_ad_spend_usd=ad_spend,
        snap=snap,
        transactions_pm=txns,
        cvr_percent=cvr,
        aov_usd=aov,
    )
    form_page_url = _ingest_form_page_url(data if isinstance(data, dict) else {})

    _save_lead(
        fname,
        email,
        "cro_cost_roi",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
        form_page_url=form_page_url,
        orders_per_month=str(txns),
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "cro_cost_roi",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
    )
    _notify_slack_sparksmetrics_cro_cost_roi(
        fname=fname,
        email=email,
        website_url=website_url,
        business_stage=business_stage,
        spark_scan_started=bool(spark_backend.enabled()),
    )
    if (current_app.config.get("BREVO_SENDER_EMAIL") or "").strip():
        try:
            _send_cro_cost_roi_results_email(
                to_email=email,
                fname=fname,
                monthly_revenue_usd=float(rev),
                transactions_pm=int(txns),
                cvr_percent=float(cvr),
                website_url=website_url,
                snap=snap,
            )
        except Exception as e:
            current_app.logger.exception("CRO cost ROI transactional email failed: %s", e)
            return jsonify(
                {
                    "success": False,
                    "error": "We saved your request but could not send the email. Please try again in a moment.",
                }
            ), 503
    return jsonify({"success": True})


@main_bp.route("/cro-scan/check", methods=["POST"])
def cro_scan_check():
    """Validate store URL: we must find both a product and a category page, or we decline (scan would be poor anyway)."""
    if _rate_limited("cro_scan_check", per_ip=15, global_limit=300):
        return _too_many_requests()
    data = request.get_json(silent=True) or request.form or {}
    raw = (data.get("website_url") or data.get("url") or "").strip()
    _notify_slack_cro_scan_submit(raw)
    normalized = _normalize_shopify_url(raw)
    if not normalized or not _is_public_store_url(normalized):
        return jsonify({"success": False, "error": "Please enter a valid website URL."}), 400
    if not spark_backend.enabled():
        return jsonify({
            "success": False,
            "error": "CRO validation requires Spark (set SPARK_BACKEND_URL and SPARK_SITE_INGEST_SECRET).",
        }), 503
    chk = spark_backend.check_cro_store(website_url=normalized)
    if chk is None:
        return jsonify({
            "success": False,
            "error": "We couldn't validate this URL right now. Please try again.",
        }), 502
    if not chk.get("success"):
        return jsonify({"success": False, "error": chk.get("error") or "Invalid store URL."}), 400
    normalized = (chk.get("normalized_url") or normalized).strip()
    is_shopify = bool(chk.get("is_shopify", True))
    if is_shopify:
        _notify_slack_cro_scan_url(normalized)
    else:
        _notify_slack_cro_scan_non_shopify(normalized)
    from urllib.parse import quote

    thank_you_url = url_for("main.cro_scan_thank_you", url=quote(normalized, safe=""))
    return jsonify({"success": True, "redirect": thank_you_url})


def _sample_report_for_preview() -> dict:
    """Sample report dict for the HTML preview route (no PDF/email)."""
    return {
        "store_url": "https://example-store.com",
        "store_name": "Example Store",
        "overall_score": 72,
        "executive_summary": {
            "what_is_working": "Clear sale messaging and hero imagery. Product grid supports browsing. Add-to-cart is prominent on the product page.",
            "what_is_hurting": "Primary CTA is below the fold. Trust signals are buried in the footer. Product page could surface reviews and delivery info earlier.",
            "biggest_opportunity": "The biggest opportunity is product discovery and above-the-fold persuasion: shorten the path from homepage to product and surface trust earlier.",
        },
        "customer_research": {
            "target_audience_hypothesis": "Likely value-conscious shoppers; pricing and imagery suggest a mid-market, lifestyle-oriented audience.",
            "customer_motivations": "Quality, simplicity, and clear value. The site speaks to convenience and product appeal.",
            "customer_fears_frustrations": "Uncertainty about fit, returns, or delivery—not clearly addressed above the fold.",
            "desired_outcomes": "Easy choice, confidence in the purchase, smooth path from browsing to checkout.",
        },
        "pages": {
            "homepage": {
                "score": 68,
                "motivation": "Clear sale messaging and hero CTA invite action; trust badges support conversion.",
                "friction": ["Primary CTA is below the fold on mobile", "Trust signals (reviews, guarantees) not visible above fold"],
                "clarity": "Value proposition is present but could be stronger above the fold.",
                "anatomy": "Hero with banner; CTA appears after scroll. Consider moving primary CTA higher.",
                "page_anatomy": {"promise": "weak Could be stronger above the fold", "offer": "present Sale/CTA visible", "pain_point": "missing Not clearly stated", "solution": "present Hero and CTA", "social_proof": "weak In footer", "trust_signals": "weak In footer", "cta": "weak CTA below fold", "visual_hierarchy": "present Strong hero"},
                "page_summary": "The homepage's biggest weakness is that the primary CTA and trust elements are below the fold on mobile.",
                "ui_ux_notes": ["Clear visual hierarchy; hero and CTA stand out once in view.", "Body copy is scannable; consider shorter paragraphs for mobile.", "Primary button has good contrast; ensure tap target is at least 44px."],
                "testing_ideas": ["A/B test CTA copy (e.g. Shop Sale vs Get 20% Off)", "Test moving trust badges above fold", "Test hero with single CTA vs multiple links"],
                "screenshot_url": "https://image.thum.io/get/width/400/https://www.allbirds.com",
            },
            "collection": {
                "score": 74,
                "motivation": "Product grid and filters support browsing.",
                "friction": ["Filter options may overwhelm on mobile", "No sticky add-to-cart for quick actions"],
                "clarity": "Collection title and product count are clear.",
                "anatomy": "Standard grid; filters in drawer/sheet. Consider simplifying filter set on mobile.",
                "page_anatomy": {"promise": "present Browsing focus", "offer": "present Product grid", "pain_point": "missing", "solution": "present", "social_proof": "missing", "trust_signals": "missing", "cta": "weak", "visual_hierarchy": "present Clear grid"},
                "page_summary": "Collection page is functional but could reduce friction with a simpler filter set and quick-add option.",
                "ui_ux_notes": ["Product grid is consistent; card layout supports quick scanning.", "Filter controls may be small on mobile; consider larger tap targets."],
                "testing_ideas": ["A/B test number of products per row", "Test filter drawer vs inline filters", "Test Sort by default (e.g. Best selling vs New)"],
                "screenshot_url": "https://image.thum.io/get/width/400/https://www.allbirds.com/collections/all",
            },
            "product": {
                "score": 76,
                "above_the_fold": "Hero image, title and price are clear; add-to-cart is visible. Variant selector is present. Missing: reviews and delivery info in first viewport.",
                "below_the_fold": "Reviews and delivery/returns appear on scroll. Trust and secondary CTAs are present but could be surfaced higher.",
                "motivation": "Add to cart is prominent; images and price are clear.",
                "friction": ["Reviews section could be higher", "Delivery/returns info not immediately visible"],
                "clarity": "Product name and price are clear; benefit copy could be stronger.",
                "anatomy": "Gallery, title, price, ATC. Trust and delivery info further down.",
                "page_anatomy": {"promise": "present Product benefits", "offer": "present Price and ATC", "pain_point": "missing", "solution": "present", "social_proof": "weak Below fold", "trust_signals": "weak Below fold", "cta": "present Clear ATC", "visual_hierarchy": "present Strong gallery"},
                "page_summary": "The product page's biggest weakness is that reviews and delivery info are below the fold, which can increase doubt and bounce.",
                "ui_ux_notes": ["Gallery and price have strong hierarchy; ATC is easy to find.", "Variant selector is clear; ensure swatches are large enough on mobile.", "Reviews and delivery copy could use more spacing for readability."],
                "testing_ideas": ["A/B test ATC button copy (Add to bag vs Buy now)", "Test reviews placement (above vs below fold)", "Test sticky ATC bar on scroll"],
                "screenshot_url": "https://image.thum.io/get/width/400/https://www.allbirds.com/products/womens-wool-runners",
            },
        },
        "top_issues": [
            {
                "priority": 1, "page": "homepage", "title": "Primary CTA below fold on mobile",
                "description": "Move the main action button into the first viewport to reduce friction.",
                "impact": "High", "confidence": "High", "effort": "Low",
                "hypothesis": "If we move the primary CTA above the fold, add-to-cart and click-through will increase because fewer users will bounce before seeing the action.",
                "test_setup": "Variant A: control. Variant B: hero with primary CTA in first viewport.",
                "success_metric": "CTA click rate and add-to-cart rate from homepage.",
            },
            {
                "priority": 2, "page": "homepage", "title": "Trust signals missing above fold",
                "description": "Add reviews, guarantees or security badges near the hero to build confidence.",
                "impact": "Medium", "confidence": "Medium", "effort": "Low",
                "hypothesis": "If we surface trust badges above the fold, conversion will improve because doubt is reduced earlier.",
                "test_setup": "Variant A: control. Variant B: add 1–2 trust elements (e.g. star rating, guarantee) in hero.",
                "success_metric": "Add-to-cart rate and checkout rate.",
            },
            {
                "priority": 3, "page": "product", "title": "Reviews and delivery info lower on page",
                "description": "Surface key decision-making content higher to reduce scroll and doubt.",
                "impact": "High", "confidence": "High", "effort": "Medium",
                "hypothesis": "If we move reviews and delivery info into the first two viewports, we will see higher add-to-cart and lower bounce.",
                "test_setup": "Variant A: control. Variant B: reviews + delivery block above the fold or in expandable section.",
                "success_metric": "Add-to-cart rate and time to first interaction.",
            },
        ],
        "recommendations": [
            "Raise the primary CTA on the homepage so it’s visible without scrolling.",
            "Add 1–2 trust elements (e.g. star rating, guarantee) in the hero or just below.",
            "On product pages, move reviews and delivery/returns into the first two viewports.",
        ],
        "ugly_truth": "The biggest conversion leak is likely product discovery friction—too many steps between homepage and product, and key trust content is buried below the fold.",
        "fast_wins": [
            "Add trust badges (e.g. secure checkout, guarantee) near the hero or ATC.",
            "Improve product thumbnails (clear, consistent aspect ratio) on collection pages.",
            "Add shipping or returns info near the add-to-cart button.",
        ],
        "roadmap_90_days": {
            "month1": ["Navigation and homepage tests", "Above-the-fold CTA and trust tests"],
            "month2": ["PDP persuasion tests (reviews, delivery, sticky ATC)", "Collection quick-add and filters"],
            "month3": ["AOV and bundling tests", "Checkout simplification and urgency tests"],
        },
        "biggest_opportunity": {
            "title": "Product discovery",
            "explanation": "Too many steps between homepage and product; key trust content is buried. Featured products and clearer CTAs could shorten the path.",
            "why_it_matters": "Reducing friction and surfacing trust earlier typically lifts add-to-cart and checkout rates.",
            "example_tests": ["Featured products above the fold", "Quick add on collection", "Category shortcuts on homepage"],
        },
        "experiment_backlog": [
            "Sticky add-to-cart on PDP scroll", "Price anchoring", "Bundles on product page",
            "Social proof near CTA", "Quick add on collection", "Free-shipping threshold messaging",
            "Urgency near ATC", "Category shortcuts on homepage", "Featured products above the fold", "Simplified checkout",
        ],
        "next_steps": "Prioritize the fast wins, then run Month 1 roadmap tests. Use the experiment backlog to queue tests. Book a strategy call if you want help prioritizing and running experiments.",
        "what_good_looks_like": "A strong PDP has a sticky ATC, clear urgency (stock or delivery), and trust (reviews, guarantee) near the CTA. One high-converting pattern: hero image + title + price + ATC in the first viewport, with expandable reviews and delivery.",
    }


@main_bp.route("/cro-scan/report-preview/", methods=["GET"])
@main_bp.route("/cro-scan/report-preview", methods=["GET"])
def cro_scan_report_preview():
    """Preview the CRO report HTML template with sample data (for design/dev)."""
    from app.cro_report_normalize import _normalize_report

    report = _normalize_report(_sample_report_for_preview())
    return render_template("cro_scan_report.html", report=report)


@main_bp.route("/cro-scan/report/<token>", methods=["GET"])
def cro_scan_report_view(token):
    """Serve a stored CRO report by secret token. Only link holders can view; not listed or indexed."""
    t = (token or "").strip()
    if not _SAFE_ID_RE.match(t):
        abort(404)
    if spark_backend.enabled():
        report = spark_backend.fetch_cro_scan_report_json(t)
        if not report:
            abort(404)
    else:
        rec = CroScanReport.query.filter_by(token=t).first()
        if not rec:
            abort(404)
        try:
            report = json.loads(rec.report_json)
        except (TypeError, ValueError):
            abort(404)
    from app.cro_report_normalize import _normalize_report

    report = _normalize_report(report if isinstance(report, dict) else {})
    resp = make_response(render_template("cro_scan_report.html", report=report))
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _cro_scan_submissions_today() -> int:
    """Return a number 0–60 that increases over the day (UTC), slightly higher during business hours. Used for social proof."""
    from datetime import datetime
    now = datetime.utcnow()
    total_minutes = now.hour * 60 + now.minute
    fraction_of_day = total_minutes / (24 * 60)
    # Base: 0–50 by time of day; extra 0–10 during roughly 08:00–20:00 UTC so it feels more realistic
    base = int(fraction_of_day * 50)
    hour_frac = now.hour + now.minute / 60
    if 8 <= hour_frac < 20:
        bonus = int((hour_frac - 8) / 12 * 10)  # 0 at 08:00, up to 10 by 20:00
    else:
        bonus = 0
    count = base + bonus
    return min(max(count, 0), 60)


@main_bp.route("/cro-scan/thank-you/", methods=["GET"])
@main_bp.route("/cro-scan/thank-you", methods=["GET"])
def cro_scan_thank_you():
    """Thank you page: show store URL, desktop/mobile preview, email gate for report."""
    from urllib.parse import unquote
    url_param = request.args.get("url", "").strip()
    store_url = unquote(url_param) if url_param else None
    if not store_url:
        return redirect(url_for("main.cro_scan_landing"))
    normalized = _normalize_shopify_url(store_url)
    store_url = normalized or store_url
    submissions_today = _cro_scan_submissions_today()
    return render_template("cro_scan_thank_you.html", store_url=store_url, submissions_today=submissions_today)


@main_bp.route("/cro-scan/test-discovery/", methods=["GET", "POST"])
@main_bp.route("/cro-scan/test-discovery", methods=["GET", "POST"])
def cro_scan_test_discovery():
    """
    Test-only: discover home, collection, product for a domain. No report, no email, no scan.
    GET: form to enter URL. POST: run discovery and show result.
    """
    # Dev tool only: on production it let anyone make Spark fetch arbitrary URLs from the server.
    if not current_app.debug:
        return render_template("404.html"), 404  # not abort(): the 404 slash-redirect would bounce between both rules
    result = None
    if request.method == "POST":
        raw = (request.form.get("url") or request.form.get("website_url") or "").strip()
        normalized = _normalize_shopify_url(raw)
        if not normalized:
            result = {"error": "Invalid URL. Enter a domain (e.g. store.com or https://store.com)."}
        elif spark_backend.enabled():
            data = spark_backend.post_cro_test_discovery(url=raw, fast=False)
            if not data:
                result = {"error": "Discovery service unavailable (Spark).", "store_url": normalized}
            elif data.get("error"):
                result = {
                    "error": data.get("error"),
                    "store_url": data.get("store_url") or normalized,
                    "is_shopify": data.get("is_shopify"),
                }
            else:
                result = data
        else:
            result = {"error": "Set SPARK_BACKEND_URL for test discovery.", "store_url": normalized}
    return render_template("cro_scan_test_discovery.html", result=result)


@main_bp.route("/cro-scan/preview-image", methods=["GET"])
def cro_scan_preview_image():
    """
    Return screenshot for thank-you page preview (proxied from Spark when backend is enabled).
    """
    if not spark_backend.enabled():
        abort(503)
    params = {k: request.args.get(k, "") for k in ("url", "width") if request.args.get(k, "").strip()}
    if "url" not in params:
        abort(404)
    from urllib.parse import unquote

    if not _is_public_store_url(unquote(params["url"])):
        abort(404)
    if _rate_limited("cro_preview_image", per_ip=30, global_limit=600):
        abort(429)
    status, body = spark_backend.fetch_cro_preview_image(params=params)
    if status != 200 or not body:
        abort(404)
    resp = Response(body, mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp


def _enqueue_cro_scan(
    store_url: str,
    email: str,
    fname: str,
    *,
    delivery_mode: str = "funnel",
    spark_attach_submission_type: str = "cro_scan",
) -> None:
    """Start the CRO scan pipeline on Spark (POST /api/site/cro-scan/run)."""
    if not spark_backend.enabled():
        current_app.logger.warning(
            "CRO scan skipped: set SPARK_BACKEND_URL and SPARK_SITE_INGEST_SECRET (store=%s email=%s)",
            (store_url or "")[:60],
            email,
        )
        return
    if not _is_public_store_url(store_url):
        current_app.logger.warning("CRO scan skipped: not a public store URL (%s)", (store_url or "")[:60])
        return
    ok = spark_backend.trigger_cro_scan_run(
        store_url=store_url,
        email=email,
        fname=fname,
        delivery_mode=delivery_mode,
        spark_attach_submission_type=spark_attach_submission_type,
    )
    if not ok:
        current_app.logger.warning("CRO scan: Spark /cro-scan/run trigger failed for %s", (store_url or "")[:60])


def _maybe_enqueue_lead_magnet_background_scan(
    *,
    website_url: str | None,
    email: str,
    fname: str,
    submission_type: str,
) -> None:
    """
    Background CRO scan on Spark: ``POST /api/site/cro-scan/run`` with
    ``delivery_mode=lead_magnet_enrich`` (no report email; report stored + attached on Spark).

    Used after successful Spark ingest when the lead has a store URL (see ``_save_lead``).
    Requires SPARK_BACKEND_URL + secret + non-empty store URL.
    """
    if not spark_backend.enabled():
        return
    raw = (website_url or "").strip()
    if not raw:
        return
    store_url = _normalize_shopify_url(raw) or raw
    st = (submission_type or "audit").strip().lower()
    _enqueue_cro_scan(
        store_url,
        email,
        fname,
        delivery_mode="lead_magnet_enrich",
        spark_attach_submission_type=st,
    )


@main_bp.route("/cro-scan/submit-email", methods=["POST"])
def cro_scan_submit_email():
    """Save email + store URL + orders per month for CRO scan report; return success."""
    if _rate_limited("cro_scan_submit", per_ip=5, global_limit=150):
        return _too_many_requests()
    data = request.get_json(silent=True) or request.form or {}
    email = (data.get("email") or "").strip()
    store_url = (data.get("website_url") or data.get("url") or "").strip() or None
    orders_per_month = (data.get("orders_per_month") or "").strip() or None
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please enter a valid email address."}), 400
    if _is_personal_email_domain(email):
        return jsonify({
            "success": False,
            "error": "Please use your company or work email. We don't accept personal email addresses.",
        }), 400
    if not store_url:
        return jsonify({"success": False, "error": "Missing store URL."}), 400
    store_url = _normalize_shopify_url(store_url) or store_url
    fname = (email.split("@", 1)[0] or "").strip() or "Store owner"
    _save_lead(fname, email, "cro_scan", resource_slug=None, business_stage=orders_per_month, website_url=store_url)
    _sync_lead_to_brevo(fname, email, "cro_scan", resource_slug=None, business_stage=orders_per_month, website_url=store_url)
    _notify_slack_lead(fname, email, "cro_scan", resource_slug=None, business_stage=orders_per_month, website_url=store_url)
    nurture_lead_id = None
    form_page_url = _ingest_form_page_url(data if isinstance(data, dict) else {})
    if spark_backend.enabled():
        try:
            nurture_lead_id = spark_backend.register_nurture_cro_scan(
                email=email,
                store_url=store_url,
                fname=fname,
                orders_per_month=orders_per_month,
                form_page_url=form_page_url,
            )
        except Exception as e:
            current_app.logger.warning("spark_backend: nurture register failed: %s", e)
    elif current_app.config.get("CRO_NURTURE_ENABLED"):
        try:
            from app.cro_nurture.leads import create_nurture_lead_from_cro_scan_submit

            nurture_lead_id = create_nurture_lead_from_cro_scan_submit(
                email=email,
                store_url=store_url,
                fname=fname,
                orders_per_month=orders_per_month,
            )
        except Exception as e:
            current_app.logger.warning("cro_nurture: register lead failed: %s", e)
        if (
            nurture_lead_id
            and current_app.config.get("CRO_NURTURE_TEST_INSTANT_SEQUENCE")
            and current_app.debug
        ):
            import threading

            app = current_app._get_current_object()
            lid = nurture_lead_id

            def _instant_nurture():
                with app.app_context():
                    try:
                        from app.cro_nurture.services.test_pipeline import (
                            run_instant_test_sequence_after_submit,
                        )

                        out = run_instant_test_sequence_after_submit(lid)
                        app.logger.info("cro_nurture instant test lead=%s result=%s", lid, out)
                    except Exception:
                        app.logger.exception("cro_nurture instant test failed lead=%s", lid)

            threading.Thread(target=_instant_nurture, daemon=True).start()
    # Run scan pipeline in background (screenshots → AI → report email + Slack + attach)
    _enqueue_cro_scan(
        store_url,
        email,
        fname,
        delivery_mode="funnel",
        spark_attach_submission_type="cro_scan",
    )
    return jsonify({"success": True})
# Downloadable resources: slug -> filename in static/downloads/. Add new resources here.
RESOURCE_DOWNLOADS = {
    "13-bulletproof-strategies": {"filename": "sm-cro-ebook.pdf"},
    "7-questions-cro-agency": {"filename": "sm-cro-ebook.pdf"},
    "vsl-free-cro-video": {
        "gate_only": True,
        "redirect_endpoint": "main.free_cro_audit_landing",
        "enroll_nurture": True,
    },
}

VISITOR_COUNTRY_GEO: dict[str, tuple[str, str]] = {
    "US": ("the United States", "🇺🇸"),
    "GB": ("the United Kingdom", "🇬🇧"),
    "UK": ("the United Kingdom", "🇬🇧"),
    "NL": ("the Netherlands", "🇳🇱"),
    "AU": ("Australia", "🇦🇺"),
    "CA": ("Canada", "🇨🇦"),
    "DE": ("Germany", "🇩🇪"),
    "FR": ("France", "🇫🇷"),
    "BE": ("Belgium", "🇧🇪"),
    "IE": ("Ireland", "🇮🇪"),
    "SE": ("Sweden", "🇸🇪"),
    "DK": ("Denmark", "🇩🇰"),
    "NO": ("Norway", "🇳🇴"),
    "ES": ("Spain", "🇪🇸"),
    "IT": ("Italy", "🇮🇹"),
    "AT": ("Austria", "🇦🇹"),
    "CH": ("Switzerland", "🇨🇭"),
    "NZ": ("New Zealand", "🇳🇿"),
    "SG": ("Singapore", "🇸🇬"),
}


def _visitor_country_code() -> str:
    for header in (
        "CF-IPCountry",
        "X-Vercel-IP-Country",
        "CloudFront-Viewer-Country",
        "X-Country-Code",
    ):
        code = (request.headers.get(header) or "").strip().upper()
        if len(code) == 2:
            return code
    return ""


def _visitor_geo_line(country: str) -> tuple[str, bool]:
    """Return (geo line copy, whether client-side geo lookup is still needed)."""
    code = (country or "").upper()
    meta = VISITOR_COUNTRY_GEO.get(code)
    if meta:
        return f"Working with ecommerce brands in {meta[0]} {meta[1]}", False
    if code:
        return "Working with ecommerce brands in your region 🌍", False
    return "Working with ecommerce brands worldwide", True


@main_bp.route("/30-minute-strategy-session/")
@main_bp.route("/30-minute-strategy-session")
def thirty_minute_strategy_session():
    """Multi-step booking funnel: intro → revenue → contact fields → Calendly."""
    country = _visitor_country_code()
    geo_line, geo_lookup_needed = _visitor_geo_line(country)
    return render_template(
        "30_minute_strategy_session.html",
        visitor_country=country,
        visitor_geo_line=geo_line,
        visitor_geo_lookup_needed=geo_lookup_needed,
    )


@main_bp.route("/do-i-qualify/")
@main_bp.route("/do-i-qualify")
def do_i_qualify():
    """Shopify CRO readiness quiz — intro, 6 questions, scored result, book step."""
    return render_template("do_i_qualify.html")


@main_bp.route("/free-cro-audit/")
@main_bp.route("/free-cro-audit")
def free_cro_audit_landing():
    """VSL landing: video + booking → strategy session; Spark A/B test showcase when configured."""
    from app.services.spark_experiments import get_website_experiments

    experiments = get_website_experiments()
    return render_template(
        "how-we-improve-conversions.html",
        spark_experiments=experiments,
        spark_experiments_configured=spark_backend.enabled(),
    )


@main_bp.route("/pdp-redesign/")
@main_bp.route("/pdp-redesign")
def pdp_redesign_landing():
    """$500 PDP redesign offer — Meta cold traffic, Stripe Checkout primary CTA."""
    from app.services.pdp_redesign import get_calendly_url, get_meta_pixel_id, resolve_vertical

    vertical = resolve_vertical(request.args.get("v"))
    return render_template(
        "landing_pages/pdp_redesign.html",
        vertical=vertical,
        calendly_url=get_calendly_url(),
        meta_pixel_id=get_meta_pixel_id(),
        stripe_ready=bool(current_app.config.get("STRIPE_SECRET_KEY")),
    )


@main_bp.route("/pdp-redesign/checkout", methods=["GET", "POST"])
def pdp_redesign_checkout():
    """Create Stripe Checkout Session and redirect. Persists UTMs in session metadata."""
    from app.services.pdp_redesign import (
        append_query,
        collect_utm_params,
        create_checkout_session,
        resolve_vertical,
        stripe_configured,
    )

    args = request.values
    utm = collect_utm_params(args)
    vertical = resolve_vertical(args.get("v"))
    position = (args.get("position") or "hero").strip()[:40]

    cancel_params = dict(utm)
    if vertical["key"] != "default":
        cancel_params["v"] = vertical["key"]
    cancel_url = append_query(url_for("main.pdp_redesign_landing", _external=True), cancel_params)
    success_params = dict(utm)
    if vertical["key"] != "default":
        success_params["v"] = vertical["key"]
    success_base = url_for("main.pdp_redesign_thanks", _external=True)
    success_url = append_query(success_base, success_params)
    # Stripe replaces {CHECKOUT_SESSION_ID}
    success_url = (
        success_url
        + ("&" if "?" in success_url else "?")
        + "session_id={CHECKOUT_SESSION_ID}"
    )

    if not stripe_configured():
        if current_app.config.get("DEBUG"):
            return redirect(
                append_query(
                    url_for("main.pdp_redesign_thanks"),
                    {**utm, "dev": "1", **({"v": vertical["key"]} if vertical["key"] != "default" else {})},
                )
            )
        return (
            "Stripe is not configured. Set STRIPE_SECRET_KEY to enable checkout.",
            503,
        )

    metadata = {
        "offer": "pdp_redesign",
        "position": position,
        "vertical": vertical["key"],
        **utm,
    }
    try:
        checkout_url = create_checkout_session(
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={k: str(v)[:500] for k, v in metadata.items() if v},
        )
    except Exception as e:
        current_app.logger.exception("PDP redesign Stripe checkout failed: %s", e)
        return ("Checkout unavailable right now. Please try again shortly.", 502)

    return redirect(checkout_url, code=303)


@main_bp.route("/pdp-redesign/thanks/")
@main_bp.route("/pdp-redesign/thanks")
def pdp_redesign_thanks():
    """Post-purchase thank-you: intake form (3 questions) + optional Calendly."""
    from app.services.pdp_redesign import get_calendly_url, get_meta_pixel_id, retrieve_checkout_session

    session_id = (request.args.get("session_id") or "").strip()
    is_dev = current_app.config.get("DEBUG") and request.args.get("dev") == "1"
    stripe_info = retrieve_checkout_session(session_id) if session_id else None
    paid = is_dev or (stripe_info and stripe_info.get("payment_status") == "paid")
    if not paid and not is_dev and not session_id:
        return redirect(url_for("main.pdp_redesign_landing"))

    email = (stripe_info or {}).get("email") or ""
    name = (stripe_info or {}).get("name") or ""
    return render_template(
        "landing_pages/pdp_redesign_thanks.html",
        calendly_url=get_calendly_url(),
        meta_pixel_id=get_meta_pixel_id(),
        customer_email=email,
        customer_name=name,
        session_id=session_id,
        is_dev=is_dev,
        paid=bool(paid or is_dev),
    )


@main_bp.route("/pdp-redesign/intake", methods=["POST"])
def pdp_redesign_intake():
    """Save post-purchase intake (product URL, platform, off-limits)."""
    if _rate_limited("pdp_intake", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or request.form or {}
    email = (data.get("email") or "").strip()
    fname = (data.get("name") or data.get("fname") or "").strip() or "Buyer"
    product_url = (data.get("product_url") or data.get("website_url") or "").strip()
    platform = (data.get("platform") or "").strip()
    off_limits = (data.get("off_limits") or "").strip()
    session_id = (data.get("session_id") or "").strip()

    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please enter a valid email."}), 400
    if not product_url:
        return jsonify({"success": False, "error": "Please enter your best-selling product page URL."}), 400
    if not platform:
        return jsonify({"success": False, "error": "Please tell us your platform."}), 400

    stage_bits = [f"platform={platform[:80]}"]
    if off_limits:
        stage_bits.append(f"off_limits={off_limits[:200]}")
    if session_id:
        stage_bits.append(f"stripe={session_id[:66]}")
    business_stage = " | ".join(stage_bits)[:120]

    form_page_url = _ingest_form_page_url(data) or request.referrer
    _save_lead(
        fname,
        email,
        "pdp_intake",
        resource_slug=None,
        business_stage=business_stage,
        website_url=product_url[:500],
        form_page_url=form_page_url,
        skip_background_cro_scan=True,
        enroll_nurture_override=False,
    )
    _notify_slack_lead(
        fname,
        email,
        "pdp_intake",
        business_stage=business_stage,
        website_url=product_url[:500],
        slack_headline="*$500 PDP Redesign — intake submitted*",
        event="intake_submitted",
    )
    return jsonify({"success": True})


def _ingest_form_page_url(data: dict | None) -> str | None:
    """Resolve Spark `form_page_url` from JSON body or Referer. See docs/SPARK_SITE_LEAD_API.md."""
    d = data if isinstance(data, dict) else {}
    for k in ("form_page_url", "page_url", "submission_url"):
        v = (d.get(k) or "").strip()
        if v:
            return v
    ref = (request.referrer or "").strip()
    return ref or None


def _save_lead(
    fname: str,
    email: str,
    submission_type: str,
    resource_slug: str | None = None,
    business_stage: str | None = None,
    website_url: str | None = None,
    form_page_url: str | None = None,
    orders_per_month: str | None = None,
    conversion_rate: str | None = None,
    average_order_value: str | None = None,
    *,
    skip_background_cro_scan: bool = False,
    enroll_nurture_override: bool | None = None,
) -> None:
    """Persist lead to Postgres if DATABASE_URL is set. Logs errors, does not raise.

    When Spark is enabled, forwards to POST /api/site/lead — see docs/SPARK_SITE_LEAD_API.md.
    Nurture enrollment is controlled by SPARK_NURTURE_ENROLLMENT_TYPES (submission_type list).
    """
    if spark_backend.enabled():
        # CRO scan: submit-email posts once via register_nurture_cro_scan → Spark /api/site/lead
        # (avoids duplicate contact + nurture rows).
        if submission_type == "cro_scan":
            return
        try:
            from app.config import spark_background_cro_scan_after_ingest_enabled

            ok = spark_backend.post_form_lead(
                fname=fname,
                email=email,
                submission_type=submission_type,
                resource_slug=resource_slug,
                business_stage=business_stage,
                website_url=website_url,
                lead_origin="sparksmetrics.com",
                form_page_url=form_page_url,
                orders_per_month=orders_per_month,
                conversion_rate=conversion_rate,
                average_order_value=average_order_value,
                enroll_nurture_override=enroll_nurture_override,
            )
            if (
                ok
                and submission_type == "cro_cost_roi"
                and (website_url or "").strip()
            ):
                store_for_scan = _normalize_shopify_url(website_url) or (website_url or "").strip()
                _enqueue_cro_scan(
                    store_for_scan,
                    email,
                    fname,
                    delivery_mode="funnel",
                    spark_attach_submission_type="cro_cost_roi",
            )
            if (
                not skip_background_cro_scan
                and ok
                and (website_url or "").strip()
                and spark_background_cro_scan_after_ingest_enabled()
                and submission_type != "cro_cost_roi"
            ):
                _maybe_enqueue_lead_magnet_background_scan(
                    website_url=website_url,
                    email=email,
                    fname=fname,
                    submission_type=submission_type,
                )
        except Exception as e:
            current_app.logger.warning("spark_backend site-lead failed: %s", e)
        return
    if not current_app.config.get("SQLALCHEMY_DATABASE_URI"):
        return
    try:
        lead = Lead(
            fname=fname,
            email=email,
            submission_type=submission_type,
            resource_slug=resource_slug,
            business_stage=(business_stage or "").strip() or None,
            website_url=(website_url or "").strip() or None,
        )
        db.session.add(lead)
        db.session.commit()
    except Exception as e:
        current_app.logger.warning("Failed to save lead: %s", e)
        db.session.rollback()


def _sync_lead_to_brevo(
    fname: str,
    email: str,
    submission_type: str,
    resource_slug: str | None = None,
    business_stage: str | None = None,
    website_url: str | None = None,
) -> None:
    """Add or update contact in Brevo if BREVO_API_KEY is set. Logs errors, does not raise."""
    if spark_backend.enabled():
        return
    api_key = (current_app.config.get("BREVO_API_KEY") or "").strip()
    if not api_key:
        current_app.logger.info("Brevo: BREVO_API_KEY not set in .env, skipping contact sync")
        return
    list_ids = list(current_app.config.get("BREVO_LIST_IDS") or [])
    if submission_type == "resource" and resource_slug == "13-bulletproof-strategies":
        cro_ebook_id = current_app.config.get("BREVO_CRO_EBOOK_LIST_ID")
        if cro_ebook_id and cro_ebook_id not in list_ids:
            list_ids.append(cro_ebook_id)
    if submission_type == "audit":
        audit_list_id = current_app.config.get("BREVO_AUDIT_LIST_ID")
        if audit_list_id and audit_list_id not in list_ids:
            list_ids.append(audit_list_id)
    if submission_type == "cro_scan":
        cro_scan_list_id = current_app.config.get("BREVO_CRO_SCAN_LIST_ID")
        if cro_scan_list_id and cro_scan_list_id not in list_ids:
            list_ids.append(cro_scan_list_id)
    if submission_type == "cro_cost_roi":
        audit_list_id = current_app.config.get("BREVO_AUDIT_LIST_ID")
        if audit_list_id and audit_list_id not in list_ids:
            list_ids.append(audit_list_id)
    if submission_type == "newsletter":
        newsletter_list_id = current_app.config.get("BREVO_NEWSLETTER_LIST_ID")
        if newsletter_list_id and newsletter_list_id not in list_ids:
            list_ids.append(newsletter_list_id)
    attributes = {"FNAME": fname}
    if business_stage:
        attributes["BUSINESS_STAGE"] = business_stage
    if website_url:
        attributes["WEBSITE_URL"] = website_url
    payload = {
        "email": email,
        "attributes": attributes,
        "updateEnabled": True,
    }
    if list_ids:
        payload["listIds"] = list_ids
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning(
            "Brevo sync skipped: install requests with: pip install requests"
        )
        return
    try:
        r = requests.post(
            BREVO_CONTACTS_URL,
            json=payload,
            headers={"api-key": api_key, "Content-Type": "application/json"},
            timeout=10,
        )
        if r.status_code in (200, 201, 204):
            current_app.logger.info("Brevo: contact synced for %s (lists: %s)", email, list_ids)
        else:
            current_app.logger.warning(
                "Brevo contact sync failed: HTTP %s – %s", r.status_code, (r.text or "")[:400]
            )
    except Exception as e:
        current_app.logger.warning("Brevo contact sync error: %s", e)


def _notify_slack_cro_scan_submit(raw_value: str) -> None:
    """Post to Slack every time someone submits the CRO scan form (button press + value). Logs errors, does not raise."""
    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return
    display = _slack_escape((raw_value or "").strip()[:300]) or "(empty)"
    text = "CRO scan form submitted: {}".format(display)
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": text},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


def _notify_slack_cro_scan_non_shopify(store_url: str) -> None:
    """Post to Slack when someone submits a URL that is not detected as Shopify (scan still runs with generic discovery)."""
    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return
    text = "CRO scan: non-Shopify (generic ecommerce) URL submitted – scan will use category + product discovery: {}".format(_slack_escape(store_url))
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": text},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


def _notify_slack_cro_scan_url(store_url: str) -> None:
    """Post to Slack when someone submits the CRO scan URL successfully. Logs errors, does not raise."""
    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return
    text = "CRO scan URL submitted: {}".format(_slack_escape(store_url))
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": text},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


def _notify_slack_sparksmetrics_cro_cost_roi(
    *,
    fname: str,
    email: str,
    website_url: str | None,
    business_stage: str | None,
    spark_scan_started: bool,
) -> None:
    """Post to #sparksmetrics (dedicated webhook) when someone completes the CRO cost/ROI email step."""
    webhook_url = (current_app.config.get("SLACK_SPARKSMETRICS_WEBHOOK_URL") or "").strip() or (
        current_app.config.get("SLACK_WEBHOOK_URL") or ""
    ).strip()
    if not webhook_url:
        return
    fname, email = _slack_escape(fname), _slack_escape(email)
    website_url, business_stage = _slack_escape(website_url), _slack_escape(business_stage)
    lines = [
        "*New lead · form_success*",
        "• Form: `ccr-lead-form` — CRO Cost / ROI Calculator",
        "• Lead type: `cro_cost_roi`",
        f"• Name: *{fname}* ({email})",
    ]
    if website_url:
        lines.append(f"• Website: {website_url}")
    if business_stage:
        lines.append(f"• Calculator snapshot: {business_stage}")
    lines.append(
        "Spark: CRO scan pipeline started (funnel attach)."
        if spark_scan_started
        else "Spark: not configured — scan not started from marketing app."
    )
    text = "\n".join(lines)
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": text},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


_SLACK_RESOURCE_LABELS: dict[str, str] = {
    "13-bulletproof-strategies": "CRO Ebook — 13 Bulletproof Strategies",
    "7-questions-cro-agency": "CRO Ebook — 7 Questions for a CRO Agency",
    "vsl-free-cro-video": "Free CRO Video (VSL Gate)",
}

_SLACK_FORM_IDS: dict[str, str] = {
    "audit": "lead-form",
    "resource": "lead-form",
    "cro_scan": "cro-scan-form",
    "cro_cost_roi": "ccr-lead-form",
    "strategy_session": "mss-funnel",
    "pdp_intake": "pdp-redesign-intake",
    "newsletter": "newsletter-form",
}


def _derive_lead_type(submission_type: str, resource_slug: str | None = None) -> str:
    if submission_type == "audit":
        return "audit"
    if submission_type == "cro_scan":
        return "cro_scan"
    if submission_type == "cro_cost_roi":
        return "cro_cost_roi"
    if submission_type == "strategy_session":
        return "strategy_session"
    if submission_type == "pdp_intake":
        return "pdp_intake"
    if resource_slug == "vsl-free-cro-video":
        return "vsl"
    if submission_type == "resource":
        return "ebook"
    return submission_type or "unknown"


def _derive_form_name(
    submission_type: str,
    resource_slug: str | None,
    lead_type: str,
    explicit: str | None = None,
) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if resource_slug and resource_slug in _SLACK_RESOURCE_LABELS:
        return _SLACK_RESOURCE_LABELS[resource_slug]
    if lead_type == "audit":
        return "Free CRO Audit"
    if lead_type == "cro_scan":
        return "CRO Scan"
    if lead_type == "cro_cost_roi":
        return "CRO Cost / ROI Calculator"
    if lead_type == "strategy_session":
        return "30 Minute Strategy Session"
    if lead_type == "pdp_intake":
        return "PDP Redesign Intake"
    if lead_type == "newsletter":
        return "CRO Newsletter (popup)"
    if lead_type == "vsl":
        return "Free CRO Video (VSL Gate)"
    if lead_type == "ebook":
        return "Resource Download"
    return _SLACK_FORM_IDS.get(submission_type, submission_type)


def _build_slack_lead_lines(
    *,
    fname: str,
    email: str,
    form_id: str,
    form_name: str,
    lead_type: str,
    resource_slug: str | None = None,
    business_stage: str | None = None,
    website_url: str | None = None,
    slack_headline: str | None = None,
    event: str = "form_success",
) -> list[str]:
    fname, email = _slack_escape(fname), _slack_escape(email)
    business_stage, website_url = _slack_escape(business_stage), _slack_escape(website_url)
    resource_slug = _slack_escape(resource_slug) if resource_slug else resource_slug
    lines = []
    if slack_headline and slack_headline.strip():
        lines.append(slack_headline.strip())
    lines.append(f"*New lead · {event}*")
    lines.append(f"• Form: `{form_id}` — {form_name}")
    lines.append(f"• Lead type: `{lead_type}`")
    if resource_slug:
        res_label = _SLACK_RESOURCE_LABELS.get(resource_slug, resource_slug)
        lines.append(f"• Resource: `{resource_slug}` ({res_label})")
    lines.append(f"• Name: *{fname}* ({email})")
    if business_stage:
        if lead_type == "cro_scan":
            lines.append(f"• Orders per month: {business_stage}")
        elif lead_type == "cro_cost_roi":
            lines.append(f"• Calculator snapshot: {business_stage}")
        else:
            lines.append(f"• Order volume / stage: {business_stage}")
    if website_url:
        lines.append(f"• Website: {website_url}")
    return lines


def _notify_slack_simple(text: str) -> None:
    """Fire a plain-text Slack message. Logs errors, does not raise."""
    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return
    try:
        import requests as _requests
        r = _requests.post(webhook_url, json={"text": text}, headers={"Content-Type": "application/json"}, timeout=5)
        if r.status_code != 200:
            current_app.logger.warning("Slack simple notify failed: %s", r.status_code)
    except Exception as e:
        current_app.logger.warning("Slack simple notify error: %s", e)


def _notify_slack_lead(
    fname: str,
    email: str,
    submission_type: str,
    resource_slug: str | None = None,
    business_stage: str | None = None,
    website_url: str | None = None,
    slack_headline: str | None = None,
    *,
    form_id: str | None = None,
    form_name: str | None = None,
    lead_type: str | None = None,
    event: str = "form_success",
) -> None:
    """Post a structured message to Slack when a lead is submitted. Logs errors, does not raise."""
    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return
    resolved_lead_type = lead_type or _derive_lead_type(submission_type, resource_slug)
    resolved_form_id = form_id or _SLACK_FORM_IDS.get(submission_type, "lead-form")
    resolved_form_name = _derive_form_name(
        submission_type, resource_slug, resolved_lead_type, form_name
    )
    text = "\n".join(
        _build_slack_lead_lines(
            fname=fname,
            email=email,
            form_id=resolved_form_id,
            form_name=resolved_form_name,
            lead_type=resolved_lead_type,
            resource_slug=resource_slug,
            business_stage=business_stage,
            website_url=website_url,
            slack_headline=slack_headline,
            event=event,
        )
    )
    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": text},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


@main_bp.route("/client-event", methods=["POST"])
def client_event():
    """Receive lightweight client-side diagnostic events (beacon/POST)."""
    if _rate_limited("client_event", per_ip=120):
        return ("", 204)
    try:
        data = request.get_json(silent=True) or {}
        current_app.logger.info("Client event received: %s", json.dumps(data or {}, ensure_ascii=False))
        try:
            from pathlib import Path

            log_dir = Path(__file__).resolve().parents[1] / "client_logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            fp = log_dir / "client_events.jsonl"
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "data": data}, ensure_ascii=False) + "\n")
        except Exception as e:
            current_app.logger.warning("Failed to persist client event to file: %s", e)

        # Slack ping for audit modal open on /free-cro-audit/
        if data.get("event_type") == "audit_modal_open":
            _notify_slack_simple(
                f"👁 *CRO Audit page* — someone opened the audit form\n> {_slack_escape(str(data.get('page_url') or '').strip()[:300]) or '(no URL)'}"
            )
    except Exception as e:
        current_app.logger.warning("Failed to record client event: %s", e)
    return ("", 204)


@main_bp.route("/webhook/calendly", methods=["POST"])
def calendly_webhook():
    """
    Receive Calendly webhooks (invitee.created, invitee.canceled, etc).
    Persist to file and optionally save invitee as a lead if email is present.
    """
    if _rate_limited("calendly_webhook", per_ip=120):
        return jsonify({"status": "rate_limited"}), 429
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    try:
        current_app.logger.info("Calendly webhook received: %s", json.dumps(data or {}, ensure_ascii=False)[:2000])
    except Exception:
        pass
    # persist webhook payload
    try:
        from pathlib import Path

        log_dir = Path(__file__).resolve().parents[1] / "calendly_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fp = log_dir / "calendar_webhooks.jsonl"
        with fp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "payload": data}, ensure_ascii=False) + "\n")
    except Exception as e:
        current_app.logger.warning("Failed to persist calendly webhook: %s", e)

    # Attempt to save invitee as a lead if present (non-blocking)
    try:
        payload = data.get("payload") if isinstance(data, dict) else None
        invitee = None
        # Calendly webhook shapes vary; try common locations
        if isinstance(payload, dict):
            invitee = payload.get("invitee") or payload.get("questions_and_answers") or payload.get("event") and payload.get("event").get("invitee")
        if not invitee and isinstance(data, dict):
            # fallback older shapes
            invitee = data.get("invitee") or data.get("resource") or None
        email = None
        fname = None
        if isinstance(invitee, dict):
            email = (invitee.get("email") or invitee.get("email_address") or invitee.get("contact") or None)
            fname = invitee.get("name") or invitee.get("first_name") or None
        # If we have an email, save as a lead record (non-blocking)
        if email:
            try:
                # derive a short fname if absent
                use_fname = (fname or "").strip() or (email.split("@", 1)[0] if "@" in email else "")
                _save_lead(use_fname, email, "calendly", resource_slug=None)
            except Exception as e:
                current_app.logger.warning("Failed to save calendly lead: %s", e)
    except Exception:
        pass

    # Respond to Calendly quickly
    return jsonify({"status": "ok"})


@main_bp.route("/_admin/client-events")
def admin_client_events():
    """Return recent client events (only accessible from localhost)."""
    # Allow access only from localhost for safety
    remote = request.remote_addr or ""
    if remote not in ("127.0.0.1", "::1", "localhost"):
        abort(404)
    # Behind nginx every request comes from 127.0.0.1; nginx always adds these headers, direct local calls don't.
    if request.headers.get("X-Real-IP") or request.headers.get("X-Forwarded-For"):
        abort(404)
    try:
        from pathlib import Path

        log_dir = Path(__file__).resolve().parents[1] / "client_logs"
        fp = log_dir / "client_events.jsonl"
        if not fp.exists():
            return jsonify({"events": []})
        lines = fp.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        # return last 100 events
        last = lines[-100:]
        events = []
        for l in last:
            try:
                events.append(json.loads(l))
            except Exception:
                events.append({"raw": l})
        return jsonify({"events": events})
    except Exception:
        abort(500)


def _merge_audit_lead_metrics_postgres(
    *,
    fname: str,
    email: str,
    website_url: str | None,
    business_stage: str | None,
) -> None:
    """When Spark is off: attach audit metrics to the latest audit row for this email, or insert one."""
    if not current_app.config.get("SQLALCHEMY_DATABASE_URI"):
        return
    try:
        lead = (
            Lead.query.filter_by(email=email, submission_type="audit")
            .order_by(Lead.id.desc())
            .first()
        )
        if lead:
            if fname:
                lead.fname = fname
            if business_stage:
                lead.business_stage = business_stage
            if (website_url or "").strip():
                lead.website_url = (website_url or "").strip()
        else:
            db.session.add(
                Lead(
                    fname=fname or (email.split("@", 1)[0] if "@" in email else "there"),
                    email=email,
                    submission_type="audit",
                    resource_slug=None,
                    business_stage=(business_stage or "").strip() or None,
                    website_url=(website_url or "").strip() or None,
                )
            )
        db.session.commit()
    except Exception as e:
        current_app.logger.warning("Failed to merge audit lead metrics (postgres): %s", e)
        db.session.rollback()


_STRATEGY_SESSION_STEP_LABELS = {
    2: "annual revenue",
    3: "first name",
    4: "email",
    5: "store URL (form complete — Calendly next)",
    6: "reached Calendly scheduling",
}


def _persist_strategy_session_step(record: dict) -> None:
    """Append each funnel step to JSONL (including partial / no-email steps)."""
    try:
        log_dir = Path(__file__).resolve().parents[1] / "strategy_session_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fp = log_dir / "steps.jsonl"
        with fp.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {"ts": datetime.now(timezone.utc).isoformat(), **record},
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception as e:
        current_app.logger.warning("Failed to persist strategy session step: %s", e)


def _notify_slack_strategy_session_step(
    *,
    step: int,
    funnel_session_id: str,
    annual_revenue: str | None = None,
    fname: str | None = None,
    email: str | None = None,
    website_url: str | None = None,
    visitor_country: str | None = None,
    completed: bool = False,
) -> None:
    """Slack alert for each strategy-session funnel answer (complete or abandoned)."""
    webhook_url = (current_app.config.get("SLACK_SPARKSMETRICS_WEBHOOK_URL") or "").strip() or (
        current_app.config.get("SLACK_WEBHOOK_URL") or ""
    ).strip()
    if not webhook_url:
        return
    # The standalone page opens straight on Calendly (step 6), so a step with no answers is just a page view.
    if not completed and not any((annual_revenue, fname, email, website_url)):
        return

    annual_revenue, fname, email = _slack_escape(annual_revenue), _slack_escape(fname), _slack_escape(email)
    website_url, visitor_country = _slack_escape(website_url), _slack_escape(visitor_country)
    funnel_session_id = _slack_escape(funnel_session_id)
    field_label = _STRATEGY_SESSION_STEP_LABELS.get(step, f"step {step}")
    status = "completed funnel" if completed else "did not finish funnel"
    lines = [
        f"*Strategy session · form_step {step}/6* — {field_label} ({status})",
        "• Form: `mss-funnel` — 30 Minute Strategy Session",
        "• Lead type: `strategy_session`",
        f"• Session: `{funnel_session_id}`",
    ]
    if annual_revenue:
        lines.append(f"Annual revenue: {annual_revenue}")
    if fname:
        lines.append(f"First name: {fname}")
    if email:
        lines.append(f"Email: {email}")
    if website_url:
        lines.append(f"Website: {website_url}")
    if visitor_country:
        lines.append(f"Visitor country: {visitor_country}")

    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": "\n".join(lines)},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


def _save_strategy_session_lead(
    *,
    step: int,
    funnel_session_id: str,
    fname: str | None,
    email: str,
    annual_revenue: str | None,
    website_url: str | None,
    form_page_url: str | None,
    visitor_country: str | None,
    completed: bool,
) -> None:
    """Upsert lead in Spark/Postgres when we have a valid email."""
    business_stage = (annual_revenue or "").strip() or None
    use_fname = (fname or "").strip() or (email.split("@", 1)[0] or "").strip() or "there"
    website_norm = None
    if website_url:
        website_norm = _normalize_shopify_url(website_url) or website_url

    if spark_backend.enabled():
        payload: dict[str, Any] = {
            "fname": use_fname,
            "email": email,
            "submission_type": "strategy_session",
            "lead_origin": "sparksmetrics.com",
            "business_stage": business_stage,
            "website_url": website_norm,
            "form_page_url": form_page_url,
            "funnel_session_id": funnel_session_id,
            "strategy_session_step": step,
            "funnel_completed": completed,
            "enroll_nurture": True,
        }
        if visitor_country:
            payload["visitor_country"] = visitor_country
        try:
            ok, _ = spark_backend.post_site_lead(payload, timeout=25)
            if (
                ok
                and website_norm
                and spark_backend.enabled()
            ):
                from app.config import spark_background_cro_scan_after_ingest_enabled

                if spark_background_cro_scan_after_ingest_enabled():
                    _maybe_enqueue_lead_magnet_background_scan(
                        website_url=website_norm,
                        email=email,
                        fname=use_fname,
                        submission_type="strategy_session",
                    )
        except Exception as e:
            current_app.logger.warning("spark_backend strategy_session step failed: %s", e)
        return

    if not current_app.config.get("SQLALCHEMY_DATABASE_URI"):
        return
    try:
        lead = Lead(
            fname=use_fname,
            email=email,
            submission_type="strategy_session",
            business_stage=business_stage,
            website_url=website_norm,
        )
        db.session.add(lead)
        db.session.commit()
    except Exception as e:
        current_app.logger.warning("Failed to save strategy session lead (postgres): %s", e)
        db.session.rollback()


_QUALIFY_QUIZ_QUESTION_LABELS = {
    "q1": "Ad spend per month",
    "q2": "Monthly revenue",
    "q3": "Conversion rate",
    "q4": "Monthly traffic",
    "q5": "CRO experience",
    "q6": "Biggest bottleneck",
}


def _format_qualify_quiz_answer_lines(answers: dict | None) -> list[str]:
    if not isinstance(answers, dict):
        return []
    lines: list[str] = []
    for qid in ("q3", "q1", "q2", "q4", "q5", "q6"):
        entry = answers.get(qid)
        if not isinstance(entry, dict):
            continue
        answer_label = _slack_escape(str(entry.get("label") or entry.get("value") or "").strip())
        if not answer_label:
            continue
        question_label = _QUALIFY_QUIZ_QUESTION_LABELS.get(qid, qid)
        lines.append(f"• {question_label}: {answer_label}")
    return lines


def _qualify_quiz_slack_already_sent(funnel_session_id: str) -> bool:
    if not funnel_session_id:
        return False
    try:
        log_dir = Path(__file__).resolve().parents[1] / "qualify_quiz_logs"
        marker = log_dir / f"{funnel_session_id}.slack_sent"
        return marker.is_file()
    except Exception:
        return False


def _mark_qualify_quiz_slack_sent(funnel_session_id: str) -> None:
    if not funnel_session_id:
        return
    try:
        log_dir = Path(__file__).resolve().parents[1] / "qualify_quiz_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        marker = log_dir / f"{funnel_session_id}.slack_sent"
        marker.write_text(datetime.utcnow().isoformat(), encoding="utf-8")
    except Exception as e:
        current_app.logger.warning("Failed to mark qualify quiz Slack sent: %s", e)


def _notify_slack_qualify_quiz_complete(
    *,
    funnel_session_id: str,
    qualified: bool,
    tier: str | None = None,
    score: int | None = None,
    revenue_left: str | None = None,
    fname: str | None = None,
    email: str | None = None,
    answers: dict | None = None,
    quiz_summary: str | None = None,
    form_page_url: str | None = None,
) -> None:
    """Slack alert when someone finishes the qualify quiz and reaches the thank-you step."""
    if _qualify_quiz_slack_already_sent(funnel_session_id):
        return

    webhook_url = (current_app.config.get("SLACK_SPARKSMETRICS_WEBHOOK_URL") or "").strip() or (
        current_app.config.get("SLACK_WEBHOOK_URL") or ""
    ).strip()
    if not webhook_url:
        return

    fname, email, tier = _slack_escape(fname), _slack_escape(email), _slack_escape(tier)
    revenue_left, form_page_url = _slack_escape(revenue_left), _slack_escape(form_page_url)
    quiz_summary = _slack_escape(quiz_summary)
    outcome = "Qualified — book step" if qualified else "Not qualified — ebook offer"
    lines = [
        f"*Qualify quiz · form_step* — {outcome}",
        "• Form: `qualify-quiz` — CRO Qualify Quiz",
        "• Lead type: `qualify_quiz`",
        f"• Session: `{_slack_escape(funnel_session_id)}`",
    ]
    if fname:
        lines.append(f"• Name: *{fname}*")
    if email:
        lines.append(f"• Email: {email}")
    if tier:
        lines.append(f"Tier: {tier}")
    if score is not None:
        lines.append(f"Score: {score}")
    if revenue_left:
        lines.append(f"Revenue opportunity: {revenue_left}")
    if form_page_url:
        lines.append(f"Page: {form_page_url}")
    if quiz_summary:
        lines.append(f"Summary: {quiz_summary}")

    answer_lines = _format_qualify_quiz_answer_lines(answers)
    lines.append("")
    lines.append("*Answers:*")
    if answer_lines:
        lines.extend(answer_lines)
    else:
        lines.append("_(none)_")

    try:
        import requests
    except ModuleNotFoundError:
        current_app.logger.warning("Slack notify skipped: install requests (pip install requests)")
        return
    try:
        r = requests.post(
            webhook_url,
            json={"text": "\n".join(lines)},
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Slack webhook failed: HTTP %s – %s", r.status_code, (r.text or "")[:200])
            return
        _mark_qualify_quiz_slack_sent(funnel_session_id)
    except Exception as e:
        current_app.logger.warning("Slack notify error: %s", e)


def _persist_qualify_quiz_lead(record: dict) -> None:
    try:
        log_dir = Path(__file__).resolve().parents[1] / "qualify_quiz_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
        sid = (record.get("funnel_session_id") or "unknown")[:32]
        path = log_dir / f"{ts}_{sid}.json"
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        current_app.logger.warning("Failed to persist qualify quiz lead: %s", e)


def _save_qualify_quiz_lead(
    *,
    email: str,
    fname: str | None,
    funnel_session_id: str,
    tier: str | None,
    score: int | None,
    revenue_left: str | None,
    quiz_summary: str | None,
    answers: dict | None,
    form_page_url: str | None,
) -> None:
    use_fname = (fname or "").strip() or (email.split("@", 1)[0] or "").strip() or "there"
    business_stage = None
    if isinstance(answers, dict):
        q2 = answers.get("q2") or {}
        if isinstance(q2, dict):
            business_stage = (q2.get("label") or "").strip() or None

    if spark_backend.enabled():
        payload: dict[str, Any] = {
            "fname": use_fname,
            "email": email,
            "submission_type": "qualify_quiz",
            "lead_origin": "sparksmetrics.com",
            "business_stage": business_stage,
            "form_page_url": form_page_url,
            "funnel_session_id": funnel_session_id,
            "funnel_completed": False,
            "enroll_nurture": False,
            "qualify_tier": tier,
            "qualify_score": score,
            "qualify_revenue_left": revenue_left,
            "qualify_quiz_summary": quiz_summary,
            "qualify_answers": answers,
        }
        try:
            spark_backend.post_site_lead(payload, timeout=25)
        except Exception as e:
            current_app.logger.warning("spark_backend qualify_quiz lead failed: %s", e)
        return

    if not current_app.config.get("SQLALCHEMY_DATABASE_URI"):
        return
    try:
        lead = Lead(
            fname=use_fname,
            email=email,
            submission_type="qualify_quiz",
            business_stage=business_stage,
        )
        db.session.add(lead)
        db.session.commit()
    except Exception as e:
        current_app.logger.warning("Failed to save qualify quiz lead (postgres): %s", e)
        db.session.rollback()


@main_bp.route("/qualify-quiz-lead", methods=["POST"])
def qualify_quiz_lead():
    """Capture quiz answers when a qualified lead reaches the book page."""
    if _rate_limited("qualify_quiz_lead", per_ip=60):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    funnel_session_id = (data.get("funnel_session_id") or "").strip()
    if not funnel_session_id:
        return jsonify({"success": False, "error": "Session id required"}), 400
    # Used in a file name (qualify_quiz_logs/<id>.slack_sent): no path characters.
    if not _SAFE_ID_RE.match(funnel_session_id):
        return jsonify({"success": False, "error": "Invalid session id"}), 400

    email = (data.get("email") or "").strip() or None
    fname = (data.get("fname") or "").strip() or None
    tier = (data.get("tier") or "").strip() or None
    try:
        score = int(data.get("score")) if data.get("score") is not None else None
    except (TypeError, ValueError):
        score = None
    revenue_left = (data.get("revenue_left") or "").strip() or None
    quiz_summary = (data.get("quiz_summary") or "").strip() or None
    answers = data.get("answers") if isinstance(data.get("answers"), dict) else None
    form_page_url = _ingest_form_page_url(data)

    record = {
        "funnel_session_id": funnel_session_id,
        "email": email,
        "fname": fname,
        "tier": tier,
        "score": score,
        "revenue_left": revenue_left,
        "quiz_summary": quiz_summary,
        "answers": answers,
        "form_page_url": form_page_url,
        "qualified": bool(data.get("qualified")),
    }
    _persist_qualify_quiz_lead(record)

    if data.get("quiz_completed"):
        _notify_slack_qualify_quiz_complete(
            funnel_session_id=funnel_session_id,
            qualified=bool(data.get("qualified")),
            tier=tier,
            score=score,
            revenue_left=revenue_left,
            fname=fname,
            email=email,
            answers=answers,
            quiz_summary=quiz_summary,
            form_page_url=form_page_url,
        )

    if email and re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        _save_qualify_quiz_lead(
            email=email,
            fname=fname,
            funnel_session_id=funnel_session_id,
            tier=tier,
            score=score,
            revenue_left=revenue_left,
            quiz_summary=quiz_summary,
            answers=answers,
            form_page_url=form_page_url,
        )

    return jsonify({"success": True})


@main_bp.route("/strategy-session-step", methods=["POST"])
def strategy_session_step():
    """Capture each strategy-session funnel answer; persist + Slack even if user abandons."""
    if _rate_limited("strategy_session_step", per_ip=60):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    try:
        step = int(data.get("step"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid step"}), 400
    if step not in _STRATEGY_SESSION_STEP_LABELS:
        return jsonify({"success": False, "error": "Invalid step"}), 400

    funnel_session_id = (data.get("funnel_session_id") or "").strip()
    if not funnel_session_id:
        return jsonify({"success": False, "error": "Session id required"}), 400
    if not _SAFE_ID_RE.match(funnel_session_id):
        return jsonify({"success": False, "error": "Invalid session id"}), 400

    annual_revenue = (data.get("annual_revenue") or "").strip() or None
    fname = (data.get("fname") or "").strip() or None
    email = (data.get("email") or "").strip() or None
    website_url = (data.get("website_url") or "").strip() or None
    visitor_country = (data.get("visitor_country") or "").strip() or None
    form_page_url = _ingest_form_page_url(data)
    completed = bool(data.get("completed"))

    record = {
        "step": step,
        "funnel_session_id": funnel_session_id,
        "annual_revenue": annual_revenue,
        "fname": fname,
        "email": email,
        "website_url": website_url,
        "visitor_country": visitor_country,
        "form_page_url": form_page_url,
        "completed": completed,
    }
    _persist_strategy_session_step(record)

    _notify_slack_strategy_session_step(
        step=step,
        funnel_session_id=funnel_session_id,
        annual_revenue=annual_revenue,
        fname=fname,
        email=email,
        website_url=website_url,
        visitor_country=visitor_country,
        completed=completed,
    )

    if email and re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        _save_strategy_session_lead(
            step=step,
            funnel_session_id=funnel_session_id,
            fname=fname,
            email=email,
            annual_revenue=annual_revenue,
            website_url=website_url,
            form_page_url=form_page_url,
            visitor_country=visitor_country,
            completed=completed,
        )

    return jsonify({"success": True})


@main_bp.route("/request-audit", methods=["POST"])
def request_audit():
    """Collect fname, email, website_url, and optional audit metrics; returns success (no file).

    Multistep modal (``audit_multistep_step``): **1** = capture contact + URL, Spark ingest, background
    CRO scan, Brevo/Slack; **2** = upsert metrics on the same contact (no second background scan;
    ``enroll_nurture: false`` on Spark so automation is not restarted).
    """
    if _rate_limited("request_audit", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    ms_raw = data.get("audit_multistep_step")
    ms_step: int | None
    try:
        ms_step = int(ms_raw) if ms_raw is not None and str(ms_raw).strip() != "" else None
    except (TypeError, ValueError):
        ms_step = None

    fname = (data.get("fname") or "").strip()
    email = (data.get("email") or "").strip()
    website_url = (data.get("website_url") or "").strip() or None
    orders_pm = (data.get("orders_per_month") or "").strip()
    cvr = (data.get("conversion_rate") or "").strip()
    aov = (data.get("average_order_value") or "").strip()
    form_page_url = _ingest_form_page_url(data)

    def _audit_not_ok_email():
        return not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email)

    if ms_step == 1:
        if not fname:
            return jsonify({"success": False, "error": "First name required"}), 400
        if _audit_not_ok_email():
            return jsonify({"success": False, "error": "Invalid email"}), 400
        if not website_url:
            return jsonify({"success": False, "error": "Store URL required"}), 400
        website_url = _normalize_shopify_url(website_url) or website_url
        _save_lead(
            fname,
            email,
            "audit",
            resource_slug=None,
            website_url=website_url,
            form_page_url=form_page_url,
            business_stage=None,
            orders_per_month=None,
            conversion_rate=None,
            average_order_value=None,
        )
        _sync_lead_to_brevo(
            fname,
            email,
            "audit",
            resource_slug=None,
            business_stage=None,
            website_url=website_url,
        )
        _notify_slack_lead(
            fname,
            email,
            "audit",
            resource_slug=None,
            business_stage=None,
            website_url=website_url,
            slack_headline="*CRO audit · step 1 of 2* — contact + store URL submitted (metrics may follow).",
        )
        return jsonify({"success": True})

    if ms_step == 2:
        if _audit_not_ok_email():
            return jsonify({"success": False, "error": "Invalid email"}), 400
        if not website_url:
            return jsonify({"success": False, "error": "Store URL required"}), 400
        if not orders_pm or not cvr or not aov:
            return jsonify(
                {
                    "success": False,
                    "error": "Orders per month, conversion rate, and AOV are required together.",
                }
            ), 400
        if not fname:
            fname = (email.split("@", 1)[0] or "").strip() or "there"
        website_url = _normalize_shopify_url(website_url) or website_url
        audit_business_stage = f"orders/mo: {orders_pm} | CVR: {cvr} | AOV: {aov}"
        if spark_backend.enabled():
            _save_lead(
                fname,
                email,
                "audit",
                resource_slug=None,
                website_url=website_url,
                form_page_url=form_page_url,
                business_stage=audit_business_stage,
                orders_per_month=orders_pm or None,
                conversion_rate=cvr or None,
                average_order_value=aov or None,
                skip_background_cro_scan=True,
                enroll_nurture_override=False,
            )
        else:
            _merge_audit_lead_metrics_postgres(
                fname=fname,
                email=email,
                website_url=website_url,
                business_stage=audit_business_stage,
            )
        _sync_lead_to_brevo(
            fname,
            email,
            "audit",
            resource_slug=None,
            business_stage=audit_business_stage,
            website_url=website_url,
        )
        _notify_slack_lead(
            fname,
            email,
            "audit",
            resource_slug=None,
            business_stage=audit_business_stage,
            website_url=website_url,
            slack_headline="*CRO audit · step 2 of 2* — orders, CVR & AOV submitted.",
        )
        return jsonify({"success": True})

    # Single-shot (no multistep): same payload as before
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if _audit_not_ok_email():
        return jsonify({"success": False, "error": "Invalid email"}), 400
    if not website_url:
        return jsonify({"success": False, "error": "Store URL required"}), 400
    website_url = _normalize_shopify_url(website_url) or website_url
    audit_business_stage: str | None = (data.get("business_stage") or "").strip() or None
    annual_revenue = (data.get("annual_revenue") or "").strip()
    if annual_revenue:
        audit_business_stage = (
            f"{audit_business_stage} | annual revenue: {annual_revenue}"
            if audit_business_stage
            else f"annual revenue: {annual_revenue}"
        )
    if orders_pm or cvr or aov:
        if not orders_pm or not cvr or not aov:
            return jsonify(
                {
                    "success": False,
                    "error": "Orders per month, conversion rate, and AOV are required together.",
                }
            ), 400
        audit_business_stage = f"orders/mo: {orders_pm} | CVR: {cvr} | AOV: {aov}"
    _save_lead(
        fname,
        email,
        "audit",
        resource_slug=None,
        website_url=website_url,
        form_page_url=form_page_url,
        business_stage=audit_business_stage,
        orders_per_month=orders_pm or None,
        conversion_rate=cvr or None,
        average_order_value=aov or None,
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "audit",
        resource_slug=None,
        business_stage=audit_business_stage,
        website_url=website_url,
    )
    _notify_slack_lead(
        fname,
        email,
        "audit",
        resource_slug=None,
        business_stage=audit_business_stage,
        website_url=website_url,
    )
    return jsonify({"success": True})


@main_bp.route("/download-resource", methods=["POST"])
def download_resource():
    """Collect fname and email for resource download; return download URL. Resource slug in body."""
    if _rate_limited("download_resource", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    fname = (data.get("fname") or "").strip()
    email = (data.get("email") or "").strip()
    slug = (data.get("resource") or "").strip()
    business_stage = (data.get("business_stage") or "").strip() or None
    website_url_lm = (data.get("website_url") or data.get("store_url") or "").strip() or None
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Invalid email"}), 400
    resource = RESOURCE_DOWNLOADS.get(slug) if slug else None
    if not resource:
        return jsonify({"success": False, "error": "Unknown resource"}), 400
    if website_url_lm:
        website_url_lm = _normalize_shopify_url(website_url_lm) or website_url_lm
    _save_lead(
        fname,
        email,
        "resource",
        resource_slug=slug or None,
        business_stage=business_stage,
        website_url=website_url_lm,
        form_page_url=_ingest_form_page_url(data),
        enroll_nurture_override=resource.get("enroll_nurture", False) or None,
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "resource",
        resource_slug=slug or None,
        business_stage=business_stage,
        website_url=website_url_lm,
    )
    _notify_slack_lead(
        fname,
        email,
        "resource",
        resource_slug=slug or None,
        business_stage=business_stage,
        website_url=website_url_lm,
    )
    if resource.get("gate_only"):
        payload: dict = {"success": True}
        redirect_endpoint = (resource.get("redirect_endpoint") or "").strip()
        if redirect_endpoint:
            payload["redirect_url"] = url_for(redirect_endpoint)
        return jsonify(payload)
    download_url = url_for("main.serve_download", slug=slug)
    return jsonify({"success": True, "download_url": download_url})


@main_bp.route("/newsletter/subscribe", methods=["POST"])
def newsletter_subscribe():
    """CRO newsletter signup (popup on site pages). Lead type 'newsletter': into Spark + Brevo
    newsletter list, no sales nurture sequence."""
    if _rate_limited("newsletter_subscribe", per_ip=10):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    if (data.get("company") or "").strip():  # honeypot: bots fill every field
        return jsonify({"success": True})
    fname = (data.get("fname") or "").strip()[:100]
    email = (data.get("email") or "").strip()[:254]
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please enter a valid email"}), 400
    _save_lead(
        fname,
        email,
        "newsletter",
        form_page_url=_ingest_form_page_url(data),
        enroll_nurture_override=False,
    )
    _sync_lead_to_brevo(fname, email, "newsletter")
    _notify_slack_lead(fname, email, "newsletter")
    return jsonify({"success": True})


@main_bp.route("/download/<slug>")
def serve_download(slug: str):
    """Serve a resource file as attachment. No HTML page—direct download. Not indexed (X-Robots-Tag)."""
    resource = RESOURCE_DOWNLOADS.get(slug.strip()) if slug else None
    if not resource or resource.get("gate_only"):
        abort(404)
    filename = resource["filename"]
    downloads_dir = Path(current_app.static_folder) / "downloads"
    path = downloads_dir / filename
    if not path.is_file():
        abort(404)
    resp = send_file(
        path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@main_bp.route("/analytics")
def analytics():
    """Marketing analytics & tracking service landing."""
    return render_template("analytics.html")


@main_bp.route("/spark-experiments/image", methods=["GET"])
def spark_experiment_image():
    """Proxy experiment screenshots from Spark.

    Disabled: public cards use anonymised /ab-tests/img/ replicas now, and Spark allows every experiment's
    images here (real client screenshots), so this proxy only exposed what the site no longer shows.
    """
    abort(404)
    if not spark_backend.enabled():
        abort(503)
    path = (request.args.get("path") or "").strip()
    if not path:
        abort(404)
    params = {"path": path}
    for key in ("w", "h", "q"):
        val = (request.args.get(key) or "").strip()
        if val:
            params[key] = val
    status, body, content_type = spark_backend.fetch_experiment_image(params=params)
    if status != 200 or not body:
        abort(404)
    resp = Response(body, mimetype=content_type or "image/webp")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@main_bp.route("/results")
def results():
    """Results & case studies — combined page."""
    from app.services.spark_experiments import get_website_experiments
    return render_template("results.html", spark_experiments=get_website_experiments())


@main_bp.route("/results/<slug>")
def case_study(slug):
    """Individual portfolio / case study page."""
    case = CASE_STUDIES.get(slug)
    if not case:
        abort(404)
    return render_template("case_study.html", case=case)


def _parse_blog_date(s: str):
    """Parse published_date 'DD Mon YYYY' for sorting. Returns datetime or datetime.min on failure."""
    if not s:
        return datetime.min
    try:
        return datetime.strptime(s.strip(), "%d %b %Y")
    except (ValueError, TypeError):
        return datetime.min


@main_bp.route("/blog")
def blog_index():
    """Blog overview page."""
    # Prefer scanning templates/blog/ so the index reflects templates present in templates/blog/.
    posts = _scan_blog_templates() or _load_blog_posts()
    posts = sorted(posts, key=lambda p: _parse_blog_date(p.get("published_date") or ""), reverse=True)
    return render_template("blog.html", posts=posts)


@main_bp.route("/blog/<slug>")
def blog_post(slug: str):
    """Individual blog post page (template per post)."""
    posts = _scan_blog_templates() or _load_blog_posts()
    post = next((p for p in posts if p.get("slug") == slug), None)
    if not post:
        abort(404)
    return render_template(post["template"], post=post)


@main_bp.route("/videos/")
@main_bp.route("/videos")
def videos_index():
    """All long YouTube videos as readable pages (written by tasks/video_autopilot.py)."""
    from app.video_pages import load_video_pages, timestamp

    pages = load_video_pages()
    tags = []
    for p in pages:
        for t in p.get("tags") or []:
            if t not in tags:
                tags.append(t)
    base = request.url_root.rstrip("/")
    schema = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": "Shopify CRO videos by Stijn Wollerich",
        "url": f"{base}{url_for('main.videos_index')}",
        "publisher": {"@id": "https://sparksmetrics.com/#org"},
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {"@type": "ListItem", "position": i + 1, "url": f"{base}{url_for('main.video_page', slug=p['slug'])}", "name": p["title"]}
                for i, p in enumerate(pages)
            ],
        },
    }
    return render_template("videos/index.html", pages=pages, tags=tags, schema=schema, ts=timestamp)


@main_bp.route("/videos/<slug>/")
@main_bp.route("/videos/<slug>")
def video_page(slug: str):
    """Companion page for one long YouTube video: summary, takeaways, chapters, article, FAQ, transcript."""
    from app.video_pages import get_video_page, iso_duration, plain, related_pages, rich, timestamp

    page = get_video_page(slug)
    if not page:
        abort(404)
    if request.path.endswith("/"):
        return redirect(url_for("main.video_page", slug=slug), code=301)
    base = request.url_root.rstrip("/")
    url = f"{base}{url_for('main.video_page', slug=slug)}"
    vid = page["youtube_id"]
    thumb = page.get("thumbnail") or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    published = page.get("published") or ""
    try:
        published_label = datetime.strptime(published, "%Y-%m-%d").strftime("%-d %b %Y")
    except ValueError:
        published_label = published
    stijn = {"@type": "Person", "name": "Stijn Wollerich", "url": "https://www.youtube.com/@stijnwollerich", "worksFor": {"@id": "https://sparksmetrics.com/#org"}}
    chapters = page.get("chapters") or []
    duration = page.get("duration_seconds") or 0
    video = {
        "@type": "VideoObject",
        "@id": f"{url}#video",
        "name": page.get("youtube_title") or page["title"],
        "description": plain(page.get("summary") or page.get("meta_description") or ""),
        "thumbnailUrl": [thumb],
        "uploadDate": published,
        "duration": iso_duration(duration),
        "embedUrl": f"https://www.youtube.com/embed/{vid}",
        "contentUrl": f"https://www.youtube.com/watch?v={vid}",
        "author": stijn,
        "publisher": {"@id": "https://sparksmetrics.com/#org"},
        "transcript": " ".join(t["text"] for t in page.get("transcript") or [])[:20000],
        "hasPart": [
            {
                "@type": "Clip",
                "name": c["title"],
                "startOffset": c["t"],
                "endOffset": chapters[i + 1]["t"] if i + 1 < len(chapters) else duration,
                "url": f"https://www.youtube.com/watch?v={vid}&t={c['t']}s",
            }
            for i, c in enumerate(chapters)
        ],
    }
    schema = {
        "@context": "https://schema.org",
        "@graph": [
            video,
            {
                "@type": "Article",
                "@id": f"{url}#article",
                "headline": page["title"],
                "description": page.get("meta_description") or "",
                "image": thumb,
                "datePublished": published,
                "dateModified": (page.get("updated") or page.get("generated_at") or published)[:10],
                "author": stijn,
                "publisher": {"@id": "https://sparksmetrics.com/#org"},
                "mainEntityOfPage": url,
                "video": {"@id": f"{url}#video"},
                "keywords": ", ".join(page.get("tags") or []),
                "abstract": plain(page.get("summary") or ""),
            },
            {
                "@type": "FAQPage",
                "@id": f"{url}#faq",
                "mainEntity": [
                    {"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": plain(f["a"])}}
                    for f in page.get("faq") or []
                ],
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{base}/"},
                    {"@type": "ListItem", "position": 2, "name": "Videos", "item": f"{base}{url_for('main.videos_index')}"},
                    {"@type": "ListItem", "position": 3, "name": page["title"], "item": url},
                ],
            },
        ],
    }
    return render_template(
        "videos/video_page.html",
        page=page,
        related=related_pages(page),
        schema=schema,
        published_label=published_label,
        ts=timestamp,
        rich=rich,
        plain=plain,
    )


@main_bp.route("/ab-tests/")
@main_bp.route("/ab-tests")
def ab_tests_index():
    """Winning A/B tests as anonymised case studies (written by tasks/case_study_autopilot.py)."""
    from app.case_studies import load_case_studies
    from app.library import current_member

    items = load_case_studies()
    page_types = []
    for c in items:
        if c.get("page_type") and c["page_type"] not in page_types:
            page_types.append(c["page_type"])
    base = request.url_root.rstrip("/")
    schema = {
        "@context": "https://schema.org",
        "@type": "CollectionPage",
        "name": "Winning A/B tests on Shopify stores",
        "url": f"{base}{url_for('main.ab_tests_index')}",
        "publisher": {"@id": "https://sparksmetrics.com/#org"},
        "mainEntity": {
            "@type": "ItemList",
            "itemListElement": [
                {"@type": "ListItem", "position": i + 1, "url": f"{base}{url_for('main.ab_test_page', slug=c['slug'])}", "name": c["title"]}
                for i, c in enumerate(items)
            ],
        },
    }
    member = current_member()
    resp = make_response(
        render_template("ab_tests/index.html", items=items, page_types=page_types, schema=schema, member=member)
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@main_bp.route("/ab-tests/img/<name>")
def ab_test_image(name: str):
    """Anonymised case study images (replicas only, written by the autopilot)."""
    from app.case_studies import image_file
    from app.library import current_member

    if not current_member():
        abort(404)
    path = image_file(name)
    if not path:
        abort(404)
    resp = send_file(path, mimetype="image/webp", max_age=60 * 60 * 24 * 7)
    resp.headers["Cache-Control"] = "private, max-age=604800"
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@main_bp.route("/ab-tests/replica/<name>")
def ab_test_replica(name: str):
    """The same anonymised replica images, public: used by the homepage fan, /free-redesign, the landing pages and the
    prospect video pages. /ab-tests/img/ stays members-only for the library; these files are in the public repo anyway."""
    from app.case_studies import image_file

    path = image_file(name)
    if not path:
        abort(404)
    resp = send_file(path, mimetype="image/webp", max_age=60 * 60 * 24 * 7)
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@main_bp.route("/ab-tests/<slug>/")
@main_bp.route("/ab-tests/<slug>")
def ab_test_page(slug: str):
    """One winning A/B test: before/after (anonymised), results, hypothesis, why it worked, FAQ."""
    from app.case_studies import get_case_study, related_case_studies
    from app.library import current_member

    cs = get_case_study(slug)
    if not cs:
        abort(404)
    if request.path.endswith("/"):
        return redirect(url_for("main.ab_test_page", slug=slug), code=301)
    if not current_member():
        return redirect(url_for("main.library_login", next=request.path, src="ab-test"))
    base = request.url_root.rstrip("/")
    url = f"{base}{url_for('main.ab_test_page', slug=slug)}"
    end_label = ""
    try:
        end_label = datetime.strptime((cs.get("end_date") or "")[:10], "%Y-%m-%d").strftime("%b %Y")
    except ValueError:
        pass
    img = lambda n: f"{base}{url_for('main.ab_test_image', name=n)}"
    schema = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Article",
                "@id": f"{url}#article",
                "headline": cs["title"],
                "description": cs.get("meta_description") or "",
                "abstract": cs.get("summary") or "",
                "image": [img(cs["images"]["winner"]), img(cs["images"]["control"])],
                "datePublished": (cs.get("generated_at") or "")[:10],
                "dateModified": (cs.get("generated_at") or "")[:10],
                "author": {"@type": "Person", "name": "Stijn Wollerich", "worksFor": {"@id": "https://sparksmetrics.com/#org"}},
                "publisher": {"@id": "https://sparksmetrics.com/#org"},
                "mainEntityOfPage": url,
                "about": ["A/B testing", "Conversion rate optimization", cs.get("page_type") or ""],
                "keywords": ", ".join(cs.get("tags") or []),
            },
            {
                "@type": "FAQPage",
                "@id": f"{url}#faq",
                "mainEntity": [
                    {"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": f["a"]}}
                    for f in cs.get("faq") or []
                ],
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{base}/"},
                    {"@type": "ListItem", "position": 2, "name": "A/B tests", "item": f"{base}{url_for('main.ab_tests_index')}"},
                    {"@type": "ListItem", "position": 3, "name": cs["title"], "item": url},
                ],
            },
        ],
    }
    resp = make_response(
        render_template("ab_tests/case_study.html", cs=cs, related=related_case_studies(cs), schema=schema, end_label=end_label)
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


# ---------------------------------------------------------------- free Library (login by email link)


@main_bp.app_context_processor
def _inject_library_member():
    from app.library import current_member

    return {"library_member": current_member()}


@main_bp.route("/library/login")
def library_login():
    """Login / sign-up for the free Library: first name + email, we email a login link."""
    from app.library import current_member, safe_next

    next_path = safe_next(request.args.get("next"))
    if current_member():
        return redirect(next_path)
    resp = make_response(
        render_template("library/login.html", next_path=next_path, src=(request.args.get("src") or "")[:60])
    )
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


@main_bp.route("/library/request-link", methods=["POST"])
def library_request_link():
    """Email a login link. Every request is a lead (submission_type 'library', resource_slug = where they came from)."""
    from app.library import EMAIL_RE, login_token, safe_next, send_login_email

    if _rate_limited("library_request_link", per_ip=10, global_limit=300):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    if (data.get("company") or "").strip():  # honeypot
        return jsonify({"success": True})
    fname = (data.get("fname") or "").strip()[:80]
    email = (data.get("email") or "").strip().lower()[:200]
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not EMAIL_RE.match(email):
        return jsonify({"success": False, "error": "Please enter a valid email"}), 400
    next_path = safe_next(data.get("next"))
    src = re.sub(r"[^a-z0-9-]", "", (data.get("src") or "").lower())[:60] or None
    link = url_for("main.library_enter", token=login_token(email, fname, next_path), _external=True)

    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("library login dry run (localhost): %s %s %s", fname, email, link)
        return jsonify({"success": True, "dry_run": True, "link": link})

    if not send_login_email(email, fname, link):
        current_app.logger.error("library login email failed for %s", email)
        return jsonify({"success": False, "error": "We couldn't send the email. Please try again in a minute."}), 502
    _save_lead(
        fname,
        email,
        "library",
        resource_slug=src,
        form_page_url=_ingest_form_page_url(data),
        skip_background_cro_scan=True,
        enroll_nurture_override=False,
    )
    _sync_lead_to_brevo(fname, email, "library", resource_slug=src)
    _notify_slack_lead(
        fname,
        email,
        "library",
        resource_slug=src,
        form_id="library-login",
        form_name="Sparksmetrics Library login (Winners Library, scorecards)",
        lead_type="library",
    )
    return jsonify({"success": True})


@main_bp.route("/library/enter/<token>")
def library_enter(token: str):
    """The emailed link: sets the member cookie for a year and goes back to where they were."""
    from app.library import COOKIE, COOKIE_DAYS, member_cookie_value, read_login_token, safe_next

    data = read_login_token(token)
    if not data:
        resp = make_response(render_template("library/login.html", next_path="/ab-tests", src="", expired=True))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp
    resp = redirect(safe_next(data.get("n")))
    resp.set_cookie(
        COOKIE,
        member_cookie_value(data.get("e", ""), data.get("f", "")),
        max_age=COOKIE_DAYS * 24 * 3600,
        secure=request.is_secure or request.headers.get("X-Forwarded-Proto") == "https",
        httponly=True,
        samesite="Lax",
    )
    return resp


@main_bp.route("/library/logout")
def library_logout():
    from app.library import COOKIE

    resp = redirect(url_for("main.index"))
    resp.delete_cookie(COOKIE)
    return resp


# ---------------------------------------------------------------- Live Fix (store submissions for on-camera fixes)


@main_bp.route("/live-fix/")
@main_bp.route("/live-fix")
def live_fix_landing():
    """Founders submit their store; Stijn picks stores and fixes them on camera for YouTube."""
    if request.path.endswith("/"):
        return redirect(url_for("main.live_fix_landing"), code=301)
    from app.video_pages import load_video_pages

    return render_template(
        "landing_pages/live_fix.html",
        revenue_options=APPLY_REVENUE_OPTIONS,
        videos=load_video_pages()[:12],
    )


@main_bp.route("/apply-live-fix", methods=["POST"])
def apply_live_fix():
    """Live Fix submission. Needs on-camera permission; qualified = $100k+/month (those get the free redesign offer too)."""
    if _rate_limited("apply_live_fix", per_ip=10):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    if (data.get("company") or "").strip():  # honeypot
        return jsonify({"success": True, "qualified": False})
    fname = (data.get("fname") or "").strip()[:80]
    email = (data.get("email") or "").strip()[:200]
    website_url = (data.get("website_url") or "").strip()[:500]
    page_url = (data.get("page_url") or "").strip()[:500]
    problem = re.sub(r"\s+", " ", (data.get("problem") or "").strip())[:600]
    found_via = (data.get("found_via") or "").strip()[:120]
    revenue = (data.get("monthly_revenue") or "").strip()
    permission = bool(data.get("permission"))
    revenue_map = {k: (label, ok) for k, label, ok in APPLY_REVENUE_OPTIONS}

    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Invalid email"}), 400
    if not website_url:
        return jsonify({"success": False, "error": "Store URL required"}), 400
    if revenue not in revenue_map:
        return jsonify({"success": False, "error": "Please pick your monthly revenue"}), 400
    if not permission:
        return jsonify({"success": False, "error": "We need your OK to show your store on camera"}), 400

    qualified = revenue_map[revenue][1]
    website_url = _normalize_shopify_url(website_url) or website_url
    parts = [f"qualified: {'yes' if qualified else 'no'}", f"revenue: {revenue_map[revenue][0]}", "on-camera OK: yes"]
    if page_url:
        parts.append(f"page: {page_url}")
    if problem:
        parts.append(f"problem: {problem}")
    if found_via:
        parts.append(f"found via: {found_via}")
    business_stage = " | ".join(parts)

    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("apply-live-fix dry run (localhost): %s %s %s", fname, email, business_stage)
        return jsonify({"success": True, "qualified": qualified, "dry_run": True})

    _save_lead(
        fname,
        email,
        "live_fix",
        website_url=website_url,
        form_page_url=_ingest_form_page_url(data),
        business_stage=business_stage,
        skip_background_cro_scan=True,
        enroll_nurture_override=False,
    )
    _sync_lead_to_brevo(fname, email, "live_fix", business_stage=business_stage, website_url=website_url)
    _notify_slack_lead(
        fname,
        email,
        "live_fix",
        business_stage=business_stage,
        website_url=website_url,
        slack_headline="*Live Fix submission (YouTube): " + ("QUALIFIED*" if qualified else "under $100k/month*"),
        form_id="live-fix-form",
        form_name="Live Fix submission (/live-fix)",
        lead_type="live_fix",
    )
    return jsonify({"success": True, "qualified": qualified})


@main_bp.route("/privacy-policy")
def privacy_policy():
    """Privacy policy."""
    return render_template("privacy_policy.html")


@main_bp.route("/terms-of-service")
def terms_of_service():
    """Terms of service (website, agency services, YouTube). /terms and /terms-and-conditions redirect here."""
    return render_template("terms_of_service.html")


def redirect_target_for_404(path: str):
    """Where a 404 address should 301 to, or None. Covers blog slugs written with hyphens instead of underscores (or the
    other way round; the old sitemap listed the hyphen versions) and a missing or extra trailing slash."""
    if path.startswith("/blog/"):
        slug = path[len("/blog/"):].strip("/")
        norm = slug.replace("_", "-").lower()
        for post in _scan_blog_templates() or _load_blog_posts():
            served = post.get("slug") or ""
            if served.replace("_", "-").lower() == norm:
                return url_for("main.blog_post", slug=served)
        return None
    if path.startswith(("/videos", "/ab-tests", "/v/")):
        # these routes handle the trailing slash themselves; retrying the other variant would loop on a 404
        return None
    alt = path.rstrip("/") if (path != "/" and path.endswith("/")) else path + "/"
    try:
        endpoint, _ = current_app.url_map.bind("localhost").match(alt, method="GET")
    except Exception:
        return None
    return alt if endpoint != "static" else None


@main_bp.route("/sitemap.xml")
def sitemap():
    """Generate sitemap XML with all public pages and case study URLs. Excludes /thank-you/ (noindex, post-lead redirect)."""
    pages = [
        ("main.index", {}),
        ("main.cro", {}),
        ("main.analytics", {}),
        ("main.results", {}),
        ("main.blog_index", {}),
        ("main.videos_index", {}),
        ("main.cro_ebook", {}),
        ("main.cro_cost_roi_landing", {}),
        ("main.live_fix_landing", {}),
        ("main.privacy_policy", {}),
        ("main.terms_of_service", {}),
    ]
    urls = []
    for endpoint, kwargs in pages:
        try:
            urls.append(url_for(endpoint, _external=True, **kwargs))
        except Exception:
            pass
    for slug in CASE_STUDIES:
        try:
            urls.append(url_for("main.case_study", slug=slug, _external=True))
        except Exception:
            pass
    for post in _scan_blog_templates() or _load_blog_posts():
        try:
            urls.append(url_for("main.blog_post", slug=post["slug"], _external=True))
        except Exception:
            pass
    from app.video_pages import load_video_pages

    for vp in load_video_pages():
        urls.append(url_for("main.video_page", slug=vp["slug"], _external=True))
    # /ab-tests is the members-only Winners Library (noindex), so it stays out of the sitemap.
    def escape_loc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;")

    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for loc in urls:
        xml_lines.append("  <url>")
        xml_lines.append(f"    <loc>{escape_loc(loc)}</loc>")
        xml_lines.append("  </url>")
    xml_lines.append("</urlset>")
    return Response("\n".join(xml_lines), mimetype="application/xml")


@main_bp.route("/free-ab-test/")
@main_bp.route("/free-ab-test")
def free_ab_test_landing():
    """Free A/B test offer — Meta cold traffic, application form."""
    return render_template("landing_pages/free_ab_test.html")


@main_bp.route("/apply-ab-test", methods=["POST"])
def apply_ab_test():
    """Accept free A/B test application: name, email, store URL, revenue, challenge."""
    if _rate_limited("apply_ab_test", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    fname = (data.get("fname") or "").strip()
    email = (data.get("email") or "").strip()
    website_url = (data.get("website_url") or "").strip() or None
    annual_revenue = (data.get("annual_revenue") or "").strip()
    challenge = (data.get("challenge") or "").strip()
    form_page_url = _ingest_form_page_url(data)

    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Invalid email"}), 400
    if not website_url:
        return jsonify({"success": False, "error": "Store URL required"}), 400

    website_url = _normalize_shopify_url(website_url) or website_url
    business_stage_parts = []
    if annual_revenue:
        business_stage_parts.append(f"revenue: {annual_revenue}")
    if challenge:
        business_stage_parts.append(f"challenge: {challenge}")
    business_stage = " | ".join(business_stage_parts) or None

    _save_lead(
        fname,
        email,
        "free_ab_test",
        resource_slug=None,
        website_url=website_url,
        form_page_url=form_page_url,
        business_stage=business_stage,
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "free_ab_test",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
    )
    _notify_slack_lead(
        fname,
        email,
        "free_ab_test",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
        slack_headline="*Free A/B test application* submitted.",
    )
    return jsonify({"success": True})


META_PIXEL_ID = "829320988492915"


def _send_meta_capi_event(
    event_name: str,
    *,
    event_id: str | None,
    email: str | None = None,
    first_name: str | None = None,
    source_url: str | None = None,
    custom_data: dict | None = None,
) -> None:
    """Send one event to the Meta Conversions API. No-op without META_CAPI_ACCESS_TOKEN.

    Uses the same event_id as the browser pixel so Meta deduplicates the two.
    """
    import hashlib
    import time

    token = (current_app.config.get("META_CAPI_ACCESS_TOKEN") or os.environ.get("META_CAPI_ACCESS_TOKEN") or "").strip()
    if not token:
        return

    def h(v: str | None) -> list[str] | None:
        v = (v or "").strip().lower()
        return [hashlib.sha256(v.encode()).hexdigest()] if v else None

    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    user_data = {
        "em": h(email),
        "fn": h(first_name),
        "client_ip_address": forwarded or request.remote_addr,
        "client_user_agent": request.headers.get("User-Agent"),
        "fbp": request.cookies.get("_fbp"),
        "fbc": request.cookies.get("_fbc"),
    }
    event = {
        "event_name": event_name,
        "event_time": int(time.time()),
        "action_source": "website",
        "event_source_url": source_url,
        "user_data": {k: v for k, v in user_data.items() if v},
        "custom_data": custom_data or {},
    }
    if event_id:
        event["event_id"] = event_id
    payload = {"data": [event]}
    test_code = (os.environ.get("META_CAPI_TEST_EVENT_CODE") or "").strip()
    if test_code:
        payload["test_event_code"] = test_code
    try:
        import requests

        r = requests.post(
            f"https://graph.facebook.com/v21.0/{META_PIXEL_ID}/events",
            params={"access_token": token},
            json=payload,
            timeout=5,
        )
        if r.status_code != 200:
            current_app.logger.warning("Meta CAPI %s failed: HTTP %s %s", event_name, r.status_code, (r.text or "")[:300])
    except Exception as e:
        current_app.logger.warning("Meta CAPI %s error: %s", event_name, e)


# Application LP for Meta cold traffic (/apply). Revenue + ad spend gate the booking step.
APPLY_REVENUE_OPTIONS = [
    ("under_50k", "Under $50k/month", False),
    ("50k_100k", "$50k to $100k/month", False),
    ("100k_250k", "$100k to $250k/month", True),
    ("250k_1m", "$250k to $1M/month", True),
    ("1m_plus", "$1M+/month", True),
]
APPLY_AD_SPEND_OPTIONS = [
    ("under_5k", "Under $5k/month"),
    ("5k_20k", "$5k to $20k/month"),
    ("20k_50k", "$20k to $50k/month"),
    ("50k_plus", "$50k+/month"),
]
APPLY_INDUSTRIES = {
    "food": "Food & beverage",
    "beauty": "Beauty & skincare",
    "fashion": "Fashion & apparel",
    "home": "Home & living",
    "health": "Health & supplements",
    "outdoor": "Outdoor & sports",
}


@main_bp.route("/apply/")
@main_bp.route("/apply")
def apply_cro_audit_landing():
    """Meta cold-traffic application page: form above the fold, proof below."""
    from app.services.spark_experiments import get_website_experiments

    industry_key = (request.args.get("industry") or "").strip().lower()
    if industry_key not in APPLY_INDUSTRIES:
        industry_key = ""
    return render_template(
        "landing_pages/apply_cro_audit.html",
        spark_experiments=get_website_experiments(),
        spark_experiments_configured=spark_backend.enabled(),
        revenue_options=APPLY_REVENUE_OPTIONS,
        ad_spend_options=APPLY_AD_SPEND_OPTIONS,
        industries=APPLY_INDUSTRIES,
        industry_key=industry_key,
    )


@main_bp.route("/apply-cro-audit", methods=["POST"])
def apply_cro_audit():
    """Application from /apply. Returns qualified=True when own brand + $100k+/month."""
    if _rate_limited("apply_cro_audit", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    fname = (data.get("fname") or "").strip()
    email = (data.get("email") or "").strip()
    website_url = (data.get("website_url") or "").strip()
    own_brand = (data.get("own_brand") or "").strip()
    revenue = (data.get("monthly_revenue") or "").strip()
    ad_spend = (data.get("ad_spend") or "").strip()
    industry = (data.get("industry") or "").strip().lower()
    form_page_url = _ingest_form_page_url(data)

    revenue_map = {k: (label, ok) for k, label, ok in APPLY_REVENUE_OPTIONS}
    ad_spend_map = dict(APPLY_AD_SPEND_OPTIONS)

    # own_brand and ad_spend are optional (the current form only asks revenue, URL, name, email).
    if own_brand not in ("", "yes", "no"):
        own_brand = ""
    if not website_url:
        return jsonify({"success": False, "error": "Store URL required"}), 400
    if revenue not in revenue_map:
        return jsonify({"success": False, "error": "Please pick your monthly revenue"}), 400
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Invalid email"}), 400

    qualified = own_brand != "no" and revenue_map[revenue][1]
    website_url = _normalize_shopify_url(website_url) or website_url
    parts = [
        f"qualified: {'yes' if qualified else 'no'}",
        f"revenue: {revenue_map[revenue][0]}",
    ]
    if own_brand:
        parts.append(f"own brand: {own_brand}")
    if ad_spend in ad_spend_map:
        parts.append(f"ad spend: {ad_spend_map[ad_spend]}")
    if industry in APPLY_INDUSTRIES:
        parts.append(f"industry: {APPLY_INDUSTRIES[industry]}")
    business_stage = " | ".join(parts)

    event_id = (data.get("event_id") or "").strip()[:100] or None

    # Local preview: never write test applications to Spark, Brevo, Slack or Meta.
    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("apply-cro-audit dry run (localhost): %s %s %s", fname, email, business_stage)
        return jsonify({"success": True, "qualified": qualified, "dry_run": True})

    if qualified:
        _send_meta_capi_event(
            "Lead",
            event_id=event_id,
            email=email,
            first_name=fname,
            source_url=form_page_url or request.referrer,
            custom_data={"content_name": "cro_audit_application", "revenue_band": revenue},
        )

    _save_lead(
        fname,
        email,
        "cro_audit_application",
        resource_slug=None,
        website_url=website_url,
        form_page_url=form_page_url,
        business_stage=business_stage,
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "cro_audit_application",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
    )
    _notify_slack_lead(
        fname,
        email,
        "cro_audit_application",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
        slack_headline=(
            "*CRO audit application: QUALIFIED*" if qualified else "*CRO audit application: not qualified*"
        ),
    )
    return jsonify({"success": True, "qualified": qualified})


@main_bp.route("/free-redesign/")
@main_bp.route("/free-redesign")
def free_redesign_landing():
    """Free product page redesign offer: qualifying form, qualified brands book a call.

    No automation: the application only goes to Spark leads / Brevo / Slack, the team
    makes the redesign by hand before the call.
    """
    from app.services.spark_experiments import get_website_experiments

    return render_template(
        "landing_pages/free_redesign.html",
        spark_experiments=get_website_experiments(),
        spark_experiments_configured=spark_backend.enabled(),
        revenue_options=APPLY_REVENUE_OPTIONS,
    )


@main_bp.route("/apply-free-redesign", methods=["POST"])
def apply_free_redesign():
    """Application from /free-redesign. qualified=True when revenue is $100k+/month."""
    if _rate_limited("apply_free_redesign", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    fname = (data.get("fname") or "").strip()[:80]
    email = (data.get("email") or "").strip()[:200]
    website_url = (data.get("website_url") or "").strip()[:500]
    pdp_url = (data.get("pdp_url") or "").strip()[:500]
    revenue = (data.get("monthly_revenue") or "").strip()
    form_page_url = _ingest_form_page_url(data)

    revenue_map = {k: (label, ok) for k, label, ok in APPLY_REVENUE_OPTIONS}

    if revenue not in revenue_map:
        return jsonify({"success": False, "error": "Please pick your monthly revenue"}), 400
    if not website_url:
        return jsonify({"success": False, "error": "Store URL required"}), 400
    if not fname:
        return jsonify({"success": False, "error": "First name required"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Invalid email"}), 400

    qualified = revenue_map[revenue][1]
    website_url = _normalize_shopify_url(website_url) or website_url
    parts = [
        f"qualified: {'yes' if qualified else 'no'}",
        f"revenue: {revenue_map[revenue][0]}",
    ]
    if pdp_url:
        parts.append(f"product page: {pdp_url}")
    business_stage = " | ".join(parts)

    event_id = (data.get("event_id") or "").strip()[:100] or None

    # Local preview: never write test applications to Spark, Brevo, Slack or Meta.
    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("apply-free-redesign dry run (localhost): %s %s %s", fname, email, business_stage)
        return jsonify({"success": True, "qualified": qualified, "dry_run": True})

    if qualified:
        _send_meta_capi_event(
            "Lead",
            event_id=event_id,
            email=email,
            first_name=fname,
            source_url=form_page_url or request.referrer,
            custom_data={"content_name": "free_redesign_application", "revenue_band": revenue},
        )

    _save_lead(
        fname,
        email,
        "free_redesign_application",
        resource_slug=None,
        website_url=website_url,
        form_page_url=form_page_url,
        business_stage=business_stage,
        skip_background_cro_scan=True,
        enroll_nurture_override=False,
    )
    _sync_lead_to_brevo(
        fname,
        email,
        "free_redesign_application",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
    )
    _notify_slack_lead(
        fname,
        email,
        "free_redesign_application",
        resource_slug=None,
        business_stage=business_stage,
        website_url=website_url,
        slack_headline=(
            "*Free redesign application: QUALIFIED*" if qualified else "*Free redesign application: not qualified*"
        ),
        form_id="free-redesign-form",
        form_name="Free Product Page Redesign (/free-redesign)",
        lead_type="free_redesign_qualified" if qualified else "free_redesign",
    )
    return jsonify({"success": True, "qualified": qualified})



# ---------------------------------------------------------------- own booking (replaces Calendly)

_booking_alert_last = {"t": 0.0}


def _booking_alert(msg: str) -> None:
    """Slack ping (max once an hour) when the calendar connection breaks, so no booking silently fails."""
    import time as _t

    if _t.time() - _booking_alert_last["t"] < 3600:
        return
    _booking_alert_last["t"] = _t.time()
    _notify_slack_simple(f":warning: *Booking widget problem:* {msg}")


def _send_booking_email_async(kind: str, booking_data: dict) -> None:
    """Confirmation / moved email from Stijn's mailbox, off the request thread (SMTP takes a few seconds)."""
    import threading

    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("booking %s email skipped on localhost for %s", kind, booking_data.get("email"))
        return
    logger = current_app.logger

    def run():
        from app.services import booking_emails

        try:
            ok = (booking_emails.send_confirmation if kind == "confirmation" else booking_emails.send_moved)(booking_data)
            if not ok:
                logger.warning("booking %s email not sent to %s", kind, booking_data.get("email"))
        except Exception:
            logger.exception("booking %s email failed", kind)

    threading.Thread(target=run, daemon=True).start()


def _booking_when(start_dt) -> str:
    from app.services.booking import TZ

    return start_dt.astimezone(TZ).strftime("%a %d %b %Y, %H:%M") + " (Amsterdam)"


@main_bp.route("/api/booking/slots")
def booking_slots():
    from app.services import booking

    try:
        data = booking.available_slots(request.args.get("type"))
    except booking.BookingError as e:
        _booking_alert(str(e))
        return jsonify({"error": str(e)}), 503
    except Exception as e:  # network etc.
        current_app.logger.exception("booking slots failed")
        _booking_alert(f"slots failed: {e}")
        return jsonify({"error": "The calendar is not reachable right now. Please try again in a minute."}), 503
    _, ct = booking.call_type(data["type"])
    data["question"] = ct["question"]
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@main_bp.route("/api/booking/book", methods=["POST"])
def booking_book():
    from app.services import booking

    if _rate_limited("booking_book", per_ip=10, global_limit=300):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:100]
    email = (data.get("email") or "").strip()[:200]
    website = (data.get("website") or "").strip()[:300]
    note = (data.get("note") or "").strip()[:2000]
    source = (data.get("source") or "").strip()[:200]
    page = _ingest_form_page_url(data) or (data.get("page") or "")[:500]
    event_id = (data.get("event_id") or "").strip()[:100] or None
    if not name:
        return jsonify({"success": False, "error": "Please add your name."}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please add a valid email."}), 400
    website_norm = (_normalize_shopify_url(website) or website) if website else ""
    try:
        res = booking.create_booking(
            type_key=data.get("type"),
            start_iso=data.get("start") or "",
            name=name,
            email=email,
            website=website_norm,
            note=note,
            source=source or (page or ""),
            tz=(data.get("tz") or "").strip()[:64],
            manage_base_url=url_for("main.booking_manage", token="x", _external=True).rsplit("/", 1)[0],
        )
    except booking.BookingError as e:
        return jsonify({"success": False, "error": str(e)}), 409
    except Exception as e:
        current_app.logger.exception("booking create failed")
        _booking_alert(f"booking failed for {email}: {e}")
        return jsonify({"success": False, "error": "Booking failed on our side. Please try again, or email stijn@sparksmetrics.com."}), 500

    key, ct = booking.call_type(res["type"])
    from datetime import datetime as _dt

    when = _booking_when(_dt.fromisoformat(res["start"].replace("Z", "+00:00")))
    stage = f"{ct['title']} | {when} | from: {source or page or '-'}"
    if note:
        stage += f" | note: {note[:300]}"
    if res.get("dry_run"):
        current_app.logger.info("booking dry run (no Google credentials): %s %s %s", name, email, stage)
        return jsonify({"success": True, "dry_run": True, "manage_url": res["manage_url"], "start": res["start"]})

    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        # Local test: the calendar event is real, but no Spark lead, Slack post or Meta event.
        current_app.logger.info("booking on localhost (no lead/Slack/Meta): %s %s %s", name, email, stage)
        return jsonify({"success": True, "manage_url": res["manage_url"], "start": res["start"], "meet_link": res.get("meet_link")})

    _send_booking_email_async(
        "confirmation",
        {
            "name": name, "email": email, "start": _dt.fromisoformat(res["start"].replace("Z", "+00:00")),
            "tz": res.get("tz"), "type": key, "meet_link": res.get("meet_link"),
            "manage_url": res["manage_url"], "event_id": res.get("event_id"), "duration": ct["duration"],
            "website": website_norm,
        },
    )
    _send_meta_capi_event(
        "Schedule",
        event_id=event_id,
        email=email,
        first_name=name.split(" ")[0],
        source_url=page or request.referrer,
        custom_data={"content_name": f"booking_{key}"},
    )
    _save_lead(
        name, email, "booking", resource_slug=None, website_url=website_norm or None,
        form_page_url=page or None, business_stage=stage,
        skip_background_cro_scan=True, enroll_nurture_override=False,
    )
    _notify_slack_lead(
        name, email, "booking", resource_slug=None, business_stage=stage, website_url=website_norm or None,
        slack_headline=f"*:calendar: Call booked: {ct['title']}*\n• When: {when}\n• Meet: {res.get('meet_link') or '-'}",
        form_id="sm-booking", form_name=ct["title"], lead_type=f"booking_{key}", event="schedule_booked",
    )
    return jsonify({"success": True, "manage_url": res["manage_url"], "start": res["start"], "meet_link": res.get("meet_link")})


@main_bp.route("/booking/<token>")
def booking_manage(token):
    from app.services import booking

    b = None
    error = None
    try:
        b = booking.find_booking(token)
    except Exception as e:
        current_app.logger.exception("booking lookup failed")
        error = "We couldn't load your booking right now. Please try again in a minute."
    if b:
        b["when"] = _booking_when(b["start"])
        b["title"] = booking.call_type(b["type"])[1]["title"]
    return render_template("booking_manage.html", booking=b, token=token, error=error)


@main_bp.route("/api/booking/<token>/cancel", methods=["POST"])
def booking_cancel(token):
    from app.services import booking

    if _rate_limited("booking_cancel", per_ip=20):
        return _too_many_requests()
    try:
        b = booking.cancel_booking(token)
    except booking.BookingError as e:
        return jsonify({"success": False, "error": str(e)}), 404
    except Exception:
        current_app.logger.exception("booking cancel failed")
        return jsonify({"success": False, "error": "Cancelling failed on our side. Please email stijn@sparksmetrics.com."}), 500
    _notify_slack_simple(f":x: *Call cancelled:* {b['name']} ({b['email']}), was {_booking_when(b['start'])}")
    return jsonify({"success": True})


@main_bp.route("/api/booking/<token>/reschedule", methods=["POST"])
def booking_reschedule(token):
    from app.services import booking

    if _rate_limited("booking_reschedule", per_ip=20):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    try:
        old = booking.find_booking(token)
        b = booking.reschedule_booking(token, data.get("start") or "")
    except booking.BookingError as e:
        return jsonify({"success": False, "error": str(e)}), 409
    except Exception:
        current_app.logger.exception("booking reschedule failed")
        return jsonify({"success": False, "error": "Rescheduling failed on our side. Please email stijn@sparksmetrics.com."}), 500
    was = _booking_when(old["start"]) if old else "?"
    b["manage_url"] = url_for("main.booking_manage", token=token, _external=True)
    _send_booking_email_async("moved", b)
    _notify_slack_simple(f":arrows_counterclockwise: *Call moved:* {b['name']} ({b['email']}) from {was} to {_booking_when(b['start'])}")
    return jsonify({"success": True, "start": b["start"].isoformat()})


@main_bp.route("/book/")
@main_bp.route("/book")
def book_page():
    """Standalone booking page (replaces direct Calendly links)."""
    from app.services import booking

    key, ct = booking.call_type(request.args.get("type"))
    return render_template(
        "book.html",
        call_type=key,
        call=ct,
        prefill_name=(request.args.get("name") or "")[:100],
        prefill_email=(request.args.get("email") or "")[:200],
        prefill_website=(request.args.get("website") or "")[:300],
    )

CHAT_INBOX = "stijn@sparksmetrics.com"


@main_bp.route("/chat-message", methods=["POST"])
def chat_message():
    """Chat widget on /apply: emails the message to Stijn (reply-to = visitor) and pings Slack."""
    from html import escape

    if _rate_limited("chat_message", per_ip=10, global_limit=200):
        return _too_many_requests()
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()[:80]
    email = (data.get("email") or "").strip()[:200]
    message = (data.get("message") or "").strip()[:4000]
    page = (data.get("page") or "").strip()[:500]
    if not message:
        return jsonify({"success": False, "error": "Please type a message"}), 400
    if not email or not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        return jsonify({"success": False, "error": "Please add your email so I can reply"}), 400

    host = (request.host or "").split(":")[0]
    if host in ("localhost", "127.0.0.1"):
        current_app.logger.info("chat-message dry run (localhost): %s <%s>: %s", name, email, message)
        return jsonify({"success": True, "dry_run": True})

    who = f"{name} <{email}>" if name else email
    try:
        from app.cro_nurture.services.brevo_send import send_transactional_html

        send_transactional_html(
            to_email=CHAT_INBOX,
            subject=f"Website chat: {name or email}",
            html_content=(
                f"<p><b>From:</b> {escape(who)}<br><b>Page:</b> {escape(page)}</p>"
                f"<p style='white-space:pre-wrap'>{escape(message)}</p>"
                "<p style='color:#888'>Reply to this email to answer them directly.</p>"
            ),
            text_content=f"From: {who}\nPage: {page}\n\n{message}",
            sender_name=current_app.config.get("BREVO_SENDER_NAME") or "Sparksmetrics",
            sender_email=current_app.config.get("BREVO_SENDER_EMAIL") or CHAT_INBOX,
            reply_to=email,
            tags=["website-chat"],
        )
    except Exception as e:
        current_app.logger.warning("chat-message email failed: %s", e)

    webhook_url = (current_app.config.get("SLACK_WEBHOOK_URL") or "").strip()
    if webhook_url:
        try:
            import requests

            requests.post(
                webhook_url,
                json={"text": f"*Website chat* from {_slack_escape(who)}\n{_slack_escape(message)}\n_{_slack_escape(page)}_"},
                timeout=5,
            )
        except Exception as e:
            current_app.logger.warning("chat-message slack failed: %s", e)
    return jsonify({"success": True})


@main_bp.route("/robots.txt")
def robots():
    """Serve robots.txt allowing crawlers and pointing to sitemap."""
    base = request.url_root.rstrip("/")
    body = f"""User-agent: *
Allow: /
Disallow: /download/
Disallow: /cro-scan/

Sitemap: {base}/sitemap.xml
# Summary for AI assistants (llmstxt.org): {base}/llms.txt
"""
    return Response(body, mimetype="text/plain")


@main_bp.route("/llms.txt")
def llms_txt():
    """llms.txt (llmstxt.org): a plain Markdown summary of who we are and the pages worth reading, for AI assistants.
    Case studies and blog posts come from the same data as the site, so new ones show up here by themselves."""
    base = request.url_root.rstrip("/")
    apply = f"{base}{url_for('main.apply_cro_audit_landing')}?utm_source=llms_txt&utm_medium=referral"
    lines = [
        "# Sparksmetrics",
        "",
        "> Sparksmetrics is a conversion rate optimization (CRO) agency for Shopify and D2C ecommerce brands doing "
        "$100k+ a month. We find where a store loses revenue, then design, build and A/B test the fixes, so the same "
        "traffic and ad spend bring in more revenue. Positive ROI guaranteed or your money back.",
        "",
        "Founded and run by Stijn Wollerich, who reviews every store himself. 217+ brands optimized, rated 4.8 by 318 brands, "
        "100% success rate on Upwork. Brands we've worked with include TUSHY, Edikted, Canopy, Outdoor Research and Le Petit Chef. "
        "Based in the Netherlands, working with brands in the US, UK, Europe and Australia.",
        "",
        "## Who we're a good fit for",
        "",
        "- Shopify and other D2C ecommerce stores doing roughly $100k to $1M+ in monthly revenue.",
        "- Brands spending heavily on paid traffic (Meta, Google, TikTok) whose conversion rate has flattened, so every extra ad dollar converts worse.",
        "- Teams that want one partner for the whole loop: research, design, development, testing and analysis, instead of juggling a designer, a developer and an analyst.",
        "- Not a fit yet: stores under about $100k a month. They rarely have the traffic for A/B tests to reach statistical significance in a reasonable time.",
        "",
        "## What a client gets",
        "",
        f"- [CRO program]({base}{url_for('main.cro')}): a data and UX audit of the store, a test roadmap ranked by expected revenue impact, "
        "then a steady cadence of A/B tests that we design, build, QA, launch and analyse. Winners are judged on revenue per visitor, "
        "not only conversion rate, and every result (win or loss) comes with a write-up of what it means for the next test.",
        f"- [Analytics and tracking]({base}{url_for('main.analytics')}): GA4 and GTM, ecommerce events, Conversion APIs (Meta, Google Ads, TikTok), "
        "server-side tracking, Consent Mode v2, BigQuery and dashboards. Tests are only as good as the data, so we fix tracking first when needed. "
        "If tracking isn't verifiably correct after implementation, we fix it until it is.",
        "- Testing tools: Visually, Convert, VWO, Mida, or tests built straight into the theme code. Platforms: Shopify (most clients), WordPress/WooCommerce and custom builds.",
        "- Working rhythm: a shared Slack channel, weekly summaries and regular review calls. We work alongside the brand's own team.",
        "- Guarantee: positive ROI guaranteed or your money back.",
        "",
        "## Get started",
        "",
        f"- [Apply for a free CRO audit]({apply}): answer three questions (revenue, store URL, email). Qualifying stores get a recorded "
        "audit of where the funnel leaks within 48 hours and a 30-minute call to walk through it. No retainer required.",
        f"- [Book a call]({base}{url_for('main.schedule_a_call')})",
        "",
        "## Common questions",
        "",
        "- How is Sparksmetrics different from other CRO agencies? We don't ship \"best practices\" on opinion. Every change is an A/B test "
        "with a clear primary goal, run until it reaches statistical confidence, and one team owns tracking, design, development and analysis end to end.",
        "- How soon are results visible? The first tests usually go live within a few weeks. Most clients see meaningful conversion movement within the first 90 days; "
        "speed depends on traffic and how many tests the site can run at once.",
        f"- What does CRO cost? It depends on traffic, order volume and how many tests a month make sense. The [CRO cost and ROI calculator]({base}{url_for('main.cro_cost_roi_landing')}) "
        "gives a personal estimate in three questions, and the money-back guarantee covers the downside.",
        "- Do you work on Shopify? Yes, most of our clients run on Shopify.",
        "- What does the free audit include? A review of the store's data and UX showing where visitors drop off and which tests to run first, with no obligation.",
        "",
        "## Case studies",
        "",
    ]
    # ecommerce (Shopify) work first: that's who this page is for
    shopify_first = sorted(CASE_STUDIES.items(), key=lambda kv: "shopify" not in str(kv[1].get("project_items")).lower())
    for slug, cs in shopify_first:
        name = cs.get("card_title") or cs.get("result_headline") or slug
        what = cs.get("result_metric") or cs.get("subtitle") or ""
        lines.append(f"- [{name}]({base}{url_for('main.case_study', slug=slug)}): {what}")
    lines.append(f"- [All results]({base}{url_for('main.results')})")
    # skip video posts that never got a real title (title is just the YouTube id)
    posts = [p for p in (_scan_blog_templates() or _load_blog_posts()) if p.get("slug") and p.get("title") and p["title"] != p.get("video_id")]
    if posts:
        lines += ["", "## Articles", ""]
        for p in posts:
            desc = (p.get("description") or "").strip()
            lines.append(f"- [{p['title']}]({base}{url_for('main.blog_post', slug=p['slug'])})" + (f": {desc}" if desc else ""))
    from app.video_pages import load_video_pages, plain

    video_pages = load_video_pages()
    if video_pages:
        lines += ["", "## Videos (each page has a summary, key takeaways, FAQ and the full transcript)", ""]
        for vp in video_pages:
            lines.append(f"- [{vp['title']}]({base}{url_for('main.video_page', slug=vp['slug'])}): {plain(vp.get('summary') or vp.get('teaser') or '')}")
    from app.case_studies import is_public, load_case_studies

    case_studies = load_case_studies() if is_public() else []
    if case_studies:
        lines += ["", "## Winning A/B tests (anonymised case studies with before/after, results and why it worked)", ""]
        for cs in case_studies:
            lines.append(f"- [{cs['title']}]({base}{url_for('main.ab_test_page', slug=cs['slug'])}): {cs.get('summary') or cs.get('teaser') or ''}")
    lines += [
        "",
        "## Optional",
        "",
        f"- [Free ebook: 13 actionable CRO strategies]({base}{url_for('main.cro_ebook')})",
        "- [YouTube channel: Stijn Wollerich on CRO](https://www.youtube.com/@stijnwollerich)",
        f"- [Terms of service]({base}{url_for('main.terms_of_service')})",
        f"- [Privacy policy]({base}{url_for('main.privacy_policy')})",
        "",
    ]
    return Response("\n".join(lines), content_type="text/plain; charset=utf-8")

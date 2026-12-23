#!/usr/bin/env python3
"""Multi-Source WordPress -> Udemy API Verifier -> Telegram Coupon Bot."""

from __future__ import annotations

import html
import json
import logging
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as http
from curl_cffi.requests.errors import RequestsError
from dotenv import load_dotenv

import state

load_dotenv()

LOG_FILE = Path(os.getenv("LOG_FILE", "state/bot.log"))
DRY_RUN = os.getenv("DRY_RUN", "1").strip() != "0"

SOURCES = [
    s.strip().rstrip("/")
    for s in os.getenv(
        "SOURCES",
        "https://couponscorpion.com,https://www.tutorialbar.com",
    ).split(",")
    if s.strip()
]

MAX_POSTS_PER_RUN = int(os.getenv("MAX_POSTS_PER_RUN", "12"))
MAX_PAGES_PER_RUN = int(os.getenv("MAX_PAGES_PER_RUN", "45"))
MAX_CANDIDATES_PER_SOURCE = int(os.getenv("MAX_CANDIDATES_PER_SOURCE", "15"))
ALLOW_PRACTICE_TESTS = os.getenv("ALLOW_PRACTICE_TESTS", "0").strip() == "1"
MAX_AGE_HOURS = float(os.getenv("MAX_AGE_HOURS", "8"))
MIN_RATING = float(os.getenv("MIN_RATING", "4.0"))
MIN_ESTABLISHED_STUDENTS = int(os.getenv("MIN_ESTABLISHED_STUDENTS", "50"))
MIN_DURATION_HOURS = float(os.getenv("MIN_DURATION_HOURS", "1.0"))
SLEEP_BETWEEN = float(os.getenv("SLEEP_BETWEEN", "3"))

AFFILIATE_PREFIX = os.getenv("AFFILIATE_PREFIX", "").strip()
PROXY_URL = os.getenv("PROXY_URL", "").strip()
TELEGRAM_GROUP_ID = os.getenv("TELEGRAM_GROUP_ID", "").strip()
FEED_FILE = Path(os.getenv("FEED_FILE", "feed.json"))
FEED_MAX_ITEMS = int(os.getenv("FEED_MAX_ITEMS", "300"))
FEED_MAX_AGE_DAYS = float(os.getenv("FEED_MAX_AGE_DAYS", "14"))
HEALTHCHECK_URL = os.getenv("HEALTHCHECK_URL", "").strip()

LANG_ALIASES = {
    "english": "en",
    "arabic": "ar",
    "spanish": "es",
    "portuguese": "pt",
    "french": "fr",
    "german": "de",
    "hindi": "hi",
    "turkish": "tr",
    "russian": "ru",
    "ukrainian": "uk",
    "indonesian": "id",
    "italian": "it",
    "dutch": "nl",
    "japanese": "ja",
    "chinese": "zh",
    "polish": "pl",
}

ALLOWED_LANGS = {
    LANG_ALIASES.get(item.strip().lower(), item.strip().lower())
    for item in os.getenv("ALLOWED_LANGS", "en").split(",")
    if item.strip()
}
BLOCKED_CATEGORIES = {
    item.strip().lower()
    for item in os.getenv("BLOCKED_CATEGORIES", "").split(",")
    if item.strip()
}

UTC = timezone.utc
log = logging.getLogger("bot")


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
        ],
    )


# ---------------------------------------------------------------- healthcheck


def ping(path: str = "") -> None:
    """Best-effort healthchecks.io ping. Never raises, never blocks a run."""
    base = os.getenv("HEALTHCHECK_URL", "").strip() or HEALTHCHECK_URL
    if not base:
        return
    url = base.rstrip("/") + path
    try:
        http.get(url, timeout=5)
    except Exception as error:  # noqa: BLE001 - healthcheck must never break a run
        log.debug("healthcheck ping failed for %s: %s", url, error)


SESSION = http.Session(impersonate="chrome")
SESSION.headers.update(
    {
        "Accept": "application/json, text/html, application/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
)

if PROXY_URL:
    SESSION.proxies = {"http": PROXY_URL, "https": PROXY_URL}

COUNTER = {"pages": 0, "udemy_checked": 0, "udemy_valid": 0, "udemy_403": 0}


class FetchError(RuntimeError):
    """Transient network failure."""


class UdemyBlockedError(RuntimeError):
    """Udemy API returned repeated 403 blocks."""


class TelegramError(RuntimeError):
    """Telegram API call failed."""


def now() -> datetime:
    return datetime.now(UTC)


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def fetch(url: str, *, tries: int = 3):
    COUNTER["pages"] += 1
    for attempt in range(1, tries + 1):
        try:
            response = SESSION.get(url, timeout=25)
        except RequestsError as error:
            log.warning("GET %s failed (%s) [%d/%d]", url, error, attempt, tries)
        else:
            if response.status_code == 200:
                return response
            if response.status_code in (403, 408, 429, 500, 502, 503, 504):
                log.warning(
                    "GET %s -> HTTP %d [%d/%d]", url, response.status_code, attempt, tries
                )
            else:
                log.info("GET %s -> HTTP %d (permanent skip)", url, response.status_code)
                return None
        time.sleep((1.5 ** attempt) + random.random())

    raise FetchError(f"retries exhausted for {url}")


# ------------------------------------------------------------------ discovery

UDEMY_LINK_RE = re.compile(
    r"https?://(?:www\.)?udemy\.com/course/([a-zA-Z0-9_-]+)/?\?[^\"'\s<>]*\bcouponCode=([A-Za-z0-9_-]+)"
)
OUT_PHP_RE = re.compile(r"[^\s\"'<>]*scripts/udemy/out\.php\?go=[^\s\"'<>]+")
DISCO_GO_RE = re.compile(r"https?://(?:www\.)?discudemy\.com/go/[^\s\"'<>]+")
AFFILIATE_LINK_RE = re.compile(r"https?://trk\.udemy\.com/[^\s\"'<>]+")
RSS_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S | re.I)
RSS_LINK_RE = re.compile(r"<link>\s*([^<\s]+)\s*</link>", re.I)
RSS_DATE_RE = re.compile(r"<pubDate>\s*([^<]+)\s*</pubDate>", re.I)
STOP_WORDS = {"free", "udemy", "course", "courses", "coupon", "100", "off", "with", "for", "and", "the"}


def slugs_match(post_url: str, udemy_slug: str) -> bool:
    """Guard against grabbing unrelated sidebar/related course coupons."""
    post_path = urlparse(post_url).path.strip("/").split("/")[-1].lower()
    post_tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", post_path)
        if len(tok) >= 3 and tok not in STOP_WORDS
    }
    clean_slug = udemy_slug.lower()
    udemy_tokens = {
        tok
        for tok in re.split(r"[^a-z0-9]+", clean_slug)
        if len(tok) >= 3 and tok not in STOP_WORDS
    }
    if not post_tokens or not udemy_tokens:
        return True

    needed = min(2, len(post_tokens), len(udemy_tokens))
    if len(post_tokens & udemy_tokens) >= needed:
        return True

    # Handle concatenated vanity slugs without hyphens (e.g. 'projectmanagementdiploma')
    if len(udemy_tokens) == 1 and len(post_tokens) >= 2:
        substring_hits = sum(1 for tok in post_tokens if tok in clean_slug)
        return substring_hits >= min(2, len(post_tokens))

    return False


def isolate_article_html(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    container = (
        soup.find("article")
        or soup.find(class_=re.compile(r"\b(entry-content|post-content|single-content)\b"))
        or soup
    )
    return str(container)


def resolve_out_php(redirect_url: str) -> tuple[str, str] | None:
    COUNTER["pages"] += 1
    try:
        resp = SESSION.get(redirect_url, allow_redirects=False, timeout=20)
    except RequestsError as err:
        log.warning("redirect check failed for %s: %s", redirect_url, err)
        return None

    location = resp.headers.get("Location") or ""
    if not location:
        return None

    match = UDEMY_LINK_RE.search(html.unescape(location))
    if not match:
        return None
    return match.group(1), match.group(2)


def resolve_page_link(page_url: str) -> tuple[str, str] | None:
    """Fetch an interstitial page and pull the Udemy coupon out of its body."""
    COUNTER["pages"] += 1
    try:
        resp = SESSION.get(page_url, allow_redirects=True, timeout=20)
    except RequestsError as err:
        log.warning("interstitial fetch failed for %s: %s", page_url, err)
        return None

    final_url = unquote(html.unescape(str(getattr(resp, "url", "") or "")))
    match = UDEMY_LINK_RE.search(final_url)
    if match:
        return match.group(1), match.group(2)

    body = html.unescape(resp.text or "")
    match = UDEMY_LINK_RE.search(body)
    if not match:
        match = UDEMY_LINK_RE.search(unquote(body))
    if not match:
        return None
    return match.group(1), match.group(2)


def extract_udemy_target(raw_html: str, post_url: str) -> tuple[str, str] | None:
    """
    Extract (slug, coupon_code) from isolated article HTML.
    Bypasses slug matching when only a single candidate exists in the article.
    """
    scoped = html.unescape(isolate_article_html(raw_html))

    # 1. Direct Udemy links inside article body
    direct_matches: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for match in UDEMY_LINK_RE.finditer(scoped):
        pair = (match.group(1), match.group(2))
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            direct_matches.append(pair)

    if len(direct_matches) == 1:
        return direct_matches[0]
    for slug, coupon in direct_matches:
        if slugs_match(post_url, slug):
            return slug, coupon

    # 1b. Affiliate wrappers (trk.udemy.com/...) keep the coupon percent-encoded.
    # They usually sit in an enrollment CTA outside the article body, so scan
    # the whole page and still guard with slug matching.
    affiliate_pairs: list[tuple[str, str]] = []
    seen_affiliate: set[tuple[str, str]] = set()
    for match in AFFILIATE_LINK_RE.finditer(html.unescape(raw_html)):
        decoded = unquote(html.unescape(match.group(0)))
        for inner in UDEMY_LINK_RE.finditer(decoded):
            pair = (inner.group(1), inner.group(2))
            if pair not in seen_affiliate:
                seen_affiliate.add(pair)
                affiliate_pairs.append(pair)

    if len(affiliate_pairs) == 1:
        return affiliate_pairs[0]
    for slug, coupon in affiliate_pairs:
        if slugs_match(post_url, slug):
            return slug, coupon

    # 1c. Discudemy hides the coupon behind a /go/<slug> interstitial page
    if "discudemy.com" in urlparse(post_url).netloc:
        for match in DISCO_GO_RE.finditer(scoped):
            resolved = resolve_page_link(urljoin(post_url, match.group(0)))
            if resolved:
                return resolved

    # 2. Redirect wrappers (e.g. CouponScorpion scripts/udemy/out.php?go=...)
    redirects: list[str] = []
    seen_redirects: set[str] = set()
    for match in OUT_PHP_RE.finditer(scoped):
        full_redirect = urljoin(post_url, match.group(0))
        if full_redirect not in seen_redirects:
            seen_redirects.add(full_redirect)
            redirects.append(full_redirect)

    if len(redirects) == 1:
        return resolve_out_php(redirects[0])

    for redirect_url in redirects:
        resolved = resolve_out_php(redirect_url)
        if resolved and slugs_match(post_url, resolved[0]):
            return resolved

    return None


def discover_wp_json(base_url: str, cutoff: datetime) -> list[dict]:
    api_url = f"{base_url}/wp-json/wp/v2/posts?per_page=25&_fields=link,date_gmt,content"
    try:
        resp = fetch(api_url, tries=2)
    except FetchError:
        return []
    if resp is None:
        return []

    try:
        posts = resp.json()
    except ValueError:
        return []
    if not isinstance(posts, list) or not posts:
        return []

    results = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        post_url = str(post.get("link") or "").strip()
        if not post_url:
            continue
        published = parse_date(post.get("date_gmt"))
        if published and published < cutoff:
            continue
        content_html = ""
        if isinstance(post.get("content"), dict):
            content_html = str(post["content"].get("rendered") or "")
        results.append(
            {
                "post_url": post_url,
                "published": published or now(),
                "inline_html": content_html,
            }
        )
    return results


def discover_rss(base_url: str, cutoff: datetime) -> list[dict]:
    feed_url = urljoin(base_url + "/", "feed/")
    try:
        resp = fetch(feed_url, tries=2)
    except FetchError as err:
        log.warning("RSS unreachable for %s (%s)", base_url, err)
        return []
    if resp is None:
        return []

    results = []
    for item in RSS_ITEM_RE.findall(resp.text):
        link_m = RSS_LINK_RE.search(item)
        if not link_m:
            continue
        post_url = link_m.group(1).strip()
        date_m = RSS_DATE_RE.search(item)
        published = parse_date(date_m.group(1)) if date_m else None
        if published and published < cutoff:
            continue
        results.append(
            {
                "post_url": post_url,
                "published": published or now(),
                "inline_html": item,
            }
        )
    return results


def discover_all() -> list[dict]:
    cutoff = now() - timedelta(hours=MAX_AGE_HOURS)
    candidates: list[dict] = []

    for source in SOURCES:
        items = discover_wp_json(source, cutoff)
        mode = "wp-json"
        if not items:
            items = discover_rss(source, cutoff)
            mode = "rss"
        items = items[:MAX_CANDIDATES_PER_SOURCE]
        log.info("source %s (%s): %d fresh posts", source, mode, len(items))
        candidates.extend(items)

    candidates.sort(key=lambda x: x["published"], reverse=True)
    seen: set[str] = set()
    unique: list[dict] = []
    for item in candidates:
        if item["post_url"] not in seen:
            seen.add(item["post_url"])
            unique.append(item)
    return unique


# --------------------------------------------------------------- udemy truth

HOURS_RE = re.compile(r"([\d.]+)\s*total\s*hours?", re.I)
MINS_RE = re.compile(r"(\d+)\s*mins?", re.I)


def parse_udemy_duration(content_info: str | None) -> float | None:
    if not content_info:
        return None
    m_hr = HOURS_RE.search(content_info)
    if m_hr:
        return float(m_hr.group(1))
    m_min = MINS_RE.search(content_info)
    if m_min:
        return int(m_min.group(1)) / 60.0
    return None


def verify_and_enrich_on_udemy(slug: str, coupon: str) -> tuple[dict | None, str]:
    """
    Queries Udemy's public course & pricing APIs directly.
    Returns (course_dict, status_reason).
    """
    COUNTER["udemy_checked"] += 1

    meta_url = (
        f"https://www.udemy.com/api-2.0/courses/{quote(slug)}/"
        "?fields[course]=id,title,headline,rating,num_subscribers,"
        "content_info_short,is_practice_test_course,locale,primary_category,image_480x270"
    )
    try:
        meta_resp = SESSION.get(meta_url, timeout=20)
    except RequestsError as err:
        return None, f"udemy_net_err:{err}"
    if meta_resp.status_code == 403:
        COUNTER["udemy_403"] += 1
        return None, "udemy_403_blocked"
    if meta_resp.status_code == 404:
        return None, "udemy_course_404"
    if meta_resp.status_code != 200:
        return None, f"udemy_meta_http_{meta_resp.status_code}"

    try:
        meta = meta_resp.json()
    except ValueError:
        return None, "udemy_meta_bad_json"

    course_id = str(meta.get("id") or "").strip()
    title = str(meta.get("title") or "").strip()
    if not course_id or not title:
        return None, "udemy_missing_id_or_title"

    locale_str = str((meta.get("locale") or {}).get("locale") or "")
    lang = locale_str.split("_")[0].split("-")[0].lower()
    if ALLOWED_LANGS and lang and lang not in ALLOWED_LANGS:
        return None, f"lang_{lang}"

    cat_title = str((meta.get("primary_category") or {}).get("title") or "").lower()
    if cat_title and cat_title in BLOCKED_CATEGORIES:
        return None, f"blocked_cat_{cat_title}"

    content_info = str(meta.get("content_info_short") or "")
    is_practice = bool(meta.get("is_practice_test_course")) or "question" in content_info.lower()
    if is_practice and not ALLOW_PRACTICE_TESTS:
        return None, "practice_test"

    duration_hours = parse_udemy_duration(content_info)
    if duration_hours is not None and duration_hours < MIN_DURATION_HOURS:
        return None, f"short_{duration_hours:.1f}h"

    students = meta.get("num_subscribers")
    rating = meta.get("rating")
    if (
        isinstance(students, int)
        and students >= MIN_ESTABLISHED_STUDENTS
        and isinstance(rating, (int, float))
        and rating > 0
        and rating < MIN_RATING
    ):
        return None, f"low_rating_{rating:.1f}"

    price_url = (
        f"https://www.udemy.com/api-2.0/course-landing-components/{course_id}/me/"
        f"?components=price_text,discount_expiration,redeem_coupon&discountCode={quote(coupon)}"
    )
    try:
        price_resp = SESSION.get(price_url, timeout=20)
    except RequestsError as err:
        return None, f"udemy_price_net_err:{err}"

    if price_resp.status_code == 403:
        COUNTER["udemy_403"] += 1
        return None, "udemy_403_blocked"
    if price_resp.status_code != 200:
        return None, f"udemy_price_http_{price_resp.status_code}"

    try:
        comp = price_resp.json()
    except ValueError:
        return None, "udemy_price_bad_json"

    attempts = (comp.get("redeem_coupon") or {}).get("discount_attempts") or []
    if not attempts or attempts[0].get("status") != "applied":
        return None, "coupon_expired_or_invalid"

    amount = (
        ((comp.get("price_text") or {}).get("data") or {})
        .get("pricing_result", {})
        .get("price", {})
        .get("amount")
    )
    if amount not in (0, 0.0):
        return None, f"not_free_amount_{amount}"

    deadline_text = (
        ((comp.get("discount_expiration") or {}).get("data") or {}).get(
            "discount_deadline_text"
        )
        or ""
    ).strip()

    COUNTER["udemy_valid"] += 1
    direct_url = f"https://www.udemy.com/course/{slug}/?couponCode={coupon}"
    final_link = (
        AFFILIATE_PREFIX.replace("{url}", quote(direct_url, safe=""))
        if AFFILIATE_PREFIX
        else direct_url
    )

    return {
        "id": course_id,
        "slug": slug,
        "title": title,
        "description": str(meta.get("headline") or "").strip(),
        "coupon": coupon,
        "rating": float(rating) if isinstance(rating, (int, float)) and rating > 0 else None,
        "students": students if isinstance(students, int) else None,
        "duration_hours": duration_hours,
        "questions": content_info.strip() if is_practice and content_info else None,
        "deadline": deadline_text,
        "image": meta.get("image_480x270"),
        "link": final_link,
    }, "ok"


# ------------------------------------------------------------------- routing

CIVIL_KEYWORDS = (
    "civil engineering", "civil", "structural analysis", "structural",
    "structure", "concrete", "reinforced concrete", "rcc", "steel design",
    "steel structure", "geotechnical", "soil mechanics", "foundation",
    "surveying", "quantity surveying", "bill of quantities", "boq",
    "construction management", "site management", "highway", "pavement",
    "road design", "bridge", "tunnel", "seismic", "earthquake engineering",
    "water resources", "sanitary", "drainage", "plumbing", "hvac", "mep",
    "infrastructure", "cost estimation", "estimation and costing",
    "bim", "revit", "autocad", "autodesk", "navisworks", "sap2000", "etabs",
    "staad", "primavera", "tekla", "archicad", "sketchup", "lumion",
    "enscape", "vray", "3ds max", "3d max", "مدني", "انشائي", "إنشائي",
    "خرسانة", "مساحة", "تصميم انشائي",
)

AI_KEYWORDS = (
    "artificial intelligence", "machine learning", "deep learning",
    "neural network", "chatgpt", "gpt", "llm", "large language model",
    "prompt engineering", "generative ai", "computer vision", "nlp",
    "data science", "tensorflow", "pytorch", "scikit-learn", "pandas",
    "numpy", "python", "openai", "langchain", "midjourney",
    "stable diffusion", "automation", "automate", "n8n", "zapier",
    "make.com", "integromat", "power automate", "workflow automation",
    "rpa", "web scraping", "api integration", "no-code", "nocode",
    "low-code", "الذكاء الاصطناعي", "الاتمتة", "الأتمتة",
)


def _keyword_re(words: tuple[str, ...]) -> re.Pattern[str]:
    alts = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    return re.compile(r"(?<![a-z0-9])(?:" + alts + r")(?![a-z0-9])", re.I)


CIVIL_RE = _keyword_re(CIVIL_KEYWORDS)
AI_RE = _keyword_re(AI_KEYWORDS)


def classify(course: dict) -> str:
    """Return 'civil', 'ai' or 'other' for one verified course."""
    text = f"{course.get('title') or ''} {course.get('description') or ''}"
    if CIVIL_RE.search(text):
        return "civil"
    if AI_RE.search(text):
        return "ai"
    return "other"


def load_feed() -> dict:
    try:
        with FEED_FILE.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    items = data.get("items")
    data["items"] = items if isinstance(items, list) else []
    return data


def record_to_feed(feed: dict, course: dict, bucket: str) -> bool:
    """Queue one non-civil course for the agent. False if it is already there."""
    for item in feed["items"]:
        if isinstance(item, dict) and item.get("id") == course["id"]:
            return False

    feed["items"].insert(
        0,
        {
            "id": course["id"],
            "title": course["title"],
            "description": course["description"],
            "coupon": course["coupon"],
            "link": course["link"],
            "rating": course["rating"],
            "students": course["students"],
            "hours": course["duration_hours"],
            "category": bucket,
            "added": now().isoformat(),
        },
    )
    return True


def save_feed(feed: dict) -> None:
    cutoff = now() - timedelta(days=FEED_MAX_AGE_DAYS)
    kept = []
    for item in feed["items"]:
        if not isinstance(item, dict):
            continue
        added = parse_date(item.get("added"))
        if added and added < cutoff:
            continue
        kept.append(item)
    feed["items"] = kept[:FEED_MAX_ITEMS]
    feed["updated"] = now().isoformat()
    FEED_FILE.parent.mkdir(parents=True, exist_ok=True)
    with FEED_FILE.open("w", encoding="utf-8") as handle:
        json.dump(feed, handle, ensure_ascii=False, indent=1)


# ----------------------------------------------------------------- telegram

def trim(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def build_caption(course: dict) -> str:
    parts = [f"\U0001F393 <b>{html.escape(trim(course['title'], 110))}</b>"]
    description = trim(course["description"], 220)
    if description:
        parts.append(html.escape(description))

    meta = [f"\U0001F511 <code>{html.escape(course['coupon'])}</code>"]
    if course["rating"] is not None:
        meta.append(f"\u2605 {course['rating']:.1f}")
    if course["duration_hours"] is not None:
        meta.append(f"\u23F1 {course['duration_hours']:.1f}h")
    elif course.get("questions"):
        meta.append(f"\U0001F4DD {html.escape(course['questions'])}")
    if course["students"] is not None and course["students"] > 0:
        meta.append(f"\U0001F465 {course['students']:,}")
    parts.append(" \u00b7 ".join(meta))

    if course["deadline"]:
        parts.append(f"\u23F3 {html.escape(course['deadline'])} left at this price")
    parts.append("\U0001F4B8 <b>100% OFF</b> \u2014 log in to Udemy first, then tap the button")
    return "\n\n".join(parts)[:1000]


def _telegram_call(method: str, payload: dict) -> dict:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise TelegramError("TELEGRAM_BOT_TOKEN missing")

    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        resp = SESSION.post(url, data=payload, timeout=20)
    except RequestsError as error:
        raise TelegramError(f"{method} network error: {error}") from error

    if resp.status_code != 200:
        raise TelegramError(f"{method} HTTP {resp.status_code}: {resp.text[:300]}")

    try:
        body = resp.json()
    except ValueError as error:
        raise TelegramError(f"{method} returned non-JSON body") from error

    if not body.get("ok"):
        raise TelegramError(f"{method} rejected: {body.get('description')}")
    return body


def publish(course: dict, chat_id: str) -> None:
    if not chat_id:
        raise TelegramError("publish called without a chat_id")

    caption = build_caption(course)
    keyboard = {
        "inline_keyboard": [
            [{"text": "\U0001F393 Enroll free", "url": course["link"]}]
        ]
    }
    image = (course.get("image") or "").strip()

    if image:
        try:
            _telegram_call(
                "sendPhoto",
                {
                    "chat_id": chat_id,
                    "photo": image,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "reply_markup": json.dumps(keyboard),
                },
            )
            return
        except TelegramError as error:
            log.warning("sendPhoto failed (%s) - falling back to text", error)

    _telegram_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"{caption}\n\n{course['link']}",
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
            "reply_markup": json.dumps(keyboard),
        },
    )


# ---------------------------------------------------------------------- run

def run() -> int:
    store = state.load()
    removed = state.prune(store)
    if removed:
        log.info("pruned %d stale entries", removed)

    known = state.seen_urls(store)
    log.info("state: %d entries, %d known URLs", len(store), len(known))

    feed = load_feed()
    feed_changed = False
    log.info("feed: %d queued items", len(feed["items"]))

    posted = skipped = rejected = failed = 0

    for item in discover_all():
        if posted >= MAX_POSTS_PER_RUN or COUNTER["pages"] >= MAX_PAGES_PER_RUN:
            log.info("cap reached (posts=%d pages=%d)", posted, COUNTER["pages"])
            break

        post_url = item["post_url"]
        if post_url in known:
            skipped += 1
            continue

        # 1. Try inline RSS/JSON content first
        target = extract_udemy_target(item["inline_html"], post_url)

        # 2. Fetch full post page if needed (for out.php?go= or RSS without content)
        if target is None:
            try:
                page_resp = fetch(post_url, tries=2)
            except FetchError as err:
                log.warning("post fetch transient error (%s), retry later", err)
                failed += 1
                continue
            if page_resp is None:
                if not DRY_RUN:
                    state.remember(store, f"post:{post_url}", post_url, "rejected")
                rejected += 1
                continue
            target = extract_udemy_target(page_resp.text, post_url)

        if target is None:
            log.info("no matching udemy coupon in post: %s", post_url)
            if not DRY_RUN:
                state.remember(store, f"post:{post_url}", post_url, "rejected")
            rejected += 1
            continue

        slug, coupon = target
        slug_key = f"slug:{slug}"
        pair_key = f"pair:{slug}:{coupon}"

        if store.get(slug_key, {}).get("status") == "posted" or pair_key in store:
            if not DRY_RUN:
                state.remember(store, f"post:{post_url}", post_url, "rejected")
            skipped += 1
            continue

        # 3. Verify live price ($0) & active coupon on Udemy once per (slug, coupon)
        course, reason = verify_and_enrich_on_udemy(slug, coupon)

        if (
            reason == "udemy_403_blocked"
            or reason.startswith("udemy_net_err")
            or reason.startswith("udemy_price_net_err")
        ):
            log.warning("Udemy transient/403 (%s) for %s — retry next run", reason, slug)
            failed += 1
            time.sleep(SLEEP_BETWEEN)
            continue

        if course is None:
            log.info("rejected (%s): %s [%s]", reason, slug, coupon)
            if not DRY_RUN:
                state.remember(store, f"post:{post_url}", post_url, "rejected")
                state.remember(store, pair_key, post_url, "rejected")
            rejected += 1
            time.sleep(0.5)
            continue

        if state.is_posted(store, course["id"]):
            if not DRY_RUN:
                state.remember(store, f"post:{post_url}", post_url, "rejected")
                state.remember(store, slug_key, post_url, "posted")
                state.remember(store, pair_key, post_url, "posted")
            skipped += 1
            continue

        bucket = classify(course)

        if DRY_RUN:
            log.info(
                "[dry-run] [%s] %s | ★=%s | ⏱=%sh | %s -> %s | to %s",
                bucket,
                course["title"],
                course["rating"],
                course["duration_hours"],
                course["coupon"],
                course["link"],
                "group" if bucket == "civil" else "feed",
            )
            posted += 1
            time.sleep(SLEEP_BETWEEN)
            continue

        if bucket == "civil":
            if not TELEGRAM_GROUP_ID:
                log.error("TELEGRAM_GROUP_ID missing - cannot post %s", course["title"])
                failed += 1
                continue
            try:
                publish(course, TELEGRAM_GROUP_ID)
            except TelegramError as error:
                log.error("publish failed %s: %s", course["title"], error)
                failed += 1
                continue
            log.info("posted to group: %s", course["title"])
            time.sleep(1)
        else:
            if record_to_feed(feed, course, bucket):
                feed_changed = True
                log.info("queued for the agent [%s]: %s", bucket, course["title"])
            else:
                log.info("already in feed: %s", course["title"])

        state.remember(store, f"id:{course['id']}", post_url, "posted")
        state.remember(store, slug_key, post_url, "posted")
        state.remember(store, pair_key, post_url, "posted")
        state.save(store)
        posted += 1
        log.info("posted: %s", course["title"])
        time.sleep(SLEEP_BETWEEN)

    if not DRY_RUN:
        state.save(store)
        if feed_changed:
            save_feed(feed)
            log.info("feed written: %d items", len(feed["items"]))

    if COUNTER["udemy_403"] >= 3 and COUNTER["udemy_valid"] == 0:
        raise UdemyBlockedError(
            f"UDEMY API BLOCKED (403 x{COUNTER['udemy_403']}) - configure PROXY_URL or run off Azure IP"
        )

    log.info(
        "run done — posted=%d skipped=%d rejected=%d failed=%d udemy_checked=%d pages=%d",
        posted,
        skipped,
        rejected,
        failed,
        COUNTER["udemy_checked"],
        COUNTER["pages"],
    )
    return posted


def main() -> int:
    setup_logging()
    if not DRY_RUN and not os.getenv("TELEGRAM_BOT_TOKEN"):
        log.error("TELEGRAM_BOT_TOKEN missing")
        return 2
    if not DRY_RUN and not TELEGRAM_GROUP_ID:
        log.error("TELEGRAM_GROUP_ID missing")
        return 2

    log.info("=== start (dry_run=%s) ===", DRY_RUN)
    try:
        run()
        ping()
    except Exception:
        log.exception("fatal")
        ping("/fail")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

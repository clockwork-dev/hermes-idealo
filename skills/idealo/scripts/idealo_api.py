"""Core idealo.de product search, offer comparison, block detection, and HTML parsing."""

from __future__ import annotations

import base64
import contextlib
import importlib.util
import json
import os
import random
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

import requests
from bs4 import BeautifulSoup, Tag

if __package__:
    from .stealth_browser import (
        DEFAULT_IDENTITY,
        StealthBrowserError,
        fetch_html_stealth,
        validate_identity_name,
    )
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    _SKILL_ROOT = _SCRIPT_DIR.parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    if str(_SKILL_ROOT) not in sys.path:
        sys.path.insert(0, str(_SKILL_ROOT))
    try:
        from stealth_browser import (
            DEFAULT_IDENTITY,
            StealthBrowserError,
            fetch_html_stealth,
            validate_identity_name,
        )
    except ImportError:
        from scripts.stealth_browser import (
            DEFAULT_IDENTITY,
            StealthBrowserError,
            fetch_html_stealth,
            validate_identity_name,
        )

BASE_URL: str = "https://www.idealo.de"
ALLOWED_FETCH_MODES: tuple[str, ...] = ("auto", "stealth", "http", "browser")
ALLOWED_SORTS: tuple[str, ...] = (
    "relevance",
    "price_asc",
    "price_desc",
    "popularity",
    "rating",
)
ALLOWED_OFFER_SORTS: tuple[str, ...] = ("total_price", "price", "rating")

BLOCKED_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "media", "font"})
BLOCKED_URL_PATTERNS: tuple[str, ...] = (
    "/consent/",
    "privacy-mgmt",
    "googletagmanager",
    "doubleclick",
    "kameleoon",
)

_SORT_PARAM_MAP: dict[str, str] = {
    "relevance": "RELEVANCE_DESC",
    "price_asc": "PRICE_ASC",
    "price_desc": "PRICE_DESC",
    "popularity": "RELEVANCE_DESC",
    "rating": "AVG_RATING",
}

_ALLOWED_IDEALO_HOSTS: frozenset[str] = frozenset({"www.idealo.de", "idealo.de"})
_BLOCKED_STATUS_CODES: frozenset[int] = frozenset({403, 429, 503})
_MAX_FETCH_RETRIES: int = 2
_DEFAULT_HTTP_TIMEOUT: float = 20.0
_MIN_PLAYWRIGHT_TIMEOUT_MS: int = 60_000
_STEALTH_TIMEOUT_MS: int = 45_000

_DEFAULT_USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_MOBILE_UA_MARKERS: tuple[str, ...] = (
    "mobile",
    "iphone",
    "ipad",
    "ipod",
    "android",
    "windows phone",
    "blackberry",
    "opera mini",
    "mobi",
)

_SCRIPT_OR_STYLE_RE: re.Pattern[str] = re.compile(
    r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>",
    re.IGNORECASE | re.DOTALL,
)
_CSR_SEARCH_RESULT_RE: re.Pattern[str] = re.compile(
    r"""window\.csr\.initialData\[['"]searchResult['"]\]\s*=\s*["']([A-Za-z0-9+/=]+)["']""",
)
_PAYMENT_ICON_NAME_RE: re.Pattern[str] = re.compile(
    r"/payment-icons/(?:[^/]+/)*([a-z0-9-]+?)(?:-[0-9a-f]{8,})?\.[a-z0-9]+$",
    re.IGNORECASE,
)
_REFERENCE_ID_RE: re.Pattern[str] = re.compile(
    r"""id\s*=\s*["']reference-id["'][^>]*>\s*([^<\s][^<]*?)\s*<""",
    re.IGNORECASE,
)
_CLOUDFLARE_TITLE_RE: re.Pattern[str] = re.compile(
    r"<title[^>]*>.*?(?:just a moment\.\.\.|attention required!?\s*\|\s*cloudflare|cloudflare.*challenge).*?</title>",
    re.IGNORECASE | re.DOTALL,
)
_OFFERS_PRODUCT_ID_RE: re.Pattern[str] = re.compile(
    r"/OffersOfProduct/(\d+)", re.IGNORECASE
)
_LEADING_PRODUCT_ID_RE: re.Pattern[str] = re.compile(r"^(\d+)(?:[_-][a-z0-9._-]+)?$", re.IGNORECASE)
_PRICE_TOKEN_RE: re.Pattern[str] = re.compile(
    r"(?:ab\s+)?(?:€|EUR)?\s*(\d{1,3}(?:\.\d{3})+,\d{1,2}|\d+,\d{1,2}|\d{1,3}(?:\.\d{3})+|\d+\.\d{1,2}|\d+)(?:\s*,-)?\s*(?:€|EUR)?",
    re.IGNORECASE,
)
_FREE_SHIPPING_RE: re.Pattern[str] = re.compile(
    r"\b(?:versandfrei|kostenlos(?:er)?\s*versand|gratis\s*versand|free\s*shipping|0[,.]00\s*€)\b",
    re.IGNORECASE,
)
_RATING_RE: re.Pattern[str] = re.compile(r"(\d(?:[.,]\d)?)\s*(?:/|von)\s*5|(\d(?:[.,]\d)?)")
_INT_RE: re.Pattern[str] = re.compile(r"(\d[\d.]*)")

_HTML_BLOCK_MARKERS: tuple[tuple[str, str], ...] = (
    ("sorry! something has gone wrong", "idealo access block page detected"),
    ("kundenservice.idealo.com", "idealo customer care block page detected"),
    ('id="reference-id"', "idealo block reference ID detected"),
    ("id='reference-id'", "idealo block reference ID detected"),
    ("cf-turnstile", "Cloudflare Turnstile challenge detected"),
    ("challenges.cloudflare.com", "Cloudflare Turnstile challenge detected"),
    ("g-recaptcha", "reCAPTCHA challenge detected"),
    ("h-captcha", "hCaptcha challenge detected"),
    ("hcaptcha", "hCaptcha challenge detected"),
    ("verify you are human", "Human verification challenge detected"),
    ("access denied", "Access Denied block page detected"),
    ("edgesuite", "Akamai block page detected"),
    ("akamai", "Akamai anti-bot block detected"),
)

_TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "timeout",
    "timed out",
    "net::err_",
    "econnreset",
    "econnrefused",
    "etimedout",
    "enotfound",
    "connection reset",
    "connection refused",
    "connection closed",
    "connection aborted",
    "network",
    "dns",
    "name not resolved",
    "unreachable",
    "temporary failure",
)

_CHROMIUM_BIN_NAMES: tuple[str, ...] = (
    "chrome.exe",
    "chrome",
    "chromium.exe",
    "chromium",
    "chrome-headless-shell.exe",
    "chrome-headless-shell",
)
_MACOS_APP_EXECUTABLES: tuple[tuple[str, str], ...] = (
    ("Google Chrome for Testing.app", "Google Chrome for Testing"),
    ("Chromium.app", "Chromium"),
)
_SYSTEM_CHROMIUM_COMMANDS: tuple[str, ...] = (
    "chromium",
    "chromium-browser",
    "google-chrome",
)
_MISSING_BINARY_MARKERS: tuple[str, ...] = (
    "executable doesn't exist",
    "please run the following command to download new browsers",
    "executable not found",
    "browser executable",
)
_MISSING_SHARED_LIB_MARKERS: tuple[str, ...] = (
    "host system is missing dependencies",
    "error while loading shared libraries",
    "cannot open shared object file",
    "libnspr4",
    "libnss3",
    "playwright install-deps",
)

__all__ = [
    "ALLOWED_FETCH_MODES",
    "ALLOWED_OFFER_SORTS",
    "ALLOWED_SORTS",
    "BASE_URL",
    "BLOCKED_RESOURCE_TYPES",
    "BLOCKED_URL_PATTERNS",
    "IdealoBlockedError",
    "IdealoError",
    "ValidationError",
    "build_offers_url",
    "build_search_url",
    "detect_block_page",
    "get_product_offers",
    "parse_german_price",
    "parse_product_offers",
    "parse_search_results",
    "search_products",
]


class IdealoError(Exception):
    """Base exception for idealo.de operations."""


class ValidationError(IdealoError):
    """Raised when input parameters or URLs fail validation."""


class IdealoBlockedError(IdealoError):
    """Raised when idealo.de or an upstream WAF blocks or challenges a request."""

    def __init__(
        self,
        status_code: int | None = None,
        url: str = "",
        reason: str = "Request blocked by idealo.de anti-bot protection",
        reference_id: str | None = None,
    ) -> None:
        if isinstance(status_code, str) and not url:
            reason = status_code
            status_code = None
        self.status_code: int | None = status_code
        self.url: str = url
        self.reason: str = reason
        self.reference_id: str | None = reference_id
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        message = "idealo.de request blocked"
        if self.status_code is not None:
            message += f" (HTTP {self.status_code})"
        if self.reference_id:
            message += f" [reference_id={self.reference_id}]"
        if self.reason:
            message += f": {self.reason}"
        if self.url:
            message += f" ({self.url})"
        return message

    def __str__(self) -> str:
        return self._format_message()


def _validate_positive_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValidationError(f"{field_name} must be an integer >= 1.")
    return value


def _validate_non_negative_price(value: int | float | None, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{field_name} must be a number.")
    if value < 0:
        raise ValidationError(f"{field_name} must be >= 0.")
    return float(value)


def _validate_fetch_mode(fetch_mode: str) -> str:
    if not isinstance(fetch_mode, str) or fetch_mode not in ALLOWED_FETCH_MODES:
        raise ValidationError(
            f"Invalid fetch_mode {fetch_mode!r}. Allowed values: {ALLOWED_FETCH_MODES}."
        )
    return fetch_mode


def _validate_sort(sort: str) -> str:
    if not isinstance(sort, str) or sort not in ALLOWED_SORTS:
        raise ValidationError(
            f"Invalid sort {sort!r}. Allowed values: {ALLOWED_SORTS}."
        )
    return sort


def _validate_offer_sort(sort_by: str) -> str:
    if not isinstance(sort_by, str) or sort_by not in ALLOWED_OFFER_SORTS:
        raise ValidationError(
            f"Invalid sort_by {sort_by!r}. Allowed values: {ALLOWED_OFFER_SORTS}."
        )
    return sort_by


def _validate_idealo_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValidationError(
            f"Unsupported URL scheme in {url!r}. Only https://www.idealo.de URLs are allowed."
        )
    if parsed.username or parsed.password:
        raise ValidationError("URL credentials are not allowed.")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_IDEALO_HOSTS:
        raise ValidationError(
            f"Disallowed host {host!r}. Only idealo.de URLs are permitted."
        )
    normalized_path = parsed.path or "/"
    if not normalized_path.startswith("/"):
        raise ValidationError("Invalid URL path.")
    rebuilt = f"https://{host}{normalized_path}"
    if parsed.query:
        rebuilt += f"?{parsed.query}"
    return rebuilt


def build_search_url(
    query: str,
    sort: str = "relevance",
    min_price: int | float | None = None,
    max_price: int | float | None = None,
    page: int = 1,
) -> str:
    """Build a canonical idealo.de search URL."""
    if not isinstance(query, str) or not query.strip():
        raise ValidationError("query must be a non-empty string.")
    clean_query = query.strip()
    clean_sort = _validate_sort(sort)
    clean_min = _validate_non_negative_price(min_price, "min_price")
    clean_max = _validate_non_negative_price(max_price, "max_price")
    if clean_min is not None and clean_max is not None and clean_min > clean_max:
        raise ValidationError("min_price cannot be greater than max_price.")
    clean_page = _validate_positive_int(page, "page")

    params: dict[str, str] = {"q": clean_query}
    if clean_sort != "relevance":
        params["sortKey"] = _SORT_PARAM_MAP[clean_sort]
    if clean_min is not None:
        params["minPrice"] = str(int(clean_min) if clean_min.is_integer() else clean_min)
    if clean_max is not None:
        params["maxPrice"] = str(int(clean_max) if clean_max.is_integer() else clean_max)
    if clean_page > 1:
        params["page"] = str(clean_page)

    return f"{BASE_URL}/preisvergleich/MainSearchProductCategory.html?{urlencode(params)}"


def build_offers_url(product_url_or_id: str) -> str:
    """Build and SSRF-validate an idealo.de product offers URL."""
    if not isinstance(product_url_or_id, str) or not product_url_or_id.strip():
        raise ValidationError("product must be a non-empty product ID or idealo.de URL.")
    raw = product_url_or_id.strip()

    if raw.isdigit():
        return f"{BASE_URL}/preisvergleich/OffersOfProduct/{raw}.html"

    slug_match = _LEADING_PRODUCT_ID_RE.fullmatch(raw)
    if slug_match and "/" not in raw and "\\" not in raw:
        suffix = raw if raw.lower().endswith(".html") else f"{raw}.html"
        return f"{BASE_URL}/preisvergleich/OffersOfProduct/{suffix}"

    if raw.startswith("/"):
        candidate = urljoin(BASE_URL, raw)
    elif "://" in raw:
        candidate = raw
    else:
        raise ValidationError(
            f"Invalid product identifier or URL: {product_url_or_id!r}. "
            "Expected a numeric idealo product ID or https://www.idealo.de/preisvergleich/OffersOfProduct/... URL."
        )

    validated = _validate_idealo_url(candidate)
    if not _OFFERS_PRODUCT_ID_RE.search(validated):
        raise ValidationError(
            f"URL does not point to an idealo.de OffersOfProduct page: {validated!r}."
        )
    return validated


def detect_block_page(
    html: str,
    status_code: int | None = None,
    url: str = "",
) -> tuple[str, str | None] | None:
    """Detect idealo.de / Akamai / Cloudflare / CAPTCHA block pages and extract reference ID."""
    text = html or ""
    # Strip <script>/<style> blocks so benign JS bundle constants (e.g. MISSING_RECAPTCHA_TOKEN)
    # on live idealo.de pages do not trigger false-positive block detection.
    visible_html = _SCRIPT_OR_STYLE_RE.sub(" ", text) if text else ""
    lower_visible = visible_html.lower()
    lower_url = (url or "").lower()

    reference_id: str | None = None
    ref_match = _REFERENCE_ID_RE.search(visible_html)
    if ref_match:
        candidate = ref_match.group(1).strip()
        if candidate:
            reference_id = candidate

    matched_reason: str | None = None
    for marker, description in _HTML_BLOCK_MARKERS:
        if marker in lower_visible:
            matched_reason = description
            break

    if matched_reason is None and visible_html and _CLOUDFLARE_TITLE_RE.search(visible_html):
        matched_reason = "Cloudflare challenge page detected"

    if matched_reason is None and (
        "kundenservice.idealo.com" in lower_url
        or "captcha" in lower_url
        or "challenge" in lower_url
    ):
        matched_reason = f"Redirected to block/challenge URL ({url})"

    if status_code in _BLOCKED_STATUS_CODES:
        if matched_reason:
            return f"HTTP {status_code}: {matched_reason}", reference_id
        return f"HTTP {status_code} response received", reference_id

    if matched_reason is not None:
        return matched_reason, reference_id

    return None


def parse_german_price(text: str | None) -> float | None:
    """Parse German or standard decimal price strings (e.g. '1.299,99 €', 'ab 499,00 €') into EUR float."""
    if not isinstance(text, str):
        return None
    cleaned = text.replace("\xa0", " ").strip()
    if not cleaned:
        return None

    match = _PRICE_TOKEN_RE.search(cleaned)
    if not match:
        return None
    token = match.group(1).strip()
    if not token:
        return None

    if "," in token:
        normalized = token.replace(".", "").replace(",", ".")
    elif "." in token:
        # Distinguish German thousands separator (e.g. '1.299') from decimal (e.g. '499.99').
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", token):
            normalized = token.replace(".", "")
        else:
            normalized = token
    else:
        normalized = token

    try:
        value = float(normalized)
    except ValueError:
        return None
    return round(value, 2)


def _parse_shipping_price(text: str | None) -> float | None:
    if not isinstance(text, str):
        return None
    cleaned = text.replace("\xa0", " ").strip()
    if not cleaned:
        return None
    if _FREE_SHIPPING_RE.search(cleaned):
        return 0.0
    return parse_german_price(cleaned)


def _normalize_text(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _extract_product_id(url: str | None, elem: Tag | None = None) -> str | None:
    if elem is not None:
        for attr in ("data-product-id", "data-id", "data-offer-id", "data-productid"):
            val = str(elem.get(attr) or "").strip()
            if val:
                return val
        heart = elem.select_one("[data-wishlist-heart]")
        heart_raw = (
            elem.get("data-wishlist-heart")
            or (heart.get("data-wishlist-heart") if heart is not None else None)
        )
        if isinstance(heart_raw, str) and heart_raw.strip():
            with contextlib.suppress(TypeError, ValueError):
                heart_data = json.loads(heart_raw)
                if isinstance(heart_data, dict):
                    heart_id = str(heart_data.get("id") or "").strip()
                    if heart_id:
                        return heart_id
    if url:
        match = _OFFERS_PRODUCT_ID_RE.search(url)
        if match:
            return match.group(1)
    return None


def _extract_ld_json_blocks(soup: BeautifulSoup) -> list[Any]:
    blocks: list[Any] = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, list):
            blocks.extend(payload)
        else:
            blocks.append(payload)
    return blocks


def _iter_ld_objects(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        graph = node.get("@graph")
        if isinstance(graph, list):
            for entry in graph:
                found.extend(_iter_ld_objects(entry))
    elif isinstance(node, list):
        for entry in node:
            found.extend(_iter_ld_objects(entry))
    return found


def _first_text(root: Tag, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        elem = root.select_one(selector)
        if elem is not None:
            text = _normalize_text(elem.get_text(" ", strip=True))
            if text:
                return text
    return ""


def _parse_rating_value(text: str | None) -> float | None:
    if not text:
        return None
    match = _RATING_RE.search(text.replace(",", "."))
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    if not raw:
        return None
    try:
        val = float(raw)
        return round(val, 2) if 0.0 <= val <= 5.0 else None
    except ValueError:
        return None


def _parse_int_value(text: str | None) -> int | None:
    if not text:
        return None
    match = _INT_RE.search(text)
    if not match:
        return None
    try:
        return int(match.group(1).replace(".", ""))
    except ValueError:
        return None


def _extract_image_from_tag(root: Tag, base_url: str) -> str | None:
    for img in root.select("img"):
        for attr in ("data-src", "data-lazy-src", "src"):
            raw = str(img.get(attr) or "").strip()
            if raw and not raw.startswith("data:"):
                return urljoin(base_url, raw)
    return None


def _parse_search_cards_dom(soup: BeautifulSoup, base_url: str) -> list[dict[str, Any]]:
    card_selectors = (
        "[data-testid='result-item']",
        "[data-testid='resultItem']",
        ".sr-resultList_item_m6xdA",
        "[class*='sr-resultList_item']",
        "article.offerList-item",
        "li[data-product-id]",
        "[data-product-id]",
    )
    cards: list[Tag] = []
    seen_nodes: set[int] = set()
    for selector in card_selectors:
        matches = soup.select(selector)
        if not matches:
            continue
        for node in matches:
            if id(node) not in seen_nodes:
                seen_nodes.add(id(node))
                cards.append(node)
        if cards:
            break

    if not cards:
        # Fallback: anchor containers linking to OffersOfProduct
        for link in soup.select("a[href*='/OffersOfProduct/']"):
            container = link.find_parent(["article", "li", "div"]) or link
            if id(container) not in seen_nodes:
                seen_nodes.add(id(container))
                cards.append(container)

    results: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for card in cards:
        link = (
            card
            if card.name == "a"
            else card.select_one(
                "[data-testid='resultItemLink'] a[href], a[href*='/OffersOfProduct/'], a[href]"
            )
        )
        href = str(link.get("href") or "").strip() if link is not None else ""
        full_url = urljoin(base_url, href) if href else ""
        product_id = _extract_product_id(full_url, card)
        is_single_offer = card.select_one("[data-testid='single-offer-content']") is not None
        if not product_id and "/OffersOfProduct/" not in full_url and not is_single_offer:
            continue

        title = _first_text(
            card,
            (
                "[data-testid='product-summary-title']",
                "[data-testid='productSummary__title']",
                "[class*='sr-productSummary__title']",
                "[class*='productSummary__title']",
                ".offerList-item-description-title",
                "h2",
                "h3",
                "a[href*='/OffersOfProduct/']",
            ),
        )
        if not title and link is not None:
            title = _normalize_text(str(link.get("title") or ""))
        if not title:
            continue

        price_text = _first_text(
            card,
            (
                "[data-testid='detailed-price-info-price']",
                "[data-testid='detailedPriceInfo__price']",
                "[class*='sr-detailedPriceInfo__price']",
                "[class*='detailedPriceInfo__price']",
                ".offerList-item-priceMin",
                "[class*='price']",
            ),
        )
        price_eur = parse_german_price(price_text)

        offer_count_text = _first_text(
            card,
            (
                "[data-testid='detailed-price-info'] div.text-xs",
                "[data-testid='detailedPriceInfo__offerCount']",
                "[class*='offerCount']",
                "[class*='offers']",
            ),
        )
        offer_count = _parse_int_value(offer_count_text)
        if offer_count is None and is_single_offer:
            offer_count = 1

        rating: float | None = None
        review_count: int | None = None
        rating_container = card.select_one("[data-testid='product-rating']")
        if rating_container is not None:
            meter = rating_container.select_one("[role='meter']")
            if meter is not None:
                rating = _parse_rating_value(
                    str(meter.get("aria-valuenow") or meter.get("aria-label") or "")
                )
            review_span = rating_container.select_one("[role='meter'] ~ span, :scope > div > span")
            if review_span is not None:
                review_count = _parse_int_value(review_span.get_text(" ", strip=True))
        if rating is None:
            rating_elem = card.select_one(
                "[data-testid='rating'], [class*='rating'], [aria-label*='Stern'], [aria-label*='Bewertung']"
            )
            if rating_elem is not None:
                rating = _parse_rating_value(
                    str(
                        rating_elem.get("aria-label")
                        or rating_elem.get("title")
                        or rating_elem.get_text(" ", strip=True)
                    )
                )
        if review_count is None:
            review_text = _first_text(
                card,
                ("[data-testid='reviewCount']", "[class*='reviewCount']", "[class*='ratingCount']"),
            )
            review_count = _parse_int_value(review_text)

        category = _first_text(
            card,
            ("[data-testid='category']", "[class*='category']"),
        ) or None

        image_elem = card.select_one("img[data-testid='result-item-image']")
        image_url = (
            urljoin(base_url, str(image_elem.get("src") or "").strip())
            if image_elem is not None and str(image_elem.get("src") or "").strip()
            else _extract_image_from_tag(card, base_url)
        )

        dedupe_key = product_id or full_url or title
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        results.append(
            {
                "product_id": product_id,
                "title": title,
                "url": full_url,
                "price_eur": price_eur,
                "price_text": price_text,
                "offer_count": offer_count,
                "image_url": image_url,
                "rating": rating,
                "review_count": review_count,
                "category": category,
            }
        )

    return results


def _parse_search_csr_json(html: str, base_url: str) -> list[dict[str, Any]]:
    """Parse idealo.de base64-encoded ``window.csr.initialData['searchResult']`` payload."""
    match = _CSR_SEARCH_RESULT_RE.search(html)
    if not match:
        return []
    try:
        decoded = base64.b64decode(match.group(1)).decode("utf-8")
        payload = json.loads(decoded)
    except Exception:
        return []

    raw_items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(raw_items, list):
        return []

    results: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        title = _normalize_text(str(item.get("title") or ""))
        if not title:
            continue
        product_id = str(item.get("id") or "").strip() or None
        raw_href = str(item.get("href") or "").strip()
        full_url = (
            urljoin(base_url, raw_href)
            if raw_href and (raw_href.startswith("/") or "://" in raw_href)
            else ""
        )
        offer_info = item.get("offerInfo") if isinstance(item.get("offerInfo"), dict) else {}
        price_text = _normalize_text(str(offer_info.get("formattedPrice") or ""))
        raw_price = item.get("rawPrice")
        price_eur: float | None = None
        if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool):
            price_eur = round(float(raw_price), 2)
        else:
            price_eur = parse_german_price(price_text)

        offer_count = (
            int(offer_info["offerCount"])
            if isinstance(offer_info.get("offerCount"), int)
            and not isinstance(offer_info.get("offerCount"), bool)
            else None
        )
        rounded_rating = item.get("roundedRating")
        rating: float | None = None
        if isinstance(rounded_rating, (int, float)) and not isinstance(rounded_rating, bool):
            # idealo CSR roundedRating is 0..100 scale (100 -> 5.0 stars)
            rating = round(float(rounded_rating) / 20.0, 2) if rounded_rating > 5 else round(float(rounded_rating), 2)

        review_count = (
            int(item["userReviewCount"])
            if isinstance(item.get("userReviewCount"), int)
            and not isinstance(item.get("userReviewCount"), bool)
            else None
        )
        raw_img = str(item.get("imageUrl") or "").strip()
        image_url = urljoin(base_url, raw_img) if raw_img else None
        category = _normalize_text(str(item.get("subheading") or "")) or None

        dedupe_key = product_id or full_url or title
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        results.append(
            {
                "product_id": product_id,
                "title": title,
                "url": full_url,
                "price_eur": price_eur,
                "price_text": price_text,
                "offer_count": offer_count,
                "image_url": image_url,
                "rating": rating,
                "review_count": review_count,
                "category": category,
            }
        )

    return results


def _parse_search_ld_json(soup: BeautifulSoup, base_url: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for block in _extract_ld_json_blocks(soup):
        for obj in _iter_ld_objects(block):
            obj_type = str(obj.get("@type") or "").lower()
            items: list[dict[str, Any]] = []
            if obj_type == "itemlist" and isinstance(obj.get("itemListElement"), list):
                for elem in obj["itemListElement"]:
                    if isinstance(elem, dict):
                        inner = elem.get("item") if isinstance(elem.get("item"), dict) else elem
                        items.append(inner)
            elif obj_type == "product":
                items.append(obj)

            for item in items:
                title = _normalize_text(str(item.get("name") or ""))
                raw_url = str(item.get("url") or "").strip()
                full_url = urljoin(base_url, raw_url) if raw_url else ""
                product_id = _extract_product_id(full_url) or (
                    str(item.get("sku")).strip() if item.get("sku") else None
                )
                if not title:
                    continue

                offers_obj = item.get("offers")
                price_eur: float | None = None
                offer_count: int | None = None
                if isinstance(offers_obj, dict):
                    raw_price = offers_obj.get("lowPrice") or offers_obj.get("price")
                    if raw_price is not None:
                        price_eur = parse_german_price(str(raw_price))
                    raw_count = offers_obj.get("offerCount")
                    if raw_count is not None and not isinstance(raw_count, bool):
                        with contextlib.suppress(TypeError, ValueError):
                            offer_count = int(raw_count)

                agg_rating = item.get("aggregateRating")
                rating: float | None = None
                review_count: int | None = None
                if isinstance(agg_rating, dict):
                    if agg_rating.get("ratingValue") is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            rating = round(float(agg_rating["ratingValue"]), 2)
                    if agg_rating.get("reviewCount") is not None:
                        with contextlib.suppress(TypeError, ValueError):
                            review_count = int(agg_rating["reviewCount"])

                raw_img = item.get("image")
                if isinstance(raw_img, list) and raw_img:
                    raw_img = raw_img[0]
                image_url = (
                    urljoin(base_url, str(raw_img).strip())
                    if isinstance(raw_img, str) and raw_img.strip()
                    else None
                )

                dedupe_key = product_id or full_url or title
                if dedupe_key in seen_keys:
                    continue
                seen_keys.add(dedupe_key)

                price_text = f"{price_eur:.2f} €".replace(".", ",") if price_eur is not None else ""
                results.append(
                    {
                        "product_id": product_id,
                        "title": title,
                        "url": full_url,
                        "price_eur": price_eur,
                        "price_text": price_text,
                        "offer_count": offer_count,
                        "image_url": image_url,
                        "rating": rating,
                        "review_count": review_count,
                        "category": str(item.get("category")).strip()
                        if item.get("category")
                        else None,
                    }
                )

    return results


def parse_search_results(
    html: str,
    base_url: str = BASE_URL,
    min_price: int | float | None = None,
    max_price: int | float | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Parse idealo.de search result HTML (DOM + JSON-LD fallback) into product dicts."""
    if not isinstance(html, str):
        raise ValidationError("html must be a string.")
    clean_min = _validate_non_negative_price(min_price, "min_price")
    clean_max = _validate_non_negative_price(max_price, "max_price")
    if clean_min is not None and clean_max is not None and clean_min > clean_max:
        raise ValidationError("min_price cannot be greater than max_price.")
    clean_limit = _validate_positive_int(limit, "limit")

    if not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    items = _parse_search_cards_dom(soup, base_url)
    if not items:
        items = _parse_search_csr_json(html, base_url)
    if not items:
        items = _parse_search_ld_json(soup, base_url)

    filtered: list[dict[str, Any]] = []
    for item in items:
        price = item.get("price_eur")
        if clean_min is not None and (price is None or price < clean_min):
            continue
        if clean_max is not None and (price is None or price > clean_max):
            continue
        filtered.append(item)
        if len(filtered) >= clean_limit:
            break

    return filtered


def _parse_offer_row_dom(row: Tag, base_url: str) -> dict[str, Any] | None:
    merchant = ""
    link_with_shop = row.select_one(
        "a.productOffers-listItemOfferLink[data-shop-name], a.productOffers-listItemOfferCtaLeadout[data-shop-name]"
    )
    if link_with_shop is not None:
        merchant = _normalize_text(str(link_with_shop.get("data-shop-name") or ""))
    if not merchant:
        merchant = _first_text(
            row,
            (
                "[data-testid='shop-name']",
                ".productOffers-listItemOfferShopV2MarketPlaceMerchantName a",
                ".productOffers-listItemOfferShopV2MarketPlaceMerchantName",
                "[class*='productOffers-listItemOfferShopName']",
                "[class*='shopName']",
                "[class*='merchant']",
                "a[data-shop-name]",
            ),
        )
    if not merchant:
        logo_link = row.select_one("a.productOffers-listItemOfferShopV2LogoLink[data-shop-name]")
        if logo_link is not None:
            merchant = _normalize_text(str(logo_link.get("data-shop-name") or ""))
    if not merchant:
        shop_img = row.select_one(
            "img.productOffers-listItemOfferShopV2LogoImage[alt], [class*='shopLogo'] img[alt], img[alt]"
        )
        if shop_img is not None:
            merchant = _normalize_text(str(shop_img.get("alt") or ""))
    if not merchant:
        merchant = str(row.get("data-shop-name") or "").strip()

    price_text = _first_text(
        row,
        (
            "a.productOffers-listItemOfferPrice",
            "[data-testid='offer-price']",
            "[class*='productOffers-listItemOfferPrice']",
            "[class*='offerPrice']",
            "[class*='price']",
        ),
    )
    price_eur = parse_german_price(price_text)

    shipping_elem = row.select_one(
        "[data-testid='shipping-cost'], div.productOffers-listItemOfferShippingDetails[title], .productOffers-listItemOfferShippingDetails, [class*='shipping']"
    )
    shipping_details_text = (
        _normalize_text(
            str(shipping_elem.get("title") or shipping_elem.get_text(" ", strip=True))
        )
        if shipping_elem is not None
        else ""
    )

    total_text = _first_text(
        row,
        (
            "[data-testid='total-price']",
            "[class*='totalPrice']",
        ),
    )
    total_price_eur = parse_german_price(total_text)
    shipping_eur: float | None = None

    lower_shipping = shipping_details_text.lower()
    if "inkl. versand" in lower_shipping or "inklusive versand" in lower_shipping:
        inkl_total = parse_german_price(shipping_details_text)
        if total_price_eur is None and inkl_total is not None:
            total_price_eur = inkl_total
        if price_eur is not None and total_price_eur is not None and total_price_eur >= price_eur:
            shipping_eur = round(total_price_eur - price_eur, 2)
    else:
        shipping_eur = _parse_shipping_price(shipping_details_text)

    if total_price_eur is None and price_eur is not None:
        total_price_eur = round(price_eur + (shipping_eur or 0.0), 2)

    if not merchant and price_eur is None:
        return None

    availability = ""
    delivery_time = ""
    delivery_nodes = row.select(
        "ul.productOffers-listItemOfferDeliveryBlock p.productOffers-listItemOfferDeliveryStatus, p.productOffers-listItemOfferDeliveryStatus"
    )
    for d_node in delivery_nodes:
        d_text = _normalize_text(d_node.get_text(" ", strip=True))
        if not d_text:
            continue
        d_lower = d_text.lower()
        if d_lower.startswith("lieferung") or "werktag" in d_lower or "bis " in d_lower or "tage" in d_lower:
            if not delivery_time:
                delivery_time = d_text
        elif not availability:
            availability = d_text

    if not availability:
        availability = _first_text(
            row,
            (
                "[data-testid='availability']",
                "[class*='availability']",
                "[class*='stock']",
            ),
        )
    if not delivery_time:
        delivery_time = _first_text(
            row,
            (
                "[data-testid='delivery-time']",
                "[class*='deliveryTime']",
            ),
        )

    rating_elem = row.select_one(
        ".starAndRatingWrapper b, [data-testid='shop-rating'], [class*='rating']"
    )
    rating = None
    if rating_elem is not None:
        rating = _parse_rating_value(
            str(
                rating_elem.get("aria-label")
                or rating_elem.get("title")
                or rating_elem.get_text(" ", strip=True)
            )
        )

    cta = row.select_one(
        "a.productOffers-listItemOfferLink[href], a.productOffers-listItemOfferCtaLeadout[href], a[data-testid='offer-cta'][href], a[class*='offerCta'][href], a[href*='/relocator/'], a[href*='/ipc/'], a[href]"
    )
    offer_href = str(cta.get("href") or "").strip() if cta is not None else ""
    offer_url = urljoin(base_url, offer_href) if offer_href else ""

    payment_methods: list[str] = []
    for pay_elem in row.select(
        ".productOffers-listItemOfferShippingDetailsRightItem, [data-testid='payment-method']"
    ):
        title_attr = _normalize_text(str(pay_elem.get("title") or ""))
        if title_attr and title_attr not in payment_methods:
            payment_methods.append(title_attr)
            continue
        img_elem = pay_elem.select_one("img.offerImage[src], img[src]")
        if img_elem is not None:
            img_alt = _normalize_text(str(img_elem.get("alt") or img_elem.get("title") or ""))
            if img_alt and img_alt not in payment_methods:
                payment_methods.append(img_alt)
                continue
            src_path = urlparse(str(img_elem.get("src") or "")).path
            icon_match = _PAYMENT_ICON_NAME_RE.search(src_path)
            if icon_match:
                icon_name = icon_match.group(1).lower()
                if icon_name not in payment_methods:
                    payment_methods.append(icon_name)
                continue
        text_label = _normalize_text(pay_elem.get_text(" ", strip=True))
        if text_label and text_label not in payment_methods:
            payment_methods.append(text_label)

    if not payment_methods:
        for pay_elem in row.select("[class*='payment'] [title], [class*='payment'] img[alt]"):
            label = _normalize_text(
                str(pay_elem.get("title") or pay_elem.get("alt") or pay_elem.get_text(" ", strip=True))
            )
            if label and label not in payment_methods:
                payment_methods.append(label)

    return {
        "merchant": merchant or "Unknown merchant",
        "price_eur": price_eur,
        "shipping_eur": shipping_eur,
        "total_price_eur": total_price_eur,
        "availability": availability,
        "delivery_time": delivery_time,
        "rating": rating,
        "offer_url": offer_url,
        "payment_methods": payment_methods,
    }


def _parse_product_offers_ld_json(
    soup: BeautifulSoup,
    base_url: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meta: dict[str, Any] = {}
    offers: list[dict[str, Any]] = []

    for block in _extract_ld_json_blocks(soup):
        for obj in _iter_ld_objects(block):
            if str(obj.get("@type") or "").lower() != "product":
                continue
            if not meta.get("title") and obj.get("name"):
                meta["title"] = _normalize_text(str(obj["name"]))
            if not meta.get("url") and obj.get("url"):
                meta["url"] = urljoin(base_url, str(obj["url"]))
            if not meta.get("image_url") and obj.get("image"):
                raw_img = obj["image"][0] if isinstance(obj["image"], list) else obj["image"]
                if isinstance(raw_img, str) and raw_img.strip():
                    meta["image_url"] = urljoin(base_url, raw_img.strip())

            agg = obj.get("aggregateRating")
            if isinstance(agg, dict):
                if agg.get("ratingValue") is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        meta["rating"] = round(float(agg["ratingValue"]), 2)
                raw_count = agg.get("reviewCount") or agg.get("ratingCount")
                if raw_count is not None:
                    with contextlib.suppress(TypeError, ValueError):
                        meta["review_count"] = int(raw_count)

            raw_offers = obj.get("offers")
            offer_nodes: list[dict[str, Any]] = []
            if isinstance(raw_offers, dict):
                nested = raw_offers.get("offers")
                if isinstance(nested, list):
                    offer_nodes.extend(n for n in nested if isinstance(n, dict))
                elif str(raw_offers.get("@type") or "").lower() == "offer":
                    offer_nodes.append(raw_offers)
            elif isinstance(raw_offers, list):
                offer_nodes.extend(n for n in raw_offers if isinstance(n, dict))

            for node in offer_nodes:
                seller = node.get("seller")
                merchant = ""
                if isinstance(seller, dict):
                    merchant = _normalize_text(str(seller.get("name") or ""))
                elif isinstance(seller, str):
                    merchant = _normalize_text(seller)

                price_eur = (
                    parse_german_price(str(node["price"]))
                    if node.get("price") is not None
                    else None
                )
                shipping_eur: float | None = None
                shipping_details = node.get("shippingDetails")
                if isinstance(shipping_details, dict):
                    rate = shipping_details.get("shippingRate")
                    if isinstance(rate, dict) and rate.get("value") is not None:
                        shipping_eur = parse_german_price(str(rate["value"]))
                total_price_eur = (
                    round(price_eur + (shipping_eur or 0.0), 2)
                    if price_eur is not None
                    else None
                )
                offer_url = str(node.get("url") or "").strip()
                offers.append(
                    {
                        "merchant": merchant or "Unknown merchant",
                        "price_eur": price_eur,
                        "shipping_eur": shipping_eur,
                        "total_price_eur": total_price_eur,
                        "availability": str(node.get("availability") or "").rsplit("/", 1)[-1],
                        "delivery_time": "",
                        "rating": None,
                        "offer_url": urljoin(base_url, offer_url) if offer_url else "",
                        "payment_methods": [],
                    }
                )

    return meta, offers


def parse_product_offers(
    html: str,
    product_url: str | None = None,
    limit: int = 20,
    sort_by: str = "total_price",
) -> dict[str, Any]:
    """Parse an idealo.de product offers page (DOM + JSON-LD fallback)."""
    if not isinstance(html, str):
        raise ValidationError("html must be a string.")
    clean_limit = _validate_positive_int(limit, "limit")
    clean_sort = _validate_offer_sort(sort_by)

    clean_url = ""
    if product_url is not None and str(product_url).strip():
        clean_url = _validate_idealo_url(str(product_url).strip())

    if not html.strip():
        return {
            "product_id": _extract_product_id(clean_url),
            "title": "",
            "url": clean_url,
            "image_url": None,
            "rating": None,
            "review_count": None,
            "best_price_eur": None,
            "best_total_price_eur": None,
            "best_merchant": None,
            "offer_count": 0,
            "offers": [],
        }

    soup = BeautifulSoup(html, "html.parser")
    ld_meta, ld_offers = _parse_product_offers_ld_json(soup, BASE_URL)

    canonical = soup.select_one("link[rel='canonical'][href]")
    canonical_url = (
        urljoin(BASE_URL, str(canonical.get("href") or "").strip())
        if canonical is not None
        else ""
    )
    resolved_url = clean_url or ld_meta.get("url") or canonical_url
    product_id = _extract_product_id(resolved_url)

    title = _first_text(
        soup,
        (
            "h1.oopStage-title",
            "[data-testid='product-title']",
            "[class*='oopStage-title']",
            "h1",
        ),
    ) or str(ld_meta.get("title") or "")

    image_url = ld_meta.get("image_url")
    if not image_url:
        hero = soup.select_one("[class*='oopStage'] img, [data-testid='product-image'] img")
        if hero is not None:
            image_url = _extract_image_from_tag(hero.parent or hero, BASE_URL)

    rating = ld_meta.get("rating")
    if rating is None:
        rating_node = soup.select_one("[class*='oopStage'] [class*='rating'], [data-testid='product-rating']")
        if rating_node is not None:
            rating = _parse_rating_value(
                str(rating_node.get("aria-label") or rating_node.get_text(" ", strip=True))
            )

    review_count = ld_meta.get("review_count")
    if review_count is None:
        review_node = soup.select_one("[class*='oopStage'] [class*='reviewCount']")
        if review_node is not None:
            review_count = _parse_int_value(review_node.get_text(" ", strip=True))

    row_selectors = (
        "ul.productOffers-list > li.productOffers-listItem",
        "li.productOffers-listItem",
        "[data-testid='offer-list-item']",
        "[data-offer-id]",
    )
    offer_rows: list[Tag] = []
    for selector in row_selectors:
        found = soup.select(selector)
        if found:
            offer_rows = found
            break

    offers: list[dict[str, Any]] = []
    for row in offer_rows:
        parsed_offer = _parse_offer_row_dom(row, BASE_URL)
        if parsed_offer is not None:
            offers.append(parsed_offer)

    if not offers and ld_offers:
        offers = ld_offers

    if clean_sort == "total_price":
        offers.sort(
            key=lambda o: (
                o["total_price_eur"] is None,
                o["total_price_eur"] if o["total_price_eur"] is not None else float("inf"),
                o["price_eur"] if o["price_eur"] is not None else float("inf"),
            )
        )
    elif clean_sort == "price":
        offers.sort(
            key=lambda o: (
                o["price_eur"] is None,
                o["price_eur"] if o["price_eur"] is not None else float("inf"),
            )
        )
    elif clean_sort == "rating":
        offers.sort(
            key=lambda o: (
                o["rating"] is None,
                -(o["rating"] if o["rating"] is not None else -1.0),
                o["total_price_eur"] if o["total_price_eur"] is not None else float("inf"),
            )
        )

    total_offer_count = len(offers)
    limited_offers = offers[:clean_limit]

    prices = [o["price_eur"] for o in offers if o["price_eur"] is not None]
    totals = [o["total_price_eur"] for o in offers if o["total_price_eur"] is not None]
    best_price_eur = min(prices) if prices else None
    best_total_price_eur = min(totals) if totals else None
    best_merchant = limited_offers[0]["merchant"] if limited_offers else None

    return {
        "product_id": product_id,
        "title": title,
        "url": resolved_url,
        "image_url": image_url,
        "rating": rating,
        "review_count": review_count,
        "best_price_eur": best_price_eur,
        "best_total_price_eur": best_total_price_eur,
        "best_merchant": best_merchant,
        "offer_count": total_offer_count,
        "offers": limited_offers,
    }


def _is_desktop_user_agent(user_agent: str) -> bool:
    lower = user_agent.lower()
    return bool(user_agent.strip()) and not any(
        marker in lower for marker in _MOBILE_UA_MARKERS
    )


def _get_user_agent() -> str:
    try:
        import fake_useragent  # type: ignore[import-not-found]

        try:
            ua = fake_useragent.UserAgent(
                browsers=["Chrome", "Edge"],
                platforms=["desktop"],
            )
        except TypeError:
            ua = fake_useragent.UserAgent()
        for _ in range(3):
            candidate = ua.random
            if isinstance(candidate, str) and _is_desktop_user_agent(candidate):
                return candidate.strip()
    except Exception:
        pass
    return _DEFAULT_USER_AGENT


def _build_headers() -> dict[str, str]:
    return {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
        "Referer": f"{BASE_URL}/",
        "Upgrade-Insecure-Requests": "1",
        "User-Agent": _get_user_agent(),
    }


def _decode_response_text(resp: Any) -> str:
    raw_text = getattr(resp, "text", "") or ""
    encoding = getattr(resp, "encoding", None)
    content = getattr(resp, "content", None)
    headers = getattr(resp, "headers", None) or {}
    content_type = headers.get("Content-Type", "") or headers.get("content-type", "")
    if (
        encoding == "ISO-8859-1"
        and isinstance(content, (bytes, bytearray))
        and content
        and "charset" not in content_type.lower()
    ):
        with contextlib.suppress(UnicodeDecodeError):
            return content.decode("utf-8")
    return raw_text


def _retry_delay(attempt: int) -> float:
    return min((2**attempt) + random.uniform(0.1, 0.5), 5.0)


def _is_transient_network_error(exc: BaseException) -> bool:
    if isinstance(exc, IdealoError):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError, requests.Timeout, requests.ConnectionError)):
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    message = str(exc).lower()
    return any(marker in message for marker in _TRANSIENT_ERROR_MARKERS)


def _fetch_html_http(
    url: str,
    *,
    timeout: float = _DEFAULT_HTTP_TIMEOUT,
) -> tuple[int | None, str, str]:
    headers = _build_headers()
    with requests.Session() as session:
        for attempt in range(_MAX_FETCH_RETRIES + 1):
            try:
                resp = session.get(
                    url,
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                if attempt < _MAX_FETCH_RETRIES and _is_transient_network_error(exc):
                    time.sleep(_retry_delay(attempt))
                    continue
                raise IdealoError(f"Network error fetching {url}: {exc}") from exc

            status_code = getattr(resp, "status_code", None)
            final_url = str(getattr(resp, "url", None) or url)
            html = _decode_response_text(resp)
            return status_code, final_url, html

    raise IdealoError(f"Network error fetching {url}")


def _resource_blocking_disabled() -> bool:
    return os.environ.get("BROWSER_DISABLE_RESOURCE_BLOCKING", "").strip() == "1"


def _get_cdp_url() -> str | None:
    return os.environ.get("BROWSER_CDP_URL", "").strip() or None


def _is_runnable_file(path: Path) -> bool:
    return path.is_file() and (sys.platform == "win32" or os.access(path, os.X_OK))


def _resolve_configured_browser_executable() -> str | None:
    raw = os.environ.get("BROWSER_EXECUTABLE_PATH", "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return str(candidate)
    if "/" not in raw and "\\" not in raw:
        resolved = shutil.which(raw)
        if resolved:
            return resolved
    raise FileNotFoundError(
        f"Configured BROWSER_EXECUTABLE_PATH does not exist or is not a file: {raw}"
    )


def _hermes_home_candidates() -> list[Path]:
    homes: list[Path] = []
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        homes.append(Path(env_home).expanduser())
    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            homes.append(Path(local_appdata) / "hermes")
    homes.append(Path.home() / ".hermes")

    unique: list[Path] = []
    seen: set[str] = set()
    for home in homes:
        key = str(home)
        if key not in seen:
            seen.add(key)
            unique.append(home)
    return unique


def _chromium_dir_sort_key(path: Path) -> tuple[int, str]:
    suffix = path.name.removeprefix("chromium-")
    try:
        return (int(suffix), path.name)
    except ValueError:
        return (-1, path.name)


def _discover_chromium_executables() -> list[str]:
    candidates: list[str] = []
    for home in _hermes_home_candidates():
        tools_dir = home / "tools"
        if not tools_dir.is_dir():
            continue
        chromium_dirs = sorted(
            (p for p in tools_dir.glob("chromium-*") if p.is_dir()),
            key=_chromium_dir_sort_key,
            reverse=True,
        )
        for chromium_dir in chromium_dirs:
            search_dirs = [chromium_dir]
            for child in sorted(chromium_dir.iterdir()):
                if child.is_dir() and child.name.lower().startswith(("chrome", "chromium")):
                    search_dirs.append(child)
            for subdir in search_dirs:
                for bin_name in _CHROMIUM_BIN_NAMES:
                    exe = subdir / bin_name
                    if _is_runnable_file(exe):
                        candidates.append(str(exe))
                for app_name, bin_name in _MACOS_APP_EXECUTABLES:
                    exe = subdir / app_name / "Contents" / "MacOS" / bin_name
                    if _is_runnable_file(exe):
                        candidates.append(str(exe))
    for cmd in _SYSTEM_CHROMIUM_COMMANDS:
        found = shutil.which(cmd)
        if found:
            candidates.append(found)
    return list(dict.fromkeys(candidates))


def _is_missing_browser_binary_error(exc: BaseException) -> bool:
    if isinstance(exc, FileNotFoundError):
        return True
    msg = str(exc).lower()
    return any(marker in msg for marker in _MISSING_BINARY_MARKERS) or (
        "playwright install" in msg and "install-deps" not in msg
    )


def _is_missing_shared_libs_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _MISSING_SHARED_LIB_MARKERS)


def _format_playwright_launch_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError) and "BROWSER_EXECUTABLE_PATH" in str(exc):
        return str(exc)
    if _is_missing_shared_libs_error(exc):
        return (
            "Playwright Chromium failed to launch due to missing OS shared libraries. "
            "Install dependencies ('playwright install-deps chromium'), set BROWSER_CDP_URL, or use fetch_mode='http'."
        )
    if _is_missing_browser_binary_error(exc):
        return (
            "Playwright Chromium executable not found. Run 'playwright install chromium --only-shell', "
            "set BROWSER_EXECUTABLE_PATH or BROWSER_CDP_URL, or use fetch_mode='http'."
        )
    return f"Playwright startup failed: {exc}"


def _block_heavy_resources(route: Any) -> None:
    if _resource_blocking_disabled():
        route.continue_()
        return
    request = route.request
    resource_type = str(getattr(request, "resource_type", "") or "").lower()
    url = str(getattr(request, "url", "") or "")
    if resource_type in BLOCKED_RESOURCE_TYPES or any(
        pattern in url for pattern in BLOCKED_URL_PATTERNS
    ):
        route.abort()
    else:
        route.continue_()


def _fetch_html_browser(
    url: str,
    *,
    timeout: float = _DEFAULT_HTTP_TIMEOUT,
) -> tuple[int | None, str, str]:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise IdealoError(
            "Playwright is not installed for browser fetch mode. "
            "Install with: pip install 'hermes-idealo[browser]'."
        ) from exc

    headers = _build_headers()
    timeout_ms = max(int(timeout * 1000), _MIN_PLAYWRIGHT_TIMEOUT_MS)
    cdp_url = _get_cdp_url()

    with sync_playwright() as pw:
        browser = None
        context = None
        page = None
        try:
            if cdp_url:
                browser = pw.chromium.connect_over_cdp(cdp_url)
            else:
                configured = _resolve_configured_browser_executable()
                if configured is not None:
                    browser = pw.chromium.launch(headless=True, executable_path=configured)
                else:
                    try:
                        browser = pw.chromium.launch(headless=True)
                    except Exception as launch_exc:
                        if not _is_missing_browser_binary_error(launch_exc):
                            raise
                        fallbacks = _discover_chromium_executables()
                        if not fallbacks:
                            raise
                        last_exc = launch_exc
                        for exe_path in fallbacks:
                            try:
                                browser = pw.chromium.launch(headless=True, executable_path=exe_path)
                                break
                            except Exception as fb_exc:
                                last_exc = fb_exc
                        else:
                            raise last_exc

            context = browser.new_context(
                locale="de-DE",
                user_agent=headers["User-Agent"],
                extra_http_headers={"Accept-Language": headers["Accept-Language"]},
            )
            if not _resource_blocking_disabled():
                context.route("**/*", _block_heavy_resources)

            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status_code = response.status if response is not None else None
            final_url = str(getattr(page, "url", "") or url)
            html = str(page.content() or "")
            return status_code, final_url, html
        except IdealoError:
            raise
        except Exception as exc:
            raise IdealoError(_format_playwright_launch_error(exc)) from exc
        finally:
            if page is not None:
                with contextlib.suppress(Exception):
                    page.close()
            if context is not None:
                with contextlib.suppress(Exception):
                    context.close()
            if browser is not None:
                with contextlib.suppress(Exception):
                    browser.close()


def _is_module_importable(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


def _raise_if_blocked_or_http_error(
    status_code: int | None,
    final_url: str,
    html: str,
) -> str:
    block_info = detect_block_page(html, status_code=status_code, url=final_url)
    if block_info is not None:
        reason, reference_id = block_info
        raise IdealoBlockedError(
            status_code=status_code,
            url=final_url,
            reason=reason,
            reference_id=reference_id,
        )
    if status_code is not None and status_code >= 400:
        raise IdealoError(f"HTTP {status_code} fetching {final_url}")
    return html


def _fetch_html(
    url: str,
    *,
    fetch_mode: str = "auto",
    stealth_identity: str = DEFAULT_IDENTITY,
    wait_selector: str | None = None,
) -> str:
    clean_mode = _validate_fetch_mode(fetch_mode)

    if clean_mode == "stealth":
        try:
            status_code, final_url, html = fetch_html_stealth(
                url,
                identity=stealth_identity,
                timeout_ms=_STEALTH_TIMEOUT_MS,
                wait_selector=wait_selector,
            )
        except StealthBrowserError as exc:
            raise IdealoError(str(exc)) from exc
        return _raise_if_blocked_or_http_error(status_code, final_url, html)

    if clean_mode == "http":
        status_code, final_url, html = _fetch_html_http(url)
        return _raise_if_blocked_or_http_error(status_code, final_url, html)

    if clean_mode == "browser":
        status_code, final_url, html = _fetch_html_browser(url)
        return _raise_if_blocked_or_http_error(status_code, final_url, html)

    # auto mode: HTTP first; on block/403 try stealth if cloakbrowser importable,
    # else browser if playwright importable, else raise IdealoBlockedError.
    status_code, final_url, html = _fetch_html_http(url)
    try:
        return _raise_if_blocked_or_http_error(status_code, final_url, html)
    except IdealoBlockedError as initial_block:
        if _is_module_importable("cloakbrowser"):
            try:
                s_code, s_url, s_html = fetch_html_stealth(
                    url,
                    identity=stealth_identity,
                    timeout_ms=_STEALTH_TIMEOUT_MS,
                    wait_selector=wait_selector,
                )
            except StealthBrowserError as exc:
                raise IdealoError(str(exc)) from exc
            return _raise_if_blocked_or_http_error(s_code, s_url, s_html)

        if _is_module_importable("playwright"):
            b_code, b_url, b_html = _fetch_html_browser(url)
            return _raise_if_blocked_or_http_error(b_code, b_url, b_html)

        raise initial_block


def _validate_stealth_identity(stealth_identity: str) -> str:
    try:
        return validate_identity_name(stealth_identity)
    except StealthBrowserError as exc:
        raise ValidationError(str(exc)) from exc


def search_products(
    query: str,
    min_price: int | float | None = None,
    max_price: int | float | None = None,
    sort: str = "relevance",
    limit: int = 10,
    fetch_mode: str = "auto",
    stealth_identity: str = DEFAULT_IDENTITY,
    html_override: str | None = None,
) -> list[dict[str, Any]]:
    """Search idealo.de products and return normalized product dictionaries."""
    clean_limit = _validate_positive_int(limit, "limit")
    _validate_fetch_mode(fetch_mode)
    clean_identity = _validate_stealth_identity(stealth_identity)
    search_url = build_search_url(
        query=query,
        sort=sort,
        min_price=min_price,
        max_price=max_price,
        page=1,
    )

    if html_override is not None:
        html = _raise_if_blocked_or_http_error(None, search_url, html_override)
    else:
        html = _fetch_html(
            search_url,
            fetch_mode=fetch_mode,
            stealth_identity=clean_identity,
        )

    return parse_search_results(
        html,
        base_url=BASE_URL,
        min_price=min_price,
        max_price=max_price,
        limit=clean_limit,
    )


def get_product_offers(
    product: str,
    limit: int = 20,
    sort_by: str = "total_price",
    fetch_mode: str = "auto",
    stealth_identity: str = DEFAULT_IDENTITY,
    html_override: str | None = None,
) -> dict[str, Any]:
    """Fetch and parse merchant offers for an idealo.de product ID or URL."""
    clean_limit = _validate_positive_int(limit, "limit")
    clean_sort = _validate_offer_sort(sort_by)
    _validate_fetch_mode(fetch_mode)
    clean_identity = _validate_stealth_identity(stealth_identity)
    offers_url = build_offers_url(product)

    if html_override is not None:
        html = _raise_if_blocked_or_http_error(None, offers_url, html_override)
    else:
        html = _fetch_html(
            offers_url,
            fetch_mode=fetch_mode,
            stealth_identity=clean_identity,
        )

    return parse_product_offers(
        html,
        product_url=offers_url,
        limit=clean_limit,
        sort_by=clean_sort,
    )

"""idealo.de search, offer comparison, stealth browsing, and price monitoring scripts."""

from __future__ import annotations

from .idealo_api import (
    ALLOWED_FETCH_MODES,
    ALLOWED_OFFER_SORTS,
    ALLOWED_SORTS,
    BASE_URL,
    BLOCKED_RESOURCE_TYPES,
    BLOCKED_URL_PATTERNS,
    IdealoBlockedError,
    IdealoError,
    ValidationError,
    build_offers_url,
    build_search_url,
    detect_block_page,
    get_product_offers,
    parse_german_price,
    parse_product_offers,
    parse_search_results,
    search_products,
)
from .monitor import (
    compute_item_key,
    evaluate_and_record,
    format_telegram_message,
    resolve_db_path,
)
from .stealth_browser import (
    DEFAULT_IDENTITY,
    StealthBrowserError,
    ensure_identity,
    fetch_html_stealth,
    open_stealth_context,
    read_profile,
    resolve_stealth_root,
)

__all__ = [
    "ALLOWED_FETCH_MODES",
    "ALLOWED_OFFER_SORTS",
    "ALLOWED_SORTS",
    "BASE_URL",
    "BLOCKED_RESOURCE_TYPES",
    "BLOCKED_URL_PATTERNS",
    "DEFAULT_IDENTITY",
    "IdealoBlockedError",
    "IdealoError",
    "StealthBrowserError",
    "ValidationError",
    "build_offers_url",
    "build_search_url",
    "compute_item_key",
    "detect_block_page",
    "ensure_identity",
    "evaluate_and_record",
    "fetch_html_stealth",
    "format_telegram_message",
    "get_product_offers",
    "open_stealth_context",
    "parse_german_price",
    "parse_product_offers",
    "parse_search_results",
    "read_profile",
    "resolve_db_path",
    "resolve_stealth_root",
    "search_products",
]

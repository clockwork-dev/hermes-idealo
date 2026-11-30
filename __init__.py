"""Hermes Agent native plugin for searching, comparing offers, and monitoring idealo.de prices."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parent
_SKILL_MD_PATH = _PLUGIN_ROOT / "skills" / "idealo" / "SKILL.md"
_SKILL_DESCRIPTION = "Search products, compare merchant offers, and monitor prices on idealo.de."
_ALLOWED_FETCH_MODES = ["auto", "stealth", "http", "browser"]
_ALLOWED_SORTS = ["relevance", "price_asc", "price_desc", "popularity", "rating"]
_ALLOWED_OFFER_SORTS = ["total_price", "price", "rating"]
_ALLOWED_FORMATS = ["json", "telegram"]
_DEFAULT_STEALTH_IDENTITY = "idealo-default"


def _common_fetch_properties() -> dict[str, Any]:
    return {
        "fetch_mode": {
            "type": "string",
            "enum": list(_ALLOWED_FETCH_MODES),
            "default": "auto",
            "description": (
                "Fetch strategy: 'auto' tries HTTP first then CloakBrowser stealth or Playwright "
                "fallback on block, 'stealth' uses pinned CloakBrowser directly, 'http' uses HTTP "
                "only, and 'browser' uses Playwright directly."
            ),
        },
        "stealth_identity": {
            "type": "string",
            "default": _DEFAULT_STEALTH_IDENTITY,
            "description": (
                "Kebab-case CloakBrowser profile identity name (default: IDEALO_STEALTH_IDENTITY "
                "or 'idealo-default')."
            ),
        },
    }


def _search_filter_properties() -> dict[str, Any]:
    return {
        "min_price": {
            "type": "number",
            "minimum": 0,
            "description": "Optional minimum price filter in EUR (>= 0).",
        },
        "max_price": {
            "type": "number",
            "minimum": 0,
            "description": "Optional maximum price filter in EUR (>= 0).",
        },
    }


SEARCH_SCHEMA: dict[str, Any] = {
    "name": "idealo_search",
    "description": (
        "Search idealo.de (Germany) products by keywords, price range, and sort order. "
        "Returns structured JSON product cards with product IDs, prices, ratings, and URLs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keywords (e.g. 'rtx 4070', 'macbook air'). Required non-empty string.",
            },
            **_search_filter_properties(),
            "sort": {
                "type": "string",
                "enum": list(_ALLOWED_SORTS),
                "default": "relevance",
                "description": "Search sort order (default: 'relevance').",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": 10,
                "description": "Maximum number of product results to return (default: 10).",
            },
            **_common_fetch_properties(),
        },
        "required": ["query"],
        "additionalProperties": False,
    },
}

OFFERS_SCHEMA: dict[str, Any] = {
    "name": "idealo_offers",
    "description": (
        "Fetch and compare merchant offers for an idealo.de product ID or OffersOfProduct URL. "
        "Returns product metadata and sorted merchant offers with item price, shipping, and total price."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "product": {
                "type": "string",
                "description": (
                    "idealo.de numeric product ID (e.g. '202290589') or full "
                    "https://www.idealo.de/preisvergleich/OffersOfProduct/... URL."
                ),
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": 20,
                "description": "Maximum number of merchant offers to return (default: 20).",
            },
            "sort_by": {
                "type": "string",
                "enum": list(_ALLOWED_OFFER_SORTS),
                "default": "total_price",
                "description": "Merchant offer sort order (default: 'total_price').",
            },
            **_common_fetch_properties(),
        },
        "required": ["product"],
        "additionalProperties": False,
    },
}

MONITOR_SCHEMA: dict[str, Any] = {
    "name": "idealo_monitor",
    "description": (
        "Track idealo.de product or search prices in SQLite, detect price drops and target-price "
        "hits, and emit JSON evaluation results (with optional Telegram Markdown alerts)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search keywords to monitor (provide either query or product, not both).",
            },
            "product": {
                "type": "string",
                "description": (
                    "Specific idealo.de product ID or OffersOfProduct URL to monitor "
                    "(provide either query or product, not both)."
                ),
            },
            "target_price": {
                "type": "number",
                "minimum": 0,
                "description": "Optional target price alert threshold in EUR (> 0).",
            },
            "min_drop_pct": {
                "type": "number",
                "minimum": 0,
                "maximum": 100,
                "default": 0,
                "description": "Minimum percentage price drop vs previous observation to alert (0-100, default: 0).",
            },
            **_search_filter_properties(),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": 10,
                "description": "Maximum search results or offers to evaluate (default: 10).",
            },
            **_common_fetch_properties(),
            "format": {
                "type": "string",
                "enum": list(_ALLOWED_FORMATS),
                "default": "json",
                "description": "Output format: 'json' (default) or 'telegram' (adds formatted 'message').",
            },
            "dry_run": {
                "type": "boolean",
                "default": False,
                "description": "Evaluate against SQLite history without recording updates (default: false).",
            },
            "db_path": {
                "type": "string",
                "description": (
                    "Optional SQLite database path override (defaults to IDEALO_DB_PATH "
                    "or Hermes plugin-data/idealo/price_tracker.db)."
                ),
            },
        },
        "required": [],
        "additionalProperties": False,
    },
}


def _load_api():
    if __package__:
        from .skills.idealo.scripts import idealo_api
        return idealo_api
    from skills.idealo.scripts import idealo_api
    return idealo_api


def _load_monitor():
    if __package__:
        from .skills.idealo.scripts import monitor
        return monitor
    from skills.idealo.scripts import monitor
    return monitor


def _json_dumps(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _default_plugin_db_path() -> Path:
    try:
        from plugins.plugin_storage import plugin_data_dir
        return Path(plugin_data_dir("idealo")) / "price_tracker.db"
    except ImportError:
        pass

    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()) / "plugin-data" / "idealo" / "price_tracker.db"
    except ImportError:
        pass

    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        hermes_home = Path(env_home).expanduser()
    elif sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        hermes_home = (
            Path(local_appdata) / "hermes"
            if local_appdata
            else Path.home() / "AppData" / "Local" / "hermes"
        )
    else:
        hermes_home = Path.home() / ".hermes"
    return hermes_home / "plugin-data" / "idealo" / "price_tracker.db"


def _resolve_plugin_db_path(db_path: Any, validation_error_cls: type[Exception]) -> Path:
    if db_path is not None:
        if not isinstance(db_path, str) or not db_path.strip():
            raise validation_error_cls("db_path must be a non-empty string.")
        return Path(db_path.strip()).expanduser()

    env_path = os.environ.get("IDEALO_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()

    return _default_plugin_db_path()


def _resolve_fetch_mode(raw: Any, validation_error_cls: type[Exception]) -> str:
    if raw is None:
        return os.environ.get("IDEALO_FETCH_MODE", "").strip() or "auto"
    if not isinstance(raw, str) or not raw.strip():
        raise validation_error_cls("fetch_mode must be a non-empty string.")
    return raw.strip()


def _resolve_stealth_identity(raw: Any, validation_error_cls: type[Exception]) -> str:
    if raw is None:
        return os.environ.get("IDEALO_STEALTH_IDENTITY", "").strip() or _DEFAULT_STEALTH_IDENTITY
    if not isinstance(raw, str) or not raw.strip():
        raise validation_error_cls("stealth_identity must be a non-empty string.")
    return raw.strip()


def _error_payload(exc: Exception, api: Any) -> str:
    if isinstance(exc, api.ValidationError):
        return _json_dumps({"ok": False, "error_type": "validation_error", "error": str(exc)})
    if isinstance(exc, api.IdealoBlockedError):
        return _json_dumps(
            {
                "ok": False,
                "error_type": "blocked",
                "status_code": exc.status_code,
                "url": exc.url,
                "reason": exc.reason,
                "reference_id": exc.reference_id,
                "error": str(exc),
            }
        )
    if isinstance(exc, api.IdealoError):
        return _json_dumps({"ok": False, "error_type": "idealo_error", "error": str(exc)})
    if isinstance(exc, sqlite3.Error):
        return _json_dumps({"ok": False, "error_type": "database_error", "error": str(exc)})
    if isinstance(exc, OSError):
        return _json_dumps({"ok": False, "error_type": "io_error", "error": str(exc)})
    return _json_dumps({"ok": False, "error_type": "unexpected_error", "error": str(exc)})


def _handle_search(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Execute an idealo.de product search and return structured JSON."""
    del kwargs
    payload = args if isinstance(args, dict) else {}
    api = _load_api()
    try:
        query = "" if payload.get("query") is None else payload.get("query")
        min_price = payload.get("min_price")
        max_price = payload.get("max_price")
        sort = "relevance" if payload.get("sort") is None else payload.get("sort")
        limit = 10 if payload.get("limit") is None else payload.get("limit")
        fetch_mode = _resolve_fetch_mode(payload.get("fetch_mode"), api.ValidationError)
        stealth_identity = _resolve_stealth_identity(
            payload.get("stealth_identity"), api.ValidationError
        )

        products = api.search_products(
            query=query,
            min_price=min_price,
            max_price=max_price,
            sort=sort,
            limit=limit,
            fetch_mode=fetch_mode,
            stealth_identity=stealth_identity,
        )
        return _json_dumps(
            {
                "ok": True,
                "query": str(query).strip(),
                "sort": sort,
                "fetch_mode": fetch_mode,
                "stealth_identity": stealth_identity,
                "count": len(products),
                "products": products,
            }
        )
    except Exception as exc:
        return _error_payload(exc, api)


def _handle_offers(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Fetch and compare merchant offers for an idealo.de product."""
    del kwargs
    payload = args if isinstance(args, dict) else {}
    api = _load_api()
    try:
        product = "" if payload.get("product") is None else payload.get("product")
        limit = 20 if payload.get("limit") is None else payload.get("limit")
        sort_by = "total_price" if payload.get("sort_by") is None else payload.get("sort_by")
        fetch_mode = _resolve_fetch_mode(payload.get("fetch_mode"), api.ValidationError)
        stealth_identity = _resolve_stealth_identity(
            payload.get("stealth_identity"), api.ValidationError
        )

        offers_data = api.get_product_offers(
            product=product,
            limit=limit,
            sort_by=sort_by,
            fetch_mode=fetch_mode,
            stealth_identity=stealth_identity,
        )
        return _json_dumps(
            {
                "ok": True,
                "product": str(product).strip(),
                "sort_by": sort_by,
                "fetch_mode": fetch_mode,
                "stealth_identity": stealth_identity,
                **offers_data,
            }
        )
    except Exception as exc:
        return _error_payload(exc, api)


def _handle_monitor(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Monitor idealo.de search or product prices against SQLite history."""
    del kwargs
    payload = args if isinstance(args, dict) else {}
    api = _load_api()
    mon = _load_monitor()
    try:
        raw_query = payload.get("query")
        raw_product = payload.get("product")

        if raw_query is not None and not isinstance(raw_query, str):
            raise api.ValidationError("query must be a string.")
        if raw_product is not None and not isinstance(raw_product, str):
            raise api.ValidationError("product must be a string.")

        clean_query = (raw_query or "").strip()
        clean_product = (raw_product or "").strip()

        if clean_query and clean_product:
            raise api.ValidationError("Provide either query or product, not both.")
        if not clean_query and not clean_product:
            raise api.ValidationError("Either query or product must be provided.")

        target_price = payload.get("target_price")
        min_drop_pct = 0.0 if payload.get("min_drop_pct") is None else payload.get("min_drop_pct")
        min_price = payload.get("min_price")
        max_price = payload.get("max_price")
        limit = 10 if payload.get("limit") is None else payload.get("limit")
        fetch_mode = _resolve_fetch_mode(payload.get("fetch_mode"), api.ValidationError)
        stealth_identity = _resolve_stealth_identity(
            payload.get("stealth_identity"), api.ValidationError
        )

        fmt = "json" if payload.get("format") is None else payload.get("format")
        if not isinstance(fmt, str) or fmt not in _ALLOWED_FORMATS:
            raise api.ValidationError(
                f"Invalid format '{fmt}'. Allowed values: {tuple(_ALLOWED_FORMATS)}."
            )
        dry_run = False if payload.get("dry_run") is None else payload.get("dry_run")
        if not isinstance(dry_run, bool):
            raise api.ValidationError("dry_run must be a boolean.")
        resolved_db = _resolve_plugin_db_path(payload.get("db_path"), api.ValidationError)

        if clean_product:
            observed = api.get_product_offers(
                product=clean_product,
                limit=limit,
                fetch_mode=fetch_mode,
                stealth_identity=stealth_identity,
            )
            label = observed.get("title") or clean_product
            query_label: str | None = None
        else:
            observed = api.search_products(
                query=clean_query,
                min_price=min_price,
                max_price=max_price,
                limit=limit,
                fetch_mode=fetch_mode,
                stealth_identity=stealth_identity,
            )
            label = f"idealo: {clean_query}"
            query_label = clean_query

        evaluation = mon.evaluate_and_record(
            observed,
            db_path=resolved_db,
            target_price=target_price,
            min_drop_pct=min_drop_pct,
            dry_run=dry_run,
            query=query_label,
        )

        result: dict[str, Any] = {
            "ok": True,
            "mode": "product" if clean_product else "search",
            "query": clean_query or None,
            "product": clean_product or None,
            "fetch_mode": fetch_mode,
            "stealth_identity": stealth_identity,
            "format": fmt,
            "db_path": str(resolved_db),
            **evaluation,
        }
        if fmt == "telegram":
            result["message"] = (
                mon.format_telegram_message(evaluation, label=label)
                if evaluation["alerts"]
                else ""
            )
        return _json_dumps(result)
    except Exception as exc:
        return _error_payload(exc, api)


def register(ctx: Any) -> None:
    """Register idealo.de search, offer comparison, price monitor tools, and bundled skill."""
    ctx.register_tool(
        name="idealo_search",
        toolset="idealo",
        schema=SEARCH_SCHEMA,
        handler=_handle_search,
        description=SEARCH_SCHEMA["description"],
    )
    ctx.register_tool(
        name="idealo_offers",
        toolset="idealo",
        schema=OFFERS_SCHEMA,
        handler=_handle_offers,
        description=OFFERS_SCHEMA["description"],
    )
    ctx.register_tool(
        name="idealo_monitor",
        toolset="idealo",
        schema=MONITOR_SCHEMA,
        handler=_handle_monitor,
        description=MONITOR_SCHEMA["description"],
    )
    if _SKILL_MD_PATH.is_file():
        ctx.register_skill(
            "idealo",
            _SKILL_MD_PATH,
            description=_SKILL_DESCRIPTION,
            frontmatter={
                "name": "idealo",
                "description": _SKILL_DESCRIPTION,
                "platforms": ["linux", "macos", "windows"],
            },
        )

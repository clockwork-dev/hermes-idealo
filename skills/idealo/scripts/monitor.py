"""SQLite price-drop monitor and Telegram alert formatter for idealo.de."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

if __package__:
    from .idealo_api import (
        ALLOWED_FETCH_MODES,
        ALLOWED_SORTS,
        IdealoBlockedError,
        IdealoError,
        ValidationError,
        get_product_offers,
        search_products,
    )
    from .stealth_browser import DEFAULT_IDENTITY
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    _SKILL_ROOT = _SCRIPT_DIR.parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    if str(_SKILL_ROOT) not in sys.path:
        sys.path.insert(0, str(_SKILL_ROOT))

    try:
        from idealo_api import (
            ALLOWED_FETCH_MODES,
            ALLOWED_SORTS,
            IdealoBlockedError,
            IdealoError,
            ValidationError,
            get_product_offers,
            search_products,
        )
        from stealth_browser import DEFAULT_IDENTITY
    except ImportError:
        from scripts.idealo_api import (
            ALLOWED_FETCH_MODES,
            ALLOWED_SORTS,
            IdealoBlockedError,
            IdealoError,
            ValidationError,
            get_product_offers,
            search_products,
        )
        from scripts.stealth_browser import DEFAULT_IDENTITY

_MARKDOWN_ESCAPE_RE: re.Pattern[str] = re.compile(r"([\\*_`\[\]])")
_PRODUCT_ID_IN_URL_RE: re.Pattern[str] = re.compile(
    r"/OffersOfProduct/(\d+)", re.IGNORECASE
)

_TRACKED_ITEMS_SQL = """
CREATE TABLE IF NOT EXISTS tracked_items (
    item_key TEXT PRIMARY KEY,
    item_type TEXT NOT NULL,
    product_id TEXT,
    title TEXT,
    url TEXT,
    last_price_eur REAL,
    lowest_price_eur REAL,
    highest_price_eur REAL,
    target_price_eur REAL,
    last_merchant TEXT,
    first_seen_at TEXT NOT NULL,
    last_checked_at TEXT NOT NULL
)
"""

_PRICE_HISTORY_SQL = """
CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL,
    price_eur REAL NOT NULL,
    shipping_eur REAL,
    total_price_eur REAL,
    merchant TEXT,
    observed_at TEXT NOT NULL,
    FOREIGN KEY (item_key) REFERENCES tracked_items (item_key)
)
"""

_PRICE_HISTORY_IDX_SQL = """
CREATE INDEX IF NOT EXISTS idx_price_history_item_key
ON price_history (item_key, observed_at)
"""

__all__ = [
    "compute_item_key",
    "evaluate_and_record",
    "format_telegram_message",
    "main",
    "resolve_db_path",
]


def _configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def resolve_db_path(cli_db: str | None = None) -> Path:
    """Resolve SQLite database path from CLI flag, ``IDEALO_DB_PATH``, or Hermes data dir."""
    if cli_db is not None:
        if not isinstance(cli_db, str) or not cli_db.strip():
            raise ValidationError("--db path must not be empty.")
        return Path(cli_db.strip()).expanduser()

    env_path = os.environ.get("IDEALO_DB_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser()

    try:
        from plugins.plugin_storage import plugin_data_dir  # type: ignore[import-not-found]

        return Path(plugin_data_dir("idealo")) / "price_tracker.db"
    except ImportError:
        pass

    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]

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


def compute_item_key(
    product_id: str | None = None,
    *,
    url: str | None = None,
    query: str | None = None,
    min_price: float | int | None = None,
    max_price: float | int | None = None,
) -> str:
    """Compute a deterministic tracking key for a product or search query."""
    clean_pid = str(product_id).strip() if product_id is not None else ""
    if clean_pid:
        if clean_pid.isdigit():
            return f"product:{clean_pid}"
        pid_match = _PRODUCT_ID_IN_URL_RE.search(clean_pid)
        if pid_match:
            return f"product:{pid_match.group(1)}"
        digest = hashlib.sha256(clean_pid.encode("utf-8")).hexdigest()[:16]
        return f"product:{digest}"

    clean_url = str(url).strip() if url is not None else ""
    if clean_url:
        pid_match = _PRODUCT_ID_IN_URL_RE.search(clean_url)
        if pid_match:
            return f"product:{pid_match.group(1)}"
        digest = hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:16]
        return f"url:{digest}"

    clean_query = str(query).strip().lower() if query is not None else ""
    if clean_query:
        payload = json.dumps(
            [clean_query, min_price, max_price],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return f"query:{digest}"

    raise ValidationError(
        "Cannot compute item key: at least one of product_id, url, or query is required."
    )


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    return None


def _normalize_monitored_item(
    raw: dict[str, Any],
    *,
    query: str | None = None,
) -> dict[str, Any] | None:
    """Normalize either a search result dict or a product-offers dict into a monitor entry."""
    if not isinstance(raw, dict):
        return None

    offers = raw.get("offers")
    is_offers_payload = isinstance(offers, list)

    product_id = raw.get("product_id") or raw.get("id")
    url = str(raw.get("url") or raw.get("product_url") or "").strip()
    title = str(raw.get("title") or "").strip()

    if is_offers_payload:
        best_total = _as_float(raw.get("best_total_price_eur"))
        best_base = _as_float(raw.get("best_price_eur"))
        top_offer = offers[0] if offers and isinstance(offers[0], dict) else {}
        offer_total = _as_float(top_offer.get("total_price_eur"))
        offer_base = _as_float(top_offer.get("price_eur"))
        offer_shipping = _as_float(top_offer.get("shipping_eur"))

        effective_price = (
            best_total
            if best_total is not None
            else (
                offer_total
                if offer_total is not None
                else (best_base if best_base is not None else offer_base)
            )
        )
        base_price = offer_base if offer_base is not None else best_base
        shipping_eur = offer_shipping
        merchant = str(top_offer.get("merchant") or raw.get("best_merchant") or "").strip() or None
    else:
        effective_price = _as_float(raw.get("price_eur"))
        base_price = effective_price
        shipping_eur = _as_float(raw.get("shipping_eur"))
        merchant = str(raw.get("merchant") or "").strip() or None

    if effective_price is None:
        return None

    item_key = compute_item_key(
        product_id=str(product_id).strip() if product_id else None,
        url=url or None,
        query=query,
    )
    item_type = "product" if item_key.startswith("product:") else (
        "url" if item_key.startswith("url:") else "query"
    )

    return {
        "item_key": item_key,
        "item_type": item_type,
        "product_id": str(product_id).strip() if product_id else None,
        "title": title or (f"idealo #{product_id}" if product_id else item_key),
        "url": url,
        "merchant": merchant,
        "current_price_eur": effective_price,
        "base_price_eur": base_price if base_price is not None else effective_price,
        "shipping_eur": shipping_eur,
        "total_price_eur": effective_price,
    }


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(_TRACKED_ITEMS_SQL)
    conn.execute(_PRICE_HISTORY_SQL)
    conn.execute(_PRICE_HISTORY_IDX_SQL)


def _validate_thresholds(
    target_price: float | int | None,
    min_drop_pct: float | int,
) -> tuple[float | None, float]:
    clean_target: float | None = None
    if target_price is not None:
        if isinstance(target_price, bool) or not isinstance(target_price, (int, float)):
            raise ValidationError("target_price must be a number.")
        if target_price <= 0:
            raise ValidationError("target_price must be > 0.")
        clean_target = round(float(target_price), 2)

    if isinstance(min_drop_pct, bool) or not isinstance(min_drop_pct, (int, float)):
        raise ValidationError("min_drop_pct must be a number.")
    if min_drop_pct < 0 or min_drop_pct > 100:
        raise ValidationError("min_drop_pct must be between 0 and 100.")
    return clean_target, float(min_drop_pct)


def evaluate_and_record(
    items: dict[str, Any] | list[dict[str, Any]],
    db_path: str | Path,
    *,
    target_price: float | int | None = None,
    min_drop_pct: float | int = 0.0,
    dry_run: bool = False,
    query: str | None = None,
) -> dict[str, Any]:
    """Compare observed prices against SQLite history and record updates unless ``dry_run``."""
    clean_target, clean_min_drop_pct = _validate_thresholds(target_price, min_drop_pct)
    if not isinstance(dry_run, bool):
        raise ValidationError("dry_run must be a boolean.")

    raw_list = [items] if isinstance(items, dict) else list(items)
    normalized_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for raw in raw_list:
        norm = _normalize_monitored_item(raw, query=query)
        if norm is None or norm["item_key"] in seen_keys:
            continue
        seen_keys.add(norm["item_key"])
        normalized_items.append(norm)

    db_target = str(db_path)
    if db_target != ":memory:":
        Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        db_target = str(Path(db_path).expanduser())

    observed_at = datetime.now(timezone.utc).isoformat()
    evaluated: list[dict[str, Any]] = []

    with contextlib.closing(sqlite3.connect(db_target)) as conn:
        conn.row_factory = sqlite3.Row
        with conn:
            _ensure_schema(conn)

            for item in normalized_items:
                item_key = item["item_key"]
                current_price = item["current_price_eur"]
                row = conn.execute(
                    """
                    SELECT
                        last_price_eur,
                        lowest_price_eur,
                        highest_price_eur,
                        target_price_eur,
                        first_seen_at
                    FROM tracked_items
                    WHERE item_key = ?
                    """,
                    (item_key,),
                ).fetchone()

                if row is None:
                    previous_price: float | None = None
                    new_lowest = current_price
                    new_highest = current_price
                    effective_target = clean_target
                    price_delta_eur: float | None = None
                    price_drop_pct: float | None = None
                    status = "baseline"
                    is_baseline = True
                    is_new_low = False
                    first_seen_at = observed_at
                    drop_triggered = False
                else:
                    previous_price = _as_float(row["last_price_eur"])
                    prev_low = _as_float(row["lowest_price_eur"])
                    prev_high = _as_float(row["highest_price_eur"])
                    stored_target = _as_float(row["target_price_eur"])
                    effective_target = clean_target if clean_target is not None else stored_target
                    first_seen_at = str(row["first_seen_at"])
                    is_baseline = False

                    if previous_price is not None and previous_price > 0:
                        price_delta_eur = round(current_price - previous_price, 2)
                        price_drop_pct = round(
                            ((previous_price - current_price) / previous_price) * 100.0, 2
                        )
                    else:
                        price_delta_eur = 0.0
                        price_drop_pct = 0.0

                    if previous_price is not None and current_price < previous_price:
                        status = "dropped"
                    elif previous_price is not None and current_price > previous_price:
                        status = "increased"
                    else:
                        status = "unchanged"

                    is_new_low = prev_low is not None and current_price < prev_low
                    new_lowest = min(prev_low, current_price) if prev_low is not None else current_price
                    new_highest = max(prev_high, current_price) if prev_high is not None else current_price
                    drop_triggered = (
                        status == "dropped"
                        and price_drop_pct is not None
                        and price_drop_pct >= clean_min_drop_pct
                    )

                target_hit = (
                    effective_target is not None and current_price <= effective_target
                )
                alert = bool(drop_triggered or target_hit)

                if not dry_run:
                    conn.execute(
                        """
                        INSERT INTO tracked_items (
                            item_key,
                            item_type,
                            product_id,
                            title,
                            url,
                            last_price_eur,
                            lowest_price_eur,
                            highest_price_eur,
                            target_price_eur,
                            last_merchant,
                            first_seen_at,
                            last_checked_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(item_key) DO UPDATE SET
                            title = excluded.title,
                            url = CASE WHEN excluded.url != '' THEN excluded.url ELSE tracked_items.url END,
                            last_price_eur = excluded.last_price_eur,
                            lowest_price_eur = excluded.lowest_price_eur,
                            highest_price_eur = excluded.highest_price_eur,
                            target_price_eur = COALESCE(excluded.target_price_eur, tracked_items.target_price_eur),
                            last_merchant = excluded.last_merchant,
                            last_checked_at = excluded.last_checked_at
                        """,
                        (
                            item_key,
                            item["item_type"],
                            item["product_id"],
                            item["title"],
                            item["url"],
                            current_price,
                            new_lowest,
                            new_highest,
                            effective_target,
                            item["merchant"],
                            first_seen_at,
                            observed_at,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO price_history (
                            item_key,
                            price_eur,
                            shipping_eur,
                            total_price_eur,
                            merchant,
                            observed_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item_key,
                            item["base_price_eur"],
                            item["shipping_eur"],
                            item["total_price_eur"],
                            item["merchant"],
                            observed_at,
                        ),
                    )

                evaluated.append(
                    {
                        "item_key": item_key,
                        "item_type": item["item_type"],
                        "product_id": item["product_id"],
                        "title": item["title"],
                        "url": item["url"],
                        "merchant": item["merchant"],
                        "current_price_eur": current_price,
                        "previous_price_eur": previous_price,
                        "lowest_price_eur": new_lowest,
                        "highest_price_eur": new_highest,
                        "target_price_eur": effective_target,
                        "price_delta_eur": price_delta_eur,
                        "price_drop_pct": price_drop_pct,
                        "status": status,
                        "is_baseline": is_baseline,
                        "is_new_low": is_new_low,
                        "target_hit": target_hit,
                        "alert": alert,
                        "observed_at": observed_at,
                    }
                )

    alerts = [entry for entry in evaluated if entry["alert"]]
    return {
        "evaluated_count": len(evaluated),
        "alert_count": len(alerts),
        "baseline_count": sum(1 for entry in evaluated if entry["status"] == "baseline"),
        "dry_run": dry_run,
        "items": evaluated,
        "alerts": alerts,
    }


def _escape_markdown(text: str) -> str:
    return _MARKDOWN_ESCAPE_RE.sub(r"\\\1", text)


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.split())


def _sanitize_url(url: str | None) -> str:
    cleaned = (url or "").strip()
    return cleaned.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _format_eur(amount: float | None) -> str:
    if amount is None:
        return "n/a"
    formatted = f"{amount:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"{formatted} €"


def format_telegram_message(
    evaluation: dict[str, Any] | list[dict[str, Any]],
    *,
    label: str | None = None,
    include_all: bool = False,
) -> str:
    """Format idealo price alerts (or all evaluated items) as Telegram-friendly Markdown."""
    if isinstance(evaluation, list):
        entries = evaluation
    elif isinstance(evaluation, dict):
        entries = (
            list(evaluation.get("items") or [])
            if include_all
            else list(evaluation.get("alerts") or [])
        )
    else:
        raise ValidationError("evaluation must be a dict or list of item dicts.")

    if not entries:
        return ""

    header_label = _escape_markdown(_clean_text(label)) if label else "idealo.de Preisalarm"
    lines = [f"📉 **{header_label}** ({len(entries)})"]

    for index, entry in enumerate(entries, start=1):
        title = _escape_markdown(_clean_text(entry.get("title")) or "idealo Produkt")
        url = _sanitize_url(entry.get("url"))
        current_str = _format_eur(_as_float(entry.get("current_price_eur")))

        if url:
            head = f"{index}. **[{title}]({url})** — **{current_str}**"
        else:
            head = f"{index}. **{title}** — **{current_str}**"

        item_lines = [head]
        details: list[str] = []

        prev_price = _as_float(entry.get("previous_price_eur"))
        delta = _as_float(entry.get("price_delta_eur"))
        drop_pct = _as_float(entry.get("price_drop_pct"))
        if prev_price is not None and delta is not None and delta < 0:
            pct_str = f" (-{drop_pct:.1f}%)" if drop_pct is not None else ""
            details.append(f"vorher {_format_eur(prev_price)}, {delta:+.2f} €{pct_str}")
        elif entry.get("status") == "baseline":
            details.append("Baseline erfasst")

        if entry.get("is_new_low"):
            details.append("🏷️ Neues Tief")
        if entry.get("target_hit"):
            target_str = _format_eur(_as_float(entry.get("target_price_eur")))
            details.append(f"🎯 Zielpreis erreicht (≤ {target_str})")

        merchant = _clean_text(entry.get("merchant"))
        if merchant:
            details.append(f"Händler: {_escape_markdown(merchant)}")

        if details:
            item_lines.append("   " + " | ".join(details))

        lines.append("")
        lines.extend(item_lines)

    return "\n".join(lines)


def _load_html_override(html_file: str | None) -> str | None:
    if html_file is None:
        return None
    if not html_file.strip():
        raise ValidationError("--html-file path must not be empty.")
    return Path(html_file).expanduser().read_text(encoding="utf-8-sig", errors="replace")


def _resolve_fetch_mode(args: argparse.Namespace) -> str:
    if getattr(args, "stealth", False):
        return "stealth"
    if getattr(args, "browser", False):
        return "browser"
    if getattr(args, "no_browser", False):
        return "http"
    explicit = getattr(args, "fetch_mode", None)
    if explicit is not None:
        return str(explicit)
    return os.environ.get("IDEALO_FETCH_MODE", "").strip() or "auto"


def _resolve_identity(args: argparse.Namespace) -> str:
    explicit = getattr(args, "identity", None)
    if explicit is not None:
        return str(explicit)
    return os.environ.get("IDEALO_STEALTH_IDENTITY", "").strip() or DEFAULT_IDENTITY


def _report_error(exc: BaseException) -> int:
    if isinstance(exc, ValidationError):
        print(f"Validation error: {exc}", file=sys.stderr)
    elif isinstance(exc, IdealoBlockedError):
        status = exc.status_code if exc.status_code is not None else "unknown"
        ref = f" reference_id={exc.reference_id}" if exc.reference_id else ""
        print(
            f"Blocked by idealo.de (status={status}{ref}): {exc.reason} ({exc.url})",
            file=sys.stderr,
        )
    elif isinstance(exc, IdealoError):
        print(f"idealo error: {exc}", file=sys.stderr)
    elif isinstance(exc, sqlite3.Error):
        print(f"Database error: {exc}", file=sys.stderr)
    elif isinstance(exc, OSError):
        print(f"File/IO error: {exc}", file=sys.stderr)
    else:
        print(f"Unexpected error: {exc}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``monitor.py``."""
    parser = argparse.ArgumentParser(
        description="Monitor idealo.de product prices in SQLite and emit price-drop alerts.",
    )
    parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Search query to monitor (omit when --product is provided).",
    )
    parser.add_argument(
        "--product",
        type=str,
        default=None,
        help="Specific idealo.de product ID or OffersOfProduct URL to monitor.",
    )
    parser.add_argument(
        "--db",
        type=str,
        default=None,
        help="SQLite database path (defaults to IDEALO_DB_PATH or Hermes plugin-data).",
    )
    parser.add_argument(
        "--target-price",
        type=float,
        default=None,
        help="Alert whenever observed price <= target price in EUR.",
    )
    parser.add_argument(
        "--min-drop-pct",
        type=float,
        default=0.0,
        help="Minimum percentage drop vs previous price to trigger an alert (default: 0.0).",
    )
    parser.add_argument(
        "--min-price",
        type=int,
        default=None,
        help="Optional minimum search price filter in EUR.",
    )
    parser.add_argument(
        "--max-price",
        type=int,
        default=None,
        help="Optional maximum search price filter in EUR.",
    )
    parser.add_argument(
        "--sort",
        choices=list(ALLOWED_SORTS),
        default="relevance",
        help="Sort order for search monitoring (default: relevance).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum search results or offers to evaluate (default: 10).",
    )
    parser.add_argument(
        "--format",
        choices=["json", "telegram"],
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate prices against SQLite without writing updates.",
    )
    parser.add_argument(
        "--html-file",
        type=str,
        default=None,
        help="Optional local HTML fixture path instead of live fetch.",
    )
    parser.add_argument(
        "--identity",
        type=str,
        default=None,
        help=f"Stealth profile identity name (default: IDEALO_STEALTH_IDENTITY or {DEFAULT_IDENTITY!r}).",
    )
    parser.add_argument(
        "--fetch-mode",
        choices=list(ALLOWED_FETCH_MODES),
        default=None,
        help="Fetch mode when no shorthand flag is used (default: IDEALO_FETCH_MODE or 'auto').",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--stealth",
        action="store_true",
        help="Use pinned CloakBrowser stealth context directly.",
    )
    mode_group.add_argument(
        "--browser",
        action="store_true",
        help="Use headless Playwright browser directly.",
    )
    mode_group.add_argument(
        "--no-browser",
        action="store_true",
        help="Use plain HTTP requests only (no stealth/browser fallback).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the idealo.de price monitor CLI."""
    _configure_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.product and args.query:
            raise ValidationError("Provide either positional query or --product, not both.")
        if not args.product and not (args.query and args.query.strip()):
            raise ValidationError("Either a search query or --product must be provided.")

        db_path = resolve_db_path(args.db)
        html_override = _load_html_override(args.html_file)
        fetch_mode = _resolve_fetch_mode(args)
        identity = _resolve_identity(args)

        if args.product:
            observed = get_product_offers(
                product=args.product,
                limit=args.limit,
                fetch_mode=fetch_mode,
                stealth_identity=identity,
                html_override=html_override,
            )
            label = observed.get("title") or str(args.product)
            query_label: str | None = None
        else:
            observed = search_products(
                query=args.query,
                min_price=args.min_price,
                max_price=args.max_price,
                sort=args.sort,
                limit=args.limit,
                fetch_mode=fetch_mode,
                stealth_identity=identity,
                html_override=html_override,
            )
            label = f"idealo: {args.query.strip()}"
            query_label = args.query

        evaluation = evaluate_and_record(
            observed,
            db_path=db_path,
            target_price=args.target_price,
            min_drop_pct=args.min_drop_pct,
            dry_run=args.dry_run,
            query=query_label,
        )
    except Exception as exc:
        return _report_error(exc)

    if args.format == "json":
        print(json.dumps(evaluation, ensure_ascii=False, indent=2))
    elif evaluation["alerts"]:
        print(format_telegram_message(evaluation, label=label))
    else:
        print("No price alerts.", file=sys.stderr)

    return 0


def _entrypoint() -> NoReturn:
    raise SystemExit(main())


if __name__ == "__main__":
    _entrypoint()

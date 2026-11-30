"""CLI entrypoint for searching idealo.de products and comparing merchant offers."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NoReturn

if __package__:
    from .idealo_api import (
        ALLOWED_FETCH_MODES,
        ALLOWED_OFFER_SORTS,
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
            ALLOWED_OFFER_SORTS,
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
            ALLOWED_OFFER_SORTS,
            ALLOWED_SORTS,
            IdealoBlockedError,
            IdealoError,
            ValidationError,
            get_product_offers,
            search_products,
        )
        from scripts.stealth_browser import DEFAULT_IDENTITY


def configure_utf8_streams() -> None:
    """Reconfigure stdout and stderr to UTF-8 for Windows compatibility."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``search_cli.py``."""
    parser = argparse.ArgumentParser(
        description="Search idealo.de products or inspect merchant offers and print JSON to stdout.",
    )
    parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Search keywords (optional when --offers <product> is given).",
    )
    parser.add_argument(
        "--offers",
        type=str,
        default=None,
        help="Fetch merchant offers for a product ID or idealo.de OffersOfProduct URL.",
    )
    parser.add_argument(
        "--min-price",
        type=float,
        default=None,
        help="Optional minimum price filter in EUR.",
    )
    parser.add_argument(
        "--max-price",
        type=float,
        default=None,
        help="Optional maximum price filter in EUR.",
    )
    parser.add_argument(
        "--sort",
        choices=list(ALLOWED_SORTS),
        default="relevance",
        help="Search sort order (default: relevance).",
    )
    parser.add_argument(
        "--offer-sort",
        choices=list(ALLOWED_OFFER_SORTS),
        default="total_price",
        help="Merchant offer sort order when --offers is used (default: total_price).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Maximum number of results or offers to return (default: 10).",
    )
    parser.add_argument(
        "--fetch-mode",
        choices=list(ALLOWED_FETCH_MODES),
        default=None,
        help="Fetch mode (default: IDEALO_FETCH_MODE env var or 'auto').",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--stealth",
        action="store_true",
        help="Fetch directly using pinned CloakBrowser stealth context.",
    )
    mode_group.add_argument(
        "--browser",
        action="store_true",
        help="Fetch directly using headless Playwright browser.",
    )
    mode_group.add_argument(
        "--no-browser",
        action="store_true",
        help="Use HTTP requests only (no stealth/browser fallback).",
    )
    parser.add_argument(
        "--identity",
        type=str,
        default=None,
        help=f"Stealth profile identity name (default: IDEALO_STEALTH_IDENTITY or {DEFAULT_IDENTITY!r}).",
    )
    parser.add_argument(
        "--html-file",
        type=str,
        default=None,
        help="Optional local HTML file path to parse instead of live HTTP.",
    )
    return parser


def load_html_override(html_file: str | None) -> str | None:
    """Read an optional local HTML fixture file for offline parsing."""
    if html_file is None:
        return None
    if not html_file.strip():
        raise ValidationError("--html-file path must not be empty.")
    path = Path(html_file).expanduser()
    return path.read_text(encoding="utf-8-sig", errors="replace")


def resolve_fetch_mode(args: argparse.Namespace) -> str:
    """Map CLI flags and environment defaults to an idealo fetch mode."""
    if getattr(args, "stealth", False):
        return "stealth"
    if getattr(args, "browser", False):
        return "browser"
    if getattr(args, "no_browser", False):
        return "http"
    explicit_mode = getattr(args, "fetch_mode", None)
    if explicit_mode is not None:
        return str(explicit_mode)
    return os.environ.get("IDEALO_FETCH_MODE", "").strip() or "auto"


def resolve_identity(args: argparse.Namespace) -> str:
    """Resolve the stealth identity from CLI flag, env var, or default."""
    explicit_identity = getattr(args, "identity", None)
    if explicit_identity is not None:
        return str(explicit_identity)
    return os.environ.get("IDEALO_STEALTH_IDENTITY", "").strip() or DEFAULT_IDENTITY


def execute_cli(args: argparse.Namespace) -> list[dict[str, Any]] | dict[str, Any]:
    """Execute search_products or get_product_offers from parsed CLI args."""
    if args.offers and args.query:
        raise ValidationError("Provide either positional query or --offers, not both.")
    if not args.offers and not (args.query and args.query.strip()):
        raise ValidationError("Provide a search query or --offers <product>.")

    html_override = load_html_override(args.html_file)
    fetch_mode = resolve_fetch_mode(args)
    identity = resolve_identity(args)

    if args.offers:
        return get_product_offers(
            product=args.offers,
            limit=args.limit,
            sort_by=args.offer_sort,
            fetch_mode=fetch_mode,
            stealth_identity=identity,
            html_override=html_override,
        )

    return search_products(
        query=args.query,
        min_price=args.min_price,
        max_price=args.max_price,
        sort=args.sort,
        limit=args.limit,
        fetch_mode=fetch_mode,
        stealth_identity=identity,
        html_override=html_override,
    )


def report_error(exc: BaseException) -> int:
    """Write a concise error message to stderr and return exit code 1."""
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


def main(argv: Sequence[str] | None = None) -> int:
    """Run the idealo.de search and offers CLI."""
    configure_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = execute_cli(args)
    except Exception as exc:
        return report_error(exc)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _entrypoint() -> NoReturn:
    raise SystemExit(main())


if __name__ == "__main__":
    _entrypoint()

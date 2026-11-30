"""Comprehensive unit, plugin contract, and CLI integration tests for hermes-idealo."""

from __future__ import annotations

import base64
import builtins
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import skills.idealo.scripts as scripts  # noqa: E402
from skills.idealo.scripts import idealo_api as api  # noqa: E402
from skills.idealo.scripts import monitor, search_cli  # noqa: E402
from skills.idealo.scripts import stealth_browser as sb  # noqa: E402

FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
BLOCKED_FIXTURE = FIXTURES_DIR / "blocked_page.html"
SEARCH_FIXTURE = FIXTURES_DIR / "search_results.html"
OFFERS_FIXTURE = FIXTURES_DIR / "product_offers.html"

EXPECTED_PRODUCT_KEYS = {
    "product_id",
    "title",
    "url",
    "price_eur",
    "price_text",
    "offer_count",
    "image_url",
    "rating",
    "review_count",
    "category",
}

EXPECTED_OFFER_KEYS = {
    "merchant",
    "price_eur",
    "shipping_eur",
    "total_price_eur",
    "availability",
    "delivery_time",
    "rating",
    "offer_url",
    "payment_methods",
}


def _read_fixture(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _run_cli(
    script_rel: str,
    args: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a CLI script with the workspace venv Python and capture UTF-8 output."""
    script_path = REPO_ROOT / script_rel
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(script_path), *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _make_search_html(items: list[tuple[str, str, str]]) -> str:
    """Build deterministic idealo.de search HTML from (product_id, title, price_text) tuples."""
    cards: list[str] = []
    for pid, title, price_text in items:
        cards.append(
            f"""
            <div data-testid="result-item">
              <div data-testid="resultItemLink">
                <a href="https://www.idealo.de/preisvergleich/OffersOfProduct/{pid}_-item.html" data-testid="link">
                  <div data-testid="product-summary-title">{title}</div>
                </a>
              </div>
              <img data-testid="result-item-image" src="https://cdn.idealo.com/folder/Product/{pid}.jpg" alt="{title}">
              <div data-testid="detailed-price-info">
                <div class="text-xs">3 Angebote</div>
                <div data-testid="detailed-price-info-price"><span>{price_text}</span></div>
              </div>
            </div>
            """
        )
    return f"<!DOCTYPE html><html lang='de'><body><div data-testid='result-list'>{''.join(cards)}</div></body></html>"


def _make_offers_html(
    product_id: str,
    title: str,
    offers: list[tuple[str, str, str, str]],
) -> str:
    """Build deterministic idealo.de product offers HTML from (merchant, price_str, shipping_str, rating_str)."""
    rows: list[str] = []
    for idx, (merchant, price_str, shipping_str, rating_str) in enumerate(offers, start=1):
        rows.append(
            f"""
            <li class="productOffers-listItem">
              <a class="productOffers-listItemOfferPrice" href="/relocator/relocate?pos={idx}">{price_str}</a>
              <div class="productOffers-listItemOfferShippingDetails" title="{shipping_str}">{shipping_str}</div>
              <div class="starAndRatingWrapper"><b>{rating_str}</b></div>
              <a class="productOffers-listItemOfferLink" data-shop-name="{merchant}" href="/relocator/relocate?pos={idx}"></a>
            </li>
            """
        )
    return (
        f"<!DOCTYPE html><html lang='de'><head>"
        f"<link rel='canonical' href='https://www.idealo.de/preisvergleich/OffersOfProduct/{product_id}_-test.html'>"
        f"</head><body>"
        f"<h1 id='oopStage-title'><span>{title}</span></h1>"
        f"<ul class='productOffers-list'>{''.join(rows)}</ul>"
        f"</body></html>"
    )


def _parse_simple_yaml_manifest(text: str) -> dict[str, Any]:
    """Parse plugin.yaml flat keys, string lists, and optional_env maps without PyYAML."""
    data: dict[str, Any] = {}
    current_key: str | None = None
    current_item: dict[str, Any] | None = None

    def _parse_scalar(raw: str) -> Any:
        val = raw.strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            return val[1:-1]
        if val == "true":
            return True
        if val == "false":
            return False
        if val.isdigit():
            return int(val)
        return val

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 0 and ":" in stripped:
            key, rest = stripped.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            current_item = None
            if rest:
                data[key] = _parse_scalar(rest)
                current_key = None
            else:
                data[key] = []
                current_key = key
        elif current_key is not None and stripped.startswith("- "):
            item_text = stripped[2:].strip()
            if ":" in item_text and not (
                item_text.startswith('"') or item_text.startswith("'")
            ):
                k, v = item_text.split(":", 1)
                current_item = {k.strip(): _parse_scalar(v)}
                data[current_key].append(current_item)
            else:
                current_item = None
                data[current_key].append(_parse_scalar(item_text))
        elif current_key is not None and current_item is not None and ":" in stripped:
            k, v = stripped.split(":", 1)
            current_item[k.strip()] = _parse_scalar(v)

    return data


def _load_plugin_module(
    monkeypatch: pytest.MonkeyPatch, *, as_hermes_package: bool = True
) -> ModuleType:
    """Load root __init__.py as a Hermes plugin package or standalone module."""
    init_path = REPO_ROOT / "__init__.py"
    if as_hermes_package:
        pkg_name = "hermes_plugins_idealo_test_pkg"
        mod_name = f"{pkg_name}.idealo"
        parent_pkg = ModuleType(pkg_name)
        parent_pkg.__path__ = []
        monkeypatch.setitem(sys.modules, pkg_name, parent_pkg)
        spec = importlib.util.spec_from_file_location(
            mod_name,
            init_path,
            submodule_search_locations=[str(REPO_ROOT)],
        )
    else:
        mod_name = "idealo_plugin_standalone_test"
        spec = importlib.util.spec_from_file_location(mod_name, init_path)

    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, mod_name, module)
    spec.loader.exec_module(module)
    return module


class _FakePluginContext:
    """Minimal PluginContext stub recording register_tool and register_skill calls."""

    def __init__(self) -> None:
        self.tools: dict[str, dict[str, Any]] = {}
        self.skills: dict[str, dict[str, Any]] = {}

    def register_tool(
        self,
        name: str,
        toolset: str,
        schema: dict[str, Any],
        handler: Any,
        check_fn: Any = None,
        requires_env: list[str] | None = None,
        is_async: bool = False,
        description: str = "",
        emoji: str = "",
        override: bool = False,
    ) -> None:
        self.tools[name] = {
            "name": name,
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "check_fn": check_fn,
            "requires_env": requires_env,
            "is_async": is_async,
            "description": description,
            "emoji": emoji,
            "override": override,
        }

    def register_skill(
        self,
        name: str,
        path: Path,
        description: str = "",
        frontmatter: dict[str, Any] | None = None,
    ) -> None:
        self.skills[name] = {
            "name": name,
            "path": Path(path),
            "description": description,
            "frontmatter": dict(frontmatter or {}),
        }


def test_public_exports() -> None:
    """Package scripts __init__ exposes all expected public symbols."""
    assert scripts.BASE_URL == "https://www.idealo.de"
    assert scripts.ALLOWED_FETCH_MODES == ("auto", "stealth", "http", "browser")
    assert scripts.ALLOWED_SORTS == (
        "relevance",
        "price_asc",
        "price_desc",
        "popularity",
        "rating",
    )
    assert scripts.ALLOWED_OFFER_SORTS == ("total_price", "price", "rating")
    assert scripts.DEFAULT_IDENTITY == "idealo-default"
    for name in (
        "IdealoError",
        "ValidationError",
        "IdealoBlockedError",
        "StealthBrowserError",
        "build_search_url",
        "build_offers_url",
        "detect_block_page",
        "parse_german_price",
        "parse_search_results",
        "parse_product_offers",
        "search_products",
        "get_product_offers",
        "resolve_stealth_root",
        "ensure_identity",
        "read_profile",
        "open_stealth_context",
        "fetch_html_stealth",
        "resolve_db_path",
        "compute_item_key",
        "evaluate_and_record",
        "format_telegram_message",
    ):
        assert hasattr(scripts, name), f"Missing export: {name}"


class TestUrlBuildersAndValidation:
    """Tests for URL construction, SSRF checks, and input validation."""

    def test_build_search_url_variants(self) -> None:
        assert (
            api.build_search_url("  rtx 4070  ")
            == "https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q=rtx+4070"
        )
        full = api.build_search_url(
            "rtx 4070",
            sort="price_asc",
            min_price=400,
            max_price=750.5,
            page=2,
        )
        assert full == (
            "https://www.idealo.de/preisvergleich/MainSearchProductCategory.html"
            "?q=rtx+4070&sortKey=PRICE_ASC&minPrice=400&maxPrice=750.5&page=2"
        )

    def test_build_offers_url_accepts_id_slug_and_idealo_urls(self) -> None:
        assert (
            api.build_offers_url("202637715")
            == "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715.html"
        )
        assert (
            api.build_offers_url("202637715_-geforce-rtx-4070-asus.html")
            == "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-geforce-rtx-4070-asus.html"
        )
        assert (
            api.build_offers_url("/preisvergleich/OffersOfProduct/202637715.html")
            == "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715.html"
        )
        assert (
            api.build_offers_url("http://idealo.de/preisvergleich/OffersOfProduct/202637715.html?sort=price")
            == "https://idealo.de/preisvergleich/OffersOfProduct/202637715.html?sort=price"
        )

    @pytest.mark.parametrize("bad_query", ["", "   ", None, 123, []])
    def test_invalid_query_raises(self, bad_query: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.build_search_url(bad_query)
        with pytest.raises(api.ValidationError):
            api.search_products(bad_query, html_override="<html></html>")

    @pytest.mark.parametrize("bad_sort", ["cheapest", "", None, 123])
    def test_invalid_sort_raises(self, bad_sort: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.build_search_url("rtx 4070", sort=bad_sort)

    @pytest.mark.parametrize("bad_price", [-1, -0.01, True, False, "100"])
    def test_invalid_prices_raise(self, bad_price: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.build_search_url("rtx 4070", min_price=bad_price)
        with pytest.raises(api.ValidationError):
            api.build_search_url("rtx 4070", max_price=bad_price)
        with pytest.raises(api.ValidationError):
            api.parse_search_results("<html></html>", min_price=bad_price)

    def test_min_greater_than_max_price_raises(self) -> None:
        with pytest.raises(api.ValidationError):
            api.build_search_url("rtx 4070", min_price=800, max_price=500)
        with pytest.raises(api.ValidationError):
            api.parse_search_results("<html></html>", min_price=800, max_price=500)

    @pytest.mark.parametrize("bad_limit", [0, -1, True, False, "5", 2.5])
    def test_invalid_limit_raises(self, bad_limit: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.parse_search_results("<html></html>", limit=bad_limit)
        with pytest.raises(api.ValidationError):
            api.parse_product_offers("<html></html>", limit=bad_limit)
        with pytest.raises(api.ValidationError):
            api.search_products("rtx 4070", limit=bad_limit, html_override="<html></html>")
        with pytest.raises(api.ValidationError):
            api.get_product_offers("202637715", limit=bad_limit, html_override="<html></html>")

    @pytest.mark.parametrize("bad_page", [0, -2, True, "1"])
    def test_invalid_page_raises(self, bad_page: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.build_search_url("rtx 4070", page=bad_page)

    @pytest.mark.parametrize(
        "bad_product",
        [
            "",
            "   ",
            None,
            12345,
            "not-an-id",
            "https://evil.example/preisvergleich/OffersOfProduct/202637715.html",
            "https://www.idealo.co.uk/preisvergleich/OffersOfProduct/202637715.html",
            "https://user:pass@www.idealo.de/preisvergleich/OffersOfProduct/202637715.html",
            "ftp://www.idealo.de/preisvergleich/OffersOfProduct/202637715.html",
            "file:///etc/passwd",
            "https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q=rtx",
        ],
    )
    def test_build_offers_url_validation_and_ssrf(self, bad_product: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.build_offers_url(bad_product)
        with pytest.raises(api.ValidationError):
            api.get_product_offers(bad_product, html_override="<html></html>")

    @pytest.mark.parametrize("bad_offer_sort", ["shipping", "discount", None, 1])
    def test_invalid_offer_sort_raises(self, bad_offer_sort: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.parse_product_offers("<html></html>", sort_by=bad_offer_sort)
        with pytest.raises(api.ValidationError):
            api.get_product_offers("202637715", sort_by=bad_offer_sort, html_override="<html></html>")

    @pytest.mark.parametrize("bad_mode", ["proxy", "", None, True])
    def test_invalid_fetch_mode_raises(self, bad_mode: Any) -> None:
        with pytest.raises(api.ValidationError):
            api.search_products("rtx 4070", fetch_mode=bad_mode, html_override="<html></html>")
        with pytest.raises(api.ValidationError):
            api.get_product_offers("202637715", fetch_mode=bad_mode, html_override="<html></html>")

    @pytest.mark.parametrize("bad_identity", ["", "   ", "UpperCase", "../escape", "bad/slash", "has space"])
    def test_invalid_stealth_identity_raises(self, bad_identity: str) -> None:
        with pytest.raises(api.ValidationError):
            api.search_products("rtx 4070", stealth_identity=bad_identity, html_override="<html></html>")
        with pytest.raises(api.ValidationError):
            api.get_product_offers("202637715", stealth_identity=bad_identity, html_override="<html></html>")


class TestBlockPageDetection:
    """Tests for idealo.de, Akamai, Cloudflare, and CAPTCHA block detection."""

    def test_blocked_page_fixture_extracts_reference_id(self) -> None:
        blocked_html = _read_fixture(BLOCKED_FIXTURE)
        detected = api.detect_block_page(
            blocked_html,
            status_code=403,
            url="https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q=rtx+4070",
        )
        assert detected is not None
        reason, ref_id = detected
        assert "HTTP 403" in reason
        assert ref_id == "0.00000000.0000000000.0000000"

        with pytest.raises(api.IdealoBlockedError) as search_exc:
            api.search_products("rtx 4070", html_override=blocked_html)
        assert search_exc.value.reference_id == "0.00000000.0000000000.0000000"
        assert "0.00000000.0000000000.0000000" in str(search_exc.value)

        with pytest.raises(api.IdealoBlockedError) as offers_exc:
            api.get_product_offers("202637715", html_override=blocked_html)
        assert offers_exc.value.reference_id == "0.00000000.0000000000.0000000"

    @pytest.mark.parametrize(
        "status_code,html,url,expected_substr",
        [
            (403, "<html><body>Forbidden</body></html>", "https://www.idealo.de/", "HTTP 403"),
            (429, "<html><body>Too Many Requests</body></html>", "https://www.idealo.de/", "HTTP 429"),
            (503, "<html><body>Service Unavailable</body></html>", "https://www.idealo.de/", "HTTP 503"),
            (200, '<html><div class="cf-turnstile"></div></html>', "https://www.idealo.de/", "Turnstile"),
            (200, "<html><script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script><div>challenges.cloudflare.com</div></html>", "https://www.idealo.de/", "Turnstile"),
            (200, "<html><head><title>Just a moment...</title></head><body></body></html>", "https://www.idealo.de/", "Cloudflare"),
            (200, '<html><div class="g-recaptcha" data-sitekey="abc"></div></html>', "https://www.idealo.de/", "reCAPTCHA"),
            (200, '<html><div class="h-captcha"></div></html>', "https://www.idealo.de/", "hCaptcha"),
            (200, "<html><p>Please verify you are human</p></html>", "https://www.idealo.de/", "Human verification"),
            (200, "<html><title>Access Denied</title></html>", "https://www.idealo.de/", "Access Denied"),
            (200, "<html><body>ok</body></html>", "https://kundenservice.idealo.com/de/contact", "kundenservice"),
        ],
    )
    def test_detect_block_markers_and_http_statuses(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        html: str,
        url: str,
        expected_substr: str,
    ) -> None:
        class BlockedSession:
            def __enter__(self) -> BlockedSession:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def get(self, req_url: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    status_code=status_code,
                    url=url or req_url,
                    text=html,
                    encoding="utf-8",
                    content=html.encode("utf-8"),
                    headers={"Content-Type": "text/html"},
                )

        monkeypatch.setattr(api.requests, "Session", BlockedSession)
        with pytest.raises(api.IdealoBlockedError) as exc_info:
            api.search_products("rtx 4070", fetch_mode="http")
        assert exc_info.value.status_code == status_code
        assert expected_substr.lower() in exc_info.value.reason.lower()

    def test_benign_script_constants_do_not_false_positive(self) -> None:
        html_with_js_constants = """
        <!DOCTYPE html><html lang="de">
        <head>
          <script>window.__APP__ = {"err": "MISSING_RECAPTCHA_TOKEN", "akamai": false};</script>
        </head>
        <body><div data-testid="result-list"></div></body>
        </html>
        """
        assert (
            api.detect_block_page(
                html_with_js_constants,
                status_code=200,
                url="https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q=rtx+4070",
            )
            is None
        )

    def test_auto_mode_falls_back_to_stealth_on_403(self, monkeypatch: pytest.MonkeyPatch) -> None:
        blocked_html = _read_fixture(BLOCKED_FIXTURE)
        search_html = _read_fixture(SEARCH_FIXTURE)

        class BlockedSession:
            def __enter__(self) -> BlockedSession:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def get(self, url: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    status_code=403,
                    url=url,
                    text=blocked_html,
                    encoding="utf-8",
                    content=blocked_html.encode("utf-8"),
                    headers={"Content-Type": "text/html"},
                )

        stealth_calls: list[dict[str, Any]] = []

        def fake_stealth(url: str, **kwargs: Any) -> tuple[int, str, str]:
            stealth_calls.append({"url": url, **kwargs})
            return 200, url, search_html

        monkeypatch.setattr(api.requests, "Session", BlockedSession)
        monkeypatch.setattr(api, "_is_module_importable", lambda name: name == "cloakbrowser")
        monkeypatch.setattr(api, "fetch_html_stealth", fake_stealth)

        results = api.search_products("rtx 4070", fetch_mode="auto", stealth_identity="qa-prof", limit=3)
        assert len(results) == 3
        assert len(stealth_calls) == 1
        assert stealth_calls[0]["identity"] == "qa-prof"


class TestSearchParsingAndGermanPrices:
    """Tests for parse_german_price and parse_search_results against fixtures and fallbacks."""

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("1.299,99 €", 1299.99),
            ("ab 499,00 €", 499.0),
            ("1.099,99\xa0€ inkl. Versand", 1099.99),
            ("89,- €", 89.0),
            ("1.299 €", 1299.0),
            ("499.99 EUR", 499.99),
            ("0,00 €", 0.0),
            ("", None),
            ("keine Angabe", None),
            (None, None),
        ],
    )
    def test_parse_german_price(self, raw: str | None, expected: float | None) -> None:
        assert api.parse_german_price(raw) == expected

    def test_parse_search_results_fixture_all_cards(self) -> None:
        html = _read_fixture(SEARCH_FIXTURE)
        results = api.parse_search_results(html, limit=10)
        assert len(results) == 6
        for item in results:
            assert set(item.keys()) == EXPECTED_PRODUCT_KEYS

        first = results[0]
        assert first["product_id"] == "202637715"
        assert first["title"] == "ASUS GeForce RTX 4070"
        assert (
            first["url"]
            == "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-geforce-rtx-4070-asus.html"
        )
        assert first["price_eur"] == 1099.99
        assert "1.099,99" in first["price_text"]
        assert first["offer_count"] == 5
        assert first["rating"] == 5.0
        assert first["review_count"] == 6
        assert first["image_url"].startswith("https://cdn.idealo.com/")

        # Single-offer card without OffersOfProduct link still resolves wishlist-heart ID & price
        last = results[5]
        assert last["product_id"] == "3d14b04efdbbbb425b49ccd76827d861"
        assert last["price_eur"] == 1199.99
        assert last["offer_count"] == 1

    def test_parse_search_results_price_filters_and_limit(self) -> None:
        html = _read_fixture(SEARCH_FIXTURE)
        filtered = api.parse_search_results(html, min_price=1200.0, max_price=1900.0, limit=10)
        assert [item["product_id"] for item in filtered] == ["202646842", "204009613", "202646843"]
        assert all(1200.0 <= item["price_eur"] <= 1900.0 for item in filtered)

        limited = api.parse_search_results(html, min_price=1200.0, max_price=1900.0, limit=2)
        assert len(limited) == 2

    def test_parse_search_csr_and_ld_json_fallbacks(self) -> None:
        csr_payload = {
            "items": [
                {
                    "id": "998877",
                    "title": "CSR Fallback GPU",
                    "href": "/preisvergleich/OffersOfProduct/998877_-csr-gpu.html",
                    "rawPrice": 549.99,
                    "offerInfo": {"formattedPrice": "549,99 €", "offerCount": 4},
                    "roundedRating": 90,
                    "userReviewCount": 12,
                    "subheading": "Grafikkarte",
                    "imageUrl": "https://cdn.idealo.com/csr.jpg",
                }
            ]
        }
        encoded = base64.b64encode(json.dumps(csr_payload).encode("utf-8")).decode("ascii")
        csr_html = (
            "<html><body><script data-csr-component='MainSearchResultNext'>"
            f"window.csr.initialData['searchResult'] = \"{encoded}\";"
            "</script></body></html>"
        )
        csr_items = api.parse_search_results(csr_html, limit=5)
        assert len(csr_items) == 1
        assert csr_items[0]["product_id"] == "998877"
        assert csr_items[0]["price_eur"] == 549.99
        assert csr_items[0]["rating"] == 4.5
        assert csr_items[0]["category"] == "Grafikkarte"

        ld_html = """
        <html><head>
          <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "ItemList",
            "itemListElement": [
              {
                "@type": "ListItem",
                "position": 1,
                "item": {
                  "@type": "Product",
                  "name": "JSON-LD Laptop",
                  "url": "/preisvergleich/OffersOfProduct/112233_-laptop.html",
                  "image": "/img/laptop.jpg",
                  "offers": {"@type": "AggregateOffer", "lowPrice": "899.00", "offerCount": 7},
                  "aggregateRating": {"@type": "AggregateRating", "ratingValue": 4.7, "reviewCount": 19}
                }
              }
            ]
          }
          </script>
        </head><body></body></html>
        """
        ld_items = api.parse_search_results(ld_html, limit=5)
        assert len(ld_items) == 1
        assert ld_items[0]["product_id"] == "112233"
        assert ld_items[0]["price_eur"] == 899.0
        assert ld_items[0]["offer_count"] == 7
        assert ld_items[0]["rating"] == 4.7
        assert ld_items[0]["image_url"] == "https://www.idealo.de/img/laptop.jpg"


class TestProductOffersParsing:
    """Tests for parse_product_offers against fixture and sorting variants."""

    def test_parse_product_offers_fixture(self) -> None:
        html = _read_fixture(OFFERS_FIXTURE)
        parsed = api.parse_product_offers(html, sort_by="total_price", limit=20)

        assert parsed["product_id"] == "202637715"
        assert parsed["title"] == "ASUS GeForce RTX 4070"
        assert (
            parsed["url"]
            == "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-geforce-rtx-4070-asus.html"
        )
        assert parsed["rating"] == 4.83
        assert parsed["review_count"] == 6
        assert parsed["offer_count"] == 5
        assert len(parsed["offers"]) == 5
        assert parsed["best_price_eur"] == 1099.99
        assert parsed["best_total_price_eur"] == 1099.99
        assert parsed["best_merchant"] == "BC GmbH"

        first = parsed["offers"][0]
        assert set(first.keys()) == EXPECTED_OFFER_KEYS
        assert first["merchant"] == "BC GmbH"
        assert first["price_eur"] == 1099.99
        assert first["shipping_eur"] == 0.0
        assert first["total_price_eur"] == 1099.99
        assert first["availability"] == "Nur noch 1 auf Lager"
        assert first["rating"] == 2.9
        assert first["offer_url"].startswith("https://www.idealo.de/relocator/relocate")
        assert "Rechnung" in first["payment_methods"]
        assert "visa" in first["payment_methods"]
        assert "mastercard" in first["payment_methods"]

        totals = [o["total_price_eur"] for o in parsed["offers"]]
        assert totals == sorted(totals)

    def test_parse_product_offers_sorting_total_vs_base_vs_rating(self) -> None:
        html = _make_offers_html(
            "555001",
            "Test GPU",
            [
                ("CheapBaseHighShip", "490,00 €", "515,00 € inkl. Versand", "3,5"),
                ("BestTotalShop", "499,00 €", "499,00 € inkl. Versand", "4,8"),
                ("MidRatingShop", "505,00 €", "510,00 € inkl. Versand", "4,2"),
            ],
        )

        by_total = api.parse_product_offers(html, sort_by="total_price")
        assert [o["merchant"] for o in by_total["offers"]] == [
            "BestTotalShop",
            "MidRatingShop",
            "CheapBaseHighShip",
        ]
        assert by_total["offers"][2]["shipping_eur"] == 25.0
        assert by_total["best_total_price_eur"] == 499.0
        assert by_total["best_price_eur"] == 490.0

        by_price = api.parse_product_offers(html, sort_by="price")
        assert [o["merchant"] for o in by_price["offers"]] == [
            "CheapBaseHighShip",
            "BestTotalShop",
            "MidRatingShop",
        ]

        by_rating = api.parse_product_offers(html, sort_by="rating")
        assert [o["merchant"] for o in by_rating["offers"]] == [
            "BestTotalShop",
            "MidRatingShop",
            "CheapBaseHighShip",
        ]


class TestStealthBrowser:
    """Unit tests for stealth_browser.py with mocked cloakbrowser."""

    def test_resolve_stealth_root_precedence(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        explicit = tmp_path / "explicit-stealth"
        assert sb.resolve_stealth_root(explicit) == explicit

        env_dir = tmp_path / "env-stealth"
        monkeypatch.setenv("IDEALO_STEALTH_DIR", str(env_dir))
        assert sb.resolve_stealth_root() == env_dir
        monkeypatch.delenv("IDEALO_STEALTH_DIR", raising=False)

        storage_dir = tmp_path / "plugin-storage"
        fake_plugins_pkg = ModuleType("plugins")
        fake_storage_mod = ModuleType("plugins.plugin_storage")
        fake_storage_mod.plugin_data_dir = lambda name: storage_dir / name  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "plugins", fake_plugins_pkg)
        monkeypatch.setitem(sys.modules, "plugins.plugin_storage", fake_storage_mod)
        assert sb.resolve_stealth_root() == storage_dir / "idealo" / "stealth"

        monkeypatch.setitem(sys.modules, "plugins", None)  # type: ignore[arg-type]
        monkeypatch.setitem(sys.modules, "plugins.plugin_storage", None)  # type: ignore[arg-type]
        hermes_home = tmp_path / "hermes-home"
        fake_const = ModuleType("hermes_constants")
        fake_const.get_hermes_home = lambda: hermes_home  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "hermes_constants", fake_const)
        assert sb.resolve_stealth_root() == hermes_home / "plugin-data" / "idealo" / "stealth"

    def test_ensure_identity_persists_nonzero_seed_and_repairs_zero_seed(
        self, tmp_path: Path
    ) -> None:
        info1 = sb.ensure_identity("shopper-de", stealth_root=tmp_path)
        seed1 = info1["seed"]
        assert isinstance(seed1, int) and seed1 > 0
        assert info1["profile_path"].is_file()
        assert info1["user_data_dir"].is_dir()

        cfg1 = tomllib.loads(info1["profile_path"].read_text(encoding="utf-8"))
        assert cfg1["identity"]["seed"] == seed1
        assert cfg1["network"]["locale"] == "de-DE"
        assert cfg1["network"]["timezone"] == "Europe/Berlin"
        assert cfg1["browser"]["humanize"] is True

        # Second call reuses the exact same pinned seed
        info2 = sb.ensure_identity("shopper-de", stealth_root=tmp_path)
        assert info2["seed"] == seed1

        # Zero seed in profile.toml is replaced by a valid non-zero seed
        info1["profile_path"].write_text("[identity]\nseed = 0\n", encoding="utf-8")
        info3 = sb.ensure_identity("shopper-de", stealth_root=tmp_path)
        assert info3["seed"] > 0

    def test_proxy_password_env_only_never_written_to_profile(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        secret = "super-secret-proxy-pass"
        monkeypatch.setenv("STEALTH_PROXY_PASSWORD", secret)

        info = sb.ensure_identity(
            "proxy-id",
            stealth_root=tmp_path,
            proxy_server="http://proxy.example:8080",
            proxy_username="alice",
        )
        profile_text = info["profile_path"].read_text(encoding="utf-8")
        assert secret not in profile_text
        assert "proxy.example:8080" in profile_text

        kwargs = sb.build_launch_kwargs(info["config"])
        assert kwargs["args"] == [f"--fingerprint={info['seed']}"]
        assert kwargs["proxy"] == {
            "server": "http://proxy.example:8080",
            "username": "alice",
            "password": secret,
        }
        assert kwargs["geoip"] is True

        monkeypatch.delenv("STEALTH_PROXY_PASSWORD", raising=False)
        kwargs_no_pw = sb.build_launch_kwargs(info["config"])
        assert "password" not in kwargs_no_pw["proxy"]

    def test_profile_lock_single_writer_and_stale_cleanup(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "idealo-default" / ".lock"
        with sb.profile_lock(lock_file):
            assert lock_file.is_file()
            with pytest.raises(sb.StealthBrowserError):
                with sb.profile_lock(lock_file):
                    pass

        try:
            import fcntl  # type: ignore[import-not-found]
        except ImportError:
            fcntl = None

        if fcntl is None:
            assert not lock_file.exists()
        else:
            # POSIX fcntl keeps the inode and releases the advisory flock cleanly.
            with sb.profile_lock(lock_file):
                assert int(lock_file.read_text(encoding="utf-8").strip()) == os.getpid()

        # Stale dead PID lock is cleaned up on Windows / non-fcntl fallback
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("99999999\n", encoding="utf-8")
        with sb.profile_lock(lock_file):
            assert int(lock_file.read_text(encoding="utf-8").strip()) == os.getpid()

    def test_missing_cloakbrowser_raises_stealth_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        real_import = builtins.__import__

        def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "cloakbrowser":
                raise ImportError("No module named 'cloakbrowser'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(sb.StealthBrowserError, match="cloakbrowser is not installed"):
            with sb.open_stealth_context("qa-missing", stealth_root=tmp_path):
                pass

    def test_fetch_html_stealth_passes_pinned_kwargs_and_closes_context(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        captured: dict[str, Any] = {}
        page = MagicMock()
        page.url = "https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q=rtx+4070"
        page.goto.return_value = SimpleNamespace(status=200)
        page.content.return_value = "<html><body>ok</body></html>"

        ctx = MagicMock()
        ctx.pages = [page]

        def fake_launch(user_data_dir: str, **kwargs: Any) -> MagicMock:
            captured["user_data_dir"] = user_data_dir
            captured["kwargs"] = kwargs
            return ctx

        monkeypatch.setitem(
            sys.modules,
            "cloakbrowser",
            SimpleNamespace(launch_persistent_context=fake_launch),
        )

        status, final_url, html = sb.fetch_html_stealth(
            page.url,
            identity="qa-stealth",
            stealth_root=tmp_path,
        )
        assert status == 200
        assert final_url == page.url
        assert html == "<html><body>ok</body></html>"
        assert Path(captured["user_data_dir"]).name == "user-data"
        assert captured["kwargs"]["locale"] == "de-DE"
        assert captured["kwargs"]["timezone_id"] == "Europe/Berlin"
        assert captured["kwargs"]["humanize"] is True
        assert captured["kwargs"]["args"][0].startswith("--fingerprint=")
        seed = int(captured["kwargs"]["args"][0].split("=", 1)[1])
        assert seed > 0
        ctx.close.assert_called_once()


class TestMonitorSqliteAndTelegram:
    """Tests for monitor.py SQLite tracking, alerts, dry_run, and Telegram formatting."""

    def test_resolve_db_path_precedence_and_validation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        env_db = tmp_path / "env.db"
        monkeypatch.setenv("IDEALO_DB_PATH", str(env_db))
        assert monitor.resolve_db_path(str(tmp_path / "cli.db")) == tmp_path / "cli.db"
        assert monitor.resolve_db_path(None) == env_db

        monkeypatch.delenv("IDEALO_DB_PATH", raising=False)
        monkeypatch.setitem(sys.modules, "plugins", None)  # type: ignore[arg-type]
        monkeypatch.setitem(sys.modules, "plugins.plugin_storage", None)  # type: ignore[arg-type]
        monkeypatch.setitem(sys.modules, "hermes_constants", None)  # type: ignore[arg-type]
        hermes_home = tmp_path / "hermes-home"
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        assert (
            monitor.resolve_db_path(None)
            == hermes_home / "plugin-data" / "idealo" / "price_tracker.db"
        )

        with pytest.raises(api.ValidationError):
            monitor.resolve_db_path("   ")

    def test_compute_item_key_determinism_and_validation(self) -> None:
        assert monitor.compute_item_key("202637715") == "product:202637715"
        assert (
            monitor.compute_item_key(
                url="https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-asus.html"
            )
            == "product:202637715"
        )
        k1 = monitor.compute_item_key(query="  RTX 4070 ", min_price=400, max_price=700)
        k2 = monitor.compute_item_key(query="rtx 4070", min_price=400, max_price=700)
        assert k1 == k2 and k1.startswith("query:")

        with pytest.raises(api.ValidationError):
            monitor.compute_item_key()

    def test_evaluate_and_record_lifecycle(self, tmp_path: Path) -> None:
        db_path = tmp_path / "tracker.db"

        def _product_payload(price: float, merchant: str = "ShopA") -> dict[str, Any]:
            return {
                "product_id": "202637715",
                "title": "ASUS GeForce RTX 4070 [OC]",
                "url": "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715.html",
                "best_price_eur": price,
                "best_total_price_eur": price,
                "best_merchant": merchant,
                "offers": [
                    {
                        "merchant": merchant,
                        "price_eur": price,
                        "shipping_eur": 0.0,
                        "total_price_eur": price,
                    }
                ],
            }

        # 1. Dry-run baseline must NOT persist to SQLite
        dry = monitor.evaluate_and_record(_product_payload(600.0), db_path, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["baseline_count"] == 1
        assert dry["alert_count"] == 0
        assert dry["items"][0]["status"] == "baseline"
        with sqlite3.connect(str(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tracked_items").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 0

        # 2. Real baseline insert
        base = monitor.evaluate_and_record(_product_payload(600.0), db_path, target_price=520.0)
        assert base["baseline_count"] == 1
        assert base["alert_count"] == 0
        assert base["items"][0]["is_baseline"] is True
        assert base["items"][0]["is_new_low"] is False
        assert base["items"][0]["target_hit"] is False

        # 3. Unchanged price
        same = monitor.evaluate_and_record(_product_payload(600.0), db_path)
        assert same["alert_count"] == 0
        assert same["items"][0]["status"] == "unchanged"
        assert same["items"][0]["price_delta_eur"] == 0.0
        assert same["items"][0]["price_drop_pct"] == 0.0

        # 4. Small drop filtered by min_drop_pct (590 vs 600 = 1.67% < 5%), no target hit
        small_drop = monitor.evaluate_and_record(_product_payload(590.0), db_path, min_drop_pct=5.0)
        assert small_drop["items"][0]["status"] == "dropped"
        assert small_drop["items"][0]["is_new_low"] is True
        assert small_drop["items"][0]["alert"] is False
        assert small_drop["alert_count"] == 0

        # 5. Significant drop + target_hit (510 vs 590 = -80.00, 13.56% drop, <= 520 target)
        big_drop = monitor.evaluate_and_record(
            _product_payload(510.0, merchant="BestDeal"),
            db_path,
            min_drop_pct=5.0,
        )
        assert big_drop["alert_count"] == 1
        entry = big_drop["items"][0]
        assert entry["status"] == "dropped"
        assert entry["previous_price_eur"] == 590.0
        assert entry["current_price_eur"] == 510.0
        assert entry["price_delta_eur"] == -80.0
        assert entry["price_drop_pct"] == 13.56
        assert entry["is_new_low"] is True
        assert entry["target_hit"] is True
        assert entry["alert"] is True

        msg = monitor.format_telegram_message(big_drop, label="RTX 4070 Monitor")
        assert "📉 **RTX 4070 Monitor** (1)" in msg
        assert "ASUS GeForce RTX 4070 \\[OC\\]" in msg
        assert "510,00 €" in msg
        assert "vorher 590,00 €, -80.00 € (-13.6%)" in msg
        assert "🏷️ Neues Tief" in msg
        assert "🎯 Zielpreis erreicht (≤ 520,00 €)" in msg
        assert "Händler: BestDeal" in msg

        # 6. Price increase updates highest_price_eur while preserving lowest_price_eur
        inc = monitor.evaluate_and_record(_product_payload(650.0), db_path)
        assert inc["items"][0]["status"] == "increased"
        assert inc["items"][0]["lowest_price_eur"] == 510.0
        assert inc["items"][0]["highest_price_eur"] == 650.0
        assert inc["alert_count"] == 0
        assert monitor.format_telegram_message(inc) == ""
        assert "ASUS GeForce RTX 4070" in monitor.format_telegram_message(inc, include_all=True)

    @pytest.mark.parametrize("bad_target", [0, -10, True, "500"])
    def test_monitor_threshold_validation(self, tmp_path: Path, bad_target: Any) -> None:
        with pytest.raises(api.ValidationError):
            monitor.evaluate_and_record([], tmp_path / "t.db", target_price=bad_target)

    @pytest.mark.parametrize("bad_pct", [-1, 101, False, "5"])
    def test_monitor_min_drop_pct_validation(self, tmp_path: Path, bad_pct: Any) -> None:
        with pytest.raises(api.ValidationError):
            monitor.evaluate_and_record([], tmp_path / "t.db", min_drop_pct=bad_pct)


class TestPluginManifestAndRegistration:
    """Tests for plugin.yaml, pyproject.toml, SKILL.md, and Hermes register(ctx) contract."""

    def test_plugin_yaml_and_pyproject_contract(self) -> None:
        manifest_path = REPO_ROOT / "plugin.yaml"
        assert manifest_path.is_file()
        manifest = _parse_simple_yaml_manifest(manifest_path.read_text(encoding="utf-8"))

        assert manifest["manifest_version"] == 2
        assert manifest["name"] == "idealo"
        assert manifest["version"] == "1.0.0"
        assert manifest["kind"] == "standalone"
        assert manifest["license"] == "MIT"
        assert manifest["requires_hermes"] == ">=0.20.0"
        assert manifest["provides_tools"] == [
            "idealo_search",
            "idealo_offers",
            "idealo_monitor",
        ]
        assert manifest["pip_dependencies"] == [
            "requests>=2.31,<3",
            "beautifulsoup4>=4.12,<5",
            "fake-useragent>=1.4,<3",
            "cloakbrowser[geoip]>=0.7,<1",
        ]
        opt_env = {entry["name"]: entry for entry in manifest["optional_env"]}
        assert set(opt_env.keys()) == {
            "IDEALO_DB_PATH",
            "IDEALO_FETCH_MODE",
            "IDEALO_STEALTH_IDENTITY",
            "IDEALO_STEALTH_DIR",
            "CLOAKBROWSER_LICENSE_KEY",
            "STEALTH_PROXY_PASSWORD",
            "BROWSER_CDP_URL",
            "BROWSER_DISABLE_RESOURCE_BLOCKING",
            "BROWSER_EXECUTABLE_PATH",
        }
        assert opt_env["CLOAKBROWSER_LICENSE_KEY"]["password"] is True
        assert opt_env["STEALTH_PROXY_PASSWORD"]["password"] is True

        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert pyproject["project"]["name"] == "hermes-idealo"
        assert pyproject["project"]["requires-python"] == ">=3.11"
        assert "stealth" in pyproject["project"]["optional-dependencies"]
        assert "dev" in pyproject["project"]["optional-dependencies"]
        assert (REPO_ROOT / "skills" / "idealo" / "SKILL.md").is_file()
        assert (REPO_ROOT / "skills" / "idealo" / "requirements.txt").is_file()
        assert (REPO_ROOT / "skills" / "idealo" / "scripts" / "setup_stealth.py").is_file()
        assert (REPO_ROOT / "scripts" / "install_e2e.sh").is_file()
        assert b"\r\n" not in (REPO_ROOT / "scripts" / "install_e2e.sh").read_bytes()
        assert (REPO_ROOT / "README.md").is_file()

    @pytest.mark.parametrize("as_hermes_package", [True, False])
    def test_register_tools_and_skill_contract(
        self, monkeypatch: pytest.MonkeyPatch, as_hermes_package: bool
    ) -> None:
        plugin = _load_plugin_module(monkeypatch, as_hermes_package=as_hermes_package)
        ctx = _FakePluginContext()
        plugin.register(ctx)

        manifest = _parse_simple_yaml_manifest(
            (REPO_ROOT / "plugin.yaml").read_text(encoding="utf-8")
        )
        assert list(ctx.tools.keys()) == manifest["provides_tools"]

        for tool_name, entry in ctx.tools.items():
            assert entry["toolset"] == "idealo"
            schema = entry["schema"]
            assert schema["name"] == tool_name
            params = schema["parameters"]
            assert params["type"] == "object"
            assert params["additionalProperties"] is False
            assert params["properties"]["fetch_mode"]["enum"] == list(api.ALLOWED_FETCH_MODES)

        assert ctx.tools["idealo_search"]["schema"]["parameters"]["required"] == ["query"]
        assert ctx.tools["idealo_search"]["schema"]["parameters"]["properties"]["sort"]["enum"] == list(
            api.ALLOWED_SORTS
        )
        assert ctx.tools["idealo_offers"]["schema"]["parameters"]["required"] == ["product"]
        assert ctx.tools["idealo_offers"]["schema"]["parameters"]["properties"]["sort_by"]["enum"] == list(
            api.ALLOWED_OFFER_SORTS
        )
        assert ctx.tools["idealo_monitor"]["schema"]["parameters"]["properties"]["format"]["enum"] == [
            "json",
            "telegram",
        ]

        assert list(ctx.skills.keys()) == ["idealo"]
        skill_entry = ctx.skills["idealo"]
        assert skill_entry["path"] == (REPO_ROOT / "skills" / "idealo" / "SKILL.md").resolve()
        assert skill_entry["path"].is_file()
        assert skill_entry["frontmatter"]["name"] == "idealo"
        assert skill_entry["frontmatter"]["platforms"] == ["linux", "macos", "windows"]

    def test_plugin_handlers_ok_and_error_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        plugin = _load_plugin_module(monkeypatch, as_hermes_package=True)
        ctx = _FakePluginContext()
        plugin.register(ctx)

        search_handler = ctx.tools["idealo_search"]["handler"]
        offers_handler = ctx.tools["idealo_offers"]["handler"]
        monitor_handler = ctx.tools["idealo_monitor"]["handler"]

        search_html = _read_fixture(SEARCH_FIXTURE)
        offers_html = _read_fixture(OFFERS_FIXTURE)
        blocked_html = _read_fixture(BLOCKED_FIXTURE)

        class RoutingSession:
            def __init__(self, payload: str, status_code: int = 200) -> None:
                self._payload = payload
                self._status = status_code

            def __enter__(self) -> RoutingSession:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def get(self, url: str, **kwargs: Any) -> Any:
                return SimpleNamespace(
                    status_code=self._status,
                    url=url,
                    text=self._payload,
                    encoding="utf-8",
                    content=self._payload.encode("utf-8"),
                    headers={"Content-Type": "text/html; charset=utf-8"},
                )

        # 1. idealo_search ok: true
        monkeypatch.setattr(api.requests, "Session", lambda: RoutingSession(search_html, 200))
        monkeypatch.setenv("IDEALO_FETCH_MODE", "http")
        monkeypatch.setenv("IDEALO_STEALTH_IDENTITY", "env-ident")
        search_res = json.loads(search_handler({"query": "rtx 4070", "limit": 2}))
        assert search_res["ok"] is True
        assert search_res["fetch_mode"] == "http"
        assert search_res["stealth_identity"] == "env-ident"
        assert search_res["count"] == 2
        assert len(search_res["products"]) == 2

        # 2. idealo_offers ok: true
        monkeypatch.setattr(api.requests, "Session", lambda: RoutingSession(offers_html, 200))
        offers_res = json.loads(offers_handler({"product": "202637715", "limit": 3}))
        assert offers_res["ok"] is True
        assert offers_res["product_id"] == "202637715"
        assert offers_res["best_merchant"] == "BC GmbH"
        assert len(offers_res["offers"]) == 3

        # 3. idealo_monitor ok: true (baseline then price drop + telegram)
        db_file = tmp_path / "plugin_monitor.db"
        v1_html = _make_offers_html(
            "202637715",
            "ASUS GeForce RTX 4070",
            [("ShopOne", "650,00 €", "650,00 € inkl. Versand", "4,5")],
        )
        v2_html = _make_offers_html(
            "202637715",
            "ASUS GeForce RTX 4070",
            [("ShopOne", "550,00 €", "550,00 € inkl. Versand", "4,5")],
        )
        monkeypatch.setattr(api.requests, "Session", lambda: RoutingSession(v1_html, 200))
        m1 = json.loads(
            monitor_handler(
                {
                    "product": "202637715",
                    "target_price": 560.0,
                    "db_path": str(db_file),
                }
            )
        )
        assert m1["ok"] is True
        assert m1["mode"] == "product"
        assert m1["baseline_count"] == 1
        assert m1["alert_count"] == 0

        monkeypatch.setattr(api.requests, "Session", lambda: RoutingSession(v2_html, 200))
        m2 = json.loads(
            monitor_handler(
                {
                    "product": "202637715",
                    "format": "telegram",
                    "db_path": str(db_file),
                }
            )
        )
        assert m2["ok"] is True
        assert m2["alert_count"] == 1
        assert "550,00 €" in m2["message"]

        # 4. ok: false error paths
        assert json.loads(search_handler({"query": "  "}))["error_type"] == "validation_error"
        assert json.loads(offers_handler({"product": "https://evil.com/OffersOfProduct/1.html"}))[
            "error_type"
        ] == "validation_error"
        assert json.loads(monitor_handler({}))["error_type"] == "validation_error"
        assert json.loads(monitor_handler({"query": "rtx", "product": "202637715"}))[
            "error_type"
        ] == "validation_error"
        assert json.loads(monitor_handler({"query": "rtx", "dry_run": "yes"}))[
            "error_type"
        ] == "validation_error"

        monkeypatch.setattr(api.requests, "Session", lambda: RoutingSession(blocked_html, 403))
        blocked = json.loads(search_handler({"query": "rtx 4070", "fetch_mode": "http"}))
        assert blocked["ok"] is False
        assert blocked["error_type"] == "blocked"
        assert blocked["status_code"] == 403
        assert blocked["reference_id"] == "0.00000000.0000000000.0000000"

        plugin_api = plugin._load_api()
        for exc_cls, expected_type in [
            (plugin_api.IdealoError, "idealo_error"),
            (sqlite3.OperationalError, "database_error"),
            (OSError, "io_error"),
            (RuntimeError, "unexpected_error"),
        ]:
            monkeypatch.setattr(
                plugin_api,
                "search_products",
                lambda *a, _cls=exc_cls, **kw: (_ for _ in ()).throw(_cls("boom")),
            )
            err = json.loads(search_handler({"query": "rtx 4070"}))
            assert err == {"ok": False, "error_type": expected_type, "error": "boom"}


class TestCliSmoke:
    """Subprocess CLI smoke tests for search_cli.py and monitor.py."""

    def test_search_cli_search_and_offers_with_html_file(self, tmp_path: Path) -> None:
        search_proc = _run_cli(
            "skills/idealo/scripts/search_cli.py",
            ["rtx 4070", "--limit", "3", "--html-file", str(SEARCH_FIXTURE)],
            cwd=tmp_path,
        )
        assert search_proc.returncode == 0
        assert search_proc.stderr == ""
        products = json.loads(search_proc.stdout)
        assert isinstance(products, list)
        assert len(products) == 3
        assert products[0]["product_id"] == "202637715"

        offers_proc = _run_cli(
            "skills/idealo/scripts/search_cli.py",
            ["--offers", "202637715", "--limit", "2", "--html-file", str(OFFERS_FIXTURE)],
            cwd=tmp_path,
        )
        assert offers_proc.returncode == 0
        assert offers_proc.stderr == ""
        offers_payload = json.loads(offers_proc.stdout)
        assert offers_payload["product_id"] == "202637715"
        assert offers_payload["offer_count"] == 5
        assert len(offers_payload["offers"]) == 2

    def test_search_cli_blocked_and_validation_errors(self, tmp_path: Path) -> None:
        blocked_proc = _run_cli(
            "skills/idealo/scripts/search_cli.py",
            ["rtx 4070", "--html-file", str(BLOCKED_FIXTURE)],
            cwd=tmp_path,
        )
        assert blocked_proc.returncode == 1
        assert blocked_proc.stdout == ""
        assert "0.00000000.0000000000.0000000" in blocked_proc.stderr

        val_proc = _run_cli(
            "skills/idealo/scripts/search_cli.py",
            ["   "],
            cwd=tmp_path,
        )
        assert val_proc.returncode == 1
        assert val_proc.stdout == ""
        assert "Validation error:" in val_proc.stderr

    def test_monitor_cli_html_file_and_db_lifecycle(self, tmp_path: Path) -> None:
        db_path = tmp_path / "cli_monitor.db"
        v1 = tmp_path / "offers_v1.html"
        v2 = tmp_path / "offers_v2.html"
        v1.write_text(
            _make_offers_html(
                "202637715",
                "ASUS GeForce RTX 4070",
                [("ShopOne", "700,00 €", "700,00 € inkl. Versand", "4,5")],
            ),
            encoding="utf-8",
        )
        v2.write_text(
            _make_offers_html(
                "202637715",
                "ASUS GeForce RTX 4070",
                [("ShopOne", "580,00 €", "580,00 € inkl. Versand", "4,5")],
            ),
            encoding="utf-8",
        )

        dry = _run_cli(
            "skills/idealo/scripts/monitor.py",
            ["--product", "202637715", "--db", str(db_path), "--html-file", str(v1), "--dry-run"],
        )
        assert dry.returncode == 0
        assert json.loads(dry.stdout)["dry_run"] is True
        with sqlite3.connect(str(db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tracked_items").fetchone()[0] == 0

        p1 = _run_cli(
            "skills/idealo/scripts/monitor.py",
            ["--product", "202637715", "--db", str(db_path), "--html-file", str(v1)],
        )
        assert p1.returncode == 0
        assert json.loads(p1.stdout)["baseline_count"] == 1

        p2 = _run_cli(
            "skills/idealo/scripts/monitor.py",
            [
                "--product",
                "202637715",
                "--target-price",
                "600",
                "--db",
                str(db_path),
                "--format",
                "telegram",
                "--html-file",
                str(v2),
            ],
        )
        assert p2.returncode == 0
        assert p2.stderr == ""
        assert "580,00 €" in p2.stdout
        assert "🎯 Zielpreis erreicht" in p2.stdout


class TestSetupStealth:
    """Unit tests for skills/idealo/scripts/setup_stealth.py."""

    def test_evaluate_ok_and_failure_states(self, tmp_path: Path) -> None:
        from skills.idealo.scripts import setup_stealth

        good_diag = {
            "license": {"tier": "free"},
            "binary": {"installed": True, "version": "156.0.8078.47.7", "path": "/opt/cb/chrome"},
            "launch": {"tested": True, "ok": True, "version": "156.0.8078.47.7"},
            "modules": {"geoip2": True},
        }
        rows, ok = setup_stealth.evaluate(
            py_version=(3, 14),
            pkg_version="0.7.3",
            diag=good_diag,
            info_error="",
            identity_state="OK",
            identity_detail="idealo-default",
            system_name="Linux",
        )
        assert ok is True
        assert all(r["state"] == "OK" for r in rows)

        # Missing license key or binary must fail probe
        no_key_diag = {
            "license": {"tier": "none"},
            "binary": {"installed": False, "version": None, "path": None},
            "launch": {"tested": False, "reason": "binary not installed"},
            "modules": {"geoip2": True},
        }
        rows_fail, ok_fail = setup_stealth.evaluate(
            py_version=(3, 14),
            pkg_version="0.7.3",
            diag=no_key_diag,
            info_error="",
            identity_state="MISSING",
            identity_detail="missing",
            system_name="Linux",
        )
        assert ok_fail is False
        states = {r["component"]: r["state"] for r in rows_fail}
        assert states["license"] == "MISSING"
        assert states["binary"] == "MISSING"
        assert states["identity"] == "MISSING"

        # Windows cloakbrowser 0.7.3 skips launch to save seat -> WARN (not FAIL) when binary is installed
        win_diag = {
            "license": {"tier": "free"},
            "binary": {"installed": True, "version": "156.0.8078.47.7", "path": "C:\\cb\\chrome.exe"},
            "launch": {"tested": False, "reason": "not launched on Windows (it would take a license seat)"},
            "modules": {"geoip2": True},
        }
        rows_win, ok_win = setup_stealth.evaluate(
            py_version=(3, 11),
            pkg_version="0.7.3",
            diag=win_diag,
            info_error="",
            identity_state="OK",
            identity_detail="idealo-default",
            system_name="Windows",
        )
        assert ok_win is True
        assert {r["component"]: r["state"] for r in rows_win}["launch"] == "WARN"

    def test_install_saves_env_key_without_leaking_and_creates_identity(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from skills.idealo.scripts import setup_stealth

        secret = "cb_deadbeefcafebabe1234567890abcdef"
        saved_calls: list[tuple[str, bool]] = []
        fake_lic_mod = SimpleNamespace(
            save_license_key=lambda key, overwrite=False: saved_calls.append((key, overwrite)) or True
        )
        monkeypatch.setitem(sys.modules, "cloakbrowser.license", fake_lic_mod)
        monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", secret)

        state = {"installed": False}

        def fake_info(quick: bool = False):
            if not state["installed"]:
                return (
                    {
                        "license": {"tier": "none"},
                        "binary": {"installed": False, "version": None, "path": None},
                        "launch": {"tested": False, "reason": "binary not installed"},
                        "modules": {"geoip2": True},
                    },
                    "",
                )
            return (
                {
                    "license": {"tier": "free"},
                    "binary": {"installed": True, "version": "156.0.8078.47.7", "path": "/opt/cb"},
                    "launch": {"tested": True, "ok": True, "version": "156.0.8078.47.7"},
                    "modules": {"geoip2": True},
                },
                "",
            )

        def fake_run(cmd: list[str], timeout: int):
            if cmd[-2:] == ["cloakbrowser", "install"]:
                state["installed"] = True
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(setup_stealth, "_cloakbrowser_info", fake_info)
        monkeypatch.setattr(setup_stealth, "_run", fake_run)
        monkeypatch.setattr(setup_stealth.metadata, "version", lambda name: "0.7.3")
        monkeypatch.setattr(setup_stealth.platform, "system", lambda: "Linux")

        stealth_root = tmp_path / "stealth"
        rc = setup_stealth.main(
            ["--install", "--identity", "idealo-e2e", "--stealth-root", str(stealth_root)]
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert "RESULT: ok" in out
        assert saved_calls == [(secret, False)]
        assert secret not in out
        profile_path = stealth_root / "idealo-e2e" / "profile.toml"
        assert profile_path.is_file()
        assert secret not in profile_path.read_text(encoding="utf-8")

    def test_install_persists_env_key_even_when_probe_already_ok(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from skills.idealo.scripts import setup_stealth

        secret = "cb_feedfacecafebabe1234567890abcdef"
        saved_calls: list[tuple[str, bool]] = []
        fake_lic_mod = SimpleNamespace(
            save_license_key=lambda key, overwrite=False: saved_calls.append((key, overwrite)) or True
        )
        monkeypatch.setitem(sys.modules, "cloakbrowser.license", fake_lic_mod)
        monkeypatch.setenv("CLOAKBROWSER_LICENSE_KEY", secret)

        stealth_root = tmp_path / "stealth"
        setup_stealth.stealth_browser.ensure_identity(identity="idealo-ok", stealth_root=stealth_root)

        monkeypatch.setattr(
            setup_stealth,
            "_cloakbrowser_info",
            lambda quick=False: (
                {
                    "license": {"tier": "free"},
                    "binary": {"installed": True, "version": "156.0.8078.47.8", "path": "/opt/cb"},
                    "launch": {"tested": True, "ok": True, "version": "156.0.8078.47.8"},
                    "modules": {"geoip2": True},
                },
                "",
            ),
        )
        monkeypatch.setattr(setup_stealth.metadata, "version", lambda name: "0.7.3")
        monkeypatch.setattr(setup_stealth.platform, "system", lambda: "Linux")

        rc = setup_stealth.main(
            ["--install", "--identity", "idealo-ok", "--stealth-root", str(stealth_root)]
        )
        out = capsys.readouterr().out
        assert rc == 0
        assert saved_calls == [(secret, False)]
        assert secret not in out

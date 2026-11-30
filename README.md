# hermes-idealo

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) **native plugin and standalone skill** for searching products, comparing merchant offers, and monitoring price drops on **idealo.de** (Germany).

## Features

- **Native Plugin + Standalone Skill**: Registers `idealo_search`, `idealo_offers`, and `idealo_monitor` tools alongside the bundled `idealo` skill, or runs via CLI scripts (`search_cli.py`, `monitor.py`).
- **Product Search & Offer Comparison**: Parses `idealo.de` search cards (DOM + CSR `MainSearchResultNext` payload) and merchant offer pages (DOM + JSON-LD `AggregateOffer`), extracting base price, shipping, total price, delivery/stock status, merchant rating, and payment methods.
- **SQLite Price-Drop & Target Monitoring**: Tracks historical prices (`tracked_items`, `price_history`), detects new all-time lows, percentage drops (`--min-drop-pct`), and target-price hits (`--target-price`), with JSON or Telegram-ready Markdown output.
- **Pluggable Fetch Modes (`auto` / `stealth` / `http` / `browser`)**: Lightweight `requests` HTTP first, with optional pinned **CloakBrowser** stealth context (`cloakbrowser[geoip]`) or **Playwright** Chromium fallback.
- **Strict Non-Bypass Policy**: Surfacing HTTP 403/429/503, Akamai reference IDs (`#reference-id`), Cloudflare Turnstile, or CAPTCHA challenges cleanly via `IdealoBlockedError`—never attempting to solve or bypass anti-bot gates.

## Installation

### One-Command End-to-End Setup (Linux / Hermes Server)

```bash
export CLOAKBROWSER_LICENSE_KEY="<your-key>"
curl -fsSL https://raw.githubusercontent.com/clockwork-dev/hermes-idealo/main/scripts/install_e2e.sh | bash
```

This installs and enables `clockwork-dev/hermes-idealo` with `cloakbrowser[geoip]`, installs Linux Chromium system libraries (`playwright install-deps chromium`), saves the CloakBrowser key outside the repo (`~/.cloakbrowser/license.key`), downloads the patched browser binary, initializes a pinned `de-DE` / `Europe/Berlin` identity via [`setup_stealth.py`](skills/idealo/scripts/setup_stealth.py), runs `hermes plugins doctor idealo --ci`, reloads `hermes-gateway.service` if active, and runs a live stealth smoke test.

### Recommended: Hermes Native Plugin

```bash
# Install from GitHub or a local clone
hermes plugins install clockwork-dev/hermes-idealo --enable --yes-deps

# Initialize CloakBrowser binary + pinned stealth identity
python skills/idealo/scripts/setup_stealth.py --install --identity idealo-default

# Verify plugin registration
hermes plugins list
hermes plugins doctor idealo --ci
```

### Browser Dependencies

Plain HTTP requests to `idealo.de` may be blocked depending on your IP range. `cloakbrowser[geoip]` is included in the default plugin dependencies; plain Playwright Chromium is also available as an optional fallback:

```bash
# Standard Playwright Chromium fallback (optional)
pip install -e ".[browser]"
playwright install chromium --only-shell
```

### Standalone CLI Setup (`uv` / `venv`)

```powershell
# Windows PowerShell
uv venv .venv
uv pip install --python .\.venv\Scripts\python.exe -r skills\idealo\requirements.txt
```

```bash
# Linux / macOS
uv venv .venv
uv pip install --python .venv/bin/python -r skills/idealo/requirements.txt
```

## Native Plugin Tools

When enabled as a Hermes plugin, three tools are registered under `toolset="idealo"`:

| Tool | Key Parameters | Behavior |
| --- | --- | --- |
| `idealo_search` | `query` (required), `min_price`, `max_price`, `sort`, `limit` (default `10`), `fetch_mode`, `stealth_identity` | Searches `idealo.de` and returns structured JSON product results (`product_id`, `title`, `url`, `price_eur`, `offer_count`, `rating`, `review_count`, `image_url`). |
| `idealo_offers` | `product` (required: numeric ID or `OffersOfProduct` URL), `limit` (default `20`), `sort_by` (`total_price` \| `price` \| `rating`), `fetch_mode`, `stealth_identity` | Compares merchant offers with `price_eur`, `shipping_eur`, `total_price_eur`, `availability`, `delivery_time`, `rating`, `offer_url`, and `payment_methods`. |
| `idealo_monitor` | `query` or `product` (one required), `target_price`, `min_drop_pct`, `min_price`, `max_price`, `limit`, `fetch_mode`, `stealth_identity`, `format` (`json` \| `telegram`), `dry_run`, `db_path` | Records price observations in SQLite (`$HERMES_HOME/plugin-data/idealo/price_tracker.db` by default) and returns price deltas, `is_new_low`, `target_hit`, and alerts. |

## CLI Usage

```powershell
# Search products
.\.venv\Scripts\python.exe skills\idealo\scripts\search_cli.py "rtx 4070" --min-price 400 --max-price 700 --sort price_asc --limit 10

# Compare merchant offers for a product ID or OffersOfProduct URL
.\.venv\Scripts\python.exe skills\idealo\scripts\search_cli.py --offers 202637715 --offer-sort total_price --limit 10

# Monitor prices with SQLite tracking and Telegram output
.\.venv\Scripts\python.exe skills\idealo\scripts\monitor.py --product 202637715 --target-price 550 --min-drop-pct 5 --format telegram
```

Use `--html-file <path>` on either CLI to test parsing offline without making network requests.

## CloakBrowser Stealth Mode & Trust Boundary

`fetch_mode="stealth"` (and automatic fallback in `fetch_mode="auto"` when `cloakbrowser` is installed) uses `skills/idealo/scripts/stealth_browser.py` to launch a pinned persistent profile under `<stealth_root>/<identity>/` (`profile.toml`, `user-data/`, `.lock`):

- **Pinned fingerprint & locale**: Generates a non-zero 32-bit `--fingerprint=<seed>` once in `profile.toml` with `locale = "de-DE"`, `timezone = "Europe/Berlin"`, `humanize = true`, and `human_preset = "careful"`.
- **Single-writer locking & licence concurrency**: Enforces a per-identity `.lock` and always closes the context in `finally:`. Free CloakBrowser licences allow **1 concurrent browser session**.
- **Licence & proxy secrets**: Authenticate once with `cloakbrowser login`, or pass `CLOAKBROWSER_LICENSE_KEY` via environment variable. If a proxy is configured in `profile.toml`, its password is read exclusively from `STEALTH_PROXY_PASSWORD`. **Never commit `CLOAKBROWSER_LICENSE_KEY`, `STEALTH_PROXY_PASSWORD`, or `.stealth/` profiles to version control.**
- **Trust boundary**:
  - CloakBrowser runs a **closed-source Chromium binary** rather than upstream open-source Chromium.
  - Its fingerprint patches require `--no-sandbox` to be enabled on launch.
  - Treat `.stealth/<identity>/user-data/` as sensitive credential/session material (`0700` / gitignored), keep the binary updated, and do not log into sensitive personal accounts inside these browsing profiles.

## Environment Variables

| Variable | Purpose |
| --- | --- |
| `IDEALO_DB_PATH` | Override SQLite database path for `idealo_monitor` / `monitor.py` |
| `IDEALO_FETCH_MODE` | Default fetch mode (`auto`, `stealth`, `http`, `browser`) |
| `IDEALO_STEALTH_IDENTITY` | Default kebab-case CloakBrowser identity name (default: `idealo-default`) |
| `IDEALO_STEALTH_DIR` | Root directory for pinned CloakBrowser identity profiles |
| `CLOAKBROWSER_LICENSE_KEY` | CloakBrowser licence key (alternative to `cloakbrowser login`) |
| `STEALTH_PROXY_PASSWORD` | Proxy password for authenticated proxy in `profile.toml` |
| `BROWSER_CDP_URL` | External Chromium DevTools CDP URL for Playwright `browser` mode |
| `BROWSER_EXECUTABLE_PATH` | Explicit Chrome/Chromium path for Playwright `browser` mode |
| `BROWSER_DISABLE_RESOURCE_BLOCKING` | Set to `1` to disable Playwright subresource blocking |

## Tests & Validation

```powershell
# Install dev + stealth extras and run offline unit/contract tests
.\.venv\Scripts\python.exe -m pip install -e ".[dev,stealth]"
.\.venv\Scripts\pytest.exe -v

# Validate the Hermes plugin manifest and entrypoint
hermes plugins validate .
```

## License

Released under the [MIT License](LICENSE).

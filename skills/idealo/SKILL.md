---
name: idealo
description: "Search products, compare merchant offers, and monitor prices on idealo.de."
category: productivity
version: "1.0.0"
author: "Hermes Idealo Contributors"
license: MIT
platforms:
  - linux
  - macos
  - windows
metadata:
  hermes:
    tags:
      - idealo
      - price-comparison
      - germany
      - price-monitoring
      - shopping
---

# Idealo

Search products on `idealo.de` (Germany), compare merchant offers (base price, shipping, total price, delivery/availability, payment methods), and track price drops or target-price thresholds in SQLite.

## When to Use

- Searching `idealo.de` for products, price ranges, and ratings.
- Comparing merchant offers for a specific product ID or `OffersOfProduct` URL (`idealo_offers` or `search_cli.py --offers`).
- Setting up recurring price-drop or target-price checks (`idealo_monitor` or `scripts/monitor.py` via `cronjob`).
- Do not use for non-German idealo domains, automated checkout/ordering, or bypassing login, Akamai, Cloudflare Turnstile, or CAPTCHA walls.

## Prerequisites & Execution

1. **Primary: Native Plugin Mode (Preferred)**:
   When installed as a Hermes plugin, the native tools `idealo_search`, `idealo_offers`, and `idealo_monitor` are registered directly in your context. **Always use these tools first** — core dependencies (`requests`, `beautifulsoup4`, `fake-useragent`) and the SQLite price tracker (`$HERMES_HOME/plugin-data/idealo/price_tracker.db`) are managed automatically with structured JSON responses.

2. **Secondary / Fallback: Standalone Skill Mode (via `terminal`)**:
   If the native plugin tools are not available (e.g. running in a minimal environment without plugin support), invoke the bundled Python scripts in `scripts/` via the Hermes `terminal` tool. Dependencies are declared in [requirements.txt](requirements.txt).

   Resolve an isolated Python interpreter (works on Linux, macOS, and Windows Git Bash):

```bash
if [ -x "${HERMES_SKILL_DIR}/.venv/Scripts/python.exe" ]; then
  PY="${HERMES_SKILL_DIR}/.venv/Scripts/python.exe"
elif [ -x "${HERMES_SKILL_DIR}/.venv/bin/python" ]; then
  PY="${HERMES_SKILL_DIR}/.venv/bin/python"
elif command -v hermes >/dev/null 2>&1; then
  PY="$(hermes pm environment idealo --requirement 'requests>=2.31,<3' --requirement 'beautifulsoup4>=4.12,<5' --requirement 'fake-useragent>=1.4,<3')"
elif python3 -c "import requests, bs4, fake_useragent" 2>/dev/null; then
  PY="python3"
else
  PY="python"
fi
```

If neither `hermes`, `${HERMES_SKILL_DIR}/.venv`, nor global packages are present, invoke via `uv run --with-requirements "${HERMES_SKILL_DIR}/requirements.txt" python "${HERMES_SKILL_DIR}/scripts/search_cli.py" ...`. Always quote `"$PY"` and `"${HERMES_SKILL_DIR}/scripts/..."` for Windows Git Bash compatibility.

## CloakBrowser Stealth Setup

`idealo.de` frequently blocks plain datacenter/HTTP requests with HTTP 403 or Akamai error pages (`Sorry! Something has gone wrong`). When plain HTTP is blocked, `fetch_mode="auto"` automatically falls back to CloakBrowser stealth mode (`cloakbrowser[geoip]>=0.7,<1`) if installed, or Playwright (`playwright>=1.49,<2`) otherwise.

- **Included stealth dependency**: `cloakbrowser[geoip]>=0.7,<1` is installed automatically with the plugin (or via `pip install -e ".[stealth]"`).
- **One-step stealth setup**: Run `"$PY" "${HERMES_SKILL_DIR}/scripts/setup_stealth.py" --install` (and `--install-system-deps` on Linux if Chromium shared libraries are missing) to save `CLOAKBROWSER_LICENSE_KEY` from the environment, download the patched binary, and initialize the pinned `idealo-default` profile.
- **Licence authentication**: Run `cloakbrowser login` once, or export `CLOAKBROWSER_LICENSE_KEY` in the runtime environment. **Never write `CLOAKBROWSER_LICENSE_KEY` or `STEALTH_PROXY_PASSWORD` into any repo file or `profile.toml`.**
- **Single-session licence limit**: The free CloakBrowser tier allows **only 1 concurrent browser session**. `stealth_browser.py` enforces a single-writer `.lock` per identity and always closes the browser context in `finally:`.
- **Pinned identity**: Identities live under `IDEALO_STEALTH_DIR` (or `$HERMES_HOME/plugin-data/idealo/stealth/<identity>/`) with a pinned non-zero 32-bit `--fingerprint=<seed>` in `profile.toml` (`locale = "de-DE"`, `timezone = "Europe/Berlin"`, `humanize = true`, `human_preset = "careful"`).
- **Trust boundary**: CloakBrowser uses a closed-source Chromium binary with `--no-sandbox` required for its C++ fingerprint patches. Do not reuse stealth profiles for sensitive personal accounts.

## How to Run

Both CLIs exit `0` on success (`stdout` only) and `1` on errors (`stderr` only).

```bash
# Product search
"$PY" "${HERMES_SKILL_DIR}/scripts/search_cli.py" "rtx 4070" --min-price 400 --max-price 700 --sort price_asc --limit 10

# Merchant offer comparison for a product ID or OffersOfProduct URL
"$PY" "${HERMES_SKILL_DIR}/scripts/search_cli.py" --offers 202637715 --offer-sort total_price --limit 10

# Price-drop / target-price monitoring with Telegram Markdown output
"$PY" "${HERMES_SKILL_DIR}/scripts/monitor.py" --product 202637715 --target-price 550 --min-drop-pct 5 --format telegram --db "${HERMES_SKILL_DIR}/data/price_tracker.db"
```

## Quick Reference

### Natural-Language Parameter Mapping

| User Intent | CLI / Tool Parameter | Validation / Allowed Values |
| --- | --- | --- |
| Search keywords | `query` (positional / `query`) | Required non-empty string unless `--offers` / `product` is set |
| Specific product offers | `--offers` / `--product` (`product`) | Numeric product ID (e.g. `202637715`) or `https://www.idealo.de/preisvergleich/OffersOfProduct/...` URL |
| Price range (EUR) | `--min-price`, `--max-price` | Non-negative numbers; `min <= max` |
| Search sort order | `--sort` (`sort`) | `relevance`, `price_asc`, `price_desc`, `popularity`, `rating` |
| Offer sort order | `--offer-sort` (`sort_by`) | `total_price` (default), `price`, `rating` |
| Target price alert | `--target-price` (`target_price`) | Positive number in EUR (`> 0`) |
| Min price drop % | `--min-drop-pct` (`min_drop_pct`) | Number `0..100` (default `0.0`) |
| Result / offer count | `--limit` (`limit`) | Integer `>= 1` (default `10` search/monitor, `20` offers) |
| Fetch strategy | `--fetch-mode` / `--stealth` / `--browser` / `--no-browser` | `auto` (default), `stealth`, `http`, `browser` |
| Stealth identity | `--identity` (`stealth_identity`) | Lowercase kebab-case (default: `IDEALO_STEALTH_IDENTITY` or `idealo-default`) |

### Environment Variables

- `IDEALO_DB_PATH`: Default SQLite database path override for price tracking.
- `IDEALO_FETCH_MODE`: Default fetch mode override (`auto`, `stealth`, `http`, `browser`).
- `IDEALO_STEALTH_IDENTITY`: Default CloakBrowser identity name (default: `idealo-default`).
- `IDEALO_STEALTH_DIR`: Root directory for pinned CloakBrowser identity profiles (`profile.toml` + `user-data/`).
- `CLOAKBROWSER_LICENSE_KEY`: CloakBrowser licence key (alternative to `cloakbrowser login`).
- `STEALTH_PROXY_PASSWORD`: Proxy password when `profile.toml` configures an authenticated proxy.
- `BROWSER_EXECUTABLE_PATH`: Explicit Chrome/Chromium executable path for Playwright `browser` mode.
- `BROWSER_CDP_URL`: Existing Chromium CDP endpoint for Playwright `browser` mode.
- `BROWSER_DISABLE_RESOURCE_BLOCKING=1`: Disable Playwright blocking of images, media, fonts, and ad/consent scripts.

## Procedure

### 1. Map parameters

Determine whether the user wants a product search (`idealo_search`), merchant offer comparison for a known product (`idealo_offers`), or recurring price-drop / target-price tracking (`idealo_monitor`). Validate price bounds (`min <= max`), sort order, and target price (`> 0`).

### 2. Execute search, offers, or monitor

Prefer native `idealo_search`, `idealo_offers`, or `idealo_monitor` tools when available; otherwise execute `"${HERMES_SKILL_DIR}/scripts/search_cli.py"` or `"${HERMES_SKILL_DIR}/scripts/monitor.py"` via `terminal`. Use `--html-file` for offline inspection of saved HTML snapshots.

### 3. Handle bot protection (Strict Non-Bypass Policy)

If the tool returns `"error_type": "blocked"` (or the CLI exits `1` with HTTP 403/429/503, `Sorry! Something has gone wrong`, `reference_id`, Akamai, Cloudflare Turnstile, or CAPTCHA):

- If plain HTTP failed and CloakBrowser (`stealth`) has not been tried yet, the user may configure `stealth` mode (`cloakbrowser[geoip]` + valid licence).
- **NEVER attempt to solve, click through, wait out, compute, or bypass any CAPTCHA, Turnstile, proof-of-work gate, or anti-bot challenge.**
- Report the exact block status code, reason, URL, and `reference_id` (if present) clearly to the user and stop.

### 4. Format results for Telegram / chat

Format `idealo_monitor` alerts (or `monitor.py --format telegram` output, which prints nothing to `stdout` when 0 alerts trigger) using this template:

```markdown
📉 **[Label]** ([N])

1. **[Product Title](URL)** — **1.099,99 €**
   vorher 1.199,00 €, -99.01 € (-8.3%) | 🏷️ Neues Tief | 🎯 Zielpreis erreicht (≤ 1.150,00 €) | Händler: BC GmbH
```

## Pitfalls

- Unquoted `${HERMES_SKILL_DIR}` in Git Bash on Windows strips backslashes; always quote `"$PY"` and `"${HERMES_SKILL_DIR}/..."`.
- Never run two concurrent CloakBrowser sessions under a free-tier licence or open the same identity simultaneously (single-writer `.lock` rejects concurrent access to protect `user-data/`).
- Only `www.idealo.de` / `idealo.de` URLs are accepted by `build_offers_url`; arbitrary external domains raise `ValidationError`.
- In `idealo_monitor`, provide either `query` or `product`, never both.

## Verification

- [ ] Parameters validated (`min_price <= max_price`, valid `sort` / `sort_by`, `target_price > 0`, valid `fetch_mode`).
- [ ] Native plugin tools called (or `"$PY"` and `"${HERMES_SKILL_DIR}/scripts/..."` quoted in `terminal`).
- [ ] JSON parsed cleanly (`ok: true` in plugin mode, exit `0` in CLI mode).
- [ ] Any HTTP 403 / Akamai / CAPTCHA block reported cleanly with `reference_id` and zero bypass attempts.
- [ ] No licence keys or proxy passwords written to any repository or profile file.

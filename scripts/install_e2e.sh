#!/usr/bin/env bash
set -euo pipefail

REPO="clockwork-dev/hermes-idealo"
HERMES_USER=""
IDENTITY="idealo-default"
SKIP_SYSTEM_DEPS=0
SKIP_SMOKE=0
NO_RESTART=0
REQUIRE_LIVE=0

usage() {
  cat <<'EOF'
Usage: install_e2e.sh [options]

End-to-end installer and verifier for the hermes-idealo Hermes Agent plugin:
  1. Installs/enables the plugin and its Python deps (including cloakbrowser[geoip])
  2. Installs Linux Chromium system libraries (when run as root on Linux)
  3. Saves CLOAKBROWSER_LICENSE_KEY (if exported), downloads CloakBrowser binary,
     and initializes a pinned de-DE / Europe/Berlin stealth identity
  4. Runs 'hermes plugins doctor idealo --ci'
  5. Reloads hermes-gateway.service (if active)
  6. Verifies installed plugin contract + offline fixtures/SQLite monitor, and
     probes live idealo.de via CloakBrowser (cleanly reporting blocks without bypass)

Options:
  --repo <spec>         GitHub owner/repo or Git URL (default: clockwork-dev/hermes-idealo)
  --hermes-user <user>  Target OS user running Hermes (auto-detects 'hermes' when root)
  --identity <name>     Stealth identity name (default: idealo-default)
  --skip-system-deps    Skip 'playwright install-deps chromium'
  --skip-smoke          Skip smoke verification step
  --require-live        Fail exit 1 if live idealo.de probe hits Akamai/CAPTCHA block
  --no-restart          Skip restarting hermes-gateway.service
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      REPO="${2:?missing value for --repo}"
      shift 2
      ;;
    --hermes-user)
      HERMES_USER="${2:?missing value for --hermes-user}"
      shift 2
      ;;
    --identity)
      IDENTITY="${2:?missing value for --identity}"
      shift 2
      ;;
    --skip-system-deps)
      SKIP_SYSTEM_DEPS=1
      shift
      ;;
    --skip-smoke)
      SKIP_SMOKE=1
      shift
      ;;
    --require-live)
      REQUIRE_LIVE=1
      shift
      ;;
    --no-restart)
      NO_RESTART=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

CURRENT_USER="$(id -un)"
if [[ -z "$HERMES_USER" ]]; then
  if [[ "$(id -u)" -eq 0 ]] && id -u hermes >/dev/null 2>&1 && [[ -d /home/hermes/.hermes ]]; then
    HERMES_USER="hermes"
  else
    HERMES_USER="$CURRENT_USER"
  fi
fi

USER_HOME="$(getent passwd "$HERMES_USER" 2>/dev/null | cut -d: -f6 || true)"
if [[ -z "$USER_HOME" ]]; then
  if [[ "$HERMES_USER" == "$CURRENT_USER" ]]; then
    USER_HOME="$HOME"
  else
    USER_HOME="/home/$HERMES_USER"
  fi
fi

HERMES_HOME_DIR="${HERMES_HOME:-$USER_HOME/.hermes}"
if [[ "$HERMES_USER" != "$CURRENT_USER" && -z "${HERMES_HOME:-}" ]]; then
  HERMES_HOME_DIR="$USER_HOME/.hermes"
fi

run_as_hermes() {
  local extra_path="$USER_HOME/.local/bin:$HERMES_HOME_DIR/bin:$HERMES_HOME_DIR/hermes-agent/.hermes/bin:$PATH"
  if [[ "$HERMES_USER" == "$CURRENT_USER" ]]; then
    HOME="$USER_HOME" PATH="$extra_path" "$@"
  else
    env -i       HOME="$USER_HOME"       USER="$HERMES_USER"       LOGNAME="$HERMES_USER"       PATH="$extra_path"       TERM="${TERM:-xterm-256color}"       LANG="${LANG:-C.UTF-8}"       CLOAKBROWSER_LICENSE_KEY="${CLOAKBROWSER_LICENSE_KEY:-}"       IDEALO_STEALTH_DIR="${IDEALO_STEALTH_DIR:-}"       IDEALO_STEALTH_IDENTITY="${IDEALO_STEALTH_IDENTITY:-}"       STEALTH_PROXY_PASSWORD="${STEALTH_PROXY_PASSWORD:-}"       su -s /bin/bash "$HERMES_USER" -c 'exec "$@"' -- bash "$@"
  fi
}

echo "==> Target Hermes user: $HERMES_USER (HERMES_HOME=$HERMES_HOME_DIR)"

echo "==> [1/6] Installing & enabling plugin '$REPO' via Hermes CLI..."
run_as_hermes hermes plugins install "$REPO" --force --yes-deps --enable

PLUGIN_DIR="$HERMES_HOME_DIR/plugins/idealo"
if [[ ! -f "$PLUGIN_DIR/__init__.py" ]]; then
  echo "ERROR: plugin directory missing at $PLUGIN_DIR" >&2
  exit 1
fi

echo "==> [2/6] Resolving Hermes plugin Python interpreter..."
HERMES_PY=""
while IFS= read -r py_cand; do
  if [[ -x "$py_cand" ]] && run_as_hermes "$py_cand" -c "import cloakbrowser, requests, bs4" >/dev/null 2>&1; then
    HERMES_PY="$py_cand"
    break
  fi
done < <(ls -td "$HERMES_HOME_DIR"/installs/*/environments/*/venv/bin/python 2>/dev/null || true)

if [[ -z "$HERMES_PY" ]]; then
  while IFS= read -r py_cand; do
    if [[ -x "$py_cand" ]] && run_as_hermes "$py_cand" -c "import cloakbrowser, requests, bs4" >/dev/null 2>&1; then
      HERMES_PY="$py_cand"
      break
    fi
  done < <(ls -td "$HERMES_HOME_DIR"/environments/*/bin/python 2>/dev/null || true)
fi

if [[ -z "$HERMES_PY" ]]; then
  echo "==> Creating dedicated Hermes PM environment for idealo..."
  HERMES_PY="$(run_as_hermes hermes pm environment idealo     --requirement 'requests>=2.31,<3'     --requirement 'beautifulsoup4>=4.12,<5'     --requirement 'fake-useragent>=1.4,<3'     --requirement 'cloakbrowser[geoip]>=0.7,<1')"
fi

if [[ -z "$HERMES_PY" || ! -x "$HERMES_PY" ]]; then
  echo "ERROR: could not resolve Python interpreter with cloakbrowser installed." >&2
  exit 1
fi
echo "    Python: $HERMES_PY"

if [[ "$SKIP_SYSTEM_DEPS" -eq 0 && "$(uname -s)" == "Linux" ]]; then
  echo "==> [3/6] Installing Linux Chromium system dependencies..."
  if [[ "$(id -u)" -eq 0 ]]; then
    "$HERMES_PY" -m playwright install-deps chromium
  else
    echo "INFO: not running as root; skipping playwright install-deps (run '$HERMES_PY -m playwright install-deps chromium' as root if Chromium libs are missing)." >&2
  fi
else
  echo "==> [3/6] Skipping Linux system deps step."
fi

echo "==> [4/6] Setting up CloakBrowser binary & pinned identity '$IDENTITY'..."
run_as_hermes "$HERMES_PY" "$PLUGIN_DIR/skills/idealo/scripts/setup_stealth.py" --install --identity "$IDENTITY"

echo "==> [5/6] Running Hermes plugin validation (hermes plugins doctor)..."
run_as_hermes hermes plugins doctor idealo --ci

if [[ "$NO_RESTART" -eq 0 && "$(uname -s)" == "Linux" ]] && command -v systemctl >/dev/null 2>&1; then
  HERMES_UID="$(id -u "$HERMES_USER")"
  if [[ -d "/run/user/$HERMES_UID" ]]; then
    if run_as_hermes env XDG_RUNTIME_DIR="/run/user/$HERMES_UID" systemctl --user is-active --quiet hermes-gateway.service 2>/dev/null; then
      echo "==> Reloading hermes-gateway.service..."
      run_as_hermes env XDG_RUNTIME_DIR="/run/user/$HERMES_UID" systemctl --user restart hermes-gateway.service
      run_as_hermes env XDG_RUNTIME_DIR="/run/user/$HERMES_UID" systemctl --user is-active --quiet hermes-gateway.service
      echo "    hermes-gateway.service is active."
    fi
  fi
fi

if [[ "$SKIP_SMOKE" -eq 0 ]]; then
  echo "==> [6/6] Running end-to-end installed plugin & live stealth smoke test..."
  run_as_hermes "$HERMES_PY" - "$PLUGIN_DIR" "$IDENTITY" "$REQUIRE_LIVE" <<'PYEOF'
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path

plugin_dir = Path(sys.argv[1])
identity = sys.argv[2]
require_live = sys.argv[3] == "1"

spec = importlib.util.spec_from_file_location("hermes_idealo_e2e", str(plugin_dir / "__init__.py"))
mod = importlib.util.module_from_spec(spec)
sys.modules["hermes_idealo_e2e"] = mod
spec.loader.exec_module(mod)

class ProbeCtx:
    def __init__(self):
        self.tools = {}
        self.skills = {}
    def register_tool(self, *, name, toolset, schema, handler, description):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, "description": description}
    def register_skill(self, name, path, *, description=None, frontmatter=None):
        self.skills[name] = {"path": str(path), "description": description, "frontmatter": frontmatter}

ctx = ProbeCtx()
mod.register(ctx)
assert sorted(ctx.tools.keys()) == ["idealo_monitor", "idealo_offers", "idealo_search"], ctx.tools.keys()
assert "idealo" in ctx.skills, ctx.skills.keys()

# Part A: Installed plugin offline E2E verification (fixtures + SQLite price tracker)
api = mod._load_api()
mon = mod._load_monitor()

fixtures = plugin_dir / "tests" / "fixtures"
search_html = (fixtures / "search_results.html").read_text(encoding="utf-8")
offers_html = (fixtures / "product_offers.html").read_text(encoding="utf-8")
blocked_html = (fixtures / "blocked_page.html").read_text(encoding="utf-8")

parsed_products = api.parse_search_results(search_html, limit=5)
assert len(parsed_products) == 5, f"expected 5 products, got {len(parsed_products)}"
parsed_offers = api.parse_product_offers(offers_html, limit=5)
assert parsed_offers["offer_count"] == 5 and len(parsed_offers["offers"]) == 5

try:
    api.search_products('rtx 4070', html_override=blocked_html)
    raise AssertionError("blocked_page.html should raise IdealoBlockedError")
except api.IdealoBlockedError as exc:
    assert exc.reference_id == "0.00000000.0000000000.0000000"

with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
    offline_db = tf.name

try:
    v1 = [{"product_id": "202637715", "title": "ASUS RTX 4070", "url": "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-geforce-rtx-4070-asus.html", "price_eur": 650.0, "offer_count": 5}]
    v2 = [{"product_id": "202637715", "title": "ASUS RTX 4070", "url": "https://www.idealo.de/preisvergleich/OffersOfProduct/202637715_-geforce-rtx-4070-asus.html", "price_eur": 550.0, "offer_count": 5}]
    r1 = mon.evaluate_and_record(v1, offline_db, target_price=580.0, query="rtx 4070")
    assert r1["baseline_count"] == 1 and r1["alert_count"] == 0
    r2 = mon.evaluate_and_record(v2, offline_db, target_price=580.0, query="rtx 4070")
    assert r2["alert_count"] == 1 and r2["alerts"][0]["target_hit"] is True
    tg = mon.format_telegram_message(r2, label="rtx 4070")
    assert "550,00" in tg
    print("SMOKE offline_e2e: PASS (tools=3, fixtures=3, sqlite_drop_alert=ok)")
finally:
    if os.path.exists(offline_db):
        os.remove(offline_db)

# Part B: Live idealo.de stealth probe (single polite request; never bypass CAPTCHA/Akamai)
search_res = json.loads(ctx.tools["idealo_search"]["handler"]({
    "query": "rtx 4070",
    "limit": 3,
    "fetch_mode": "stealth",
    "stealth_identity": identity,
}))
if search_res.get("ok") and search_res.get("products"):
    first_url = search_res["products"][0]["url"]
    offers_res = json.loads(ctx.tools["idealo_offers"]["handler"]({
        "product": first_url,
        "limit": 5,
        "fetch_mode": "stealth",
        "stealth_identity": identity,
    }))
    if not offers_res.get("ok") or not offers_res.get("offers"):
        print("SMOKE live idealo_offers FAILED:", json.dumps(offers_res, ensure_ascii=False))
        sys.exit(1)
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf2:
        live_db = tf2.name
    try:
        mon_res = json.loads(ctx.tools["idealo_monitor"]["handler"]({
            "query": "rtx 4070",
            "limit": 3,
            "fetch_mode": "stealth",
            "stealth_identity": identity,
            "format": "telegram",
            "dry_run": True,
            "db_path": live_db,
        }))
        if not mon_res.get("ok") or mon_res.get("evaluated_count", 0) < 1:
            print("SMOKE live idealo_monitor FAILED:", json.dumps(mon_res, ensure_ascii=False))
            sys.exit(1)
    finally:
        if os.path.exists(live_db):
            os.remove(live_db)
    print("SMOKE live: PASS", json.dumps({
        "search_count": search_res.get("count"),
        "first_title": search_res["products"][0].get("title"),
        "first_price_eur": search_res["products"][0].get("price_eur"),
        "best_merchant": offers_res.get("best_merchant"),
        "best_total_price_eur": offers_res.get("best_total_price_eur"),
        "evaluated_count": mon_res.get("evaluated_count"),
    }, ensure_ascii=False))
elif search_res.get("error_type") == "blocked":
    print("SMOKE live: BLOCKED (cleanly detected without bypass):", search_res.get("error"))
    if require_live:
        sys.exit(1)
else:
    print("SMOKE live FAILED:", json.dumps(search_res, ensure_ascii=False))
    sys.exit(1)
PYEOF
else
  echo "==> [6/6] Skipping smoke verification."
fi

echo "==> End-to-end installation complete."

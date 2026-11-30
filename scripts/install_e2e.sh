#!/usr/bin/env bash
set -euo pipefail

REPO="clockwork-dev/hermes-idealo"
HERMES_USER=""
IDENTITY="idealo-default"
SKIP_SYSTEM_DEPS=0
SKIP_SMOKE=0
NO_RESTART=0

usage() {
  cat <<'EOF'
Usage: install_e2e.sh [options]

End-to-end installer and verifier for the hermes-idealo Hermes Agent plugin:
  1. Installs/enables the plugin and its Python deps (including cloakbrowser[geoip])
  2. Installs Linux Chromium system libraries (when root/sudo on Linux)
  3. Saves CLOAKBROWSER_LICENSE_KEY (if exported), downloads CloakBrowser binary,
     and initializes a pinned de-DE / Europe/Berlin stealth identity
  4. Runs 'hermes plugins doctor idealo --ci'
  5. Reloads hermes-gateway.service (if active)
  6. Runs an end-to-end live stealth smoke test of idealo_search, idealo_offers,
     and idealo_monitor

Options:
  --repo <spec>         GitHub owner/repo or Git URL (default: clockwork-dev/hermes-idealo)
  --hermes-user <user>  Target OS user running Hermes (auto-detects 'hermes' when root)
  --identity <name>     Stealth identity name (default: idealo-default)
  --skip-system-deps    Skip 'playwright install-deps chromium'
  --skip-smoke          Skip live idealo.de smoke check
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
if [[ -d "$HERMES_HOME_DIR/plugins/idealo" ]]; then
  run_as_hermes hermes plugins install "$REPO" --force --yes-deps --enable
else
  run_as_hermes hermes plugins install "$REPO" --yes-deps --enable
fi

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
  # Fallback: look up Hermes runtime python or pm environment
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
  elif command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
    sudo -n "$HERMES_PY" -m playwright install-deps chromium
  else
    echo "WARN: not root and passwordless sudo unavailable; skipping playwright install-deps." >&2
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
  echo "==> [6/6] Running live end-to-end plugin smoke test against idealo.de..."
  run_as_hermes "$HERMES_PY" - "$PLUGIN_DIR" "$IDENTITY" <<'PYEOF'
import importlib.util
import json
import os
import sys
from pathlib import Path

plugin_dir = Path(sys.argv[1])
identity = sys.argv[2]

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

search_res = json.loads(ctx.tools["idealo_search"]["handler"]({
    "query": "rtx 4070",
    "limit": 3,
    "fetch_mode": "stealth",
    "stealth_identity": identity,
}))
print("SMOKE idealo_search:", json.dumps({
    "ok": search_res.get("ok"),
    "count": search_res.get("count"),
    "first_title": (search_res.get("products") or [{}])[0].get("title"),
    "first_price_eur": (search_res.get("products") or [{}])[0].get("price_eur"),
    "error_type": search_res.get("error_type"),
    "error": search_res.get("error"),
}, ensure_ascii=False))
if not search_res.get("ok") or not search_res.get("products"):
    sys.exit(1)

first_url = search_res["products"][0]["url"]
offers_res = json.loads(ctx.tools["idealo_offers"]["handler"]({
    "product": first_url,
    "limit": 5,
    "fetch_mode": "stealth",
    "stealth_identity": identity,
}))
print("SMOKE idealo_offers:", json.dumps({
    "ok": offers_res.get("ok"),
    "product_id": offers_res.get("product_id"),
    "best_merchant": offers_res.get("best_merchant"),
    "best_total_price_eur": offers_res.get("best_total_price_eur"),
    "offer_count": len(offers_res.get("offers") or []),
    "error_type": offers_res.get("error_type"),
    "error": offers_res.get("error"),
}, ensure_ascii=False))
if not offers_res.get("ok") or not offers_res.get("offers"):
    sys.exit(1)

smoke_db = "/tmp/idealo-e2e-smoke.db"
try:
    mon_res = json.loads(ctx.tools["idealo_monitor"]["handler"]({
        "query": "rtx 4070",
        "limit": 3,
        "fetch_mode": "stealth",
        "stealth_identity": identity,
        "format": "telegram",
        "dry_run": True,
        "db_path": smoke_db,
    }))
    print("SMOKE idealo_monitor:", json.dumps({
        "ok": mon_res.get("ok"),
        "evaluated_count": mon_res.get("evaluated_count"),
        "baseline_count": mon_res.get("baseline_count"),
        "error_type": mon_res.get("error_type"),
    }, ensure_ascii=False))
    if not mon_res.get("ok") or mon_res.get("evaluated_count", 0) < 1:
        sys.exit(1)
finally:
    if os.path.exists(smoke_db):
        os.remove(smoke_db)
PYEOF
else
  echo "==> [6/6] Skipping live smoke test."
fi

echo "==> End-to-end installation complete."

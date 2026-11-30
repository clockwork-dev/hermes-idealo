#!/usr/bin/env python3
"""Cross-platform idempotent setup and verification for hermes-idealo CloakBrowser stealth."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any

if __package__:
    from . import stealth_browser
else:
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))
    import stealth_browser  # type: ignore[no-redef]

MIN_PYTHON: tuple[int, int] = (3, 11)
INFO_TIMEOUT_SECONDS: int = 180
INSTALL_TIMEOUT_SECONDS: int = 1800
SYSDEPS_TIMEOUT_SECONDS: int = 900


def _last_line(text: str, fallback: str) -> str:
    lines = (text or "").strip().splitlines()
    return lines[-1] if lines else fallback


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def _cloakbrowser_info(quick: bool = False) -> tuple[dict[str, Any] | None, str]:
    cmd = [sys.executable, "-m", "cloakbrowser", "info", "--json"]
    if quick:
        cmd.append("--quick")
    proc = _run(cmd, INFO_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        return None, _last_line(proc.stderr or proc.stdout, f"cloakbrowser info exited {proc.returncode}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"cloakbrowser info emitted invalid JSON: {exc}"
    if not isinstance(data, dict):
        return None, "cloakbrowser info JSON root must be an object"
    return data, ""


def _check_identity(identity: str, stealth_root: str | Path | None) -> tuple[str, str]:
    try:
        clean_id = stealth_browser.validate_identity_name(identity)
        root = stealth_browser.resolve_stealth_root(stealth_root)
        profile_path = root / clean_id / stealth_browser.PROFILE_FILENAME
        if not profile_path.is_file():
            return "MISSING", f"profile missing at {profile_path} — run with --install"
        cfg = stealth_browser.read_profile(profile_path)
        kwargs = stealth_browser.build_launch_kwargs(cfg)
        seed_arg = next((a for a in kwargs.get("args", []) if a.startswith("--fingerprint=")), "")
        return "OK", f"{clean_id} ({seed_arg}) at {profile_path}"
    except Exception as exc:
        return "FAIL", str(exc)


def evaluate(
    *,
    py_version: tuple[int, int],
    pkg_version: str | None,
    diag: dict[str, Any] | None,
    info_error: str,
    identity_state: str,
    identity_detail: str,
    system_name: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Map raw setup probes into (status rows, all_required_ok)."""
    rows: list[dict[str, Any]] = []
    os_name = system_name or platform.system()
    ok = True

    def add(component: str, state: str, detail: str = "", required: bool = True) -> None:
        rows.append(
            {
                "component": component,
                "state": state,
                "detail": detail,
                "required": required,
            }
        )

    if py_version >= MIN_PYTHON:
        add("python", "OK", ".".join(map(str, py_version)))
    else:
        add(
            "python",
            "FAIL",
            f"{'.'.join(map(str, py_version))} < {'.'.join(map(str, MIN_PYTHON))}",
        )
        ok = False

    if pkg_version:
        add("cloakbrowser_pkg", "OK", pkg_version)
    else:
        add(
            "cloakbrowser_pkg",
            "MISSING",
            "install 'cloakbrowser[geoip]>=0.7,<1'",
        )
        ok = False

    if diag is None:
        add("geoip_extra", "SKIP", info_error or "cloakbrowser unavailable", required=False)
        add("license", "SKIP", "cloakbrowser unavailable")
        add("binary", "SKIP", info_error or "cloakbrowser unavailable")
        add("launch", "SKIP", "binary not probed")
        ok = False
    else:
        modules = diag.get("modules") or {}
        has_geoip = bool(modules.get("geoip2"))
        add(
            "geoip_extra",
            "OK" if has_geoip else "WARN",
            "" if has_geoip else "install 'cloakbrowser[geoip]' for proxy geoip",
            required=False,
        )

        lic = diag.get("license") or {}
        tier = str(lic.get("tier") or "none")
        lic_err = str(lic.get("error") or "").strip()
        if tier != "none" and not lic_err:
            add("license", "OK", f"tier: {tier}")
        elif tier != "none":
            add("license", "FAIL", f"tier {tier}: {lic_err}")
            ok = False
        else:
            add(
                "license",
                "MISSING",
                "no license key saved — set CLOAKBROWSER_LICENSE_KEY or run 'cloakbrowser login'",
            )
            ok = False

        binary = diag.get("binary") or {}
        bin_ver = binary.get("version") or "?"
        if binary.get("error"):
            add("binary", "FAIL", str(binary["error"]))
            ok = False
        elif binary.get("installed"):
            add(
                "binary",
                "OK",
                f"chromium {bin_ver} (licence tier: {tier}) at {binary.get('path')}",
            )
        else:
            add(
                "binary",
                "MISSING",
                f"chromium {bin_ver} not downloaded (licence tier: {tier}) — run with --install",
            )
            ok = False

        launch = diag.get("launch") or {}
        if launch.get("tested") and launch.get("ok"):
            add("launch", "OK", f"binary executed, reports {launch.get('version') or '?'}")
        elif launch.get("tested"):
            detail = str(launch.get("error") or "launch test failed")
            if launch.get("missing_libs"):
                detail += f" (missing libs: {launch['missing_libs']})"
            add("launch", "FAIL", detail)
            ok = False
        else:
            reason = str(launch.get("reason") or "not tested")
            if os_name == "Windows" and "not launched on Windows" in reason and binary.get("installed"):
                add(
                    "launch",
                    "WARN",
                    f"{reason} (Windows limitation; verify with live search/canary)",
                    required=False,
                )
            else:
                add("launch", "SKIP", f"{reason} — not a pass")
                ok = False

    add("identity", identity_state, identity_detail)
    if identity_state != "OK":
        ok = False

    return rows, ok


def probe(
    *,
    identity: str,
    stealth_root: str | Path | None,
    quick: bool = False,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any] | None]:
    try:
        pkg_version: str | None = metadata.version("cloakbrowser")
    except metadata.PackageNotFoundError:
        pkg_version = None

    if pkg_version:
        diag, info_error = _cloakbrowser_info(quick=quick)
    else:
        diag, info_error = None, "cloakbrowser not installed"

    id_state, id_detail = _check_identity(identity, stealth_root)
    rows, ok = evaluate(
        py_version=sys.version_info[:2],
        pkg_version=pkg_version,
        diag=diag,
        info_error=info_error,
        identity_state=id_state,
        identity_detail=id_detail,
    )
    return rows, ok, diag


def _emit(component: str, state: str, detail: str = "") -> None:
    print(f"STATUS {component}: {state}{(' ' + detail) if detail else ''}")


def _save_env_license_key(force_key: bool = False) -> tuple[bool, str]:
    raw_key = os.environ.get("CLOAKBROWSER_LICENSE_KEY", "").strip()
    if not raw_key:
        return False, "CLOAKBROWSER_LICENSE_KEY not set in environment"
    try:
        from cloakbrowser.license import save_license_key  # type: ignore[import-not-found]

        saved = bool(save_license_key(raw_key, overwrite=force_key))
        return True, "license key saved to cache" if saved else "existing license key preserved"
    except Exception as exc:
        return False, f"failed to save license key: {exc}"


def install_system_deps() -> tuple[bool, str]:
    if platform.system() != "Linux":
        return True, f"skipped (not Linux: {platform.system()})"

    cmd = [sys.executable, "-m", "playwright", "install-deps", "chromium"]
    geteuid = getattr(os, "geteuid", None)
    if callable(geteuid) and geteuid() != 0:
        return False, "root privileges required for 'playwright install-deps chromium'"

    proc = _run(cmd, SYSDEPS_TIMEOUT_SECONDS)
    if proc.returncode != 0:
        return False, _last_line(proc.stderr or proc.stdout, "playwright install-deps failed")
    return True, "chromium Linux system dependencies installed"


def install_missing(
    rows: list[dict[str, Any]],
    *,
    identity: str,
    stealth_root: str | Path | None,
    force_key: bool = False,
) -> None:
    states = {r["component"]: r["state"] for r in rows}

    if states.get("cloakbrowser_pkg") in ("MISSING", "FAIL"):
        _emit("cloakbrowser_pkg", "INSTALLING")
        proc = _run([sys.executable, "-m", "pip", "install", "-U", "cloakbrowser[geoip]>=0.7,<1"], INSTALL_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            _emit("cloakbrowser_pkg", "FAIL", _last_line(proc.stderr or proc.stdout, "pip install failed"))
            return

    has_env_key = bool(os.environ.get("CLOAKBROWSER_LICENSE_KEY", "").strip())
    if states.get("license") in ("MISSING", "FAIL") or has_env_key or force_key:
        ok_key, msg_key = _save_env_license_key(force_key=force_key)
        if ok_key:
            _emit("license", "OK", msg_key)
        elif states.get("license") in ("MISSING", "FAIL"):
            _emit("license", "WARN", msg_key)

    if states.get("binary") in ("MISSING", "FAIL", "SKIP"):
        _emit("binary", "DOWNLOADING")
        proc = _run([sys.executable, "-m", "cloakbrowser", "install"], INSTALL_TIMEOUT_SECONDS)
        if proc.returncode != 0:
            _emit("binary", "FAIL", _last_line(proc.stderr or proc.stdout, "cloakbrowser install failed"))

    if states.get("identity") in ("MISSING", "FAIL"):
        try:
            info = stealth_browser.ensure_identity(identity=identity, stealth_root=stealth_root)
            _emit("identity", "OK", f"initialized {info['identity']} (seed={info['seed']})")
        except Exception as exc:
            _emit("identity", "FAIL", str(exc))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--identity",
        default=os.environ.get("IDEALO_STEALTH_IDENTITY", "").strip() or stealth_browser.DEFAULT_IDENTITY,
        help="Stealth identity name (default: IDEALO_STEALTH_IDENTITY or 'idealo-default')",
    )
    ap.add_argument(
        "--stealth-root",
        default=None,
        help="Optional override directory for stealth identities",
    )
    ap.add_argument(
        "--install",
        action="store_true",
        help="Save CLOAKBROWSER_LICENSE_KEY (if set), download binary, and initialize identity",
    )
    ap.add_argument(
        "--install-system-deps",
        action="store_true",
        help="Linux: install Playwright/Chromium system libraries via 'playwright install-deps chromium'",
    )
    ap.add_argument(
        "--force-key",
        action="store_true",
        help="Overwrite any cached ~/.cloakbrowser/license.key with CLOAKBROWSER_LICENSE_KEY",
    )
    ap.add_argument(
        "--quick",
        action="store_true",
        help="Skip the cloakbrowser launch test",
    )
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.install_system_deps:
        ok_deps, detail_deps = install_system_deps()
        _emit("system_deps", "OK" if ok_deps else "FAIL", detail_deps)
        if not ok_deps:
            print("RESULT: fail")
            return 1

    rows, ok, diag = probe(
        identity=args.identity,
        stealth_root=args.stealth_root,
        quick=args.quick,
    )

    has_env_key = bool(os.environ.get("CLOAKBROWSER_LICENSE_KEY", "").strip())
    if args.install and (not ok or args.force_key or has_env_key):
        install_missing(
            rows,
            identity=args.identity,
            stealth_root=args.stealth_root,
            force_key=args.force_key,
        )
        rows, ok, diag = probe(
            identity=args.identity,
            stealth_root=args.stealth_root,
            quick=args.quick,
        )

    if args.json:
        print(json.dumps({"components": rows, "ok": ok, "info": diag}, indent=2, default=str))
    else:
        for row in rows:
            _emit(row["component"], row["state"], row["detail"])

    print(f"RESULT: {'ok' if ok else 'fail'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

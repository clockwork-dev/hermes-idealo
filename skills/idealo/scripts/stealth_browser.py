"""Pinned CloakBrowser stealth identity management and HTML fetching for idealo.de."""

from __future__ import annotations

import contextlib
import ctypes
import os
import re
import secrets
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

DEFAULT_IDENTITY: str = "idealo-default"
DEFAULT_LOCALE: str = "de-DE"
DEFAULT_TIMEZONE: str = "Europe/Berlin"
DEFAULT_HUMAN_PRESET: str = "careful"
ALLOWED_HUMAN_PRESETS: tuple[str, ...] = ("default", "careful")
DEFAULT_TIMEOUT_MS: int = 45_000

PROFILE_FILENAME: str = "profile.toml"
USER_DATA_DIRNAME: str = "user-data"
LOCK_FILENAME: str = ".lock"

_IDENTITY_NAME_RE: re.Pattern[str] = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PROXY_SCHEME_RE: re.Pattern[str] = re.compile(r"^(?:https?|socks5)://", re.IGNORECASE)
_MAX_IDENTITY_LEN: int = 64

__all__ = [
    "ALLOWED_HUMAN_PRESETS",
    "DEFAULT_HUMAN_PRESET",
    "DEFAULT_IDENTITY",
    "DEFAULT_LOCALE",
    "DEFAULT_TIMEOUT_MS",
    "DEFAULT_TIMEZONE",
    "LOCK_FILENAME",
    "PROFILE_FILENAME",
    "StealthBrowserError",
    "USER_DATA_DIRNAME",
    "build_launch_kwargs",
    "ensure_identity",
    "fetch_html_stealth",
    "generate_seed",
    "open_stealth_context",
    "profile_lock",
    "read_profile",
    "resolve_stealth_root",
    "validate_identity_name",
]


class StealthBrowserError(Exception):
    """Raised when stealth profile setup, locking, or CloakBrowser launch fails."""


def validate_identity_name(identity: str) -> str:
    """Validate that a stealth identity name is safe kebab-case."""
    if not isinstance(identity, str):
        raise StealthBrowserError("Stealth identity name must be a string.")
    cleaned = identity.strip()
    if (
        not cleaned
        or len(cleaned) > _MAX_IDENTITY_LEN
        or not _IDENTITY_NAME_RE.fullmatch(cleaned)
    ):
        raise StealthBrowserError(
            f"Invalid stealth identity {identity!r}. Use lowercase kebab-case "
            "(letters, digits, hyphens; e.g. 'idealo-default')."
        )
    return cleaned


def resolve_stealth_root(stealth_root: str | Path | None = None) -> Path:
    """Resolve the root directory for pinned stealth browser identities.

    Resolution order:
    1. Explicit ``stealth_root`` argument.
    2. ``IDEALO_STEALTH_DIR`` environment variable.
    3. Hermes ``plugins.plugin_storage.plugin_data_dir("idealo") / "stealth"``.
    4. ``hermes_constants.get_hermes_home() / "plugin-data" / "idealo" / "stealth"``.
    5. ``HERMES_HOME`` or Windows ``%LOCALAPPDATA%/hermes`` ``plugin-data/idealo/stealth``.
    6. Fallback ``<repo>/.stealth``.
    """
    if stealth_root is not None:
        raw = str(stealth_root).strip()
        if not raw:
            raise StealthBrowserError("stealth_root must not be empty.")
        return Path(raw).expanduser()

    env_dir = os.environ.get("IDEALO_STEALTH_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()

    try:
        from plugins.plugin_storage import plugin_data_dir  # type: ignore[import-not-found]

        return Path(plugin_data_dir("idealo")) / "stealth"
    except ImportError:
        pass

    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]

        return Path(get_hermes_home()) / "plugin-data" / "idealo" / "stealth"
    except ImportError:
        pass

    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser() / "plugin-data" / "idealo" / "stealth"

    if sys.platform == "win32":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "hermes" / "plugin-data" / "idealo" / "stealth"

    hermes_dot = Path.home() / ".hermes"
    if hermes_dot.is_dir():
        return hermes_dot / "plugin-data" / "idealo" / "stealth"

    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / ".stealth"


def generate_seed() -> int:
    """Return a non-zero positive 32-bit device fingerprint seed."""
    return secrets.randbelow(2**31 - 1) + 1


def _toml_scalar(value: str | int | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _render_profile_toml(
    *,
    seed: int,
    headless: bool,
    humanize: bool,
    human_preset: str,
    locale: str,
    timezone: str,
    geoip: bool,
    proxy_server: str,
    proxy_username: str,
    proxy_bypass: str,
) -> str:
    lines = [
        "# Pinned CloakBrowser identity for hermes-idealo.",
        "# Secrets (STEALTH_PROXY_PASSWORD, CLOAKBROWSER_LICENSE_KEY) are NEVER stored here.",
        "",
        "[identity]",
        f"seed = {_toml_scalar(seed)}",
        "",
        "[browser]",
        f"headless = {_toml_scalar(headless)}",
        f"humanize = {_toml_scalar(humanize)}",
        f"human_preset = {_toml_scalar(human_preset)}",
        "",
        "[network]",
        f"locale = {_toml_scalar(locale)}",
        f"timezone = {_toml_scalar(timezone)}",
        f"geoip = {_toml_scalar(geoip)}",
        f"proxy_server = {_toml_scalar(proxy_server)}",
        f"proxy_username = {_toml_scalar(proxy_username)}",
        f"proxy_bypass = {_toml_scalar(proxy_bypass)}",
        "",
    ]
    return "\n".join(lines)


def _write_text_atomic(path: Path, content: str) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def read_profile(profile_path: str | Path) -> dict[str, Any]:
    """Read and parse a stealth identity's ``profile.toml`` via stdlib ``tomllib``."""
    path = Path(profile_path)
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise StealthBrowserError(f"Profile file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise StealthBrowserError(f"Invalid TOML in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StealthBrowserError(f"Invalid profile structure in {path}.")
    return data


def _extract_valid_seed(cfg: dict[str, Any]) -> int | None:
    ident = cfg.get("identity")
    raw_seed = ident.get("seed") if isinstance(ident, dict) else cfg.get("seed")
    if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) and raw_seed > 0:
        return raw_seed
    return None


def _validate_human_preset(preset: str) -> str:
    cleaned = preset.strip()
    if cleaned not in ALLOWED_HUMAN_PRESETS:
        raise StealthBrowserError(
            f"Invalid human_preset {preset!r}. Allowed values: {ALLOWED_HUMAN_PRESETS}."
        )
    return cleaned


def _validate_proxy_server(proxy_server: str) -> str:
    cleaned = proxy_server.strip()
    if cleaned and not _PROXY_SCHEME_RE.match(cleaned):
        raise StealthBrowserError(
            f"Invalid proxy_server {proxy_server!r}. Must start with http://, https://, or socks5://."
        )
    return cleaned


def ensure_identity(
    identity: str = DEFAULT_IDENTITY,
    stealth_root: str | Path | None = None,
    *,
    locale: str | None = None,
    timezone: str | None = None,
    headless: bool | None = None,
    humanize: bool | None = None,
    human_preset: str | None = None,
    proxy_server: str | None = None,
    proxy_username: str | None = None,
    proxy_bypass: str | None = None,
    geoip: bool | None = None,
) -> dict[str, Any]:
    """Ensure ``<stealth_root>/<identity>/`` exists with a pinned non-zero seed."""
    clean_identity = validate_identity_name(identity)
    root = resolve_stealth_root(stealth_root)
    idir = root / clean_identity
    user_data_dir = idir / USER_DATA_DIRNAME
    profile_path = idir / PROFILE_FILENAME
    lock_path = idir / LOCK_FILENAME

    idir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(idir, 0o700)
    user_data_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(user_data_dir, 0o700)

    existing_cfg: dict[str, Any] = {}
    existing_seed: int | None = None
    profile_exists = profile_path.is_file()
    if profile_exists:
        existing_cfg = read_profile(profile_path)
        existing_seed = _extract_valid_seed(existing_cfg)

    browser_sec = existing_cfg.get("browser") if isinstance(existing_cfg.get("browser"), dict) else {}
    net_sec = existing_cfg.get("network") if isinstance(existing_cfg.get("network"), dict) else {}

    resolved_seed = existing_seed if existing_seed is not None else generate_seed()
    resolved_headless = (
        headless
        if headless is not None
        else bool(browser_sec.get("headless", True))
    )
    resolved_humanize = (
        humanize
        if humanize is not None
        else bool(browser_sec.get("humanize", True))
    )
    resolved_preset = _validate_human_preset(
        human_preset
        if human_preset is not None
        else str(browser_sec.get("human_preset", DEFAULT_HUMAN_PRESET))
    )
    resolved_locale = (
        locale.strip()
        if locale is not None
        else str(net_sec.get("locale", DEFAULT_LOCALE)).strip() or DEFAULT_LOCALE
    )
    resolved_timezone = (
        timezone.strip()
        if timezone is not None
        else str(net_sec.get("timezone", DEFAULT_TIMEZONE)).strip() or DEFAULT_TIMEZONE
    )
    resolved_proxy_server = _validate_proxy_server(
        proxy_server
        if proxy_server is not None
        else str(net_sec.get("proxy_server", ""))
    )
    resolved_proxy_username = (
        proxy_username.strip()
        if proxy_username is not None
        else str(net_sec.get("proxy_username", "")).strip()
    )
    resolved_proxy_bypass = (
        proxy_bypass.strip()
        if proxy_bypass is not None
        else str(net_sec.get("proxy_bypass", "")).strip()
    )
    if geoip is not None:
        resolved_geoip = bool(geoip)
    elif "geoip" in net_sec:
        resolved_geoip = bool(net_sec["geoip"])
    else:
        resolved_geoip = bool(resolved_proxy_server)

    needs_write = (
        not profile_exists
        or existing_seed is None
        or any(
            val is not None
            for val in (
                locale,
                timezone,
                headless,
                humanize,
                human_preset,
                proxy_server,
                proxy_username,
                proxy_bypass,
                geoip,
            )
        )
    )

    if needs_write:
        toml_text = _render_profile_toml(
            seed=resolved_seed,
            headless=resolved_headless,
            humanize=resolved_humanize,
            human_preset=resolved_preset,
            locale=resolved_locale,
            timezone=resolved_timezone,
            geoip=resolved_geoip,
            proxy_server=resolved_proxy_server,
            proxy_username=resolved_proxy_username,
            proxy_bypass=resolved_proxy_bypass,
        )
        _write_text_atomic(profile_path, toml_text)

    final_cfg = read_profile(profile_path)
    return {
        "identity": clean_identity,
        "stealth_root": root,
        "identity_dir": idir,
        "profile_path": profile_path,
        "user_data_dir": user_data_dir,
        "lock_path": lock_path,
        "seed": resolved_seed,
        "config": final_cfg,
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
        if kernel32 is not None:
            process_query_limited_info = 0x1000
            still_active = 259
            error_access_denied = 5
            handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
            if not handle:
                return ctypes.GetLastError() == error_access_denied
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


@contextlib.contextmanager
def profile_lock(lock_path: str | Path) -> Iterator[None]:
    """Acquire an exclusive single-writer lock on ``lock_path``."""
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd: int | None = None

    try:
        import fcntl  # type: ignore[import-not-found]
    except ImportError:
        fcntl = None

    if fcntl is not None:
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise StealthBrowserError(
                f"Stealth identity is already in use by another process ({path})."
            ) from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
        return

    if path.exists():
        try:
            holder_text = path.read_text(encoding="utf-8").strip()
            holder_pid = int(holder_text) if holder_text else 0
        except (OSError, ValueError):
            holder_pid = 0
        if holder_pid and _pid_alive(holder_pid):
            raise StealthBrowserError(
                f"Stealth identity is already in use by PID {holder_pid} ({path})."
            )
        with contextlib.suppress(OSError):
            path.unlink()

    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError as exc:
        raise StealthBrowserError(
            f"Stealth identity lock contention on {path}."
        ) from exc

    try:
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            path.unlink()


def build_launch_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    """Convert parsed ``profile.toml`` config into ``launch_persistent_context`` kwargs."""
    seed = _extract_valid_seed(cfg)
    if seed is None:
        raise StealthBrowserError(
            "Stealth profile is missing a positive integer identity.seed."
        )

    browser_sec = cfg.get("browser") if isinstance(cfg.get("browser"), dict) else {}
    net_sec = cfg.get("network") if isinstance(cfg.get("network"), dict) else {}

    headless = bool(browser_sec.get("headless", True))
    humanize = bool(browser_sec.get("humanize", True))
    human_preset = _validate_human_preset(
        str(browser_sec.get("human_preset", DEFAULT_HUMAN_PRESET))
    )
    locale = str(net_sec.get("locale", DEFAULT_LOCALE)).strip() or DEFAULT_LOCALE
    timezone = str(net_sec.get("timezone", DEFAULT_TIMEZONE)).strip() or DEFAULT_TIMEZONE
    proxy_server = _validate_proxy_server(str(net_sec.get("proxy_server", "")))
    proxy_username = str(net_sec.get("proxy_username", "")).strip()
    proxy_bypass = str(net_sec.get("proxy_bypass", "")).strip()
    geoip = bool(net_sec.get("geoip", bool(proxy_server)))

    kwargs: dict[str, Any] = {
        "headless": headless,
        "humanize": humanize,
        "human_preset": human_preset,
        "args": [f"--fingerprint={seed}"],
        "locale": locale,
        "timezone_id": timezone,
        "geoip": geoip,
    }

    if proxy_server:
        proxy: dict[str, str] = {"server": proxy_server}
        if proxy_username:
            proxy["username"] = proxy_username
            proxy_password = os.environ.get("STEALTH_PROXY_PASSWORD", "")
            if proxy_password:
                proxy["password"] = proxy_password
        if proxy_bypass:
            proxy["bypass"] = proxy_bypass
        kwargs["proxy"] = proxy

    return kwargs


@contextlib.contextmanager
def open_stealth_context(
    identity: str = DEFAULT_IDENTITY,
    stealth_root: str | Path | None = None,
) -> Iterator[Any]:
    """Open a locked, pinned CloakBrowser persistent context and always close it."""
    try:
        from cloakbrowser import launch_persistent_context  # type: ignore[import-not-found]
    except ImportError as exc:
        raise StealthBrowserError(
            "cloakbrowser is not installed. Install with: "
            "pip install 'hermes-idealo[stealth]' (or pip install 'cloakbrowser[geoip]')."
        ) from exc

    info = ensure_identity(identity=identity, stealth_root=stealth_root)
    launch_kwargs = build_launch_kwargs(info["config"])

    with profile_lock(info["lock_path"]):
        ctx = launch_persistent_context(
            str(info["user_data_dir"]),
            **launch_kwargs,
        )
        try:
            yield ctx
        finally:
            with contextlib.suppress(Exception):
                ctx.close()


def fetch_html_stealth(
    url: str,
    identity: str = DEFAULT_IDENTITY,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    wait_selector: str | None = None,
    stealth_root: str | Path | None = None,
) -> tuple[int, str, str]:
    """Fetch ``url`` inside a pinned CloakBrowser context and return ``(status_code, final_url, html)``."""
    if not isinstance(url, str) or not url.strip():
        raise StealthBrowserError("url must be a non-empty string.")
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms < 1000:
        raise StealthBrowserError("timeout_ms must be an integer >= 1000.")

    with open_stealth_context(identity=identity, stealth_root=stealth_root) as ctx:
        existing_pages = getattr(ctx, "pages", None) or []
        created_page = False
        if existing_pages:
            page = existing_pages[0]
        else:
            page = ctx.new_page()
            created_page = True

        try:
            response = page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=timeout_ms,
            )
            if wait_selector:
                with contextlib.suppress(Exception):
                    page.wait_for_selector(
                        wait_selector,
                        timeout=min(timeout_ms, 10_000),
                    )
            else:
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 5_000))

            status_code = int(response.status) if response is not None else 0
            final_url = str(getattr(page, "url", "") or url)
            html = str(page.content() or "")
            return status_code, final_url, html
        except StealthBrowserError:
            raise
        except Exception as exc:
            raise StealthBrowserError(
                f"CloakBrowser failed fetching {url}: {exc}"
            ) from exc
        finally:
            if created_page:
                close_fn = getattr(page, "close", None)
                if callable(close_fn):
                    with contextlib.suppress(Exception):
                        close_fn()

"""Physically isolated browser profiles & cross-process auth channel lock.

Enforces two invariants from Guangxi University's CARSI/WebVPN operational rules:
1. CARSI and WebVPN MUST use completely disjoint browser profile directories
   (never equal and never ancestor/descendant of one another).
2. CARSI and WebVPN MUST NEVER be active simultaneously on the same workspace,
   enforced via an exclusive cross-process file lock + metadata JSON.
"""

from __future__ import annotations

import importlib.util
import json
import os
import platform
import shutil
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import utc_now_iso

AuthChannel = Literal["carsi", "webvpn", "ezproxy"]
VALID_AUTH_CHANNELS: frozenset[str] = frozenset({"carsi", "webvpn", "ezproxy"})


class AuthChannelConflictError(RuntimeError):
    """Raised when activating a conflicting institutional auth channel."""


class ProfileIsolationError(ValueError):
    """Raised when CARSI and WebVPN browser profile directories overlap."""


@dataclass
class _ActiveChannelState:
    channel: AuthChannel
    pid: int
    thread_id: int
    fd: int
    depth: int
    acquired_at: str


_REGISTRY_GUARD = threading.RLock()
_PROCESS_ACTIVE_LOCKS: dict[Path, _ActiveChannelState] = {}


def validate_isolated_profiles(
    carsi_profile_dir: str | Path,
    webvpn_profile_dir: str | Path,
) -> tuple[Path, Path]:
    """Validate that CARSI and WebVPN profile dirs are strictly disjoint."""
    carsi_path = Path(carsi_profile_dir).expanduser().resolve()
    webvpn_path = Path(webvpn_profile_dir).expanduser().resolve()

    if carsi_path == webvpn_path:
        raise ProfileIsolationError(
            f"CARSI and WebVPN profile directories must be distinct: {carsi_path}"
        )
    if carsi_path.is_relative_to(webvpn_path) or webvpn_path.is_relative_to(carsi_path):
        raise ProfileIsolationError(
            "CARSI and WebVPN profile directories must not be parent/child of each other: "
            f"carsi={carsi_path}, webvpn={webvpn_path}"
        )
    return carsi_path, webvpn_path


def _acquire_os_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        if os.fstat(fd).st_size == 0:
            os.write(fd, b"0")
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


class ExclusiveAuthChannelLock:
    """Cross-process exclusive lock guaranteeing CARSI and WebVPN never overlap.

    - Same thread + same channel: reentrant (depth-counted).
    - Same process + different channel (or different thread): raises ``AuthChannelConflictError``.
    - Different process holding the OS lock: raises ``AuthChannelConflictError`` with metadata.
    """

    def __init__(
        self,
        lock_path: str | Path,
        *,
        metadata_path: str | Path | None = None,
    ) -> None:
        self.lock_path = Path(lock_path).expanduser().resolve()
        self.metadata_path = (
            Path(metadata_path).expanduser().resolve()
            if metadata_path is not None
            else self.lock_path.with_name(self.lock_path.name + ".meta.json")
        )

    def _read_metadata(self) -> dict[str, Any]:
        if not self.metadata_path.is_file():
            return {}
        try:
            raw = json.loads(self.metadata_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _write_metadata(self, payload: dict[str, Any]) -> None:
        self.metadata_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.metadata_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.metadata_path)

    def _clear_metadata(self) -> None:
        try:
            self.metadata_path.unlink(missing_ok=True)
        except OSError:
            pass

    def active_status(self) -> dict[str, Any]:
        """Inspect current lock status and metadata JSON."""
        with _REGISTRY_GUARD:
            in_proc = _PROCESS_ACTIVE_LOCKS.get(self.lock_path)
            if in_proc is not None:
                return {
                    "active": True,
                    "channel": in_proc.channel,
                    "pid": in_proc.pid,
                    "thread_id": in_proc.thread_id,
                    "depth": in_proc.depth,
                    "acquired_at": in_proc.acquired_at,
                    "lock_path": str(self.lock_path),
                }

        meta = self._read_metadata()
        # Probe OS lock briefly to verify whether another process actually holds it.
        if not self.lock_path.exists():
            return {"active": False, "channel": None, "lock_path": str(self.lock_path)}
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return {"active": True, **meta, "lock_path": str(self.lock_path)}
        try:
            _acquire_os_file_lock(fd)
        except OSError:
            return {"active": True, **meta, "lock_path": str(self.lock_path)}
        else:
            try:
                _release_os_file_lock(fd)
            except OSError:
                pass
            return {"active": False, "channel": None, "lock_path": str(self.lock_path)}
        finally:
            os.close(fd)

    def _acquire_once(self, channel: AuthChannel) -> None:
        if channel not in VALID_AUTH_CHANNELS:
            raise ValueError(f"Unsupported auth channel: {channel!r}")

        cur_thread = threading.get_ident()
        with _REGISTRY_GUARD:
            existing = _PROCESS_ACTIVE_LOCKS.get(self.lock_path)
            if existing is not None:
                if existing.channel != channel:
                    raise AuthChannelConflictError(
                        f"Auth channel '{existing.channel}' is already active in pid={existing.pid}; "
                        f"cannot activate '{channel}' concurrently."
                    )
                if existing.thread_id != cur_thread:
                    raise AuthChannelConflictError(
                        f"Auth channel '{existing.channel}' is currently held by another thread "
                        f"in pid={existing.pid}."
                    )
                existing.depth += 1
                self._write_metadata(
                    {
                        "active": True,
                        "channel": existing.channel,
                        "pid": existing.pid,
                        "thread_id": existing.thread_id,
                        "depth": existing.depth,
                        "acquired_at": existing.acquired_at,
                        "lock_path": str(self.lock_path),
                    }
                )
                return

            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                _acquire_os_file_lock(fd)
            except OSError as exc:
                os.close(fd)
                meta = self._read_metadata()
                holder_channel = meta.get("channel", "unknown")
                holder_pid = meta.get("pid", "unknown")
                raise AuthChannelConflictError(
                    f"Cannot activate '{channel}': lock held by channel={holder_channel} "
                    f"(pid={holder_pid}) at {self.lock_path}"
                ) from exc

            now_iso = utc_now_iso()
            state = _ActiveChannelState(
                channel=channel,
                pid=os.getpid(),
                thread_id=cur_thread,
                fd=fd,
                depth=1,
                acquired_at=now_iso,
            )
            _PROCESS_ACTIVE_LOCKS[self.lock_path] = state
            try:
                self._write_metadata(
                    {
                        "active": True,
                        "channel": channel,
                        "pid": state.pid,
                        "thread_id": state.thread_id,
                        "depth": 1,
                        "acquired_at": now_iso,
                        "lock_path": str(self.lock_path),
                    }
                )
            except Exception:
                # Roll back OS lock if metadata creation failed.
                _PROCESS_ACTIVE_LOCKS.pop(self.lock_path, None)
                try:
                    _release_os_file_lock(fd)
                finally:
                    os.close(fd)
                raise

    def release(self, channel: AuthChannel) -> None:
        """Release one reentrancy level (and OS file lock when depth reaches 0)."""
        with _REGISTRY_GUARD:
            state = _PROCESS_ACTIVE_LOCKS.get(self.lock_path)
            if state is None:
                return
            if state.channel != channel:
                raise AuthChannelConflictError(
                    f"Cannot release '{channel}' while '{state.channel}' holds the lock"
                )
            state.depth -= 1
            if state.depth > 0:
                self._write_metadata(
                    {
                        "active": True,
                        "channel": state.channel,
                        "pid": state.pid,
                        "thread_id": state.thread_id,
                        "depth": state.depth,
                        "acquired_at": state.acquired_at,
                        "lock_path": str(self.lock_path),
                    }
                )
                return

            _PROCESS_ACTIVE_LOCKS.pop(self.lock_path, None)
            self._clear_metadata()
            try:
                _release_os_file_lock(state.fd)
            finally:
                os.close(state.fd)

    @contextmanager
    def acquire(
        self,
        channel: AuthChannel,
        *,
        timeout: float = 0.0,
        poll_interval: float = 0.05,
    ) -> Iterator[dict[str, Any]]:
        """Acquire exclusive lock for ``channel`` with optional bounded wait."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                self._acquire_once(channel)
                break
            except AuthChannelConflictError:
                if timeout <= 0.0 or time.monotonic() >= deadline:
                    raise
                time.sleep(min(poll_interval, max(0.01, deadline - time.monotonic())))

        try:
            yield self.active_status()
        finally:
            self.release(channel)


def find_chrome_executable(explicit_path: str | Path | None = None) -> Path | None:
    """Locate the user's installed Google Chrome executable (read-only)."""
    if explicit_path:
        candidate = Path(explicit_path).expanduser()
        return candidate if candidate.exists() else None

    env_path = os.environ.get("PAPERPIPE_CHROME_EXECUTABLE", "").strip()
    if env_path:
        candidate = Path(env_path).expanduser()
        return candidate if candidate.exists() else None

    sys_name = platform.system()
    candidates: list[Path] = []
    if sys_name == "Darwin":
        candidates = [
            Path(base) / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"
            for base in ("/Applications", str(Path.home() / "Applications"))
        ]
    elif sys_name == "Windows":
        for root_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(root_var, "").strip()
            if root:
                candidates.append(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe")
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

    return next((c for c in candidates if c.exists()), None)


def is_patchright_available() -> bool:
    """Return True if patchright is importable in the current Python environment."""
    return importlib.util.find_spec("patchright") is not None


_SESSION_COOKIES_FILE = ".paperpipe_session_cookies.json"
_SESSION_COOKIE_MAX_AGE_SEC = 18 * 3600
_VALID_SAME_SITE = frozenset({"Strict", "Lax", "None"})


def _read_singleton_lock_pid(lock_path: Path) -> int | None:
    """Extract holder PID from Chromium's POSIX ``SingletonLock`` symlink."""
    try:
        if lock_path.is_symlink():
            target = os.readlink(lock_path)
            parts = target.rsplit("-", 1)
            if len(parts) == 2 and parts[1].isdigit():
                return int(parts[1])
    except OSError:
        return None
    return None


def wait_for_profile_release(
    profile_dir: str | Path,
    *,
    timeout_sec: float = 8.0,
    poll_interval_sec: float = 0.2,
) -> bool:
    """Wait boundedly for a previous Chromium process to release ``profile_dir``.

    On POSIX, cleans up stale ``SingletonLock`` / ``SingletonSocket`` /
    ``SingletonCookie`` files left behind by a crashed or dead PID.
    """
    profile = Path(profile_dir).expanduser()
    singleton_lock = profile / "SingletonLock"
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        if not singleton_lock.exists() and not singleton_lock.is_symlink():
            return True
        pid = _read_singleton_lock_pid(singleton_lock)
        if pid is not None and not _is_pid_alive(pid):
            for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                try:
                    (profile / name).unlink(missing_ok=True)
                except OSError:
                    pass
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.02, poll_interval_sec))


def _sanitize_session_cookie(cookie: dict[str, Any]) -> dict[str, Any] | None:
    name = str(cookie.get("name") or "").strip()
    domain = str(cookie.get("domain") or "").strip()
    if not name or not domain or cookie.get("value") is None:
        return None
    expires = cookie.get("expires", -1)
    try:
        exp_val = float(expires) if expires is not None else -1.0
    except (TypeError, ValueError):
        exp_val = -1.0
    if exp_val > 0:
        return None
    entry: dict[str, Any] = {
        "name": name,
        "value": str(cookie["value"]),
        "domain": domain,
        "path": str(cookie.get("path") or "/"),
        "httpOnly": bool(cookie.get("httpOnly", False)),
        "secure": bool(cookie.get("secure", False)),
    }
    same_site = str(cookie.get("sameSite") or "").strip()
    if same_site in _VALID_SAME_SITE:
        entry["sameSite"] = same_site
    return entry


def save_profile_session_cookies(
    context: Any,
    profile_dir: str | Path,
    *,
    now: float | None = None,
) -> int:
    """Persist session-only cookies (e.g. CARSI/Shibboleth) across Chrome restarts."""
    try:
        raw_cookies = context.cookies()
    except Exception:
        return 0
    if not isinstance(raw_cookies, list):
        return 0
    session_cookies = [
        cleaned
        for item in raw_cookies
        if isinstance(item, dict)
        for cleaned in [_sanitize_session_cookie(item)]
        if cleaned is not None
    ]
    profile = Path(profile_dir).expanduser()
    profile.mkdir(parents=True, exist_ok=True)
    target = profile / _SESSION_COOKIES_FILE
    payload = {
        "saved_at": time.time() if now is None else float(now),
        "cookies": session_cookies,
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, target)
    return len(session_cookies)


def restore_profile_session_cookies(
    context: Any,
    profile_dir: str | Path,
    *,
    now: float | None = None,
    max_age_sec: float = _SESSION_COOKIE_MAX_AGE_SEC,
) -> int:
    """Restore recently saved session-only cookies into a persistent Chrome context."""
    target = Path(profile_dir).expanduser() / _SESSION_COOKIES_FILE
    if not target.is_file():
        return 0
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(raw, dict):
        return 0
    cur = time.time() if now is None else float(now)
    saved_at = float(raw.get("saved_at") or 0.0)
    if saved_at <= 0 or (cur - saved_at) > max_age_sec:
        return 0
    cookies = raw.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return 0
    valid = [
        cleaned
        for item in cookies
        if isinstance(item, dict)
        for cleaned in [_sanitize_session_cookie(item)]
        if cleaned is not None
    ]
    if not valid:
        return 0
    try:
        context.add_cookies(valid)
        return len(valid)
    except Exception:
        restored = 0
        for item in valid:
            try:
                context.add_cookies([item])
                restored += 1
            except Exception:
                continue
        return restored


def _enable_background_tabs(context: Any) -> None:
    """Open new headed tabs in the background so Chrome does not steal OS focus."""
    browser = getattr(context, "browser", None)
    new_browser_cdp = getattr(browser, "new_browser_cdp_session", None)
    expect_page = getattr(context, "expect_page", None)
    if not callable(new_browser_cdp) or not callable(expect_page):
        return
    try:
        cdp = new_browser_cdp()
    except Exception:
        return
    open_page = context.new_page

    def _new_background_page(*args: Any, **kwargs: Any) -> Any:
        if args or kwargs:
            return open_page(*args, **kwargs)
        try:
            with expect_page() as created:
                cdp.send("Target.createTarget", {"url": "about:blank", "background": True})
            return created.value
        except Exception:
            return open_page()

    context.new_page = _new_background_page


class AttachedContextProxy:
    """Non-destructive wrapper over an already-running user browser connected via CDP.

    Guarantees three invariants:
    1. Only tabs created by this proxy (and their popups) are visible or closed.
    2. Never writes or injects cookies into the user's running browser.
    3. Teardown closes only owned tabs and resets ``Browser.setDownloadBehavior``
       without closing the user's browser window.
    """

    def __init__(self, context: Any, browser: Any) -> None:
        self._context = context
        self._browser = browser
        self._owned: list[Any] = []
        self._wrapped_listeners: dict[Any, Any] = {}
        self._page_tracker = self._track_popup
        try:
            context.on("page", self._page_tracker)
        except Exception:
            pass

    @property
    def browser(self) -> Any:
        return self._browser

    @property
    def pages(self) -> list[Any]:
        return [p for p in list(self._owned) if not self._is_closed(p)]

    @staticmethod
    def _is_closed(page: Any) -> bool:
        try:
            return bool(page.is_closed())
        except Exception:
            return False

    def _track_popup(self, page: Any) -> None:
        if page in self._owned:
            return
        try:
            opener = page.opener()
        except Exception:
            opener = None
        if opener is not None and opener in self._owned:
            self._owned.append(page)

    def new_page(self, *args: Any, **kwargs: Any) -> Any:
        page = self._context.new_page(*args, **kwargs)
        if page not in self._owned:
            self._owned.append(page)
        return page

    def cookies(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return self._context.cookies(*args, **kwargs)

    def add_cookies(self, _cookies: list[dict[str, Any]]) -> None:
        """No-op: never mutate cookies inside an attached user browser."""
        return None

    def new_cdp_session(self, page: Any) -> Any:
        return self._context.new_cdp_session(page)

    def on(self, event: str, handler: Any) -> Any:
        if event != "page":
            return self._context.on(event, handler)

        def _own_only(page: Any) -> None:
            self._track_popup(page)
            if page in self._owned:
                handler(page)

        self._wrapped_listeners[handler] = _own_only
        return self._context.on(event, _own_only)

    def remove_listener(self, event: str, handler: Any) -> Any:
        target = self._wrapped_listeners.pop(handler, handler) if event == "page" else handler
        rm = getattr(self._context, "remove_listener", None)
        if callable(rm):
            return rm(event, target)
        return None

    @property
    def request(self) -> Any:
        return getattr(self._context, "request", None)

    def close_owned_tabs(self) -> None:
        rm = getattr(self._context, "remove_listener", None)
        if callable(rm):
            try:
                rm("page", self._page_tracker)
            except Exception:
                pass
        for page in list(self._owned):
            try:
                if not self._is_closed(page):
                    page.close()
            except Exception:
                pass
        self._owned.clear()
        new_browser_cdp = getattr(self._browser, "new_browser_cdp_session", None)
        if callable(new_browser_cdp):
            try:
                new_browser_cdp().send("Browser.setDownloadBehavior", {"behavior": "default"})
            except Exception:
                pass


def default_warm_browser_dirs() -> list[tuple[str, Path]]:
    """Return candidate everyday Chromium user-data dirs (ego-lite first, then Chrome)."""
    candidates: list[tuple[str, Path]] = []
    env_ego = os.environ.get("PAPERPIPE_EGO_USER_DATA_DIR", "").strip()
    if env_ego:
        candidates.append(("ego-lite", Path(env_ego).expanduser()))
    env_chrome = os.environ.get("PAPERPIPE_CHROME_USER_DATA_DIR", "").strip()
    if env_chrome:
        candidates.append(("chrome", Path(env_chrome).expanduser()))

    home = Path.home()
    if sys.platform == "darwin":
        app_support = home / "Library" / "Application Support"
        candidates.extend(
            [
                ("ego-lite", app_support / "Citro Labs" / "ego lite"),
                ("chrome", app_support / "Google" / "Chrome"),
            ]
        )
    elif os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home)))
        candidates.extend(
            [
                ("ego-lite", local_app / "Citro Labs" / "ego lite" / "User Data"),
                ("chrome", local_app / "Google" / "Chrome" / "User Data"),
                ("edge", local_app / "Microsoft" / "Edge" / "User Data"),
            ]
        )
    else:
        cfg_root = home / ".config"
        candidates.extend(
            [
                ("ego-lite", cfg_root / "Citro Labs" / "ego lite"),
                ("chrome", cfg_root / "google-chrome"),
                ("chromium", cfg_root / "chromium"),
            ]
        )
    deduped: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for label, path in candidates:
        if path not in seen:
            seen.add(path)
            deduped.append((label, path))
    return deduped


def read_devtools_active_port(
    user_data_dir: str | Path,
    *,
    check_reachable: bool = True,
    timeout_sec: float = 0.25,
) -> str | None:
    """Parse Chromium's ``DevToolsActivePort`` into a ``ws://127.0.0.1:<port><path>`` URL.

    Enabled when the user turns on remote debugging once at
    ``chrome://inspect/#remote-debugging`` (adapted from MIT PaperSearch-v0.6.1/school).
    """
    port_file = Path(user_data_dir).expanduser() / "DevToolsActivePort"
    try:
        lines = port_file.read_text(encoding="utf-8", errors="ignore").split()
    except OSError:
        return None
    if len(lines) < 2 or not lines[0].isdigit() or not lines[1].startswith("/devtools/"):
        return None
    port = int(lines[0])
    if not (1 <= port <= 65535):
        return None
    if check_reachable:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=max(0.05, timeout_sec)):
                pass
        except OSError:
            return None
    return f"ws://127.0.0.1:{port}{lines[1]}"


def discover_warm_browser_cdp_url(
    *,
    candidates: list[tuple[str, Path]] | None = None,
    check_reachable: bool = True,
) -> tuple[str, str] | None:
    """Auto-discover a running user browser with remote debugging enabled."""
    for label, directory in (candidates if candidates is not None else default_warm_browser_dirs()):
        ws_url = read_devtools_active_port(directory, check_reachable=check_reachable)
        if ws_url:
            return label, ws_url
    return None


class IsolatedBrowserPool:
    """Manages physically isolated Patchright+Chrome persistent contexts per channel.

    Supports three modes under ``ExclusiveAuthChannelLock``:
    - Dedicated persistent Chrome profiles (with session-cookie survival across restarts,
      bounded profile-release waits, and non-focus-stealing background tabs);
    - Non-destructive CDP attach to a running warm user browser via explicit ``cdp_url``
      / ``PAPERPIPE_BROWSER_CDP_URL`` or automatic ``DevToolsActivePort`` discovery;
    - Reentrant batch ``shared_session(channel)`` so multi-paper downloads reuse a single
      live Chromium window without restarting Chrome between papers.
    """

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        carsi_profile_dir: str | Path | None = None,
        webvpn_profile_dir: str | Path | None = None,
        lock_path: str | Path | None = None,
        lock: ExclusiveAuthChannelLock | None = None,
        headless: bool | None = None,
        timeout_sec: int | None = None,
        chrome_executable: str | Path | None = None,
        cdp_url: str | None = None,
        auto_discover_cdp: bool | None = None,
    ) -> None:
        raw_carsi = carsi_profile_dir or (config.carsi_profile_dir if config else None)
        raw_webvpn = webvpn_profile_dir or (config.webvpn_profile_dir if config else None)
        if not raw_carsi or not raw_webvpn:
            raise ProfileIsolationError(
                "Both carsi_profile_dir and webvpn_profile_dir are required for browser isolation."
            )

        self.carsi_profile_dir, self.webvpn_profile_dir = validate_isolated_profiles(
            raw_carsi, raw_webvpn
        )
        resolved_lock_path = lock_path or (
            config.auth_channel_lock_path
            if config is not None
            else self.carsi_profile_dir.parent / ".auth_channel.lock"
        )
        self.lock = lock or ExclusiveAuthChannelLock(resolved_lock_path)
        self.headless = config.browser_headless if (headless is None and config is not None) else (
            True if headless is None else headless
        )
        self.timeout_sec = (
            config.browser_timeout_sec if (timeout_sec is None and config is not None) else (
                90 if timeout_sec is None else timeout_sec
            )
        )
        self.chrome_executable = chrome_executable
        env_cdp = os.environ.get("PAPERPIPE_BROWSER_CDP_URL", "").strip()
        self.cdp_url = (cdp_url if cdp_url is not None else env_cdp).strip()
        if auto_discover_cdp is None:
            env_auto = os.environ.get("PAPERPIPE_AUTO_ATTACH_BROWSER", "1").strip().lower()
            self.auto_discover_cdp = (
                env_auto not in ("0", "false", "no") and not os.environ.get("PYTEST_CURRENT_TEST")
            )
        else:
            self.auto_discover_cdp = bool(auto_discover_cdp)
        # Maps channel -> (pw, context, is_attached, profile_dir, effective_headless)
        self._active_contexts: dict[str, tuple[Any, Any, bool, Path, bool]] = {}
        self._shared_depth: dict[str, int] = {}
        self._batch_depth: dict[str, int] = {}

    def get_profile_dir(self, channel: Literal["carsi", "webvpn"]) -> Path:
        if channel == "carsi":
            return self.carsi_profile_dir
        if channel == "webvpn":
            return self.webvpn_profile_dir
        raise ValueError(f"IsolatedBrowserPool only manages 'carsi' or 'webvpn', got {channel!r}")

    def resolve_cdp_url(self) -> tuple[str, str] | None:
        """Resolve an explicit or auto-discovered warm browser CDP endpoint."""
        if self.cdp_url:
            return ("configured", self.cdp_url)
        if self.auto_discover_cdp:
            return discover_warm_browser_cdp_url()
        return None

    def has_warm_profile(self, channel: Literal["carsi", "webvpn"]) -> bool:
        """Return True if a warm CDP browser or initialized persistent profile exists."""
        if channel in self._active_contexts:
            return True
        if self.resolve_cdp_url() is not None:
            return True
        profile = self.get_profile_dir(channel)
        return any(
            (profile / rel).is_file()
            for rel in (
                _SESSION_COOKIES_FILE,
                Path("Default") / "Cookies",
                Path("Default") / "Network" / "Cookies",
            )
        )

    def is_cdp_attached(self, channel: Literal["carsi", "webvpn"]) -> bool:
        entry = self._active_contexts.get(channel)
        return bool(entry[2]) if entry is not None else (self.resolve_cdp_url() is not None)

    def active_channel_status(self) -> dict[str, Any]:
        return self.lock.active_status()

    def launch_persistent(
        self,
        channel: Literal["carsi", "webvpn"],
        *,
        headless: bool | None = None,
        proxy: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> tuple[Any, Any]:
        """Launch an isolated persistent Patchright+Chrome context (or attach via CDP) under lock."""
        validate_isolated_profiles(self.carsi_profile_dir, self.webvpn_profile_dir)
        profile_dir = self.get_profile_dir(channel)
        profile_dir.mkdir(parents=True, exist_ok=True)

        self.lock._acquire_once(channel)
        pw = None
        try:
            from patchright.sync_api import sync_playwright

            pw = sync_playwright().start()

            cdp_resolved = self.resolve_cdp_url()
            if cdp_resolved is not None:
                _, endpoint = cdp_resolved
                try:
                    browser = pw.chromium.connect_over_cdp(endpoint)
                    raw_ctx = browser.contexts[0] if browser.contexts else browser.new_context()
                    wrapped = AttachedContextProxy(raw_ctx, browser)
                    page = wrapped.new_page()
                    self._active_contexts[channel] = (pw, wrapped, True, profile_dir, False)
                    return wrapped, page
                except Exception:
                    if self.cdp_url:
                        raise
                    # Auto-discovered DevToolsActivePort may have gone stale; fall back cleanly.

            wait_for_profile_release(profile_dir)
            effective_headless = self.headless if headless is None else headless
            switches = list(
                dict.fromkeys(
                    [
                        *(args or []),
                        "--disable-features=CrossOriginOpenerPolicy",
                        "--test-type",
                    ]
                )
            )
            if channel == "webvpn" and proxy is None and "--no-proxy-server" not in switches:
                switches.append("--no-proxy-server")

            launch_opts: dict[str, Any] = {
                "headless": effective_headless,
                "args": switches,
                "chromium_sandbox": sys.platform != "linux",
            }
            exe = find_chrome_executable(self.chrome_executable)
            if exe is not None:
                launch_opts["executable_path"] = str(exe)
            else:
                launch_opts["channel"] = "chrome"
            if proxy is not None:
                launch_opts["proxy"] = proxy
            if not effective_headless:
                launch_opts["no_viewport"] = True

            try:
                context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_opts)
            except Exception:
                if sys.platform == "win32" and launch_opts.get("channel") != "msedge":
                    fallback_opts = {k: v for k, v in launch_opts.items() if k != "executable_path"}
                    fallback_opts["channel"] = "msedge"
                    context = pw.chromium.launch_persistent_context(str(profile_dir), **fallback_opts)
                else:
                    raise
            restore_profile_session_cookies(context, profile_dir)
            if not effective_headless:
                _enable_background_tabs(context)
            page = context.pages[0] if context.pages else context.new_page()
            self._active_contexts[channel] = (pw, context, False, profile_dir, effective_headless)
            return context, page
        except Exception:
            if pw is not None:
                try:
                    pw.stop()
                except Exception:
                    pass
            self.lock.release(channel)
            raise

    def close_channel(self, channel: Literal["carsi", "webvpn"]) -> None:
        entry = self._active_contexts.pop(channel, None)
        if entry is not None:
            pw, context, is_attached, profile_dir, _ = entry
            if is_attached:
                try:
                    context.close_owned_tabs()
                except Exception:
                    pass
            else:
                try:
                    save_profile_session_cookies(context, profile_dir)
                except Exception:
                    pass
                try:
                    context.close()
                except Exception:
                    pass
            try:
                pw.stop()
            except Exception:
                pass
        self.lock.release(channel)

    @contextmanager
    def shared_session(
        self,
        channel: Literal["carsi", "webvpn"],
        *,
        headless: bool | None = None,
        proxy: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> Iterator[tuple[Any, Any]]:
        """Keep one live browser context open across a batch of downloads.

        Nested ``open_channel_context(channel)`` calls reuse this live context and
        only create/close a fresh temporary tab per paper.
        """
        depth = self._shared_depth.get(channel, 0)
        if depth > 0 and channel in self._active_contexts:
            self._shared_depth[channel] = depth + 1
            context = self._active_contexts[channel][1]
            tab = context.new_page()
            try:
                yield context, tab
            finally:
                try:
                    if not tab.is_closed():
                        tab.close()
                except Exception:
                    pass
                self._shared_depth[channel] = max(0, self._shared_depth.get(channel, 1) - 1)
            return

        context, page = self.launch_persistent(
            channel,
            headless=headless,
            proxy=proxy,
            args=args,
        )
        self._shared_depth[channel] = 1
        try:
            yield context, page
        finally:
            self._shared_depth[channel] = 0
            self.close_channel(channel)

    @contextmanager
    def batch_session(self, channel: Literal["carsi", "webvpn"]) -> Iterator[None]:
        """Lazily keep a single browser context alive across a batch of downloads.

        Unlike ``shared_session``, this does NOT launch Chromium upfront — if all
        items succeed via OA HTTP, zero browsers are opened. Once the first
        ``open_channel_context(channel)`` launches Chromium, subsequent calls reuse
        that live context (opening/closing only temporary tabs) until exit.
        """
        self._batch_depth[channel] = self._batch_depth.get(channel, 0) + 1
        try:
            yield
        finally:
            remaining = max(0, self._batch_depth.get(channel, 1) - 1)
            self._batch_depth[channel] = remaining
            if remaining == 0 and self._shared_depth.get(channel, 0) == 0 and channel in self._active_contexts:
                self.close_channel(channel)

    @contextmanager
    def open_channel_context(
        self,
        channel: Literal["carsi", "webvpn"],
        *,
        headless: bool | None = None,
        proxy: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> Iterator[tuple[Any, Any]]:
        """Context manager wrapping ``launch_persistent`` (or reusing an active ``shared_session`` / ``batch_session``)."""
        keep_open = self._shared_depth.get(channel, 0) > 0 or self._batch_depth.get(channel, 0) > 0
        if keep_open and channel in self._active_contexts:
            entry = self._active_contexts[channel]
            _, context, is_attached, _, active_headless = entry
            # Reuse the live shared context whenever it's CDP-attached or already headed, or matches requested mode.
            if is_attached or (not active_headless) or headless in (None, active_headless):
                tab = context.new_page()
                try:
                    yield context, tab
                finally:
                    try:
                        if not tab.is_closed():
                            tab.close()
                    except Exception:
                        pass
                return

        context, page = self.launch_persistent(
            channel,
            headless=headless,
            proxy=proxy,
            args=args,
        )
        try:
            yield context, page
        finally:
            if not keep_open:
                self.close_channel(channel)


class JsonCookieStore:
    """Atomic JSON cookie persistence shared across CARSI, WebVPN, and EZProxy."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()

    @staticmethod
    def _normalize_cookie(cookie: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(cookie)
        expires = normalized.get("expires", 0)
        try:
            exp_val = float(expires) if expires is not None else 0.0
        except (TypeError, ValueError):
            exp_val = 0.0
        normalized["expires"] = 0 if exp_val < 0 else exp_val
        return normalized

    @staticmethod
    def _is_valid(cookie: dict[str, Any], now: float) -> bool:
        if not cookie.get("name") or cookie.get("value") is None:
            return False
        expires = cookie.get("expires", 0)
        if not expires or expires == 0:
            return True
        return float(expires) > now

    def load(self, *, now: float | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(raw, list):
            return []
        cur_time = time.time() if now is None else now
        normalized = [self._normalize_cookie(c) for c in raw if isinstance(c, dict)]
        return [c for c in normalized if self._is_valid(c, cur_time)]

    def save(self, cookies: list[dict[str, Any]], *, now: float | None = None) -> list[dict[str, Any]]:
        cur_time = time.time() if now is None else now
        valid = [
            norm
            for cookie in cookies
            if isinstance(cookie, dict)
            for norm in [self._normalize_cookie(cookie)]
            if self._is_valid(norm, cur_time)
        ]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(valid, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, self.path)
        return valid

    def to_httpx_cookies(self, *, now: float | None = None) -> httpx.Cookies:
        jar = httpx.Cookies()
        for c in self.load(now=now):
            domain = str(c.get("domain") or "").strip()
            path = str(c.get("path") or "/")
            jar.set(str(c["name"]), str(c["value"]), domain=domain, path=path)
        return jar

    def apply_to_client(self, client: httpx.Client, *, now: float | None = None) -> int:
        cookies = self.load(now=now)
        for c in cookies:
            domain = str(c.get("domain") or "").strip()
            path = str(c.get("path") or "/")
            client.cookies.set(str(c["name"]), str(c["value"]), domain=domain, path=path)
        return len(cookies)

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = [
    "AttachedContextProxy",
    "AuthChannel",
    "AuthChannelConflictError",
    "ExclusiveAuthChannelLock",
    "IsolatedBrowserPool",
    "JsonCookieStore",
    "ProfileIsolationError",
    "VALID_AUTH_CHANNELS",
    "default_warm_browser_dirs",
    "discover_warm_browser_cdp_url",
    "find_chrome_executable",
    "is_patchright_available",
    "read_devtools_active_port",
    "restore_profile_session_cookies",
    "save_profile_session_cookies",
    "validate_isolated_profiles",
    "wait_for_profile_release",
]

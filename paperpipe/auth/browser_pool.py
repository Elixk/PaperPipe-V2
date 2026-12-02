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


class IsolatedBrowserPool:
    """Manages physically isolated Patchright+Chrome persistent contexts per channel."""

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
        self._active_contexts: dict[str, tuple[Any, Any]] = {}

    def get_profile_dir(self, channel: Literal["carsi", "webvpn"]) -> Path:
        if channel == "carsi":
            return self.carsi_profile_dir
        if channel == "webvpn":
            return self.webvpn_profile_dir
        raise ValueError(f"IsolatedBrowserPool only manages 'carsi' or 'webvpn', got {channel!r}")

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
        """Launch an isolated persistent Patchright+Chrome context under the channel lock."""
        validate_isolated_profiles(self.carsi_profile_dir, self.webvpn_profile_dir)
        profile_dir = self.get_profile_dir(channel)
        profile_dir.mkdir(parents=True, exist_ok=True)

        self.lock._acquire_once(channel)
        pw = None
        try:
            from patchright.sync_api import sync_playwright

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

            pw = sync_playwright().start()
            context = pw.chromium.launch_persistent_context(str(profile_dir), **launch_opts)
            page = context.pages[0] if context.pages else context.new_page()
            self._active_contexts[channel] = (pw, context)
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
            pw, context = entry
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
    def open_channel_context(
        self,
        channel: Literal["carsi", "webvpn"],
        *,
        headless: bool | None = None,
        proxy: dict[str, str] | None = None,
        args: list[str] | None = None,
    ) -> Iterator[tuple[Any, Any]]:
        """Context manager wrapping ``launch_persistent`` and guaranteed cleanup."""
        context, page = self.launch_persistent(
            channel,
            headless=headless,
            proxy=proxy,
            args=args,
        )
        try:
            yield context, page
        finally:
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
    "AuthChannel",
    "AuthChannelConflictError",
    "ExclusiveAuthChannelLock",
    "IsolatedBrowserPool",
    "JsonCookieStore",
    "ProfileIsolationError",
    "VALID_AUTH_CHANNELS",
    "find_chrome_executable",
    "is_patchright_available",
    "validate_isolated_profiles",
]

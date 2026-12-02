"""University WebVPN engine (147-school directory + GXU vpn.gxu.edu.cn + WRDVPN AES-128-CFB).

Adapted from MIT-licensed scansci-pdf-v1.21.0 (schools.py + instsci.py), rewritten
to use ``cryptography`` (AES-128-CFB), ``httpx``, and ``ExclusiveAuthChannelLock("webvpn")``.
"""

from __future__ import annotations

import json
import re
import ssl
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:
    import truststore as _truststore
except ImportError:  # pragma: no cover
    _truststore = None  # type: ignore[assignment]

try:
    from cryptography.hazmat.decrepit.ciphers import modes as _cfb_modes
except ImportError:  # pragma: no cover - older cryptography fallback
    from cryptography.hazmat.primitives.ciphers import modes as _cfb_modes

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import AuthChallengeTask, safe_path_token

from .browser_pool import (
    ExclusiveAuthChannelLock,
    IsolatedBrowserPool,
    JsonCookieStore,
)


def create_os_trust_ssl_context() -> ssl.SSLContext:
    """Create a TLS context backed by the OS native CA trust store when available.

    Fixes verification errors on university WebVPN gateways (e.g. ``vpn.gxu.edu.cn``)
    whose intermediate CA chain is trusted by macOS/Windows system stores rather than
    bundled certifi alone, without ever disabling TLS certificate verification.
    """
    if _truststore is not None:
        try:
            return _truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        except Exception:
            pass
    return ssl.create_default_context()

WEBVPN_DEFAULT_KEY = b"wrdvpnisthebest!"
WEBVPN_DEFAULT_IV = b"wrdvpnisthebest!"

_WEBVPN_DATA_PATH = Path(__file__).resolve().parent / "data" / "webvpn.json"
_VPN_PATH_RE = re.compile(
    r"^/(?P<scheme>[a-z][a-z0-9+.-]*?)(?:-(?P<port>\d+))?/(?P<token>[^/?#]+)(?P<rest>.*)$",
    re.I,
)
_HEX_CIPHER_RE = re.compile(r"^[0-9a-fA-F]{34,}$")


@dataclass(frozen=True)
class WebVPNSchool:
    """Single university WebVPN gateway entry from ``webvpn.json``."""

    name: str
    province: str
    host: str
    english_name: str = ""
    school_type: str = "webvpn"
    gateway: str = ""
    login_url: str = ""
    requires_sms_2fa: bool = False
    crypto_key: bytes = WEBVPN_DEFAULT_KEY
    crypto_iv: bytes = WEBVPN_DEFAULT_IV
    note: str = ""

    @property
    def base_url(self) -> str:
        if not self.host:
            return ""
        if self.host.startswith(("http://", "https://")):
            return self.host.rstrip("/")
        return f"https://{self.host.rstrip('/')}"

    @property
    def has_host(self) -> bool:
        return bool(self.host)


def _to_bytes(val: bytes | str) -> bytes:
    return val.encode("utf-8") if isinstance(val, str) else bytes(val)


def _normalize_base(base_url: str) -> str:
    clean = str(base_url or "").strip().rstrip("/")
    if not clean:
        raise ValueError("WebVPN base URL cannot be empty")
    if not clean.startswith(("http://", "https://")):
        clean = f"https://{clean}"
    return clean


def encrypt_webvpn_url(
    url: str,
    webvpn_base: str,
    *,
    key: bytes | str = WEBVPN_DEFAULT_KEY,
    iv: bytes | str = WEBVPN_DEFAULT_IV,
    mode: Literal["wrdvpn", "plain"] = "wrdvpn",
) -> str:
    """Rewrite a publisher URL for WRDVPN (AES-128-CFB) or plain gateway concatenation."""
    base = _normalize_base(webvpn_base)
    parsed = urlparse(str(url or "").strip())
    if not parsed.hostname:
        return url

    base_host = (urlparse(base).hostname or "").lower()
    if (parsed.hostname or "").lower() == base_host and _VPN_PATH_RE.match(parsed.path or ""):
        return str(url)

    scheme = (parsed.scheme or "https").lower()
    scheme_part = f"{scheme}-{parsed.port}" if parsed.port else scheme
    hostname = parsed.hostname

    if mode == "plain":
        token = hostname
    else:
        key_bytes = _to_bytes(key)
        iv_bytes = _to_bytes(iv)
        cipher = Cipher(algorithms.AES(key_bytes), _cfb_modes.CFB(iv_bytes))
        encryptor = cipher.encryptor()
        encrypted = encryptor.update(hostname.encode("utf-8")) + encryptor.finalize()
        token = iv_bytes.hex() + encrypted.hex()

    rewritten = f"{base}/{scheme_part}/{token}{parsed.path or ''}"
    if parsed.query:
        rewritten += f"?{parsed.query}"
    if parsed.fragment:
        rewritten += f"#{parsed.fragment}"
    return rewritten


def decrypt_webvpn_url(
    vpn_url: str,
    *,
    key: bytes | str = WEBVPN_DEFAULT_KEY,
    webvpn_base: str = "",
) -> str:
    """Restore an original target URL from a WRDVPN AES-128-CFB or plain gateway URL."""
    parsed = urlparse(str(vpn_url or "").strip())
    path = parsed.path or ""
    if webvpn_base:
        base_path = (urlparse(_normalize_base(webvpn_base)).path or "").rstrip("/")
        if base_path and path.startswith(base_path):
            path = path[len(base_path) :]

    match = _VPN_PATH_RE.match(path)
    if not match:
        raise ValueError(f"Not a recognized WebVPN path: {vpn_url!r}")

    scheme = match.group("scheme").lower()
    port = match.group("port")
    token = match.group("token")
    rest = match.group("rest") or ""

    if _HEX_CIPHER_RE.fullmatch(token):
        iv_bytes = bytes.fromhex(token[:32])
        ciphertext = bytes.fromhex(token[32:])
        key_bytes = _to_bytes(key)
        cipher = Cipher(algorithms.AES(key_bytes), _cfb_modes.CFB(iv_bytes))
        decryptor = cipher.decryptor()
        hostname = (decryptor.update(ciphertext) + decryptor.finalize()).decode("utf-8")
    else:
        hostname = token

    netloc = f"{hostname}:{port}" if port else hostname
    return urlunparse((scheme, netloc, rest, "", parsed.query, parsed.fragment))


@lru_cache(maxsize=4)
def load_webvpn_directory(
    path: Path = _WEBVPN_DATA_PATH,
    *,
    include_empty_host: bool = True,
) -> tuple[WebVPNSchool, ...]:
    """Load all 147 universities from ``paperpipe/auth/data/webvpn.json``."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    schools: list[WebVPNSchool] = []
    for province, entries in raw.items():
        if not isinstance(entries, dict):
            continue
        for name, info in entries.items():
            if not isinstance(info, dict):
                continue
            host = str(info.get("host") or "").strip()
            if not host and not include_empty_host:
                continue
            key_str = str(info.get("crypto_key") or "")
            iv_str = str(info.get("crypto_iv") or "")
            key_bytes = key_str.encode("utf-8") if key_str else WEBVPN_DEFAULT_KEY
            iv_bytes = iv_str.encode("utf-8") if iv_str else key_bytes
            schools.append(
                WebVPNSchool(
                    name=str(name),
                    province=str(province),
                    host=host,
                    english_name=str(info.get("english_name") or ""),
                    school_type=str(info.get("type") or "webvpn"),
                    gateway=str(info.get("gateway") or ""),
                    login_url=str(info.get("login_url") or (f"https://{host}" if host else "")),
                    requires_sms_2fa=bool(info.get("requires_sms_2fa", False)),
                    crypto_key=key_bytes,
                    crypto_iv=iv_bytes,
                    note=str(info.get("note") or ""),
                )
            )
    return tuple(schools)


def search_webvpn_schools(
    query: str,
    *,
    path: Path = _WEBVPN_DATA_PATH,
) -> list[WebVPNSchool]:
    q = str(query or "").strip().lower()
    if not q:
        return list(load_webvpn_directory(path))
    hits: list[WebVPNSchool] = []
    for s in load_webvpn_directory(path):
        if (
            q in s.name.lower()
            or q in s.english_name.lower()
            or q in s.host.lower()
            or q in s.province.lower()
        ):
            hits.append(s)
    return hits


def get_webvpn_school(query: str, *, path: Path = _WEBVPN_DATA_PATH) -> WebVPNSchool:
    """Resolve one school by exact name, english name, host, or unique/shortest substring."""
    q = str(query or "").strip()
    if not q:
        raise ValueError("School query cannot be empty")
    schools = load_webvpn_directory(path)
    q_low = q.lower()
    for s in schools:
        if q_low in (s.name.lower(), s.english_name.lower(), s.host.lower()):
            return s
    partial = [
        s
        for s in schools
        if q_low in s.name.lower()
        or (s.english_name and q_low in s.english_name.lower())
        or (s.host and q_low in s.host.lower())
    ]
    if partial:
        partial.sort(key=lambda s: (len(s.name), s.name))
        return partial[0]
    raise ValueError(f"WebVPN school not found: {query!r}")


def _looks_like_webvpn_login(url: str, body: str = "") -> bool:
    lower_url = (url or "").lower()
    if any(tok in lower_url for tok in ("/login", "/cas", "/auth", "2fa", "sms", "/idp/")):
        return True
    lower_body = (body or "")[:8000].lower()
    return any(tok in lower_body for tok in ("短信验证码", "动态验证码", "统一身份认证", 'type="password"'))


class WebVPNClient:
    """University WebVPN client with WRDVPN AES-128-CFB, SMS 2FA cookie reuse, and lock guard."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        school: str | WebVPNSchool | None = None,
        db: PaperPipeDB | None = None,
        lock: ExclusiveAuthChannelLock | None = None,
        pool: IsolatedBrowserPool | None = None,
        cookie_path: str | Path | None = None,
        webvpn_json_path: Path = _WEBVPN_DATA_PATH,
    ) -> None:
        self.config = config
        self.db = db
        self.webvpn_json_path = Path(webvpn_json_path)
        self._schools = load_webvpn_directory(self.webvpn_json_path)
        self.school = self._resolve_school(school)

        if lock is not None:
            self.lock = lock
        elif config is not None:
            self.lock = ExclusiveAuthChannelLock(config.auth_channel_lock_path)
        else:
            raise ValueError("Either config or lock must be provided to WebVPNClient")

        self.pool = pool
        if cookie_path is not None:
            self._cookie_path = Path(cookie_path).expanduser()
        elif config is not None:
            token = safe_path_token(self.school.host or self.school.name or "webvpn")
            self._cookie_path = config.cookies_dir / "webvpn" / f"{token}.json"
        else:
            raise ValueError("Either config or cookie_path must be provided to WebVPNClient")

    def _resolve_school(self, school: str | WebVPNSchool | None) -> WebVPNSchool:
        if isinstance(school, WebVPNSchool):
            return school
        candidates = [
            school,
            self.config.institution.webvpn_host if self.config else "",
            self.config.institution.name if self.config else "",
            "广西大学",
        ]
        for candidate in candidates:
            if candidate and candidate.strip():
                try:
                    return get_webvpn_school(candidate.strip(), path=self.webvpn_json_path)
                except ValueError:
                    continue
        raise ValueError("Unable to resolve WebVPN school from configuration")

    def list_schools(self, *, include_empty_host: bool = True) -> list[WebVPNSchool]:
        if include_empty_host:
            return list(self._schools)
        return [s for s in self._schools if s.has_host]

    def search_schools(self, query: str) -> list[WebVPNSchool]:
        return search_webvpn_schools(query, path=self.webvpn_json_path)

    def get_school(self, query: str) -> WebVPNSchool:
        return get_webvpn_school(query, path=self.webvpn_json_path)

    def encrypt_url(
        self,
        url: str,
        *,
        mode: Literal["wrdvpn", "plain"] = "wrdvpn",
    ) -> str:
        if not self.school.base_url:
            raise ValueError(f"School '{self.school.name}' has no configured WebVPN host")
        return encrypt_webvpn_url(
            url,
            self.school.base_url,
            key=self.school.crypto_key,
            iv=self.school.crypto_iv,
            mode=mode,
        )

    def decrypt_url(self, vpn_url: str) -> str:
        return decrypt_webvpn_url(
            vpn_url,
            key=self.school.crypto_key,
            webvpn_base=self.school.base_url,
        )

    convert_url = encrypt_url
    restore_url = decrypt_url

    @property
    def cookie_path(self) -> Path:
        return self._cookie_path

    def _cookie_store(self) -> JsonCookieStore:
        return JsonCookieStore(self._cookie_path)

    def save_session_cookies(
        self,
        cookies: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Persist WebVPN session cookies (e.g., ``wengine_vpn_ticket*`` after SMS 2FA)."""
        return self._cookie_store().save(cookies, now=now)

    def load_session_cookies(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Load persisted non-expired WebVPN cookies for session reuse."""
        return self._cookie_store().load(now=now)

    def has_gateway_ticket(self, cookies: list[dict[str, Any]] | None = None) -> bool:
        items = self.load_session_cookies() if cookies is None else cookies
        vpn_host = (self.school.host or "").lower()
        for cookie in items:
            name = str(cookie.get("name") or "").lower()
            domain = str(cookie.get("domain") or "").lower().lstrip(".")
            if name.startswith("wengine_vpn_ticket") or "vpn_ticket" in name:
                return True
            if vpn_host and (domain == vpn_host or vpn_host.endswith(f".{domain}")):
                return True
        return False

    def is_session_valid(
        self,
        *,
        client: httpx.Client | None = None,
        verify_remote: bool = False,
        test_url: str = "https://www.nature.com",
        now: float | None = None,
    ) -> bool:
        """Check whether persisted WebVPN cookies exist (and optionally probe gateway)."""
        store = self._cookie_store()
        cookies = store.load(now=now)
        if not cookies or not self.has_gateway_ticket(cookies):
            return False
        if client is None and not verify_remote:
            return True

        proxied = self.encrypt_url(test_url)
        own_client = client is None
        http = client if client is not None else httpx.Client(
            trust_env=False,
            follow_redirects=True,
            verify=create_os_trust_ssl_context(),
            timeout=15.0,
        )
        try:
            store.apply_to_client(http, now=now)
            with self.lock.acquire("webvpn"):
                resp = http.get(proxied)
            body = resp.text[:8000] if resp.text else ""
            if resp.status_code >= 400 or _looks_like_webvpn_login(str(resp.url), body):
                return False
            return True
        except httpx.HTTPError:
            return False
        finally:
            if own_client:
                http.close()

    def acquire_channel(self, *, timeout: float = 0.0):
        """Context manager acquiring ``ExclusiveAuthChannelLock('webvpn')``."""
        return self.lock.acquire("webvpn", timeout=timeout)

    def interactive_login(self, *, timeout_sec: int = 120) -> bool:
        """Open the school's WebVPN in its own browser profile; verify the saved session."""
        import time

        if self.pool is None:
            return False
        url = self.school.login_url or self.school.base_url
        with self.pool.open_channel_context("webvpn", headless=False) as (context, page):
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            deadline = time.monotonic() + max(5, timeout_sec)
            while time.monotonic() < deadline:
                cookies = context.cookies()
                if self.has_gateway_ticket(cookies) and not _looks_like_webvpn_login(page.url):
                    self.save_session_cookies(cookies)
                    break
                time.sleep(2)
            else:
                return False
        return self.is_session_valid(verify_remote=True)

    def request_sms_2fa_challenge(
        self,
        *,
        identifier: str = "",
        publisher: str = "",
        reason: str = "",
    ) -> AuthChallengeTask:
        """Queue a human-takeover task for SMS 2FA sign-in on WebVPN."""
        task = AuthChallengeTask(
            task_id=f"webvpn_{safe_path_token(self.school.host or 'gxu')}_{uuid4().hex[:8]}",
            channel="webvpn",
            institution=self.school.name,
            publisher=publisher,
            identifier=identifier,
            reason=reason or f"{self.school.name} WebVPN requires human SMS 2FA sign-in.",
            action_url=self.school.login_url or self.school.base_url,
            status="pending",
        )
        if self.db is not None:
            self.db.upsert_auth_task(task)
        return task

    def fetch(
        self,
        url: str,
        *,
        client: httpx.Client | None = None,
        mode: Literal["wrdvpn", "plain"] = "wrdvpn",
        method: str = "GET",
        timeout: float = 30.0,
    ) -> httpx.Response:
        """Fetch ``url`` through WebVPN under ``ExclusiveAuthChannelLock('webvpn')``."""
        proxied = self.encrypt_url(url, mode=mode)
        store = self._cookie_store()
        own_client = client is None
        http = client if client is not None else httpx.Client(
            trust_env=False,
            follow_redirects=True,
            timeout=timeout,
            verify=create_os_trust_ssl_context(),
        )
        try:
            store.apply_to_client(http)
            with self.lock.acquire("webvpn"):
                return http.request(method, proxied)
        finally:
            if own_client:
                http.close()


__all__ = [
    "WEBVPN_DEFAULT_IV",
    "WEBVPN_DEFAULT_KEY",
    "WebVPNClient",
    "WebVPNSchool",
    "create_os_trust_ssl_context",
    "decrypt_webvpn_url",
    "encrypt_webvpn_url",
    "get_webvpn_school",
    "load_webvpn_directory",
    "search_webvpn_schools",
]

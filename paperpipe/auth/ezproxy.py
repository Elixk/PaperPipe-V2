"""Overseas university EZProxy URL rewriting and session client.

Adapted from MIT-licensed scansci-pdf-v1.21.0/sources/ezproxy.py.
Supports both prefix templates (``https://ezproxy.lib.foo.edu/login?url={url}``)
and hostname-rewriting templates (``https://{host_dashed}.ezproxy.foo.edu``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import safe_path_token

from .browser_pool import ExclusiveAuthChannelLock, JsonCookieStore


def is_ezproxy_domain(domain: str) -> bool:
    lower = str(domain or "").lower()
    return "ezproxy" in lower or "libproxy" in lower


def _looks_like_login(url: str, body: str = "") -> bool:
    parsed = urlparse(url or "")
    path_q = f"{parsed.path}?{parsed.query}".lower()
    if any(tok in path_q for tok in ("/login", "wayf", "shibboleth", "/cas/")):
        return True
    lower_body = (body or "")[:4000].lower()
    return "ezproxy login" in lower_body or "shibboleth authentication request" in lower_body


class EZProxyClient:
    """Manages EZProxy URL prefix/hostname rewriting and persistent cookie sessions."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        proxy_template: str = "",
        lock: ExclusiveAuthChannelLock | None = None,
        cookie_path: str | Path | None = None,
    ) -> None:
        self.config = config
        self.proxy_template = (
            proxy_template.strip()
            or (config.institution.ezproxy_prefix.strip() if config else "")
        )
        if lock is not None:
            self.lock = lock
        elif config is not None:
            self.lock = ExclusiveAuthChannelLock(config.auth_channel_lock_path)
        else:
            self.lock = None  # optional for pure URL rewriting

        if cookie_path is not None:
            self._cookie_path = Path(cookie_path).expanduser()
        elif config is not None:
            token = safe_path_token(self.proxy_origin() or "ezproxy")
            self._cookie_path = config.cookies_dir / "ezproxy" / f"{token}.json"
        else:
            self._cookie_path = None

    @property
    def is_configured(self) -> bool:
        return bool(self.proxy_template)

    def proxy_origin(self) -> str:
        """Derive ``scheme://host`` for the EZProxy login endpoint."""
        tpl = self.proxy_template
        if not tpl:
            return ""
        if "{host_dashed}" in tpl:
            parsed = urlparse(tpl.replace("{host_dashed}", ""))
            return f"{parsed.scheme}://{parsed.netloc.lstrip('.')}" if parsed.netloc else ""
        parsed = urlparse(tpl if "://" in tpl else f"https://{tpl}")
        return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""

    def rewrite_url(self, target_url: str) -> str:
        """Rewrite ``target_url`` through prefix or hostname-rewriting EZProxy."""
        tpl = self.proxy_template
        if not tpl:
            raise ValueError("EZProxy template is not configured")

        raw = str(target_url or "").strip()
        if not raw:
            return raw

        origin_host = (urlparse(self.proxy_origin()).hostname or "").lower()
        target_parsed = urlparse(raw)
        target_host = (target_parsed.hostname or "").lower()
        if origin_host and (target_host == origin_host or target_host.endswith(f".{origin_host}")):
            return raw

        if "{url}" in tpl:
            return tpl.replace("{url}", raw)
        if "{url_quoted}" in tpl:
            return tpl.replace("{url_quoted}", quote(raw, safe=""))
        if "{host_dashed}" in tpl:
            if not target_host:
                return raw
            parsed_tpl = urlparse(tpl if "://" in tpl else f"https://{tpl}")
            rewritten_origin = f"{parsed_tpl.scheme}://{parsed_tpl.netloc}".replace(
                "{host_dashed}", target_host.replace(".", "-")
            )
            rest = target_parsed.path or "/"
            if target_parsed.query:
                rest += f"?{target_parsed.query}"
            if target_parsed.fragment:
                rest += f"#{target_parsed.fragment}"
            return rewritten_origin + rest
        # Bare prefix (e.g. "https://ezproxy.lib.example.edu/login?url=")
        return tpl + raw

    def restore_url(self, proxied_url: str) -> str:
        """Best-effort unwrap of an EZProxy URL back to its target URL."""
        parsed = urlparse(str(proxied_url or "").strip())
        qs = parse_qs(parsed.query)
        for key in ("url", "qurl"):
            if key in qs and qs[key]:
                return unquote(qs[key][0])

        origin_host = (urlparse(self.proxy_origin()).hostname or "").lower()
        host = (parsed.hostname or "").lower()
        if origin_host and host.endswith(f".{origin_host}"):
            dashed = host[: -(len(origin_host) + 1)]
            restored_host = dashed.replace("-", ".")
            return urlunparse((parsed.scheme, restored_host, parsed.path, "", parsed.query, parsed.fragment))
        return proxied_url

    def _cookie_store(self) -> JsonCookieStore:
        if self._cookie_path is None:
            raise ValueError("cookie_path or config is required for EZProxy cookie persistence")
        return JsonCookieStore(self._cookie_path)

    def save_session_cookies(
        self,
        cookies: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        return self._cookie_store().save(cookies, now=now)

    def load_session_cookies(self, *, now: float | None = None) -> list[dict[str, Any]]:
        return self._cookie_store().load(now=now)

    def is_session_valid(
        self,
        *,
        client: httpx.Client | None = None,
        verify_remote: bool = False,
        now: float | None = None,
    ) -> bool:
        store = self._cookie_store()
        cookies = store.load(now=now)
        if not cookies:
            return False
        if not any(is_ezproxy_domain(str(c.get("domain") or "")) for c in cookies):
            return False
        if client is None and not verify_remote:
            return True

        origin = self.proxy_origin()
        if not origin:
            return False
        own_client = client is None
        http = client if client is not None else httpx.Client(
            trust_env=False,
            follow_redirects=True,
            timeout=15.0,
        )
        try:
            store.apply_to_client(http, now=now)
            resp = http.get(f"{origin}/login")
            body = resp.text[:4000] if resp.text else ""
            if resp.status_code >= 400 or _looks_like_login(str(resp.url), body):
                return False
            return True
        except httpx.HTTPError:
            return False
        finally:
            if own_client:
                http.close()

    def fetch(
        self,
        url: str,
        *,
        client: httpx.Client | None = None,
        method: str = "GET",
        timeout: float = 30.0,
    ) -> httpx.Response:
        proxied = self.rewrite_url(url)
        own_client = client is None
        http = client if client is not None else httpx.Client(
            trust_env=False,
            follow_redirects=True,
            timeout=timeout,
        )
        try:
            if self._cookie_path:
                self._cookie_store().apply_to_client(http)
            if self.lock is not None:
                with self.lock.acquire("ezproxy"):
                    return http.request(method, proxied)
            return http.request(method, proxied)
        finally:
            if own_client:
                http.close()


__all__ = [
    "EZProxyClient",
    "is_ezproxy_domain",
]

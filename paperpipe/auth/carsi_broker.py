"""CARSI federated session broker with window guard, lock isolation, and 2FA queue."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlencode, urlparse
from uuid import uuid4

import httpx

from paperpipe.core.config import DEFAULT_CN_NO_PROXY, PaperPipeConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import AuthChallengeTask, safe_path_token
from paperpipe.core.scheduler import CarsiWindowGuard, WindowStatus

from .browser_pool import (
    ExclusiveAuthChannelLock,
    IsolatedBrowserPool,
    JsonCookieStore,
    save_profile_session_cookies,
)
from .federations.registry import CarsiSchool, FederationRegistry
from .proxy import detect_system_proxy, select_proxy_for_url

_AUTH_URL_SIGNALS = (
    "/login",
    "/logon",
    "/signin",
    "/sign-in",
    "/saml/",
    "/sso/",
    "/shibboleth",
    "/wayf",
    "/idp/",
    "/cas/",
    "ds.carsi.edu.cn/login",
    "login.openathens.net",
)

_AUTH_BODY_SIGNALS = (
    "统一身份认证",
    "shibboleth",
    "duo security",
    "two-factor",
    "短信验证码",
    "动态口令",
    "扫码登录",
    "session expired",
    "please sign in",
    "institutional login",
    'type="password"',
    "type='password'",
)

_CARSI_SESSION_COOKIE_HINTS = ("shibsession", "saml", "carsi", "idp", "jsessionid")


@dataclass(frozen=True)
class CarsiSessionStatus:
    """Result of evaluating window guard, cookies, and live/mock health probe."""

    status: Literal[
        "valid",
        "deferred_window",
        "needs_human_auth",
        "expired",
        "unreachable",
        "none",
    ]
    allowed: bool
    institution: str
    idp_entity_id: str
    ds_url: str
    next_open_at: str = ""
    cookie_count: int = 0
    challenge_task: AuthChallengeTask | None = None
    detail: str = ""


def _looks_like_auth_or_challenge(url: str, body: str = "") -> bool:
    parsed = urlparse(url or "")
    host_path = f"{(parsed.hostname or '').lower()}{parsed.path.lower()}"
    if any(sig in host_path for sig in _AUTH_URL_SIGNALS):
        return True
    if (parsed.hostname or "").lower().startswith(("idp.", "login.", "sso.", "auth.", "cas.")):
        return True
    lower_body = (body or "")[:12000].lower()
    return any(sig in lower_body for sig in _AUTH_BODY_SIGNALS)


class CarsiBroker:
    """Coordinates CARSI service window, exclusive lock, GXU IdP, cookies, and health probing."""

    def __init__(
        self,
        config: PaperPipeConfig,
        *,
        db: PaperPipeDB | None = None,
        pool: IsolatedBrowserPool | None = None,
        lock: ExclusiveAuthChannelLock | None = None,
        federation_registry: FederationRegistry | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.lock = lock or ExclusiveAuthChannelLock(config.auth_channel_lock_path)
        self.pool = pool
        self.federations = federation_registry or FederationRegistry()
        self.window_guard = CarsiWindowGuard(config.institution.carsi_window)

    @property
    def ds_url(self) -> str:
        return self.config.institution.carsi_ds_url or "https://ds.carsi.edu.cn/ds/index.html"

    def resolve_institution(self, query: str | None = None) -> CarsiSchool | None:
        """Resolve configured or queried CARSI school from the federation catalog."""
        candidates = [
            query,
            self.config.institution.idp_entity_id,
            self.config.institution.name,
            self.config.institution.english_name,
            self.config.institution.code,
        ]
        for candidate in candidates:
            if candidate and candidate.strip():
                hit = self.federations.resolve_carsi_school(candidate.strip())
                if hit is not None:
                    return hit
        return None

    def check_window(self, now: datetime | None = None) -> WindowStatus:
        """Check whether CARSI institutional operations are permitted at ``now``."""
        return self.window_guard.evaluate(now)

    def build_wayf_url(
        self,
        target_url: str = "",
        *,
        entity_id: str | None = None,
    ) -> str:
        """Build a CARSI discovery portal URL pre-bound to the configured institution."""
        school = self.resolve_institution()
        eid = (
            entity_id
            or self.config.institution.idp_entity_id
            or (school.entity_id if school else "")
        )
        base = self.ds_url.split("?", 1)[0]
        params: dict[str, str] = {}
        if eid:
            params["entityID"] = eid
        if target_url:
            params["return"] = target_url
        if not params:
            return base
        return f"{base}?{urlencode(params, quote_via=quote)}"

    def cookie_path(self, publisher: str = "carsi") -> Path:
        token = safe_path_token(publisher or "carsi")
        return self.config.cookies_dir / "carsi" / f"{token}.json"

    def _cookie_store(self, publisher: str = "carsi") -> JsonCookieStore:
        return JsonCookieStore(self.cookie_path(publisher))

    def save_session_cookies(
        self,
        cookies: list[dict[str, Any]],
        publisher: str = "carsi",
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Persist non-expired CARSI/publisher cookies as JSON."""
        return self._cookie_store(publisher).save(cookies, now=now)

    def load_session_cookies(
        self,
        publisher: str = "carsi",
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Restore non-expired CARSI/publisher cookies from JSON."""
        return self._cookie_store(publisher).load(now=now)

    @staticmethod
    def has_carsi_auth_cookies(cookies: list[dict[str, Any]]) -> bool:
        """Verify that cookies contain an actual Shibboleth/CARSI/IdP auth artifact."""
        for cookie in cookies:
            name = str(cookie.get("name") or "").lower()
            domain = str(cookie.get("domain") or "").lower()
            if any(hint in name for hint in _CARSI_SESSION_COOKIE_HINTS):
                return True
            if "idp." in domain or domain.endswith(".edu.cn") or "carsi.edu.cn" in domain:
                return True
        return False

    def register_challenge(
        self,
        *,
        publisher: str = "",
        identifier: str = "",
        reason: str,
        action_url: str = "",
    ) -> AuthChallengeTask:
        """Record a human-takeover task in SQLite (if attached) for 2FA/expired CARSI."""
        school = self.resolve_institution()
        inst_label = school.name if school else self.config.institution.name
        task = AuthChallengeTask(
            task_id=f"carsi_{safe_path_token(publisher or 'session')}_{uuid4().hex[:8]}",
            channel="carsi",
            institution=inst_label,
            publisher=publisher,
            identifier=identifier,
            reason=reason,
            action_url=action_url or self.build_wayf_url(),
            status="pending",
        )
        if self.db is not None:
            self.db.upsert_auth_task(task)
        return task

    def _build_client(self, target_url: str) -> httpx.Client:
        proxy_info = detect_system_proxy()
        proxy = select_proxy_for_url(
            target_url,
            proxy_info=proxy_info,
            extra_no_proxy=self.config.cn_no_proxy or DEFAULT_CN_NO_PROXY,
        )
        return httpx.Client(
            trust_env=False,
            follow_redirects=True,
            timeout=15.0,
            proxy=proxy,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/126.0.0.0 Safari/537.36"
                )
            },
        )

    def probe_health(
        self,
        probe_url: str = "",
        *,
        publisher: str = "carsi",
        identifier: str = "",
        client: httpx.Client | None = None,
        now: datetime | None = None,
        register_on_failure: bool = True,
    ) -> CarsiSessionStatus:
        """Evaluate CARSI window guard, saved cookies, and live/mock session health."""
        school = self.resolve_institution()
        inst_name = school.name if school else self.config.institution.name
        idp_eid = self.config.institution.idp_entity_id or (school.entity_id if school else "")

        window = self.check_window(now)
        if not window.allowed:
            return CarsiSessionStatus(
                status="deferred_window",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                next_open_at=window.next_open_at,
                detail=window.reason,
            )

        store = self._cookie_store(publisher)
        cookies = store.load()
        if not cookies:
            task = (
                self.register_challenge(
                    publisher=publisher,
                    identifier=identifier,
                    reason="No saved CARSI session cookies; manual login required.",
                    action_url=probe_url or self.build_wayf_url(),
                )
                if register_on_failure
                else None
            )
            return CarsiSessionStatus(
                status="needs_human_auth",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                cookie_count=0,
                challenge_task=task,
                detail="missing_carsi_cookies",
            )

        target = probe_url or self.ds_url
        own_client = client is None
        http = client if client is not None else self._build_client(target)
        try:
            store.apply_to_client(http)
            with self.lock.acquire("carsi"):
                resp = http.get(target)
        except httpx.HTTPError as exc:
            return CarsiSessionStatus(
                status="unreachable",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                cookie_count=len(cookies),
                detail=f"probe_network_error: {type(exc).__name__}",
            )
        finally:
            if own_client:
                http.close()

        final_url = str(resp.url)
        body = resp.text[:16000] if resp.text else ""
        if resp.status_code in (401, 403) or _looks_like_auth_or_challenge(final_url, body):
            reason = f"CARSI session expired or 2FA challenge encountered at {final_url}"
            task = (
                self.register_challenge(
                    publisher=publisher,
                    identifier=identifier,
                    reason=reason,
                    action_url=final_url or self.build_wayf_url(target),
                )
                if register_on_failure
                else None
            )
            return CarsiSessionStatus(
                status="needs_human_auth",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                cookie_count=len(cookies),
                challenge_task=task,
                detail=reason,
            )

        if resp.status_code >= 400:
            return CarsiSessionStatus(
                status="unreachable",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                cookie_count=len(cookies),
                detail=f"http_{resp.status_code}",
            )

        return CarsiSessionStatus(
            status="valid",
            allowed=True,
            institution=inst_name,
            idp_entity_id=idp_eid,
            ds_url=self.ds_url,
            cookie_count=len(cookies),
            detail="carsi_session_healthy",
        )

    def ensure_session(
        self,
        *,
        publisher: str = "carsi",
        identifier: str = "",
        probe_url: str = "",
        client: httpx.Client | None = None,
        now: datetime | None = None,
    ) -> CarsiSessionStatus:
        """Check window and verify/probe CARSI session under ``ExclusiveAuthChannelLock``."""
        return self.probe_health(
            probe_url=probe_url,
            publisher=publisher,
            identifier=identifier,
            client=client,
            now=now,
            register_on_failure=True,
        )

    def auth_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Return diagnostic summary of CARSI window, warm browser CDP, profile, and cookies."""
        school = self.resolve_institution()
        inst_name = school.name if school else self.config.institution.name
        idp_eid = self.config.institution.idp_entity_id or (school.entity_id if school else "")
        window = self.check_window(now)
        pool = self.pool or IsolatedBrowserPool(self.config, lock=self.lock)
        cdp = pool.resolve_cdp_url()
        warm_profile = pool.has_warm_profile("carsi")
        cookies = self.load_session_cookies("carsi")
        domains = sorted({str(c.get("domain") or "").lstrip(".").lower() for c in cookies if c.get("domain")})
        return {
            "institution": inst_name,
            "idp_entity_id": idp_eid,
            "ds_url": self.ds_url,
            "window_allowed": window.allowed,
            "window_label": window.window_label,
            "next_open_at": window.next_open_at,
            "warm_cdp_browser": {"source": cdp[0], "endpoint": cdp[1]} if cdp else None,
            "warm_persistent_profile": warm_profile,
            "saved_cookie_count": len(cookies),
            "saved_cookie_has_carsi_auth": self.has_carsi_auth_cookies(cookies),
            "saved_cookie_domains": domains[:20],
            "ready_for_browser_carsi": bool(window.allowed and (cdp is not None or warm_profile or cookies)),
        }

    def interactive_login(
        self,
        *,
        publisher: str = "carsi",
        target_url: str = "",
        timeout_sec: int = 300,
        now: datetime | None = None,
        auto_sso: bool = True,
    ) -> CarsiSessionStatus:
        """Open isolated CARSI Chrome profile (or warm CDP browser) to complete SAML/2FA login."""
        from ..download.publishers.browser_capture import is_bot_challenge_page
        from ..download.publishers.registry import default_registry
        from ..download.publishers.sso_navigator import (
            SsoNavigator,
            has_institution_session_banner,
            is_idp_login_url,
            is_wayf_or_chooser_url,
        )

        school = self.resolve_institution()
        inst_name = school.name if school else self.config.institution.name
        idp_eid = self.config.institution.idp_entity_id or (school.entity_id if school else "")

        window = self.check_window(now)
        if not window.allowed:
            return CarsiSessionStatus(
                status="deferred_window",
                allowed=False,
                institution=inst_name,
                idp_entity_id=idp_eid,
                ds_url=self.ds_url,
                next_open_at=window.next_open_at,
                detail=window.reason,
            )

        pool = self.pool or IsolatedBrowserPool(self.config, lock=self.lock)
        start_url = (target_url or "").strip() or self.ds_url.split("?", 1)[0]
        explicit_browser_proxy = os.environ.get("PAPERPIPE_BROWSER_PROXY", "").strip()
        proxy_cfg: dict[str, str] | None = None
        if explicit_browser_proxy:
            proxy_cfg = {
                "server": explicit_browser_proxy,
                "bypass": self.config.cn_no_proxy or DEFAULT_CN_NO_PROXY,
            }
        nav = SsoNavigator(self.config, bot_challenge_fn=is_bot_challenge_page)
        profile = default_registry().resolve_by_url(start_url) if target_url else None

        with pool.open_channel_context("carsi", headless=False, proxy=proxy_cfg) as (context, page):
            existing = self.load_session_cookies(publisher)
            if existing:
                try:
                    context.add_cookies(
                        [
                            {k: v for k, v in c.items() if k != "expires" or v not in (None, 0, -1)}
                            for c in existing
                        ]
                    )
                except Exception:
                    pass

            page.goto(start_url, wait_until="domcontentloaded", timeout=60000)
            if auto_sso:
                try:
                    nav.dismiss_cookie_banners(page)
                    cur0 = str(getattr(page, "url", "") or "")
                    if is_wayf_or_chooser_url(cur0, profile):
                        nav.select_institution_on_wayf(page, profile)
                    elif target_url and not is_idp_login_url(cur0, nav.identity):
                        nav.click_sso_entry(page, profile)
                        cur1 = str(getattr(page, "url", "") or "")
                        if is_wayf_or_chooser_url(cur1, profile):
                            nav.select_institution_on_wayf(page, profile)
                except Exception:
                    pass

            deadline = time.monotonic() + max(5, timeout_sec)
            while time.monotonic() < deadline:
                cur_url = str(getattr(page, "url", "") or "")
                title = str(page.title() or "") if callable(getattr(page, "title", None)) else ""
                html = str(page.content() or "") if callable(getattr(page, "content", None)) else ""
                cookies = context.cookies()

                if is_idp_login_url(cur_url, nav.identity):
                    nav.try_auto_consent_idp(page)
                elif auto_sso and is_wayf_or_chooser_url(cur_url, profile) and not is_bot_challenge_page(title, html, cur_url):
                    nav.select_institution_on_wayf(page, profile)

                on_challenge = is_bot_challenge_page(title, html, cur_url)
                on_auth_page = _looks_like_auth_or_challenge(cur_url) or is_idp_login_url(cur_url, nav.identity)
                has_banner = has_institution_session_banner(html, nav.identity)
                has_cookies = self.has_carsi_auth_cookies(cookies)
                is_bare_ds = "ds.carsi.edu.cn" in cur_url.lower() and not has_banner

                if not on_challenge and not on_auth_page and not is_bare_ds and (has_cookies or has_banner):
                    saved = self.save_session_cookies(cookies, publisher)
                    if publisher != "carsi":
                        self.save_session_cookies(cookies, "carsi")
                    try:
                        save_profile_session_cookies(context, pool.get_profile_dir("carsi"))
                    except Exception:
                        pass
                    return CarsiSessionStatus(
                        status="valid",
                        allowed=True,
                        institution=inst_name,
                        idp_entity_id=idp_eid,
                        ds_url=self.ds_url,
                        cookie_count=len(saved),
                        detail="carsi_interactive_login_complete",
                    )
                time.sleep(1.5)

        task = self.register_challenge(
            publisher=publisher,
            reason=f"Interactive CARSI login timed out after {timeout_sec}s",
            action_url=start_url,
        )
        return CarsiSessionStatus(
            status="needs_human_auth",
            allowed=False,
            institution=inst_name,
            idp_entity_id=idp_eid,
            ds_url=self.ds_url,
            challenge_task=task,
            detail="carsi_login_timeout",
        )


__all__ = [
    "CarsiBroker",
    "CarsiSessionStatus",
]

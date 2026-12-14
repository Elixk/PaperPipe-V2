"""Five-tier universal download router: OA URL -> Legal OA Race -> Domestic CN -> CARSI Publishers -> WebVPN/EZProxy."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urljoin

import httpx

from ..auth.browser_pool import (
    ExclusiveAuthChannelLock,
    IsolatedBrowserPool,
    is_patchright_available,
)
from ..auth.carsi_broker import CarsiBroker
from ..auth.ezproxy import EZProxyClient
from ..auth.gxu_library import find_gxu_discontinued_by_url
from ..auth.webvpn import WebVPNClient
from ..core.config import PaperPipeConfig
from ..core.db import PaperPipeDB
from ..core.models import (
    DownloadOutcome,
    PaperRecord,
    canonicalize_doi,
    is_chinese_doi,
    is_chinese_text,
    safe_path_token,
)
from ..core.scheduler import CarsiWindowGuard
from .domestic_cn.router_cn import DomesticCNRouter
from .oa.dedup import pick_best_pdf
from .oa.pdf_guard import MIN_VALID_PDF_BYTES, is_valid_pdf_file, write_validated_pdf
from .oa.racing import OARacingEngine
from .publishers.adapters_gxu import analyze_with_adapter
from .publishers.browser_capture import BrowserPdfCapturer
from .publishers.elsevier_api import fetch_elsevier_api_pdf, resolve_elsevier_credentials
from .publishers.extractor import PublisherPageAnalyzer
from .publishers.registry import PublisherRegistry, default_registry

logger = logging.getLogger(__name__)


class DownloadRouter:
    """Unified 5-tier download orchestrator with zero external CLI calls and strict legal-only OA default."""

    def __init__(
        self,
        cfg: PaperPipeConfig,
        db: PaperPipeDB,
        *,
        client: httpx.Client | None = None,
        publisher_registry: PublisherRegistry | None = None,
        enable_browser_fallback: bool | None = None,
        browser_capturer: BrowserPdfCapturer | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self._client = client
        self.openalex_content: Callable[[PaperRecord, Path], str] | None = None
        self.public_body_status: Callable[[PaperRecord, bytes], str] | None = None
        self.window_guard = CarsiWindowGuard(cfg.institution.carsi_window)
        self.lock = ExclusiveAuthChannelLock(cfg.auth_channel_lock_path)
        self.browser_pool = IsolatedBrowserPool(
            cfg,
            lock=self.lock,
            headless=cfg.browser_headless,
        )
        self.oa_engine = OARacingEngine(cfg, client=client, allow_tor=False, strategy="legal_only")
        self.publishers = publisher_registry or default_registry()
        self.page_analyzer = PublisherPageAnalyzer()
        self.carsi_broker = CarsiBroker(cfg, db=db, pool=self.browser_pool, lock=self.lock)
        self.webvpn_client = WebVPNClient(cfg, db=db, lock=self.lock, pool=self.browser_pool)
        self.ezproxy_client = EZProxyClient(cfg.institution.ezproxy_prefix) if cfg.institution.ezproxy_prefix else None
        env_browser = os.environ.get("PAPERPIPE_BROWSER_FALLBACK", "1").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        self.enable_browser_fallback = (
            (client is None and env_browser)
            if enable_browser_fallback is None
            else bool(enable_browser_fallback)
        )
        self.browser_capturer = browser_capturer or BrowserPdfCapturer(
            cfg,
            self.browser_pool,
            registry=self.publishers,
            carsi_broker=self.carsi_broker,
        )
        self.cn_router = DomesticCNRouter(
            cfg,
            client=client,
            browser_capturer=self.browser_capturer,
            enable_browser_fallback=self.enable_browser_fallback,
        )

    def _is_chinese_paper(self, paper: PaperRecord) -> bool:
        if paper.language.lower().startswith("zh"):
            return True
        if is_chinese_doi(paper.doi):
            return True
        if is_chinese_text(paper.title):
            return True
        cn_hosts = (
            "cnki.net",
            "wanfangdata.com.cn",
            "cqvip.com",
            "zhizhen.com",
            "blyun.com",
            "duxiu.com",
            "airitilibrary.",
            "rdfybk.com",
            "pishu.com.cn",
            "cei.cn",
            "chndoi.org",
            "sslibrary.com",
            "cadal.edu.cn",
            "apabi.com",
            "bookan.com.cn",
            "dachengdata.com",
            "se.zhangyue.com",
            "ersjk.com",
        )
        return any(h in (paper.url or "").lower() for h in cn_hosts)

    def _download_direct_pdf(
        self,
        url: str,
        dest_pdf: Path,
        *,
        client: httpx.Client,
        cookies: httpx.Cookies | None = None,
    ) -> tuple[bool, str]:
        try:
            if cookies:
                client.cookies.update(cookies)
            resp = client.get(
                url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
                },
                follow_redirects=True,
            )
        except Exception as exc:
            return False, f"request_error:{type(exc).__name__}:{exc}"

        if resp.status_code >= 400:
            return False, f"http_{resp.status_code}"

        vr = write_validated_pdf(resp.content, dest_pdf)
        if vr.valid:
            return True, "ok"
        return False, vr.reason or "invalid_pdf_payload"

    def _try_publisher_institutional_http(
        self,
        paper: PaperRecord,
        dest_pdf: Path,
        *,
        channel: str,
        client: httpx.Client,
        cookies: httpx.Cookies | None = None,
        url_rewriter: Any | None = None,
    ) -> tuple[str, str, str]:
        """Attempt institutional fetch via profile + HTML extraction.

        Returns (outcome_status, publisher_id, detail) where outcome_status in:
        'archived' | 'no_entitlement' | 'needs_human_auth' | 'failed'
        """
        c_doi = canonicalize_doi(paper.doi)
        decision = self.publishers.route(
            doi=c_doi,
            url=paper.url,
            journal=paper.journal,
            allow_site_fallback=True,
        )
        profile = decision.profile
        pub_id = decision.adapter_key or (
            profile.key if profile and profile.key else (profile.name.lower().replace(" ", "-") if profile else "generic")
        )
        pub_name = profile.name if profile else "Generic Site"
        pub_cat = (
            "international_gxu_new"
            if profile and profile.tier == "gxu_m2_new"
            else ("international_builtin" if profile and not decision.is_site_fallback else "generic")
        )

        # Check entitlement negative cache
        ent_key = f"{pub_id}:{safe_path_token(paper.journal or c_doi, 48)}"
        cached_ent = self.db.get_entitlement(ent_key)
        if cached_ent and cached_ent.get("status") == "no_entitlement":
            self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "no_entitlement", "cached")
            return "no_entitlement", pub_id, f"cached_no_entitlement:{ent_key}"

        # Optional direct Elsevier API FULL XML -> MAIN PDF lane when ELSEVIER_API_KEY is configured
        if pub_id == "elsevier" and c_doi and resolve_elsevier_credentials()[0]:
            els_bytes, els_detail = fetch_elsevier_api_pdf(c_doi, client=client)
            if els_bytes is not None:
                vr = write_validated_pdf(els_bytes, dest_pdf)
                if vr.valid:
                    self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "VERIFIED", els_detail[:180])
                    return "archived", pub_id, els_detail

        article_url = paper.url or (f"https://doi.org/{c_doi}" if c_doi else "")
        if not article_url:
            return "failed", pub_id, "missing_article_url_and_doi"

        target_url = url_rewriter(article_url) if url_rewriter else article_url
        try:
            if cookies:
                client.cookies.update(cookies)
            resp = client.get(
                target_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
                },
                follow_redirects=True,
            )
        except Exception as exc:
            self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "failed", str(exc)[:180])
            return "failed", pub_id, f"fetch_error:{type(exc).__name__}:{exc}"

        # Direct PDF response
        vr_direct = write_validated_pdf(resp.content, dest_pdf)
        if vr_direct.valid:
            self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "VERIFIED", "direct_pdf")
            return "archived", pub_id, "direct_pdf"

        final_url = str(resp.url)
        html_text = resp.text

        # Use specialized GXU adapter if available, else generic PublisherPageAnalyzer
        analysis = analyze_with_adapter(
            html_text,
            final_url,
            key=pub_id,
            doi=c_doi,
            journal=paper.journal,
            http_status=resp.status_code,
            registry=self.publishers,
        )

        if analysis.status == "no_entitlement":
            self.db.set_entitlement(ent_key, pub_name, "no_entitlement", analysis.reason or "paywall")
            self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "no_entitlement", analysis.reason)
            return "no_entitlement", pub_id, analysis.reason or "no_entitlement"

        if analysis.status == "needs_human_auth":
            self.carsi_broker.register_challenge(
                publisher=pub_name,
                identifier=c_doi or paper.canonical_id,
                reason=analysis.reason or "institutional_login_required",
                action_url=final_url,
            )
            self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "needs_human_auth", analysis.reason)
            return "needs_human_auth", pub_id, analysis.reason or "needs_human_auth"

        pdf_candidates = list(analysis.pdf_urls)
        if profile and c_doi:
            for tmpl in profile.pdf_url_templates:
                rendered = tmpl.replace("{doi}", c_doi)
                if rendered not in pdf_candidates:
                    pdf_candidates.append(rendered)

        for raw_pdf_url in pdf_candidates:
            resolved_pdf = urljoin(final_url, raw_pdf_url)
            if url_rewriter and not resolved_pdf.startswith(f"https://{self.cfg.institution.webvpn_host}"):
                resolved_pdf = url_rewriter(resolved_pdf)
            ok, reason = self._download_direct_pdf(resolved_pdf, dest_pdf, client=client, cookies=cookies)
            if ok:
                self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "VERIFIED", resolved_pdf[:180])
                return "archived", pub_id, resolved_pdf

        self.db.record_publisher_outcome(pub_id, pub_name, pub_cat, channel, "failed", analysis.reason or "no_valid_pdf")
        return "failed", pub_id, analysis.reason or "no_valid_pdf"

    @contextmanager
    def browser_session(self, channel: Literal["carsi", "webvpn"] = "carsi") -> Iterator[None]:
        """Lazily keep a single persistent/attached browser open across a batch of downloads."""
        if not self.enable_browser_fallback:
            yield
            return
        with self.browser_pool.batch_session(channel):
            yield

    def _should_try_browser_capture(
        self,
        http_status: str,
        channel: Literal["carsi", "webvpn"],
    ) -> bool:
        if not self.enable_browser_fallback:
            return False
        if self.browser_capturer._context_factory is None and not is_patchright_available():
            return False
        if http_status in ("archived", "no_entitlement"):
            return False
        if http_status == "needs_human_auth":
            return (
                self.browser_pool.has_warm_profile(channel)
                or not self.browser_pool.headless
            )
        return True

    def _try_publisher_browser(
        self,
        paper: PaperRecord,
        dest_pdf: Path,
        *,
        channel: Literal["carsi", "webvpn"],
        pub_id: str,
        url_rewriter: Any | None = None,
    ) -> tuple[str, str, str]:
        """Fallback to real Chromium + CDP Fetch interception for Cloudflare/JS/PDF-viewer sites."""
        c_doi = canonicalize_doi(paper.doi)
        decision = self.publishers.route(
            doi=c_doi,
            url=paper.url,
            journal=paper.journal,
            allow_site_fallback=True,
        )
        profile = decision.profile
        resolved_pub = pub_id or decision.adapter_key or (
            profile.key if profile and profile.key else "generic"
        )
        pub_name = profile.name if profile else "Generic Site"
        pub_cat = (
            "international_gxu_new"
            if profile and profile.tier == "gxu_m2_new"
            else ("international_builtin" if profile and not decision.is_site_fallback else "generic")
        )
        ent_key = f"{resolved_pub}:{safe_path_token(paper.journal or c_doi, 48)}"

        article_url = paper.url or (f"https://doi.org/{c_doi}" if c_doi else "")
        target_url = url_rewriter(article_url) if (url_rewriter and article_url) else article_url

        try:
            res = self.browser_capturer.capture(
                paper,
                dest_pdf,
                channel=channel,
                article_url=target_url,
                pub_id=resolved_pub,
            )
        except Exception as exc:
            detail = f"browser_capture_error:{type(exc).__name__}:{exc}"
            self.db.record_publisher_outcome(resolved_pub, pub_name, pub_cat, channel, "failed", detail[:180])
            return "failed", resolved_pub, detail

        if res.status == "archived":
            self.db.record_publisher_outcome(resolved_pub, pub_name, pub_cat, channel, "VERIFIED", res.detail[:180])
            return "archived", resolved_pub, res.detail

        if res.status == "no_entitlement":
            self.db.set_entitlement(ent_key, pub_name, "no_entitlement", res.detail or "browser_paywall")
            self.db.record_publisher_outcome(resolved_pub, pub_name, pub_cat, channel, "no_entitlement", res.detail[:180])
            return "no_entitlement", resolved_pub, res.detail or "no_entitlement"

        if res.status == "needs_human_auth":
            if channel == "carsi":
                self.carsi_broker.register_challenge(
                    publisher=pub_name,
                    identifier=c_doi or paper.canonical_id,
                    reason=res.detail or "institutional_login_or_challenge_required",
                    action_url=res.final_url or target_url,
                )
            self.db.record_publisher_outcome(resolved_pub, pub_name, pub_cat, channel, "needs_human_auth", res.detail[:180])
            return "needs_human_auth", resolved_pub, res.detail or "needs_human_auth"

        self.db.record_publisher_outcome(resolved_pub, pub_name, pub_cat, channel, "failed", res.detail[:180])
        return "failed", resolved_pub, res.detail or "browser_no_valid_pdf"

    def download(
        self,
        paper: PaperRecord,
        *,
        staging_dir: Path | None = None,
        now: datetime | None = None,
        client: httpx.Client | None = None,
        allow_institutional: bool = True,
    ) -> DownloadOutcome:
        """Execute 5-tier download cascade with strict legal-only OA, CARSI window guard, and dual-profile isolation."""
        dest_root = Path(staging_dir) if staging_dir else self.cfg.staging_dir
        dest_root.mkdir(parents=True, exist_ok=True)
        dest_pdf = dest_root / f"{safe_path_token(paper.canonical_id, 64)}.pdf"

        attempts: list[dict[str, Any]] = []
        owned_client = client is None and self._client is None
        active_client = (
            client
            or self._client
            or httpx.Client(timeout=self.cfg.download_timeout_sec, follow_redirects=True)
        )

        try:
            # Tier 1: Direct oa_url fast lane
            validate = self.public_body_status if not allow_institutional else None
            if paper.oa_url:
                ok, reason = self._download_direct_pdf(paper.oa_url, dest_pdf, client=active_client)
                if ok and validate:
                    reason = validate(paper, dest_pdf.read_bytes())
                    ok = reason == "ok"
                attempts.append({"tier": "oa_url", "ok": ok, "url": paper.oa_url, "detail": reason})
                if ok:
                    return DownloadOutcome(
                        success=True,
                        status="archived",
                        channel="oa:direct_url",
                        pdf_path=str(dest_pdf),
                        attempts=attempts,
                    )

            # Tier 2: Legal-only 22-source OA racing (strictly zero Tor)
            oa_res = self.oa_engine.download(
                paper,
                dest_root,
                allow_tor=False,
                strategy="legal_only",
                client=active_client,
                filename=dest_pdf.name,
            )
            attempts.append(
                {
                    "tier": "oa_racing",
                    "ok": oa_res.success,
                    "channel": oa_res.channel,
                    "legal_only": oa_res.legal_only,
                    "detail": oa_res.error_detail or "ok",
                }
            )
            usable = oa_res.success and oa_res.pdf_path and is_valid_pdf_file(Path(oa_res.pdf_path))
            if usable and validate:
                verdict = validate(paper, Path(oa_res.pdf_path).read_bytes())
                usable = verdict == "ok"
                attempts[-1].update(ok=usable, detail=verdict)
            if usable:
                return DownloadOutcome(
                    success=True,
                    status="archived",
                    channel=f"oa:{oa_res.channel}",
                    pdf_path=oa_res.pdf_path,
                    attempts=attempts,
                )

            if not allow_institutional:
                detail = "OA unavailable and institutional channels disabled"
                if self.openalex_content is not None:
                    # Only persist the failure class, never raw exception messages or signed URLs.
                    direct = reason.split(":", 2) if paper.oa_url else ["no_url"]
                    state = direct[1] if direct[0] == "request_error" and len(direct) > 1 else direct[0]
                    result = self.openalex_content(paper, dest_pdf)
                    valid = result in ("ok", "repository_ok") and is_valid_pdf_file(dest_pdf)
                    attempts.append({"tier": "openalex_content", "ok": valid, "detail": result})
                    if valid:
                        channel = "oa:repository" if result == "repository_ok" else "oa:openalex_content"
                        return DownloadOutcome(success=True, status="archived", channel=channel,
                                               pdf_path=str(dest_pdf), attempts=attempts)
                    detail = f"direct={state}; openalex_content={result}"
                return DownloadOutcome(
                    success=False,
                    status="failed",
                    error_code="oa_not_available",
                    error_detail=detail,
                    attempts=attempts,
                )

            # Guard against GXU 2026 discontinued non-OA institutional databases (save wasted CARSI retries)
            if self.cfg.institution.code.lower() == "gxu" and paper.url:
                disc = find_gxu_discontinued_by_url(paper.url)
                if disc is not None and not disc.get("oa_allowed", False):
                    detail = f"gxu_discontinued_2026:{disc.get('name', '')}: {disc.get('reason', '')}"
                    attempts.append({"tier": "gxu_entitlement_guard", "ok": False, "status": "no_entitlement", "detail": detail})
                    return DownloadOutcome(
                        success=False,
                        status="no_entitlement",
                        channel="gxu_catalog",
                        error_code="gxu_discontinued_2026",
                        error_detail=detail,
                        attempts=attempts,
                    )

            # Tier 3: Domestic Chinese full-stack router (chndoi/editorial -> CNKI 3-lane -> Wanfang -> VIP -> Chaoxing/Airiti/RDFYBK/Pishu/CEI)
            if self._is_chinese_paper(paper):
                cn_res = self.cn_router.route(
                    paper.doi or paper.url or paper.title,
                    dest_pdf,
                    doi=paper.doi,
                    title=paper.title,
                    url=paper.url,
                    client=active_client,
                    now=now,
                )
                attempts.append(
                    {
                        "tier": "domestic_cn",
                        "ok": cn_res.success,
                        "channel": cn_res.channel,
                        "status": cn_res.status,
                        "detail": cn_res.error_detail or "ok",
                    }
                )
                self.db.record_publisher_outcome(
                    cn_res.channel or "domestic_cn",
                    cn_res.channel or "Domestic CN",
                    "domestic_cn",
                    cn_res.channel or "domestic_cn",
                    "VERIFIED" if cn_res.success else cn_res.status,
                    cn_res.error_detail,
                )
                if cn_res.success and cn_res.pdf_path:
                    return DownloadOutcome(
                        success=True,
                        status="archived",
                        channel=cn_res.channel or "domestic_cn",
                        pdf_path=str(cn_res.pdf_path),
                        attempts=attempts,
                    )
                if cn_res.status in ("deferred_window", "needs_human_auth", "no_entitlement"):
                    return DownloadOutcome(
                        success=False,
                        status=cn_res.status,
                        channel=cn_res.channel,
                        error_code=cn_res.error_code or cn_res.status,
                        error_detail=cn_res.error_detail,
                        attempts=attempts,
                    )

            # Tier 4: Institutional CARSI (guarded by 07:00-23:00 service window + exclusive channel lock)
            win = self.window_guard.evaluate(now)
            if not win.allowed:
                attempts.append(
                    {
                        "tier": "carsi",
                        "ok": False,
                        "status": "deferred_window",
                        "next_open_at": win.next_open_at,
                        "detail": win.reason,
                    }
                )
                # Try WebVPN fallback if valid session exists and enabled, else defer cleanly
                if self.cfg.institution.webvpn_enabled and self.webvpn_client.is_session_valid():
                    with self.webvpn_client.acquire_channel():
                        vpn_cookies = self.webvpn_client._cookie_store().to_httpx_cookies()
                        st, pub_id, detail = self._try_publisher_institutional_http(
                            paper,
                            dest_pdf,
                            channel="webvpn",
                            client=active_client,
                            cookies=vpn_cookies,
                            url_rewriter=self.webvpn_client.encrypt_url,
                        )
                    attempts.append({"tier": "webvpn", "ok": st == "archived", "publisher": pub_id, "detail": detail})
                    if st == "archived":
                        return DownloadOutcome(
                            success=True,
                            status="archived",
                            channel=f"webvpn:{pub_id}",
                            pdf_path=str(dest_pdf),
                            attempts=attempts,
                        )
                return DownloadOutcome(
                    success=False,
                    status="deferred_window",
                    channel="carsi",
                    error_code="outside_carsi_window",
                    error_detail=win.reason,
                    next_window_at=win.next_open_at,
                    attempts=attempts,
                )

            # Inside CARSI window: acquire exclusive CARSI lock
            with self.lock.acquire("carsi"):
                carsi_cookies = self.carsi_broker._cookie_store("carsi").to_httpx_cookies()
                st, pub_id, detail = self._try_publisher_institutional_http(
                    paper,
                    dest_pdf,
                    channel="carsi",
                    client=active_client,
                    cookies=carsi_cookies,
                )
                attempts.append(
                    {"tier": "carsi", "ok": st == "archived", "publisher": pub_id, "status": st, "detail": detail}
                )
                if self._should_try_browser_capture(st, "carsi"):
                    bst, bpub, bdet = self._try_publisher_browser(
                        paper,
                        dest_pdf,
                        channel="carsi",
                        pub_id=pub_id,
                    )
                    attempts.append(
                        {
                            "tier": "carsi_browser",
                            "ok": bst == "archived",
                            "publisher": bpub,
                            "status": bst,
                            "detail": bdet,
                        }
                    )
                    if bst in ("archived", "no_entitlement", "needs_human_auth") or st != "needs_human_auth":
                        st, pub_id, detail = bst, bpub, bdet
            if st == "archived":
                return DownloadOutcome(
                    success=True,
                    status="archived",
                    channel=f"carsi:{pub_id}",
                    pdf_path=str(dest_pdf),
                    attempts=attempts,
                )
            if st == "no_entitlement":
                return DownloadOutcome(
                    success=False,
                    status="no_entitlement",
                    channel=f"carsi:{pub_id}",
                    error_code="no_entitlement",
                    error_detail=detail,
                    entitlement_key=f"{pub_id}:{safe_path_token(paper.journal or paper.doi, 48)}",
                    attempts=attempts,
                )

            # Tier 5: WebVPN / EZProxy fallback (strictly after CARSI lock is released)
            if self.cfg.institution.webvpn_enabled and self.webvpn_client.is_session_valid():
                with self.webvpn_client.acquire_channel():
                    vpn_cookies = self.webvpn_client._cookie_store().to_httpx_cookies()
                    wst, wpub, wdet = self._try_publisher_institutional_http(
                        paper,
                        dest_pdf,
                        channel="webvpn",
                        client=active_client,
                        cookies=vpn_cookies,
                        url_rewriter=self.webvpn_client.encrypt_url,
                    )
                    attempts.append(
                        {"tier": "webvpn", "ok": wst == "archived", "publisher": wpub, "status": wst, "detail": wdet}
                    )
                    if self._should_try_browser_capture(wst, "webvpn"):
                        bwst, bwpub, bwdet = self._try_publisher_browser(
                            paper,
                            dest_pdf,
                            channel="webvpn",
                            pub_id=wpub,
                            url_rewriter=self.webvpn_client.encrypt_url,
                        )
                        attempts.append(
                            {
                                "tier": "webvpn_browser",
                                "ok": bwst == "archived",
                                "publisher": bwpub,
                                "status": bwst,
                                "detail": bwdet,
                            }
                        )
                        if bwst == "archived":
                            wst, wpub, wdet = bwst, bwpub, bwdet
                if wst == "archived":
                    return DownloadOutcome(
                        success=True,
                        status="archived",
                        channel=f"webvpn:{wpub}",
                        pdf_path=str(dest_pdf),
                        attempts=attempts,
                    )

            if self.ezproxy_client is not None:
                est, epub, edet = self._try_publisher_institutional_http(
                    paper,
                    dest_pdf,
                    channel="ezproxy",
                    client=active_client,
                    url_rewriter=self.ezproxy_client.rewrite_url,
                )
                attempts.append({"tier": "ezproxy", "ok": est == "archived", "publisher": epub, "status": est, "detail": edet})
                if est == "archived":
                    return DownloadOutcome(
                        success=True,
                        status="archived",
                        channel=f"ezproxy:{epub}",
                        pdf_path=str(dest_pdf),
                        attempts=attempts,
                    )

            final_status = "needs_human_auth" if st == "needs_human_auth" else "failed"
            return DownloadOutcome(
                success=False,
                status=final_status,
                channel=f"carsi:{pub_id}",
                error_code=final_status,
                error_detail=detail,
                attempts=attempts,
            )
        finally:
            if owned_client:
                active_client.close()


__all__ = [
    "DownloadRouter",
    "MIN_VALID_PDF_BYTES",
    "is_valid_pdf_file",
    "pick_best_pdf",
]

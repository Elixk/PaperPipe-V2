"""Unified domestic Chinese download router orchestrating editorial templates, CNKI 3-channel, Wanfang, VIP, and CARSI libraries."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from paperpipe.auth.browser_pool import is_patchright_available
from paperpipe.core.config import PaperPipeConfig, load_config
from paperpipe.core.models import (
    CandidatePaper,
    DownloadOutcome,
    PaperRecord,
    PaperStatus,
    make_canonical_id,
)
from paperpipe.core.scheduler import CarsiWindowGuard

from .airiti import AiritiAdapter
from .base import CNDownloadResult, normalize_cn_title
from .cei import CEIAdapter
from .chaoxing import ChaoxingAdapter
from .cnki import CNKIAdapter
from .cnki_data import CNKIDataAdapter
from .editorial_templates import ChineseEditorialExtractor
from .patyee import PatyeeAdapter
from .pishu import PishuAdapter
from .rdfybk import RDFYBKAdapter
from .vip import VIPAdapter
from .wanfang import WanfangAdapter

DEFAULT_CN_ROUTE_ORDER: tuple[str, ...] = (
    "editorial_direct",
    "cnki",
    "cnki_data",
    "wanfang",
    "vip",
    "chaoxing",
    "airiti",
    "rdfybk",
    "pishu",
    "cei",
    "patyee",
)

_DOMAIN_HINT_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (("data.cnki.net",), "cnki_data"),
    (("cnki.net", "cnki.com.cn"), "cnki"),
    (("wanfangdata.com.cn",), "wanfang"),
    (("cqvip.com",), "vip"),
    (("zhizhen.com", "blyun.com", "duxiu.com", "sslibrary.com"), "chaoxing"),
    (("airitilibrary.cn", "airitilibrary.com"), "airiti"),
    (("rdfybk.com",), "rdfybk"),
    (("pishu.com.cn",), "pishu"),
    (("cei.cn",), "cei"),
    (("patyee.com",), "patyee"),
)

_BROWSER_CAPABLE_CN_DOMAINS: tuple[str, ...] = (
    "cnki.net",
    "cnki.com.cn",
    "wanfangdata.com.cn",
    "cqvip.com",
    "zhizhen.com",
    "blyun.com",
    "duxiu.com",
    "sslibrary.com",
    "airitilibrary.cn",
    "rdfybk.com",
    "pishu.com.cn",
    "cei.cn",
    "patyee.com",
    "cadal.edu.cn",
    "apabi.com",
    "bookan.com.cn",
    "dachengdata.com",
    "se.zhangyue.com",
    "ersjk.com",
)


class DomesticCNRouter:
    """Orchestrates domestic Chinese paper downloads across editorial templates and 10 academic databases."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
        clients: dict[str, httpx.Client] | None = None,
        browser_capturer: Any | None = None,
        enable_browser_fallback: bool | None = None,
    ) -> None:
        self.config = config or load_config()
        self._default_client = client
        self._clients = dict(clients or {})
        self.browser_capturer = browser_capturer
        self.window_guard = CarsiWindowGuard(self.config.institution.carsi_window)
        if enable_browser_fallback is None:
            self.enable_browser_fallback = bool(
                browser_capturer is not None and client is None and not self._clients
            )
        else:
            self.enable_browser_fallback = bool(enable_browser_fallback and browser_capturer is not None)

        self.editorial = ChineseEditorialExtractor(self.config, client=self._client_for("editorial_direct"))
        self.adapters: dict[str, Any] = {
            "cnki": CNKIAdapter(self.config, client=self._client_for("cnki")),
            "cnki_data": CNKIDataAdapter(self.config, client=self._client_for("cnki_data")),
            "wanfang": WanfangAdapter(self.config, client=self._client_for("wanfang")),
            "vip": VIPAdapter(self.config, client=self._client_for("vip")),
            "chaoxing": ChaoxingAdapter(self.config, client=self._client_for("chaoxing")),
            "airiti": AiritiAdapter(self.config, client=self._client_for("airiti")),
            "rdfybk": RDFYBKAdapter(self.config, client=self._client_for("rdfybk")),
            "pishu": PishuAdapter(self.config, client=self._client_for("pishu")),
            "cei": CEIAdapter(self.config, client=self._client_for("cei")),
            "patyee": PatyeeAdapter(self.config, client=self._client_for("patyee")),
        }

    def _client_for(self, lane: str) -> httpx.Client | None:
        return self._clients.get(lane) or self._default_client

    @staticmethod
    def _infer_hint_lane(url: str, discovery_source: str) -> str:
        host = (urlparse(url).hostname or "").lower()
        for domains, lane in _DOMAIN_HINT_MAP:
            if any(host == d or host.endswith(f".{d}") for d in domains):
                return lane
        src = (discovery_source or "").lower()
        for lane in DEFAULT_CN_ROUTE_ORDER:
            if lane != "editorial_direct" and lane in src:
                return lane
        return ""

    def _build_lane_order(
        self,
        preferred_order: list[str] | None,
        url: str,
        discovery_source: str,
    ) -> list[str]:
        if preferred_order is not None:
            return list(preferred_order)
        order = list(DEFAULT_CN_ROUTE_ORDER)
        hint = self._infer_hint_lane(url, discovery_source)
        if hint and hint in order:
            # Always let editorial_direct check official journal / SciEngine / chndoi first,
            # then try the URL-matched or discovery-matched database lane before generic fallbacks.
            order.remove(hint)
            order.insert(1, hint)
        return order

    def route(
        self,
        target: CandidatePaper | str,
        output_path: Path | str,
        *,
        doi: str = "",
        title: str = "",
        url: str = "",
        preferred_order: list[str] | None = None,
        client: httpx.Client | None = None,
        now: datetime | None = None,
        carsi_cookies: dict[str, str] | None = None,
        webvpn_cookies: dict[str, str] | None = None,
        roaming_cookies: dict[str, str] | None = None,
        roaming_token: str = "",
    ) -> CNDownloadResult:
        """Route a Chinese paper request through editorial direct templates -> CNKI -> Wanfang -> VIP -> specialized CARSI DBs."""
        if isinstance(target, CandidatePaper):
            resolved_doi = doi or target.doi
            resolved_title = normalize_cn_title(title or target.title)
            resolved_url = url or target.oa_url or target.url
            disc_src = target.discovery_source
        else:
            raw = str(target or "").strip()
            resolved_doi = doi or (raw if raw.lower().startswith("10.") else "")
            resolved_title = normalize_cn_title(title or ("" if raw.startswith(("http://", "https://")) or raw.lower().startswith("10.") else raw))
            resolved_url = url or (raw if raw.startswith(("http://", "https://")) else "")
            disc_src = ""

        lane_order = self._build_lane_order(preferred_order, resolved_url, disc_src)
        out_path = Path(output_path)
        all_attempts: list[dict[str, Any]] = []

        saw_auth = False
        saw_no_entitlement = False
        saw_deferred = False
        next_window_at = ""
        caj_only_result: CNDownloadResult | None = None

        for lane in lane_order:
            lane_client = client or self._client_for(lane)
            if lane == "editorial_direct":
                res = self.editorial.download_direct(
                    target,
                    out_path,
                    doi=resolved_doi,
                    title=resolved_title,
                    url=resolved_url,
                    client=lane_client,
                )
            elif lane == "cnki":
                res = self.adapters["cnki"].download(
                    target,
                    out_path,
                    doi=resolved_doi,
                    title=resolved_title,
                    url=resolved_url,
                    client=lane_client,
                    now=now,
                    carsi_cookies=carsi_cookies,
                    webvpn_cookies=webvpn_cookies,
                    roaming_cookies=roaming_cookies,
                    roaming_token=roaming_token,
                )
            elif lane in self.adapters:
                adapter = self.adapters[lane]
                # Skip specialized adapters when no URL or domain/ID hint applies to them
                # unless explicitly requested via preferred_order.
                if preferred_order is None and lane in (
                    "cnki_data",
                    "chaoxing",
                    "airiti",
                    "rdfybk",
                    "pishu",
                    "cei",
                    "patyee",
                ):
                    hint = self._infer_hint_lane(resolved_url, disc_src)
                    if hint != lane:
                        continue
                if preferred_order is None and lane in ("wanfang", "vip"):
                    hint = self._infer_hint_lane(resolved_url, disc_src)
                    extra_id_key = "wanfang_id" if lane == "wanfang" else "vip_id"
                    has_extra_id = isinstance(target, CandidatePaper) and bool(target.extra.get(extra_id_key))
                    if hint != lane and not has_extra_id and not resolved_doi:
                        continue
                res = adapter.download(
                    target,
                    out_path,
                    doi=resolved_doi,
                    title=resolved_title,
                    url=resolved_url,
                    client=lane_client,
                )
            else:
                continue

            all_attempts.append({"lane": lane, "success": res.success, "status": res.status, "error_code": res.error_code})
            all_attempts.extend(res.attempts)

            if res.success:
                res.attempts = all_attempts
                return res

            if res.caj_only and caj_only_result is None:
                caj_only_result = res
            if res.status == "needs_human_auth":
                saw_auth = True
            elif res.status == "no_entitlement":
                saw_no_entitlement = True
            elif res.status == "deferred_window":
                saw_deferred = True
                next_window_at = res.next_window_at or next_window_at

        if caj_only_result is not None:
            caj_only_result.attempts = all_attempts
            return caj_only_result

        # Browser fallback for GXU Chinese CARSI / e-book / newspaper portals when pure HTTP fails
        browser_res = self._try_cn_browser_fallback(
            resolved_url=resolved_url,
            resolved_doi=resolved_doi,
            resolved_title=resolved_title,
            hint_lane=self._infer_hint_lane(resolved_url, disc_src),
            out_path=out_path,
            now=now,
            all_attempts=all_attempts,
        )
        if browser_res is not None:
            return browser_res

        final_status: PaperStatus = "failed"
        err_code = "all_cn_lanes_failed"
        if saw_auth:
            final_status = "needs_human_auth"
            err_code = "needs_human_auth"
        elif saw_no_entitlement:
            final_status = "no_entitlement"
            err_code = "no_entitlement"
        elif saw_deferred:
            final_status = "deferred_window"
            err_code = "outside_carsi_window"

        return CNDownloadResult(
            success=False,
            status=final_status,
            source="domestic_cn_router",
            channel="domestic_cn_router",
            format="none",
            title=resolved_title,
            doi=resolved_doi,
            url=resolved_url,
            error_code=err_code,
            error_detail="All domestic CN download lanes failed",
            next_window_at=next_window_at,
            attempts=all_attempts,
        )

    def _try_cn_browser_fallback(
        self,
        *,
        resolved_url: str,
        resolved_doi: str,
        resolved_title: str,
        hint_lane: str,
        out_path: Path,
        now: datetime | None,
        all_attempts: list[dict[str, Any]],
    ) -> CNDownloadResult | None:
        """Fallback to real Chromium + CARSI SSO + CDP capture for GXU Chinese databases/ebooks/newspapers."""
        if not self.enable_browser_fallback or self.browser_capturer is None:
            return None
        if not resolved_url:
            return None
        host = (urlparse(resolved_url).hostname or "").lower()
        if not any(host == d or host.endswith(f".{d}") for d in _BROWSER_CAPABLE_CN_DOMAINS):
            return None
        if getattr(self.browser_capturer, "_context_factory", None) is None and not is_patchright_available():
            return None

        win = self.window_guard.evaluate(now)
        if not win.allowed:
            all_attempts.append(
                {
                    "lane": f"{hint_lane or 'domestic_cn'}_browser",
                    "success": False,
                    "status": "deferred_window",
                    "error_code": "outside_carsi_window",
                }
            )
            return CNDownloadResult(
                success=False,
                status="deferred_window",
                source=hint_lane or "domestic_cn_browser",
                channel=f"carsi_browser:{hint_lane or 'domestic_cn'}",
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                url=resolved_url,
                error_code="outside_carsi_window",
                error_detail=win.reason,
                next_window_at=win.next_open_at,
                attempts=all_attempts,
            )

        paper_rec = PaperRecord(
            canonical_id=make_canonical_id(doi=resolved_doi, title=resolved_title or resolved_url),
            doi=resolved_doi,
            title=resolved_title or resolved_url,
            url=resolved_url,
            language="zh",
        )
        lane_tag = hint_lane or "domestic_cn"
        try:
            cap = self.browser_capturer.capture(
                paper_rec,
                out_path,
                channel="carsi",
                article_url=resolved_url,
                pub_id=lane_tag,
            )
        except Exception as exc:
            all_attempts.append(
                {
                    "lane": f"{lane_tag}_browser",
                    "success": False,
                    "status": "failed",
                    "error_code": f"browser_error:{type(exc).__name__}",
                }
            )
            return None

        all_attempts.append(
            {
                "lane": f"{lane_tag}_browser",
                "success": cap.status == "archived",
                "status": cap.status,
                "error_code": "" if cap.status == "archived" else cap.detail,
            }
        )
        if cap.status == "archived":
            return CNDownloadResult(
                success=True,
                status="archived",
                source=lane_tag,
                channel=f"carsi_browser:{lane_tag}",
                format="pdf",
                pdf_path=str(out_path),
                file_path=str(out_path),
                title=resolved_title,
                doi=resolved_doi,
                url=cap.pdf_url or cap.final_url or resolved_url,
                attempts=all_attempts,
            )
        if cap.status in ("needs_human_auth", "no_entitlement"):
            return CNDownloadResult(
                success=False,
                status=cap.status,
                source=lane_tag,
                channel=f"carsi_browser:{lane_tag}",
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                url=cap.final_url or resolved_url,
                error_code=cap.status,
                error_detail=cap.detail,
                attempts=all_attempts,
            )
        return None

    def download(
        self,
        target: CandidatePaper | str,
        output_path: Path | str,
        **kwargs: Any,
    ) -> DownloadOutcome:
        """Execute routing and return core :class:`DownloadOutcome`."""
        return self.route(target, output_path, **kwargs).to_outcome()


__all__ = ["DEFAULT_CN_ROUTE_ORDER", "DomesticCNRouter"]

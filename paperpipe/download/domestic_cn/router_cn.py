"""Unified domestic Chinese download router orchestrating editorial templates, CNKI 3-channel, Wanfang, VIP, and CARSI libraries."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from paperpipe.core.config import PaperPipeConfig, load_config
from paperpipe.core.models import CandidatePaper, DownloadOutcome, PaperStatus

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
    (("zhizhen.com", "blyun.com", "duxiu.com"), "chaoxing"),
    (("airitilibrary.cn", "airitilibrary.com"), "airiti"),
    (("rdfybk.com",), "rdfybk"),
    (("pishu.com.cn",), "pishu"),
    (("cei.cn",), "cei"),
    (("patyee.com",), "patyee"),
)


class DomesticCNRouter:
    """Orchestrates domestic Chinese paper downloads across editorial templates and 10 academic databases."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
        clients: dict[str, httpx.Client] | None = None,
    ) -> None:
        self.config = config or load_config()
        self._default_client = client
        self._clients = dict(clients or {})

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

    def download(
        self,
        target: CandidatePaper | str,
        output_path: Path | str,
        **kwargs: Any,
    ) -> DownloadOutcome:
        """Execute routing and return core :class:`DownloadOutcome`."""
        return self.route(target, output_path, **kwargs).to_outcome()


__all__ = ["DEFAULT_CN_ROUTE_ORDER", "DomesticCNRouter"]

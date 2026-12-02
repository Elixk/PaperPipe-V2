"""CNKI adapter with CARSI <-> WebVPN <-> Personal Roaming 3-channel automatic failover."""

from __future__ import annotations

import html as _html
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import CandidatePaper, PaperStatus
from paperpipe.core.scheduler import CarsiWindowGuard

from .base import (
    BaseCNAdapter,
    CNDownloadResult,
    caj_conversion_hints,
    decode_cn_response,
    extract_citation_meta,
    looks_like_carsi_wayf,
    looks_like_login_page,
    looks_like_no_entitlement,
    normalize_cn_title,
    rewrite_webvpn_url,
)

CNKI_FSSO_URL = "https://fsso.cnki.net/"
CNKI_DEFAULT_CHANNELS = ("carsi", "webvpn", "cnki_roaming")


def parse_cnki_detail_page(html_text: str, base_url: str = "https://kns.cnki.net/") -> dict[str, Any]:
    """Parse CNKI article detail HTML to extract PDF/CAJ links, metadata, and auth/CAJ-only state."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        h1 = soup.select_one("div.wx-tit h1, h1.title, h1")
        if h1:
            title = normalize_cn_title(h1.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    detail: dict[str, Any] = {
        "title": title,
        "authors": meta.get("authors") or [],
        "doi": meta.get("doi") or "",
        "journal": meta.get("journal") or "",
        "year": meta.get("year"),
    }

    for field_name in ("filename", "dbcode", "tablename"):
        match = re.search(rf"{field_name}\s*[=:]\s*[\"']?([A-Za-z0-9_.-]+)", text, re.I)
        if match:
            detail[field_name] = match.group(1)

    pdf_candidates: list[str] = []
    caj_candidates: list[str] = []

    if meta.get("pdf_url"):
        pdf_candidates.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        el_id = (anchor.get("id") or "").lower()
        el_name = (anchor.get("name") or "").lower()
        link_text = anchor.get_text(" ", strip=True).lower()
        href_lower = href.lower()
        abs_url = BaseCNAdapter._make_absolute(href, base_url)

        if el_id == "pdfdown" or el_name == "pdfdown" or "dflag=pdfdown" in href_lower:
            pdf_candidates.insert(0, abs_url)
        elif el_id == "cajdown" or el_name == "cajdown" or "dflag=nhdown" in href_lower or "dflag=cajdown" in href_lower:
            caj_candidates.insert(0, abs_url)
        elif "pdf" in link_text and ("download" in href_lower or "down" in href_lower or ".pdf" in href_lower):
            pdf_candidates.append(abs_url)
        elif "caj" in link_text and ("download" in href_lower or "down" in href_lower or ".caj" in href_lower):
            caj_candidates.append(abs_url)

    # Fallback regex for embedded JSON/JS download links
    for pattern in (
        r'["\']pdfUrl["\']\s*:\s*["\']([^"\']+)["\']',
        r'["\']pdf_url["\']\s*:\s*["\']([^"\']+)["\']',
    ):
        for match in re.finditer(pattern, text, re.I):
            pdf_candidates.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    pdf_url = next((u for u in pdf_candidates if u), "")
    caj_url = next((u for u in caj_candidates if u), "")
    detail["pdf_url"] = pdf_url
    detail["caj_url"] = caj_url
    detail["caj_only"] = bool(caj_url and not pdf_url)
    detail["is_login"] = looks_like_login_page(text, base_url) and not (pdf_url or caj_url)
    detail["no_entitlement"] = looks_like_no_entitlement(text) and not (pdf_url or caj_url)
    return detail


def _classify_transport_error(exc: Exception) -> str:
    if isinstance(exc, httpx.ConnectTimeout):
        return "connect_timeout"
    if isinstance(exc, httpx.ReadTimeout):
        return "read_timeout"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        return "connect_error"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "remote_disconnect"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http_{exc.response.status_code}"
    return "transport_error"


class CNKIAdapter(BaseCNAdapter):
    """CNKI downloader with automatic 3-channel failover: CARSI -> WebVPN -> Personal Roaming."""

    source_id = "cnki"
    display_name = "中国知网 CNKI"
    domains = ("cnki.net", "cnki.com.cn", "fsso.cnki.net", "kns.cnki.net", "link.cnki.net")

    def _resolve_landing_url(self, doi: str, title: str, url: str) -> str:
        if url:
            return url
        if doi:
            return f"https://link.cnki.net/doi/{doi}"
        if title:
            return f"https://kns.cnki.net/kns8s/defaultresult/index?kw={quote(title)}"
        return ""

    def _active_channels(self, requested: list[str] | None) -> list[str]:
        if requested is not None:
            return [ch.lower() for ch in requested]
        channels = ["carsi"]
        if self.config.institution.webvpn_enabled and self.config.institution.webvpn_host:
            channels.append("webvpn")
        if self.config.institution.cnki_roaming_enabled:
            channels.append("cnki_roaming")
        return channels

    def download(
        self,
        target: CandidatePaper | str,
        output_path: Path | str,
        *,
        doi: str = "",
        title: str = "",
        url: str = "",
        channels: list[str] | None = None,
        client: httpx.Client | None = None,
        now: datetime | None = None,
        carsi_cookies: dict[str, str] | None = None,
        webvpn_cookies: dict[str, str] | None = None,
        roaming_cookies: dict[str, str] | None = None,
        roaming_token: str = "",
        allow_caj_download: bool = True,
    ) -> CNDownloadResult:
        """Download a CNKI paper with automatic failover across CARSI, WebVPN, and personal roaming."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        landing_url = self._resolve_landing_url(resolved_doi, resolved_title, resolved_url)
        out_path = Path(output_path)

        if not landing_url:
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="CNKI download requires a URL, Chinese DOI, or title",
            )

        active_channels = self._active_channels(channels)
        attempts: list[dict[str, Any]] = []
        http_client, should_close = self._resolve_client(client)

        saw_auth_needed = False
        saw_deferred = False
        saw_no_entitlement = False
        next_window_at = ""

        try:
            for channel in active_channels:
                if channel == "carsi":
                    guard = CarsiWindowGuard(self.config.institution.carsi_window)
                    win = guard.can_run_task("carsi", now=now)
                    if not win.allowed:
                        saw_deferred = True
                        next_window_at = win.next_open_at
                        attempts.append(
                            {
                                "channel": "carsi",
                                "status": "deferred_window",
                                "error_code": "outside_carsi_window",
                                "detail": win.reason,
                                "next_window_at": win.next_open_at,
                            }
                        )
                        continue
                    outcome = self._try_carsi(
                        http_client,
                        landing_url=landing_url,
                        output_path=out_path,
                        doi=resolved_doi,
                        title=resolved_title,
                        extra=extra,
                        cookies=carsi_cookies,
                        allow_caj_download=allow_caj_download,
                        attempts=attempts,
                    )
                elif channel == "webvpn":
                    outcome = self._try_webvpn(
                        http_client,
                        landing_url=landing_url,
                        output_path=out_path,
                        doi=resolved_doi,
                        title=resolved_title,
                        extra=extra,
                        cookies=webvpn_cookies,
                        allow_caj_download=allow_caj_download,
                        attempts=attempts,
                    )
                elif channel in ("cnki_roaming", "roaming"):
                    outcome = self._try_roaming(
                        http_client,
                        landing_url=landing_url,
                        output_path=out_path,
                        doi=resolved_doi,
                        title=resolved_title,
                        extra=extra,
                        cookies=roaming_cookies,
                        roaming_token=roaming_token,
                        allow_caj_download=allow_caj_download,
                        attempts=attempts,
                    )
                else:
                    attempts.append({"channel": channel, "status": "skipped", "detail": "unknown_channel"})
                    continue

                if outcome is not None:
                    return outcome

                # Inspect latest channel attempts to track soft auth/entitlement states
                for entry in reversed(attempts):
                    if entry.get("channel") != channel:
                        break
                    st = entry.get("status")
                    if st == "needs_human_auth":
                        saw_auth_needed = True
                    elif st == "no_entitlement":
                        saw_no_entitlement = True
        finally:
            if should_close:
                http_client.close()

        final_status: PaperStatus = "failed"
        error_code = "all_channels_failed"
        if saw_auth_needed:
            final_status = "needs_human_auth"
            error_code = "needs_human_auth"
        elif saw_no_entitlement:
            final_status = "no_entitlement"
            error_code = "no_entitlement"
        elif saw_deferred and not any(a.get("status") not in ("deferred_window", "skipped") for a in attempts):
            final_status = "deferred_window"
            error_code = "outside_carsi_window"

        last_detail = attempts[-1].get("detail", "all CNKI channels failed") if attempts else "no channels enabled"
        return CNDownloadResult(
            success=False,
            status=final_status,
            source=self.source_id,
            channel=active_channels[-1] if active_channels else "",
            format="none",
            title=resolved_title,
            doi=resolved_doi,
            url=landing_url,
            error_code=error_code,
            error_detail=str(last_detail),
            next_window_at=next_window_at,
            attempts=attempts,
        )

    def _try_carsi(
        self,
        client: httpx.Client,
        *,
        landing_url: str,
        output_path: Path,
        doi: str,
        title: str,
        extra: dict[str, Any],
        cookies: dict[str, str] | None,
        allow_caj_download: bool,
        attempts: list[dict[str, Any]],
    ) -> CNDownloadResult | None:
        # 1. Probe CARSI SP endpoint fsso.cnki.net (the known flaky node that may timeout/refuse)
        try:
            fsso_resp = self._http_get(
                client,
                CNKI_FSSO_URL,
                cookies=cookies,
                headers={"X-PaperPipe-Channel": "carsi"},
            )
            if fsso_resp.status_code >= 500:
                attempts.append(
                    {
                        "channel": "carsi",
                        "stage": "fsso_probe",
                        "url": CNKI_FSSO_URL,
                        "status": "error",
                        "error_code": f"http_{fsso_resp.status_code}",
                        "detail": f"fsso.cnki.net returned HTTP {fsso_resp.status_code}",
                    }
                )
                return None
            if fsso_resp.status_code >= 400:
                attempts.append(
                    {
                        "channel": "carsi",
                        "stage": "fsso_probe",
                        "url": CNKI_FSSO_URL,
                        "status": "needs_human_auth",
                        "error_code": f"http_{fsso_resp.status_code}",
                        "detail": f"fsso.cnki.net rejected session (HTTP {fsso_resp.status_code})",
                    }
                )
                return None
            fsso_html = decode_cn_response(fsso_resp)
            if looks_like_carsi_wayf(fsso_html, str(fsso_resp.url)) and not cookies:
                attempts.append(
                    {
                        "channel": "carsi",
                        "stage": "fsso_probe",
                        "url": str(fsso_resp.url),
                        "status": "needs_human_auth",
                        "error_code": "carsi_wayf_login_required",
                        "detail": "fsso.cnki.net requires interactive CARSI WAYF login",
                    }
                )
                return None
        except Exception as exc:
            attempts.append(
                {
                    "channel": "carsi",
                    "stage": "fsso_probe",
                    "url": CNKI_FSSO_URL,
                    "status": "error",
                    "error_code": _classify_transport_error(exc),
                    "detail": f"fsso.cnki.net unavailable: {exc}",
                }
            )
            return None

        return self._execute_article_fetch(
            client,
            channel="carsi",
            fetch_url=landing_url,
            output_path=output_path,
            doi=doi,
            title=title,
            extra=extra,
            cookies=cookies,
            allow_caj_download=allow_caj_download,
            attempts=attempts,
            url_rewriter=None,
        )

    def _try_webvpn(
        self,
        client: httpx.Client,
        *,
        landing_url: str,
        output_path: Path,
        doi: str,
        title: str,
        extra: dict[str, Any],
        cookies: dict[str, str] | None,
        allow_caj_download: bool,
        attempts: list[dict[str, Any]],
    ) -> CNDownloadResult | None:
        webvpn_host = self.config.institution.webvpn_host or "vpn.gxu.edu.cn"
        rewritten_landing = rewrite_webvpn_url(landing_url, webvpn_host)

        def _rewrite(target_url: str) -> str:
            parsed = urlparse(target_url)
            host = (parsed.hostname or "").lower()
            vpn_host_clean = urlparse(
                webvpn_host if webvpn_host.startswith(("http://", "https://")) else f"https://{webvpn_host}"
            ).hostname
            if host and vpn_host_clean and host == vpn_host_clean.lower():
                return target_url
            return rewrite_webvpn_url(target_url, webvpn_host)

        return self._execute_article_fetch(
            client,
            channel="webvpn",
            fetch_url=rewritten_landing,
            output_path=output_path,
            doi=doi,
            title=title,
            extra=extra,
            cookies=cookies,
            allow_caj_download=allow_caj_download,
            attempts=attempts,
            url_rewriter=_rewrite,
        )

    def _try_roaming(
        self,
        client: httpx.Client,
        *,
        landing_url: str,
        output_path: Path,
        doi: str,
        title: str,
        extra: dict[str, Any],
        cookies: dict[str, str] | None,
        roaming_token: str,
        allow_caj_download: bool,
        attempts: list[dict[str, Any]],
    ) -> CNDownloadResult | None:
        roaming_cookies = dict(cookies or {})
        if roaming_token:
            roaming_cookies.setdefault("CNKI_ROAMING_TOKEN", roaming_token)
        extra_headers = {"X-PaperPipe-Channel": "cnki_roaming"}
        if roaming_token:
            extra_headers["X-CNKI-Roaming"] = roaming_token

        return self._execute_article_fetch(
            client,
            channel="cnki_roaming",
            fetch_url=landing_url,
            output_path=output_path,
            doi=doi,
            title=title,
            extra=extra,
            cookies=roaming_cookies or None,
            extra_headers=extra_headers,
            allow_caj_download=allow_caj_download,
            attempts=attempts,
            url_rewriter=None,
        )

    def _execute_article_fetch(
        self,
        client: httpx.Client,
        *,
        channel: str,
        fetch_url: str,
        output_path: Path,
        doi: str,
        title: str,
        extra: dict[str, Any],
        cookies: dict[str, str] | None,
        allow_caj_download: bool,
        attempts: list[dict[str, Any]],
        url_rewriter: Any | None,
        extra_headers: dict[str, str] | None = None,
    ) -> CNDownloadResult | None:
        req_headers = {"X-PaperPipe-Channel": channel}
        if extra_headers:
            req_headers.update(extra_headers)
        try:
            resp = self._http_get(client, fetch_url, cookies=cookies, headers=req_headers)
        except Exception as exc:
            attempts.append(
                {
                    "channel": channel,
                    "stage": "landing",
                    "url": fetch_url,
                    "status": "error",
                    "error_code": _classify_transport_error(exc),
                    "detail": str(exc),
                }
            )
            return None

        if resp.status_code >= 500:
            attempts.append(
                {
                    "channel": channel,
                    "stage": "landing",
                    "url": str(resp.url),
                    "status": "error",
                    "error_code": f"http_{resp.status_code}",
                    "detail": f"CNKI {channel} returned HTTP {resp.status_code}",
                }
            )
            return None

        # Check if landing URL itself returned direct PDF/CAJ bytes
        ctype = resp.headers.get("content-type", "")
        if resp.content.lstrip().startswith((b"%PDF-", b"CAJ", b"KDH", b"NH", b"TEB")) or "application/pdf" in ctype.lower():
            return self._finalize_binary(
                resp.content,
                content_type=ctype,
                content_disposition=resp.headers.get("content-disposition", ""),
                final_url=str(resp.url),
                channel=channel,
                output_path=output_path,
                doi=doi,
                title=title,
                detail={},
                attempts=attempts,
            )

        html_text = decode_cn_response(resp)
        detail = parse_cnki_detail_page(html_text, base_url=str(resp.url))
        resolved_title = title or detail.get("title", "")
        resolved_doi = doi or detail.get("doi", "")

        if detail.get("is_login"):
            attempts.append(
                {
                    "channel": channel,
                    "stage": "landing",
                    "url": str(resp.url),
                    "status": "needs_human_auth",
                    "error_code": "login_required",
                    "detail": f"CNKI {channel} redirected to login page",
                }
            )
            return None

        if detail.get("no_entitlement"):
            attempts.append(
                {
                    "channel": channel,
                    "stage": "landing",
                    "url": str(resp.url),
                    "status": "no_entitlement",
                    "error_code": "no_entitlement",
                    "detail": f"CNKI {channel} reports no institutional entitlement",
                }
            )
            return None

        pdf_url = detail.get("pdf_url") or extra.get("pdf_url") or ""
        caj_url = detail.get("caj_url") or extra.get("caj_url") or ""

        if pdf_url:
            dl_url = url_rewriter(pdf_url) if url_rewriter else pdf_url
            try:
                dl_resp = self._http_get(
                    client,
                    dl_url,
                    cookies=cookies,
                    headers={"Referer": str(resp.url), "Accept": "application/pdf,*/*", **req_headers},
                )
                if dl_resp.status_code >= 500:
                    attempts.append(
                        {
                            "channel": channel,
                            "stage": "pdf_download",
                            "url": dl_url,
                            "status": "error",
                            "error_code": f"http_{dl_resp.status_code}",
                            "detail": f"PDF endpoint returned HTTP {dl_resp.status_code}",
                        }
                    )
                    return None
                res = self._finalize_binary(
                    dl_resp.content,
                    content_type=dl_resp.headers.get("content-type", ""),
                    content_disposition=dl_resp.headers.get("content-disposition", ""),
                    final_url=str(dl_resp.url),
                    channel=channel,
                    output_path=output_path,
                    doi=resolved_doi,
                    title=resolved_title,
                    detail=detail,
                    attempts=attempts,
                )
                if res is not None:
                    return res
            except Exception as exc:
                attempts.append(
                    {
                        "channel": channel,
                        "stage": "pdf_download",
                        "url": dl_url,
                        "status": "error",
                        "error_code": _classify_transport_error(exc),
                        "detail": str(exc),
                    }
                )
                return None

        # CAJ-only handling: do NOT disguise CAJ as PDF; save .caj if available and flag caj_only=True
        if detail.get("caj_only") or (caj_url and not pdf_url):
            saved_caj_path = ""
            if allow_caj_download and caj_url:
                dl_caj_url = url_rewriter(caj_url) if url_rewriter else caj_url
                try:
                    caj_resp = self._http_get(
                        client,
                        dl_caj_url,
                        cookies=cookies,
                        headers={"Referer": str(resp.url), **req_headers},
                    )
                    if caj_resp.status_code < 400:
                        fmt, saved_path, _ = self._save_validated_binary(
                            caj_resp.content,
                            output_path,
                            content_type=caj_resp.headers.get("content-type", ""),
                            content_disposition=caj_resp.headers.get("content-disposition", ""),
                            final_url=str(caj_resp.url),
                        )
                        if fmt == "caj" and saved_path is not None:
                            saved_caj_path = str(saved_path)
                        elif fmt == "pdf" and saved_path is not None:
                            attempts.append(
                                {
                                    "channel": channel,
                                    "stage": "caj_link_yielded_pdf",
                                    "url": dl_caj_url,
                                    "status": "success",
                                }
                            )
                            return CNDownloadResult(
                                success=True,
                                status="archived",
                                source=self.source_id,
                                channel=channel,
                                file_path=str(saved_path),
                                format="pdf",
                                title=resolved_title,
                                doi=resolved_doi,
                                url=str(resp.url),
                                attempts=attempts,
                                extra={"cnki_filename": detail.get("filename", ""), "dbcode": detail.get("dbcode", "")},
                            )
                except Exception as exc:
                    attempts.append(
                        {
                            "channel": channel,
                            "stage": "caj_download",
                            "url": dl_caj_url,
                            "status": "error",
                            "error_code": _classify_transport_error(exc),
                            "detail": str(exc),
                        }
                    )

            hints = caj_conversion_hints(saved_caj_path or None)
            attempts.append(
                {
                    "channel": channel,
                    "stage": "caj_only",
                    "url": caj_url or str(resp.url),
                    "status": "caj_only",
                    "error_code": "caj_only",
                    "detail": "CNKI article provides CAJ only (no PDF link found)",
                }
            )
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel=channel,
                file_path=saved_caj_path,
                format="caj",
                caj_only=True,
                caj_hint=hints,
                title=resolved_title,
                doi=resolved_doi,
                url=str(resp.url),
                error_code="caj_only",
                error_detail=hints["reason"],
                attempts=attempts,
                extra={"cnki_filename": detail.get("filename", ""), "dbcode": detail.get("dbcode", ""), "caj_url": caj_url},
            )

        attempts.append(
            {
                "channel": channel,
                "stage": "parse",
                "url": str(resp.url),
                "status": "no_pdf_link",
                "error_code": "no_pdf_link",
                "detail": "No PDF or CAJ link found on CNKI detail page",
            }
        )
        return None

    def _finalize_binary(
        self,
        data: bytes,
        *,
        content_type: str,
        content_disposition: str,
        final_url: str,
        channel: str,
        output_path: Path,
        doi: str,
        title: str,
        detail: dict[str, Any],
        attempts: list[dict[str, Any]],
    ) -> CNDownloadResult | None:
        fmt, saved_path, reason = self._save_validated_binary(
            data,
            output_path,
            content_type=content_type,
            content_disposition=content_disposition,
            final_url=final_url,
        )
        if fmt == "pdf" and saved_path is not None:
            attempts.append(
                {
                    "channel": channel,
                    "stage": "pdf_download",
                    "url": final_url,
                    "status": "success",
                    "bytes": len(data),
                }
            )
            return CNDownloadResult(
                success=True,
                status="archived",
                source=self.source_id,
                channel=channel,
                file_path=str(saved_path),
                format="pdf",
                caj_only=False,
                title=title,
                doi=doi,
                url=final_url,
                attempts=attempts,
                extra={
                    "cnki_filename": detail.get("filename", ""),
                    "dbcode": detail.get("dbcode", ""),
                },
            )

        if fmt == "caj" and saved_path is not None:
            hints = caj_conversion_hints(saved_path)
            attempts.append(
                {
                    "channel": channel,
                    "stage": "pdf_download",
                    "url": final_url,
                    "status": "caj_only",
                    "error_code": "caj_only",
                    "detail": "CNKI returned CAJ stream instead of PDF",
                }
            )
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel=channel,
                file_path=str(saved_path),
                format="caj",
                caj_only=True,
                caj_hint=hints,
                title=title,
                doi=doi,
                url=final_url,
                error_code="caj_only",
                error_detail=hints["reason"],
                attempts=attempts,
            )

        attempts.append(
            {
                "channel": channel,
                "stage": "pdf_download",
                "url": final_url,
                "status": "needs_human_auth" if reason == "needs_human_auth" else "no_entitlement" if reason == "no_entitlement" else "invalid_pdf",
                "error_code": reason,
                "detail": f"CNKI {channel} did not yield valid PDF ({reason})",
            }
        )
        return None


__all__ = ["CNKIAdapter", "CNKI_DEFAULT_CHANNELS", "CNKI_FSSO_URL", "parse_cnki_detail_page"]

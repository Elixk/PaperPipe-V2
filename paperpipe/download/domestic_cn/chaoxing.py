"""Chaoxing Discovery / Bailian / Duxiu adapter (zhizhen.com / blyun.com / duxiu.com)."""

from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import CandidatePaper, PaperStatus

from .base import (
    BaseCNAdapter,
    CNDownloadResult,
    decode_cn_response,
    extract_citation_meta,
    looks_like_carsi_wayf,
    looks_like_login_page,
    normalize_cn_title,
)

CHAOXING_FSSO_URL = "https://fsso.zhizhen.com/"

_TRIAL_MARKERS = (
    "部分试读",
    "试读页",
    "试读前",
    "在线试读",
    "仅提供试读",
    "试读章节",
    "previewpages",
    "trialread",
)
_DELIVERY_MARKERS = (
    "文献传递",
    "邮箱接收",
    "文献求助",
    "图书馆文献传递",
    "咨询馆员",
    "literature_delivery",
    "sendemail",
    "/deliver",
)


def parse_chaoxing_detail_page(html_text: str, base_url: str = "https://www.zhizhen.com/") -> dict[str, Any]:
    """Parse Chaoxing/Bailian/Duxiu detail HTML for full-text PDF, trial preview, or literature delivery."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        h1 = soup.select_one("h1, .book-title, .article-title, .px18, .title")
        if h1:
            title = normalize_cn_title(h1.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pdf_urls: list[str] = []
    delivery_urls: list[str] = []
    trial_urls: list[str] = []

    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        anchor_text = anchor.get_text(" ", strip=True)
        combined = f"{href} {anchor_text} {' '.join(anchor.get('class', []))}".lower()
        abs_url = BaseCNAdapter._make_absolute(href, base_url)

        if any(m in combined for m in _DELIVERY_MARKERS):
            delivery_urls.append(abs_url)
        elif any(m in combined for m in _TRIAL_MARKERS):
            trial_urls.append(abs_url)
        elif any(m in combined for m in ("全文下载", "pdf下载", "下载pdf", "本馆全文", "downpdf", ".pdf", "downloadpdf")):
            pdf_urls.append(abs_url)

    for pat in (
        r'["\'](?:pdfUrl|fulltextPdfUrl|downUrl)["\']\s*:\s*["\']([^"\']+)["\']',
    ):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    lowered = text.lower()
    has_trial = bool(trial_urls) or any(m in lowered for m in _TRIAL_MARKERS)
    has_delivery = bool(delivery_urls) or any(m in lowered for m in _DELIVERY_MARKERS)

    dxid = ""
    dx_match = re.search(r'(?:dxid|ssid)\s*[=:]\s*["\']?([A-Za-z0-9_-]+)', text, re.I)
    if dx_match:
        dxid = dx_match.group(1)

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    deduped_delivery = list(dict.fromkeys(u for u in delivery_urls if u))
    is_carsi = looks_like_carsi_wayf(text, base_url)
    is_login = (looks_like_login_page(text, base_url) or is_carsi) and not (deduped_pdfs or deduped_delivery or has_trial)

    if deduped_pdfs:
        access_mode = "fulltext"
    elif deduped_delivery or has_delivery:
        access_mode = "literature_delivery"
    elif has_trial:
        access_mode = "trial_preview"
    else:
        access_mode = "unknown"

    return {
        "title": title,
        "authors": meta.get("authors") or [],
        "doi": meta.get("doi") or "",
        "dxid": dxid,
        "pdf_urls": deduped_pdfs,
        "delivery_url": deduped_delivery[0] if deduped_delivery else "",
        "trial_urls": list(dict.fromkeys(trial_urls)),
        "trial_preview_only": bool(has_trial and not deduped_pdfs),
        "literature_delivery": bool(has_delivery and not deduped_pdfs),
        "access_mode": access_mode,
        "carsi_entry": is_carsi,
        "is_login": is_login,
    }


class ChaoxingAdapter(BaseCNAdapter):
    """Chaoxing (超星发现/百链/读秀) adapter with CARSI detection, PDF extraction, trial & delivery classification."""

    source_id = "chaoxing"
    display_name = "超星发现/百链/读秀"
    domains = (
        "zhizhen.com",
        "fsso.zhizhen.com",
        "ss.zhizhen.com",
        "blyun.com",
        "duxiu.com",
    )

    def download(
        self,
        target: CandidatePaper | str,
        output_path: Path | str,
        *,
        doi: str = "",
        title: str = "",
        url: str = "",
        client: httpx.Client | None = None,
        cookies: dict[str, str] | None = None,
    ) -> CNDownloadResult:
        """Download full-text PDF or classify trial preview / literature delivery on Chaoxing/Bailian/Duxiu."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not resolved_url and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="Chaoxing download requires a zhizhen/blyun/duxiu URL",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "doi": resolved_doi,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
            }
            referer = resolved_url or CHAOXING_FSSO_URL

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "chaoxing", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"})
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="chaoxing",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"Chaoxing returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    parsed = parse_chaoxing_detail_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v not in ("", [], None)})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "carsi", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="carsi" if parsed.get("carsi_entry") else "chaoxing",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="carsi_login_required" if parsed.get("carsi_entry") else "needs_human_auth",
                            error_detail="Chaoxing requires CARSI or institutional login",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append({"channel": "chaoxing", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="chaoxing",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=resolved_url,
                        error_code="transport_error",
                        error_detail=str(exc),
                        attempts=attempts,
                    )

            for pdf_url in detail.get("pdf_urls") or []:
                try:
                    fmt, saved_path, reason, status_code = self._download_pdf_url(
                        http_client, pdf_url, out_path, referer=referer, cookies=cookies
                    )
                    attempts.append({"channel": "chaoxing", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="chaoxing",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            attempts=attempts,
                            extra={"dxid": detail.get("dxid", ""), "access_mode": "fulltext"},
                        )
                except Exception as exc:
                    attempts.append({"channel": "chaoxing", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            if detail.get("literature_delivery"):
                attempts.append(
                    {
                        "channel": "literature_delivery",
                        "stage": "classify",
                        "url": detail.get("delivery_url") or referer,
                        "status": "literature_delivery",
                    }
                )
                return CNDownloadResult(
                    success=False,
                    status="no_entitlement",
                    source=self.source_id,
                    channel="literature_delivery",
                    format="none",
                    literature_delivery=True,
                    trial_preview_only=bool(detail.get("trial_preview_only")),
                    title=str(detail.get("title") or resolved_title),
                    doi=resolved_doi,
                    url=referer,
                    error_code="literature_delivery",
                    error_detail="仅支持文献传递（邮箱接收），无直接全文 PDF 下载链接",
                    attempts=attempts,
                    extra={
                        "access_mode": "literature_delivery",
                        "delivery_url": detail.get("delivery_url", ""),
                        "dxid": detail.get("dxid", ""),
                    },
                )

            if detail.get("trial_preview_only"):
                attempts.append({"channel": "chaoxing", "stage": "classify", "url": referer, "status": "trial_preview_only"})
                return CNDownloadResult(
                    success=False,
                    status="no_entitlement",
                    source=self.source_id,
                    channel="chaoxing",
                    format="none",
                    trial_preview_only=True,
                    title=str(detail.get("title") or resolved_title),
                    doi=resolved_doi,
                    url=referer,
                    error_code="trial_preview_only",
                    error_detail="该资源仅提供部分试读页，无完整全文 PDF",
                    attempts=attempts,
                    extra={"access_mode": "trial_preview", "trial_urls": detail.get("trial_urls", [])},
                )

            final_status: PaperStatus = "failed"
            return CNDownloadResult(
                success=False,
                status=final_status,
                source=self.source_id,
                channel="chaoxing",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_found",
                error_detail="No direct PDF, trial preview, or literature delivery found on Chaoxing page",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["CHAOXING_FSSO_URL", "ChaoxingAdapter", "parse_chaoxing_detail_page"]

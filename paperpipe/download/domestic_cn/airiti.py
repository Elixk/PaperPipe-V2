"""Airiti Library (台湾学术文献数据库 / 華藝線上圖書館) adapter."""

from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import CandidatePaper

from .base import (
    BaseCNAdapter,
    CNDownloadResult,
    decode_cn_response,
    extract_citation_meta,
    looks_like_carsi_wayf,
    looks_like_login_page,
    looks_like_no_entitlement,
    normalize_cn_title,
    traditional_to_simplified,
)

AIRITI_FSSO_URL = "https://www.airitilibrary.cn/Home/CarsiLogin"


def parse_airiti_detail_page(html_text: str, base_url: str = "https://www.airitilibrary.cn/") -> dict[str, Any]:
    """Parse Airiti Library HTML, normalizing Traditional/Simplified titles and extracting PDF URLs."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    raw_title = meta.get("title") or ""
    if not raw_title:
        title_node = soup.select_one("h1.title, .article-title, .detail-title, h1")
        if title_node:
            raw_title = normalize_cn_title(title_node.get_text(" ", strip=True))
    if not raw_title and soup.title:
        raw_title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    traditional_title = normalize_cn_title(raw_title, convert_traditional=False)
    simplified_title = normalize_cn_title(raw_title, convert_traditional=True)

    pdf_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for el in soup.select("a[href], button[data-pdf-url], [data-download-url]"):
        for attr in ("data-pdf-url", "data-download-url", "href"):
            val = (el.get(attr) or "").strip()
            if not val or val.lower().startswith(("javascript:", "#", "mailto:")):
                continue
            label = f"{val} {el.get_text(' ', strip=True)}".lower()
            if any(
                marker in label
                for marker in (
                    "downloadpdf",
                    "file/download",
                    "pdf全文",
                    "全文下載",
                    "全文下载",
                    "下載pdf",
                    "下载pdf",
                    ".pdf",
                    "btndownloadpdf",
                )
            ):
                pdf_urls.append(BaseCNAdapter._make_absolute(val, base_url))

    for pat in (
        r'["\'](?:pdfUrl|downloadPdfUrl|fileUrl)["\']\s*:\s*["\']([^"\']+)["\']',
    ):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    docid = ""
    doc_match = re.search(r"(?:docid|DocID)=([A-Za-z0-9_-]+)", f"{base_url} {text}", re.I)
    if doc_match:
        docid = doc_match.group(1)

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    is_carsi = looks_like_carsi_wayf(text, base_url)
    return {
        "title": simplified_title or traditional_title,
        "traditional_title": traditional_title,
        "simplified_title": simplified_title or traditional_to_simplified(traditional_title),
        "authors": meta.get("authors") or [],
        "journal": traditional_to_simplified(meta.get("journal") or ""),
        "year": meta.get("year"),
        "doi": meta.get("doi") or "",
        "docid": docid,
        "pdf_urls": deduped_pdfs,
        "carsi_entry": is_carsi,
        "is_login": (looks_like_login_page(text, base_url) or is_carsi) and not deduped_pdfs,
        "no_entitlement": looks_like_no_entitlement(text) and not deduped_pdfs,
    }


class AiritiAdapter(BaseCNAdapter):
    """Airiti Library (airitilibrary.cn / .com) adapter with CARSI detection and Traditional/Simplified normalization."""

    source_id = "airiti"
    display_name = "台湾学术文献数据库 Airiti"
    domains = ("airitilibrary.cn", "www.airitilibrary.cn", "airitilibrary.com", "www.airitilibrary.com")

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
        """Download full-text PDF from Airiti Library."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not resolved_url and extra.get("docid"):
            resolved_url = f"https://www.airitilibrary.cn/Publication/alDetailedMesh?docid={extra['docid']}"

        if not resolved_url and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="Airiti download requires an airitilibrary URL or docid",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": normalize_cn_title(resolved_title, convert_traditional=True),
                "traditional_title": normalize_cn_title(resolved_title, convert_traditional=False),
                "doi": resolved_doi,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
            }
            referer = resolved_url or AIRITI_FSSO_URL

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "airiti", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"})
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="airiti",
                            title=str(detail["title"]),
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"Airiti returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    parsed = parse_airiti_detail_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v not in ("", [], None)})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "carsi", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="carsi" if parsed.get("carsi_entry") else "airiti",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            error_code="carsi_login_required" if parsed.get("carsi_entry") else "needs_human_auth",
                            error_detail="Airiti requires CARSI login",
                            attempts=attempts,
                            extra={
                                "traditional_title": detail.get("traditional_title", ""),
                                "simplified_title": detail.get("simplified_title", ""),
                            },
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append({"channel": "airiti", "stage": "landing", "url": referer, "status": "no_entitlement"})
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="airiti",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="Airiti reports no entitlement",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append({"channel": "airiti", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="airiti",
                        title=str(detail["title"]),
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
                    attempts.append({"channel": "airiti", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="airiti",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            attempts=attempts,
                            extra={
                                "docid": detail.get("docid", ""),
                                "traditional_title": detail.get("traditional_title", ""),
                                "simplified_title": detail.get("simplified_title", ""),
                            },
                        )
                except Exception as exc:
                    attempts.append({"channel": "airiti", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="airiti",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_found",
                error_detail="Airiti did not yield a valid PDF",
                attempts=attempts,
                extra={
                    "traditional_title": detail.get("traditional_title", ""),
                    "simplified_title": detail.get("simplified_title", ""),
                },
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["AIRITI_FSSO_URL", "AiritiAdapter", "parse_airiti_detail_page"]

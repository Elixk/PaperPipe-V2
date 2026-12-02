"""RDFYBK (人大复印报刊资料全文库 rdfybk.com) adapter."""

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
    normalize_cn_text,
    normalize_cn_title,
)


def parse_rdfybk_detail_page(html_text: str, base_url: str = "https://www.rdfybk.com/") -> dict[str, Any]:
    """Parse RDFYBK detail HTML for CARSI status, full-text PDF links, and original HTML fulltext."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.article-title, .qw-title, .title, h1")
        if title_node:
            title = normalize_cn_title(title_node.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pdf_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        if any(marker in label for marker in ("/qw/pdf", "pdf下载", "下载pdf", "全文下载", "原文下载", "downpdf", ".pdf")):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    for pat in (
        r'["\'](?:pdfUrl|pdfPath|downUrl)["\']\s*:\s*["\']([^"\']+)["\']',
    ):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    fulltext_node = soup.select_one("#qw_content, .fulltext-body, .article-content, .qw-content")
    fulltext_text = normalize_cn_text(fulltext_node.get_text("\n", strip=True)) if fulltext_node else ""

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    is_carsi = looks_like_carsi_wayf(text, base_url)
    return {
        "title": title,
        "authors": meta.get("authors") or [],
        "journal": meta.get("journal") or "",
        "year": meta.get("year"),
        "doi": meta.get("doi") or "",
        "pdf_urls": deduped_pdfs,
        "fulltext_text": fulltext_text,
        "carsi_entry": is_carsi,
        "is_login": (looks_like_login_page(text, base_url) or is_carsi) and not (deduped_pdfs or fulltext_text),
        "no_entitlement": looks_like_no_entitlement(text) and not (deduped_pdfs or fulltext_text),
    }


class RDFYBKAdapter(BaseCNAdapter):
    """RDFYBK (人大复印报刊资料全文库) downloader supporting CARSI, PDF, and HTML full-text fallback."""

    source_id = "rdfybk"
    display_name = "人大复印报刊资料全文库"
    domains = ("rdfybk.com", "www.rdfybk.com", "ipub.rdfybk.com")
    carsi_login_url = "https://www.rdfybk.com/CarsiOAuth/CarsiLogin"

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
        """Download full-text PDF (or original HTML fulltext) from RDFYBK."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not resolved_url and extra.get("rdfybk_id"):
            resolved_url = f"https://www.rdfybk.com/qw/detail?id={extra['rdfybk_id']}"

        if not resolved_url and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="RDFYBK download requires an rdfybk.com URL or article ID",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "doi": resolved_doi,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
                "fulltext_text": "",
            }
            referer = resolved_url or "https://www.rdfybk.com/"

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "rdfybk", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"})
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="rdfybk",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"RDFYBK returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    parsed = parse_rdfybk_detail_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v not in ("", [], None)})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "carsi", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="carsi" if parsed.get("carsi_entry") else "rdfybk",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="carsi_login_required" if parsed.get("carsi_entry") else "needs_human_auth",
                            error_detail="RDFYBK requires CARSI login",
                            attempts=attempts,
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append({"channel": "rdfybk", "stage": "landing", "url": referer, "status": "no_entitlement"})
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="rdfybk",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="RDFYBK reports no institutional entitlement",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append({"channel": "rdfybk", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="rdfybk",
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
                    attempts.append({"channel": "rdfybk", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="rdfybk",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            attempts=attempts,
                            extra={"fulltext_text": detail.get("fulltext_text", "")},
                        )
                except Exception as exc:
                    attempts.append({"channel": "rdfybk", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            # Original HTML full-text fallback when RDFYBK provides HTML body instead of PDF
            fulltext = str(detail.get("fulltext_text") or "")
            if len(fulltext) >= 40:
                html_out = out_path.with_suffix(".md")
                html_out.parent.mkdir(parents=True, exist_ok=True)
                md_body = f"# {detail.get('title') or resolved_title}\n\n{fulltext}\n"
                html_out.write_text(md_body, encoding="utf-8")
                attempts.append({"channel": "rdfybk", "stage": "html_fulltext", "url": referer, "status": "success"})
                return CNDownloadResult(
                    success=True,
                    status="archived",
                    source=self.source_id,
                    channel="rdfybk",
                    file_path=str(html_out),
                    format="html",
                    title=str(detail.get("title") or resolved_title),
                    doi=resolved_doi,
                    url=referer,
                    attempts=attempts,
                    extra={"fulltext_text": fulltext},
                )

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="rdfybk",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_found",
                error_detail="RDFYBK did not yield a PDF or full-text HTML body",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["RDFYBKAdapter", "parse_rdfybk_detail_page"]

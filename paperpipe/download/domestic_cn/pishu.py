"""Pishu Database (皮书数据库 pishu.com.cn) adapter with TOC parsing and full-text fetching."""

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


def parse_pishu_toc(html_text: str, base_url: str = "https://www.pishu.com.cn/") -> list[dict[str, str]]:
    """Parse book/report chapter table of contents from a Pishu detail page."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    chapters: list[dict[str, str]] = []
    seen: set[str] = set()
    selectors = ".catalog-list a[href], .chapter-list a[href], .book-catalog a[href], ul.mulu a[href]"
    toc_anchors = soup.select(selectors)
    has_toc_container = bool(toc_anchors)
    anchors = toc_anchors if has_toc_container else soup.find_all("a", href=True)
    for anchor in anchors:
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        title = normalize_cn_text(anchor.get_text(" ", strip=True))
        if not title:
            continue
        lowered_href = href.lower()
        if has_toc_container or (
            "initdatabasedetail" in lowered_href or "contentid=" in lowered_href or "chapter" in lowered_href
        ):
            abs_url = BaseCNAdapter._make_absolute(href, base_url)
            if abs_url not in seen:
                seen.add(abs_url)
                chapters.append({"title": title, "url": abs_url})
    return chapters


def parse_pishu_detail_page(html_text: str, base_url: str = "https://www.pishu.com.cn/") -> dict[str, Any]:
    """Parse Pishu report/chapter HTML for TOC, CARSI auth state, PDF links, and full text."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.book-title, h1.chapter-title, .detail-title, h1")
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
        if any(marker in label for marker in ("multimedia/download", "pdf下载", "下载pdf", "全文下载", "downloadpdf", ".pdf")):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    for pat in (r'["\'](?:pdfUrl|fileUrl|downUrl)["\']\s*:\s*["\']([^"\']+)["\']',):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    chapters = parse_pishu_toc(text, base_url=base_url)
    body_node = soup.select_one(".pishu-content, .article-body, #chapterContent, .read-content")
    body_text = normalize_cn_text(body_node.get_text("\n", strip=True)) if body_node else ""

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    is_carsi = looks_like_carsi_wayf(text, base_url)
    return {
        "title": title,
        "authors": meta.get("authors") or [],
        "year": meta.get("year"),
        "pdf_urls": deduped_pdfs,
        "chapters": chapters,
        "body_text": body_text,
        "carsi_entry": is_carsi,
        "is_login": (looks_like_login_page(text, base_url) or is_carsi) and not (deduped_pdfs or body_text),
        "no_entitlement": looks_like_no_entitlement(text) and not (deduped_pdfs or body_text),
    }


class PishuAdapter(BaseCNAdapter):
    """Pishu Database (pishu.com.cn) adapter for reports, chapter TOCs, and full-text downloads."""

    source_id = "pishu"
    display_name = "皮书数据库"
    domains = ("pishu.com.cn", "www.pishu.com.cn")
    carsi_login_url = "https://www.pishu.com.cn/skwx_ps/ssologin?siteId=14"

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
        """Download full-text PDF or report body from Pishu Database."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not resolved_url and extra.get("content_id"):
            resolved_url = f"https://www.pishu.com.cn/skwx_ps/initDatabaseDetail?contentId={extra['content_id']}"

        if not resolved_url and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="Pishu download requires a pishu.com.cn URL or content_id",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
                "chapters": [],
                "body_text": "",
            }
            referer = resolved_url or "https://www.pishu.com.cn/"

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "pishu", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"})
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="pishu",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"Pishu returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    parsed = parse_pishu_detail_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v not in ("", [], None)})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "carsi", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="carsi" if parsed.get("carsi_entry") else "pishu",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="carsi_login_required" if parsed.get("carsi_entry") else "needs_human_auth",
                            error_detail="Pishu requires CARSI authentication",
                            attempts=attempts,
                            extra={"chapters": detail.get("chapters", [])},
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append({"channel": "pishu", "stage": "landing", "url": referer, "status": "no_entitlement"})
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="pishu",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="Pishu reports no institutional entitlement",
                            attempts=attempts,
                            extra={"chapters": detail.get("chapters", [])},
                        )
                except Exception as exc:
                    attempts.append({"channel": "pishu", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="pishu",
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
                    attempts.append({"channel": "pishu", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="pishu",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            attempts=attempts,
                            extra={"chapters": detail.get("chapters", [])},
                        )
                except Exception as exc:
                    attempts.append({"channel": "pishu", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            body_text = str(detail.get("body_text") or "")
            if len(body_text) >= 40:
                md_out = out_path.with_suffix(".md")
                md_out.parent.mkdir(parents=True, exist_ok=True)
                md_out.write_text(f"# {detail.get('title') or resolved_title}\n\n{body_text}\n", encoding="utf-8")
                attempts.append({"channel": "pishu", "stage": "html_fulltext", "url": referer, "status": "success"})
                return CNDownloadResult(
                    success=True,
                    status="archived",
                    source=self.source_id,
                    channel="pishu",
                    file_path=str(md_out),
                    format="html",
                    title=str(detail.get("title") or resolved_title),
                    doi=resolved_doi,
                    url=referer,
                    attempts=attempts,
                    extra={"chapters": detail.get("chapters", []), "body_text": body_text},
                )

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="pishu",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_found",
                error_detail="Pishu did not yield a PDF or readable chapter body",
                attempts=attempts,
                extra={"chapters": detail.get("chapters", [])},
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["PishuAdapter", "parse_pishu_detail_page", "parse_pishu_toc"]

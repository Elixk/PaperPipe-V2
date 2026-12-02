"""CEI (中经网系列 cei.cn) research report adapter."""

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
    looks_like_login_page,
    looks_like_no_entitlement,
    normalize_cn_text,
    normalize_cn_title,
)


def parse_cei_report_page(html_text: str, base_url: str = "https://www.cei.cn/") -> dict[str, Any]:
    """Parse CEI research report HTML for PDF attachments and structured report body."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.doc-title, h1.article-title, .biaoti, h1")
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
        if any(marker in label for marker in (".pdf", "pdf下载", "下载pdf", "附件下载", "全文下载", "downloadpdf")):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    for pat in (r'["\'](?:pdfUrl|attachUrl|downUrl)["\']\s*:\s*["\']([^"\']+)["\']',):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    body_node = soup.select_one(".article_con, .trs_editor, .doc-content, #zoom, .TRS_Editor")
    report_text = normalize_cn_text(body_node.get_text("\n", strip=True)) if body_node else ""

    date_node = soup.select_one(".pub-date, .doc-date, .time, .source-time")
    pub_date = normalize_cn_text(date_node.get_text(" ", strip=True)) if date_node else (meta.get("published_date") or "")

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    return {
        "title": title,
        "published_date": pub_date,
        "pdf_urls": deduped_pdfs,
        "report_text": report_text,
        "is_login": looks_like_login_page(text, base_url) and not (deduped_pdfs or report_text),
        "no_entitlement": looks_like_no_entitlement(text) and not (deduped_pdfs or report_text),
    }


class CEIAdapter(BaseCNAdapter):
    """CEI (中经网产业数据库 / 统计数据库 / 中经专网 cei.cn) research report downloader."""

    source_id = "cei"
    display_name = "中经网系列 CEI (产业/统计/专网)"
    domains = ("cei.cn", "www.cei.cn", "cyk.cei.cn", "db.cei.cn")
    sub_platforms = ("中经网产业数据库", "中经网统计数据库", "中经专网")
    carsi_login_url = "https://www.cei.cn/"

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
        """Download a CEI research report as validated PDF or structured Markdown report text."""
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
                error_detail="CEI download requires a cei.cn report URL",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
                "report_text": "",
                "published_date": "",
            }
            referer = resolved_url or "https://www.cei.cn/"

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "cei", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"})
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="cei",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"CEI returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    parsed = parse_cei_report_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v not in ("", [], None)})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "cei", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="cei",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="needs_human_auth",
                            error_detail="CEI requires institutional authentication",
                            attempts=attempts,
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append({"channel": "cei", "stage": "landing", "url": referer, "status": "no_entitlement"})
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="cei",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="CEI reports no institutional entitlement",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append({"channel": "cei", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="cei",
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
                    attempts.append({"channel": "cei", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="cei",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=resolved_doi,
                            url=referer,
                            attempts=attempts,
                            extra={
                                "published_date": detail.get("published_date", ""),
                                "report_text": detail.get("report_text", ""),
                            },
                        )
                except Exception as exc:
                    attempts.append({"channel": "cei", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            report_text = str(detail.get("report_text") or "")
            if len(report_text) >= 40:
                md_out = out_path.with_suffix(".md")
                md_out.parent.mkdir(parents=True, exist_ok=True)
                md_out.write_text(f"# {detail.get('title') or resolved_title}\n\n{report_text}\n", encoding="utf-8")
                attempts.append({"channel": "cei", "stage": "html_report", "url": referer, "status": "success"})
                return CNDownloadResult(
                    success=True,
                    status="archived",
                    source=self.source_id,
                    channel="cei",
                    file_path=str(md_out),
                    format="html",
                    title=str(detail.get("title") or resolved_title),
                    doi=resolved_doi,
                    url=referer,
                    attempts=attempts,
                    extra={
                        "published_date": detail.get("published_date", ""),
                        "report_text": report_text,
                    },
                )

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="cei",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_found",
                error_detail="CEI did not yield a PDF or report body",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["CEIAdapter", "parse_cei_report_page"]

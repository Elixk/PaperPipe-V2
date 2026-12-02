"""VIP (维普中文期刊) adapter with legacy TLS SSLContext compatibility and 2026+classic page parsing."""

from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import CandidatePaper, PaperStatus

from .base import (
    BaseCNAdapter,
    CNDownloadResult,
    decode_cn_response,
    extract_citation_meta,
    looks_like_login_page,
    looks_like_no_entitlement,
    normalize_cn_title,
)

VIP_FSSO_URL = "https://fsso.cqvip.com/"
VIP_LEGACY_BASE = "https://qikan.cqvip.com"
VIP_MODERN_BASE = "https://www.cqvip.com"

_SHOWDOWN_RE = re.compile(r"showdown\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)", re.I)


def parse_vip_detail_page(html_text: str, base_url: str = VIP_MODERN_BASE) -> dict[str, Any]:
    """Parse both 2026 modern VIP pages and classic ``qikan.cqvip.com`` detail pages."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    is_modern = (
        "www.cqvip.com" in base_url.lower()
        or "/doc/journal/" in base_url.lower()
        or bool(soup.select_one(".article-detail-wrap, .doc-detail, [data-pdf-url], .btn-download-pdf"))
    )

    title = meta.get("title") or ""
    if not title:
        h1 = soup.select_one("h1.article-title, h1.doc-title, .detailtitle h1, h1")
        if h1:
            title = normalize_cn_title(h1.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pdf_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    # 2026 modern VIP attributes & JSON fields
    for el in soup.select("[data-pdf-url], [data-down-url], a.btn-download-pdf, a#downpdf"):
        for attr in ("data-pdf-url", "data-down-url", "href"):
            val = (el.get(attr) or "").strip()
            if val and not val.lower().startswith(("javascript:", "#")):
                pdf_urls.append(BaseCNAdapter._make_absolute(val, base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        if any(marker in label for marker in ("下载pdf", "下载 pdf", "pdf下载", "全文下载", "articledown", ".pdf", "download/pdf")):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    for pat in (
        r'["\'](?:pdfUrl|pdf_url|downUrl|downloadUrl|fulltextUrl)["\']\s*:\s*["\']([^"\']+)["\']',
    ):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    showdown_match = _SHOWDOWN_RE.search(text)
    article_id = ""
    token = ""
    if showdown_match:
        article_id, token = showdown_match.group(1), showdown_match.group(2)
    else:
        id_match = re.search(r"(?:[?&]id=|/doc/journal/)(\d+)", base_url)
        if id_match:
            article_id = id_match.group(1)

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    return {
        "title": title,
        "authors": meta.get("authors") or [],
        "journal": meta.get("journal") or "",
        "year": meta.get("year"),
        "doi": meta.get("doi") or "",
        "layout": "modern_2026" if is_modern else "classic",
        "vip_article_id": article_id,
        "vip_token": token,
        "pdf_urls": deduped_pdfs,
        "is_login": looks_like_login_page(text, base_url) and not deduped_pdfs and not token,
        "no_entitlement": looks_like_no_entitlement(text) and not deduped_pdfs and not token,
    }


class VIPAdapter(BaseCNAdapter):
    """VIP (cqvip) downloader with legacy TLS SSLContext support and 2026/classic HTML parsing."""

    source_id = "vip"
    display_name = "维普中文期刊"
    domains = ("cqvip.com", "qikan.cqvip.com", "www.cqvip.com", "fsso.cqvip.com")
    uses_legacy_tls = True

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
        """Download a VIP paper using legacy-TLS-compatible HTTP client and 2026/classic parser."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not resolved_url and extra.get("vip_id"):
            resolved_url = f"{VIP_MODERN_BASE}/doc/journal/{extra['vip_id']}"

        if not resolved_url and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="VIP download requires a cqvip.com URL or vip_id",
            )

        http_client, should_close = self._resolve_client(client, legacy_tls=True)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "doi": resolved_doi,
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
            }
            referer = resolved_url or VIP_MODERN_BASE

            if resolved_url:
                try:
                    resp = self._http_get(http_client, resolved_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append(
                            {"channel": "vip", "stage": "landing", "url": resolved_url, "status": "error", "error_code": f"http_{resp.status_code}"}
                        )
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="vip",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=resolved_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"VIP landing returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    if resp.content.lstrip().startswith(b"%PDF-"):
                        fmt, saved_path, _ = self._save_validated_binary(
                            resp.content,
                            out_path,
                            content_type=resp.headers.get("content-type", ""),
                            final_url=referer,
                        )
                        if fmt == "pdf" and saved_path:
                            attempts.append({"channel": "vip", "stage": "direct_pdf", "url": referer, "status": "success"})
                            return CNDownloadResult(
                                success=True,
                                status="archived",
                                source=self.source_id,
                                channel="vip",
                                file_path=str(saved_path),
                                format="pdf",
                                title=resolved_title,
                                doi=resolved_doi,
                                url=referer,
                                attempts=attempts,
                            )

                    parsed = parse_vip_detail_page(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v})
                    if parsed.get("is_login"):
                        attempts.append({"channel": "vip", "stage": "landing", "url": referer, "status": "needs_human_auth"})
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="vip",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            error_code="needs_human_auth",
                            error_detail="VIP requires CARSI or campus IP authentication",
                            attempts=attempts,
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append({"channel": "vip", "stage": "landing", "url": referer, "status": "no_entitlement"})
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="vip",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="VIP reports no entitlement",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append({"channel": "vip", "stage": "landing", "url": resolved_url, "status": "error", "detail": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="vip",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=resolved_url,
                        error_code="transport_error",
                        error_detail=str(exc),
                        attempts=attempts,
                    )

            pdf_urls: list[str] = list(detail.get("pdf_urls") or [])
            if not pdf_urls and detail.get("vip_article_id") and detail.get("vip_token"):
                # Classic VIP ArticleDown JSON resolution
                parsed_ref = urlparse(referer)
                origin = f"{parsed_ref.scheme}://{parsed_ref.netloc}" if parsed_ref.netloc else VIP_LEGACY_BASE
                try:
                    down_resp = self._http_post(
                        http_client,
                        f"{origin}/Qikan/Article/ArticleDown",
                        data={"id": detail["vip_article_id"], "info": detail["vip_token"]},
                        cookies=cookies,
                        headers={"X-Requested-With": "XMLHttpRequest", "Referer": referer},
                    )
                    if down_resp.status_code < 400:
                        payload = down_resp.json()
                        if isinstance(payload, dict) and payload.get("url"):
                            pdf_urls.append(self._make_absolute(str(payload["url"]), origin))
                except Exception as exc:
                    attempts.append({"channel": "vip", "stage": "article_down", "status": "error", "detail": str(exc)})

            saw_auth = False
            for pdf_url in pdf_urls:
                try:
                    fmt, saved_path, reason, status_code = self._download_pdf_url(
                        http_client, pdf_url, out_path, referer=referer, cookies=cookies
                    )
                    attempts.append({"channel": "vip", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="vip",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            attempts=attempts,
                            extra={
                                "layout": detail.get("layout", ""),
                                "vip_article_id": detail.get("vip_article_id", ""),
                            },
                        )
                    if reason == "needs_human_auth":
                        saw_auth = True
                except Exception as exc:
                    attempts.append({"channel": "vip", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})

            final_status: PaperStatus = "needs_human_auth" if saw_auth else "failed"
            return CNDownloadResult(
                success=False,
                status=final_status,
                source=self.source_id,
                channel="vip",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=str(detail.get("doi") or resolved_doi),
                url=referer,
                error_code="needs_human_auth" if saw_auth else "no_pdf_found",
                error_detail="VIP did not yield a valid PDF",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = ["VIPAdapter", "VIP_FSSO_URL", "VIP_LEGACY_BASE", "VIP_MODERN_BASE", "parse_vip_detail_page"]

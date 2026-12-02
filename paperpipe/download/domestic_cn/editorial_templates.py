"""Direct-harvest template engine for Chinese core journal editorial systems, chndoi.org, and SciEngine."""

from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from paperpipe.core.models import CandidatePaper, canonicalize_doi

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

_AGGREGATOR_HOSTS = (
    "cnki.net",
    "cnki.com.cn",
    "chndoi.org",
    "doi.org",
    "wanfangdata.com.cn",
    "cqvip.com",
    "ncpssd.cn",
    "ncpssd.org",
)

_NEGATIVE_LINK_MARKERS = (
    "supplement",
    "supplementary",
    "suppl",
    "figure",
    "cover",
    "logo",
    "qrcode",
    "share",
    "weibo",
    "xml",
    "endnote",
    "bibtex",
)


def _is_aggregator_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == dom or host.endswith(f".{dom}") for dom in _AGGREGATOR_HOSTS)


def parse_chndoi_handler(html_text: str, *, doi: str = "") -> dict[str, Any]:
    """Parse ``chndoi.org/Resolution/Handler`` HTML into metadata and target journal/aggregator URLs."""
    text = html_text or ""

    def _label(name: str) -> str:
        m = re.search(rf"<label>\s*{re.escape(name)}\s*[:：]\s*</label>\s*([^<]+)", text, re.I)
        if m:
            return normalize_cn_text(m.group(1))
        m2 = re.search(rf"{re.escape(name)}\s*[:：]\s*([^<\n]+)", text, re.I)
        return normalize_cn_text(m2.group(1)) if m2 else ""

    soup = BeautifulSoup(text, "html.parser")
    all_urls: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = _html.unescape((anchor.get("href") or "").strip())
        if href.startswith(("http://", "https://")) and href not in all_urls:
            all_urls.append(href)

    # Also capture literal URLs inside text blocks if not wrapped in <a>
    for m in re.finditer(r'href=["\'](https?://[^"\']+)["\']', text, re.I):
        u = _html.unescape(m.group(1))
        if u not in all_urls:
            all_urls.append(u)

    journal_urls = [u for u in all_urls if not _is_aggregator_host(u)]
    aggregator_urls = [u for u in all_urls if _is_aggregator_host(u) and "chndoi.org" not in u.lower()]

    authors_raw = _label("作者")
    authors = [normalize_cn_text(a) for a in re.split(r"[;；,]", authors_raw) if a.strip()]
    return {
        "doi": canonicalize_doi(doi),
        "title": _label("题名"),
        "authors": authors,
        "publisher": _label("出版机构"),
        "all_urls": all_urls,
        "journal_urls": journal_urls,
        "aggregator_urls": aggregator_urls,
    }


class ChndoiResolution(BaseModel):
    """Resolution output from ``chndoi.org`` and/or DOI Handle API."""

    doi: str
    title: str = ""
    authors: list[str] = Field(default_factory=list)
    publisher: str = ""
    landing_url: str = ""
    journal_urls: list[str] = Field(default_factory=list)
    aggregator_urls: list[str] = Field(default_factory=list)
    all_urls: list[str] = Field(default_factory=list)
    resolved: bool = False


class EditorialExtractionResult(BaseModel):
    """Structured extraction result for Chinese journal editorial templates and SciEngine."""

    platform: str  # magtech | qinyun | renhe | sciengine | generic_cn_journal | unknown
    url: str = ""
    title: str = ""
    doi: str = ""
    authors: list[str] = Field(default_factory=list)
    journal: str = ""
    pdf_urls: list[str] = Field(default_factory=list)
    constructed_pdf_urls: list[str] = Field(default_factory=list)
    article_id: str = ""
    file_no: str = ""
    requires_auth: bool = False
    no_entitlement: bool = False


class ChineseEditorialExtractor(BaseCNAdapter):
    """Direct PDF extraction & chndoi.org resolution for Magtech, Qinyun, Renhe/OJS-CN, and SciEngine."""

    source_id = "editorial_templates"
    display_name = "国内期刊采编直采模板"
    domains = ("chndoi.org", "sciengine.com", "engine.scichina.com", "scichina.com")

    @staticmethod
    def detect_platform(html_text: str, url: str = "") -> str:
        """Identify the Chinese editorial platform or publisher engine from HTML and URL."""
        combined = f"{url}\n{(html_text or '')[:12000]}".lower()
        url_lower = (url or "").lower()

        if "sciengine.com" in url_lower or "engine.scichina.com" in url_lower or "sciengine" in combined:
            return "sciengine"
        if (
            "ch/reader/view_abstract.aspx" in combined
            or "ch/reader/create_pdf.aspx" in combined
            or "ch/reader/view_full.aspx" in combined
            or "journalx" in combined
        ):
            return "qinyun"
        if (
            "/cn/abstract/abstract" in combined
            or "downloadarticlefile.do" in combined
            or "attachtype=pdf" in combined
            or "magtech" in combined
        ):
            return "magtech"
        if (
            "article/exportpdf" in combined
            or "/article/doi/" in url_lower
            or "renhe" in combined
            or ("citation_pdf_url" in combined and ("/article/view/" in combined or "/article/download/" in combined))
        ):
            return "renhe"
        if "citation_pdf_url" in combined or "pdf下载" in combined or "下载pdf" in combined or "全文下载" in combined:
            return "generic_cn_journal"
        return "unknown"

    @staticmethod
    def _origin_prefix(url: str, marker: str) -> str:
        if not url:
            return ""
        idx = url.lower().find(marker.lower())
        if idx >= 0:
            return url[:idx].rstrip("/")
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""

    def extract(self, html_text: str, url: str = "") -> EditorialExtractionResult:
        """Analyze a Chinese journal landing page and return prioritized + constructed PDF URLs."""
        text = html_text or ""
        platform = self.detect_platform(text, url=url)
        meta = extract_citation_meta(text)
        soup = BeautifulSoup(text, "html.parser")

        title = meta.get("title") or ""
        if not title:
            h1 = soup.select_one("h1.article-title, h1.title, .article-title, h1")
            if h1:
                title = normalize_cn_title(h1.get_text(" ", strip=True))
        if not title and soup.title:
            title = normalize_cn_title(soup.title.get_text(" ", strip=True))

        doi = meta.get("doi") or ""
        if not doi:
            doi_match = re.search(r"(10\.\d{4,9}/[^\s\"'<>]+)", url or "")
            if doi_match:
                doi = canonicalize_doi(doi_match.group(1))

        found_urls: list[str] = []
        constructed_urls: list[str] = []

        if meta.get("pdf_url"):
            found_urls.append(self._make_absolute(meta["pdf_url"], url))

        # Scan anchor links
        for anchor in soup.find_all("a", href=True):
            href = (anchor.get("href") or "").strip()
            if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
                continue
            label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
            if any(neg in label for neg in _NEGATIVE_LINK_MARKERS):
                continue
            if any(
                pos in label
                for pos in (
                    "attachtype=pdf",
                    "downloadarticlefile",
                    "create_pdf.aspx",
                    "exportpdf",
                    "/doi/pdf/",
                    "/article/download/",
                    ".pdf",
                    "pdf下载",
                    "下载pdf",
                    "全文下载",
                    "原文下载",
                )
            ):
                found_urls.append(self._make_absolute(href, url))

        article_id = ""
        file_no = ""

        # Platform-specific link extraction & URL construction
        if platform == "magtech":
            id_match = (
                re.search(r"abstract(\d+)\.shtml", url, re.I)
                or re.search(r"downloadArticleFile\.do\?[^\"']*?\bid=([A-Za-z0-9_-]+)", text, re.I)
                or re.search(r"(?:lsdy1|downloadpdf)\s*\(\s*['\"]?(\d+)", text, re.I)
                or re.search(r'id=["\'](?:articleId|txt_id)["\'][^>]*value=["\'](\d+)["\']', text, re.I)
            )
            if id_match:
                article_id = id_match.group(1)
                prefix = self._origin_prefix(url, "/CN/")
                if prefix:
                    constructed_urls.append(
                        f"{prefix}/CN/article/downloadArticleFile.do?attachType=PDF&id={article_id}"
                    )

        elif platform == "qinyun":
            qs = parse_qs(urlparse(url).query)
            file_no = (qs.get("file_no") or [""])[0]
            if not file_no:
                m_fno = re.search(r"file_no\s*=\s*([A-Za-z0-9_-]+)", text, re.I) or re.search(
                    r"create_pdf\.aspx\?[^\"']*?file_no=([A-Za-z0-9_-]+)", text, re.I
                )
                if m_fno:
                    file_no = m_fno.group(1)
            if file_no:
                prefix = self._origin_prefix(url, "/ch/reader/")
                if prefix:
                    constructed_urls.append(
                        f"{prefix}/ch/reader/create_pdf.aspx?file_no={file_no}&flag=1"
                    )

        elif platform == "renhe":
            m_aid = re.search(r"exportPdf(?:/|\?id=)([A-Za-z0-9_.-]+)", text, re.I) or re.search(
                r'data-article-id=["\']([A-Za-z0-9_.-]+)["\']', text, re.I
            )
            if m_aid:
                article_id = m_aid.group(1)
            prefix = self._origin_prefix(url, "/article/")
            if prefix:
                if article_id:
                    constructed_urls.append(f"{prefix}/article/exportPdf?id={article_id}")
                elif doi:
                    constructed_urls.append(f"{prefix}/article/exportPdf?doi={doi}")

        elif platform == "sciengine":
            for m in re.finditer(r'["\'](?:pdfUrl|pdfPath|fullTextPdfUrl)["\']\s*:\s*["\']([^"\']+)["\']', text, re.I):
                found_urls.append(self._make_absolute(_html.unescape(m.group(1)), url))
            if doi:
                parsed = urlparse(url)
                origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://www.sciengine.com"
                constructed_urls.append(f"{origin}/doi/pdf/{doi}")

        all_pdf_urls = list(dict.fromkeys(u for u in (found_urls + constructed_urls) if u.startswith(("http://", "https://"))))
        constructed_unique = list(dict.fromkeys(u for u in constructed_urls if u.startswith(("http://", "https://"))))

        return EditorialExtractionResult(
            platform=platform,
            url=url,
            title=title,
            doi=doi,
            authors=meta.get("authors") or [],
            journal=meta.get("journal") or "",
            pdf_urls=all_pdf_urls,
            constructed_pdf_urls=constructed_unique,
            article_id=article_id,
            file_no=file_no,
            requires_auth=looks_like_login_page(text, url) and not all_pdf_urls,
            no_entitlement=looks_like_no_entitlement(text) and not all_pdf_urls,
        )

    def resolve_chndoi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> ChndoiResolution:
        """Resolve a Chinese DOI via ``chndoi.org`` (and DOI Handle API fallback) to find official journal sites."""
        cleaned_doi = canonicalize_doi(doi)
        if not cleaned_doi:
            return ChndoiResolution(doi="")

        http_client, should_close = self._resolve_client(client)
        try:
            handler_url = f"https://www.chndoi.org/Resolution/Handler?doi={quote(cleaned_doi, safe='/._-()')}"
            try:
                resp = http_client.get(handler_url)
                if resp.status_code < 400:
                    parsed = parse_chndoi_handler(decode_cn_response(resp), doi=cleaned_doi)
                    landing = (
                        parsed["journal_urls"][0]
                        if parsed["journal_urls"]
                        else (parsed["aggregator_urls"][0] if parsed["aggregator_urls"] else "")
                    )
                    return ChndoiResolution(
                        doi=cleaned_doi,
                        title=parsed["title"],
                        authors=parsed["authors"],
                        publisher=parsed["publisher"],
                        landing_url=landing,
                        journal_urls=parsed["journal_urls"],
                        aggregator_urls=parsed["aggregator_urls"],
                        all_urls=parsed["all_urls"],
                        resolved=bool(parsed["all_urls"]),
                    )
            except Exception:
                pass

            # Handle API fallback
            handle_url = f"https://doi.org/api/handles/{quote(cleaned_doi, safe='/._-()')}"
            try:
                h_resp = http_client.get(handle_url)
                if h_resp.status_code < 400:
                    payload = h_resp.json()
                    urls: list[str] = []
                    for item in payload.get("values", []) or []:
                        if item.get("type") == "URL":
                            val = str((item.get("data") or {}).get("value") or "").strip()
                            if val.startswith(("http://", "https://")) and val not in urls:
                                urls.append(val)
                    journal_urls = [u for u in urls if not _is_aggregator_host(u)]
                    agg_urls = [u for u in urls if _is_aggregator_host(u)]
                    return ChndoiResolution(
                        doi=cleaned_doi,
                        landing_url=journal_urls[0] if journal_urls else (agg_urls[0] if agg_urls else ""),
                        journal_urls=journal_urls,
                        aggregator_urls=agg_urls,
                        all_urls=urls,
                        resolved=bool(urls),
                    )
            except Exception:
                pass
            return ChndoiResolution(doi=cleaned_doi)
        finally:
            if should_close:
                http_client.close()

    def download_direct(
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
        """Resolve chndoi.org / Chinese editorial landing page and directly download validated PDF."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []
        http_client, should_close = self._resolve_client(client)

        try:
            candidate_urls: list[str] = []
            if resolved_url and not _is_aggregator_host(resolved_url):
                candidate_urls.append(resolved_url)

            # SciEngine (10.1360/) DOIs map directly to sciengine.com
            if resolved_doi and resolved_doi.startswith("10.1360/") and not candidate_urls:
                candidate_urls.append(f"https://www.sciengine.com/doi/{resolved_doi}")

            chndoi_res: ChndoiResolution | None = None
            if resolved_doi and (not candidate_urls or "chndoi.org" in resolved_url.lower()):
                chndoi_res = self.resolve_chndoi(resolved_doi, client=http_client)
                attempts.append(
                    {
                        "channel": "chndoi",
                        "stage": "resolve",
                        "doi": resolved_doi,
                        "journal_urls": chndoi_res.journal_urls,
                    }
                )
                for u in chndoi_res.journal_urls:
                    if u not in candidate_urls:
                        candidate_urls.append(u)
                if not resolved_title and chndoi_res.title:
                    resolved_title = chndoi_res.title

            if not candidate_urls and extra.get("pdf_url") and not _is_aggregator_host(str(extra["pdf_url"])):
                candidate_urls.append(str(extra["pdf_url"]))

            if not candidate_urls:
                return CNDownloadResult(
                    success=False,
                    status="failed",
                    source=self.source_id,
                    channel="editorial_direct",
                    format="none",
                    title=resolved_title,
                    doi=resolved_doi,
                    error_code="no_journal_direct_url",
                    error_detail="No non-aggregator Chinese journal or SciEngine URL found",
                    attempts=attempts,
                )

            for landing in candidate_urls:
                if urlparse(landing).path.lower().endswith(".pdf"):
                    try:
                        fmt, saved_path, reason, status_code = self._download_pdf_url(
                            http_client, landing, out_path, referer=landing, cookies=cookies
                        )
                        attempts.append({"channel": "editorial_direct", "stage": "pdf_download", "url": landing, "status": reason, "http_status": status_code})
                        if fmt == "pdf" and saved_path is not None:
                            return CNDownloadResult(
                                success=True,
                                status="archived",
                                source="editorial_direct",
                                channel="editorial_direct",
                                file_path=str(saved_path),
                                format="pdf",
                                title=resolved_title,
                                doi=resolved_doi,
                                url=landing,
                                attempts=attempts,
                            )
                    except Exception as exc:
                        attempts.append({"channel": "editorial_direct", "stage": "pdf_download", "url": landing, "status": "error", "detail": str(exc)})
                    continue

                try:
                    resp = self._http_get(http_client, landing, cookies=cookies)
                    final_url = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append({"channel": "editorial_direct", "stage": "landing", "url": landing, "status": "error", "error_code": f"http_{resp.status_code}"})
                        continue
                    if resp.content.lstrip().startswith(b"%PDF-"):
                        fmt, saved_path, reason = self._save_validated_binary(
                            resp.content, out_path, content_type=resp.headers.get("content-type", ""), final_url=final_url
                        )
                        if fmt == "pdf" and saved_path:
                            attempts.append({"channel": "editorial_direct", "stage": "direct_pdf", "url": final_url, "status": "success"})
                            return CNDownloadResult(
                                success=True,
                                status="archived",
                                source="editorial_direct",
                                channel="editorial_direct",
                                file_path=str(saved_path),
                                format="pdf",
                                title=resolved_title,
                                doi=resolved_doi,
                                url=final_url,
                                attempts=attempts,
                            )

                    extracted = self.extract(decode_cn_response(resp), url=final_url)
                    if extracted.title and not resolved_title:
                        resolved_title = extracted.title
                    if extracted.doi and not resolved_doi:
                        resolved_doi = extracted.doi

                    for pdf_url in extracted.pdf_urls:
                        try:
                            fmt, saved_path, reason, status_code = self._download_pdf_url(
                                http_client, pdf_url, out_path, referer=final_url, cookies=cookies
                            )
                            attempts.append(
                                {
                                    "channel": f"editorial_{extracted.platform}",
                                    "stage": "pdf_download",
                                    "url": pdf_url,
                                    "status": reason,
                                    "http_status": status_code,
                                }
                            )
                            if fmt == "pdf" and saved_path is not None:
                                return CNDownloadResult(
                                    success=True,
                                    status="archived",
                                    source=f"editorial_{extracted.platform}",
                                    channel=f"editorial_{extracted.platform}",
                                    file_path=str(saved_path),
                                    format="pdf",
                                    title=resolved_title,
                                    doi=resolved_doi,
                                    url=final_url,
                                    attempts=attempts,
                                    extra={"platform": extracted.platform, "article_id": extracted.article_id, "file_no": extracted.file_no},
                                )
                        except Exception as exc:
                            attempts.append({"channel": f"editorial_{extracted.platform}", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)})
                except Exception as exc:
                    attempts.append({"channel": "editorial_direct", "stage": "landing", "url": landing, "status": "error", "detail": str(exc)})

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="editorial_direct",
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                url=candidate_urls[0],
                error_code="editorial_pdf_unavailable",
                error_detail="Editorial templates found no downloadable PDF",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = [
    "ChineseEditorialExtractor",
    "ChndoiResolution",
    "EditorialExtractionResult",
    "parse_chndoi_handler",
]

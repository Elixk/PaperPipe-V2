"""Patyee (壹专利检索分析数据库 www.patyee.com) CARSI patent adapter."""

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

PATYEE_BASE_URL = "https://www.patyee.com/"
PATYEE_CARSI_URL = "https://www.patyee.com/home"

_PATENT_NO_RE = re.compile(r"\b(?:CN|US|EP|WO|JP|KR)\d{6,14}[A-Z]\d?\b", re.I)


def parse_patyee_detail_page(html_text: str, base_url: str = PATYEE_BASE_URL) -> dict[str, Any]:
    """Parse Patyee (壹专利) patent detail page for specification PDF links and structured claims/abstract."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.patent-title, .detail-title h1, .pat-title, h1")
        if title_node:
            title = normalize_cn_title(title_node.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pub_no = ""
    pub_node = soup.select_one(".pub-no, .publication-number, [data-pub-no]")
    if pub_node:
        pub_no = normalize_cn_text(str(pub_node.get("data-pub-no") or pub_node.get_text(" ", strip=True)))
    if not pub_no:
        m_no = _PATENT_NO_RE.search(text)
        if m_no:
            pub_no = m_no.group(0).upper()

    applicant_node = soup.select_one(".applicant, .assignee, .pat-applicant")
    applicant = normalize_cn_text(applicant_node.get_text(" ", strip=True)) if applicant_node else ""

    ipc_node = soup.select_one(".ipc-code, .pat-ipc")
    ipc = normalize_cn_text(ipc_node.get_text(" ", strip=True)) if ipc_node else ""

    abstract_node = soup.select_one(".patent-abstract, .abstract-content, #abstract")
    abstract_text = normalize_cn_text(abstract_node.get_text("\n", strip=True)) if abstract_node else ""

    claims_node = soup.select_one(".patent-claims, .claims-content, #claims")
    claims_text = normalize_cn_text(claims_node.get_text("\n", strip=True)) if claims_node else ""

    pdf_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        if any(
            m in label
            for m in (".pdf", "pdf下载", "下载说明书", "专利说明书", "全文下载", "downloadpdf", "/pdf/")
        ):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    for pat in (r'["\'](?:pdfUrl|specPdfUrl|fulltextPdfUrl|downUrl)["\']\s*:\s*["\']([^"\']+)["\']',):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    has_content = bool(deduped_pdfs or abstract_text or claims_text)
    is_carsi = looks_like_carsi_wayf(text, base_url)
    return {
        "title": title,
        "publication_no": pub_no,
        "applicant": applicant,
        "ipc": ipc,
        "abstract": abstract_text,
        "claims": claims_text,
        "pdf_urls": deduped_pdfs,
        "carsi_entry": is_carsi,
        "is_login": (looks_like_login_page(text, base_url) or is_carsi) and not has_content,
        "no_entitlement": looks_like_no_entitlement(text) and not has_content,
    }


class PatyeeAdapter(BaseCNAdapter):
    """Patyee (壹专利检索分析数据库 www.patyee.com) CARSI patent downloader."""

    source_id = "patyee"
    display_name = "壹专利检索分析数据库 (Patyee)"
    domains = ("patyee.com", "www.patyee.com")
    carsi_login_url = PATYEE_CARSI_URL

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
        """Download patent specification PDF or structured patent Markdown from Patyee."""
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
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="PatyeeAdapter requires a patyee.com patent detail URL or pdf_url",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            detail: dict[str, Any] = {
                "title": resolved_title,
                "publication_no": str(extra.get("publication_no") or ""),
                "applicant": "",
                "ipc": "",
                "abstract": "",
                "claims": "",
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
            }
            referer = resolved_url or PATYEE_BASE_URL

            if resolved_url:
                try:
                    resp = self._http_get(
                        http_client,
                        resolved_url,
                        cookies=cookies,
                        headers={"Referer": PATYEE_BASE_URL},
                    )
                    html_text = decode_cn_response(resp)
                    parsed = parse_patyee_detail_page(html_text, base_url=str(resp.url))
                    detail.update(parsed)
                    if extra.get("pdf_url") and extra["pdf_url"] not in detail["pdf_urls"]:
                        detail["pdf_urls"].insert(0, str(extra["pdf_url"]))
                    resolved_title = detail.get("title") or resolved_title
                    referer = str(resp.url)
                    attempts.append({"stage": "detail", "url": resolved_url, "status": resp.status_code})
                except httpx.HTTPError as exc:
                    attempts.append({"stage": "detail", "url": resolved_url, "error": str(exc)})
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=resolved_url,
                        error_code="network_error",
                        error_detail=str(exc),
                        attempts=attempts,
                    )

                if detail.get("is_login"):
                    return CNDownloadResult(
                        success=False,
                        status="needs_human_auth",
                        source=self.source_id,
                        channel="carsi",
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=referer,
                        error_code="needs_human_auth",
                        error_detail="Patyee (壹专利) requires Guangxi University CARSI authentication",
                        attempts=attempts,
                    )
                if detail.get("no_entitlement"):
                    return CNDownloadResult(
                        success=False,
                        status="no_entitlement",
                        source=self.source_id,
                        channel="carsi",
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=referer,
                        error_code="no_entitlement",
                        error_detail="Institution has no entitlement for this Patyee patent document",
                        attempts=attempts,
                    )

            for pdf_url in detail.get("pdf_urls") or []:
                try:
                    fmt, saved_path, reason, status_code = self._download_pdf_url(
                        http_client,
                        pdf_url,
                        out_path,
                        referer=referer,
                        cookies=cookies,
                    )
                    attempts.append({"stage": "pdf", "url": pdf_url, "status": status_code, "format": fmt, "reason": reason})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="carsi",
                            file_path=str(saved_path),
                            format="pdf",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=pdf_url,
                            attempts=attempts,
                            extra={
                                "publication_no": detail.get("publication_no", ""),
                                "applicant": detail.get("applicant", ""),
                                "ipc": detail.get("ipc", ""),
                            },
                        )
                except httpx.HTTPError as exc:
                    attempts.append({"stage": "pdf", "url": pdf_url, "error": str(exc)})

            # Structured patent abstract + claims Markdown fallback (never fake PDF)
            abstract_txt = str(detail.get("abstract") or "").strip()
            claims_txt = str(detail.get("claims") or "").strip()
            if abstract_txt or claims_txt:
                md_path = out_path.with_suffix(".md")
                md_path.parent.mkdir(parents=True, exist_ok=True)
                lines = [f"# {resolved_title or '壹专利文献'}"]
                if detail.get("publication_no"):
                    lines.append(f"- 公开(公告)号：{detail['publication_no']}")
                if detail.get("applicant"):
                    lines.append(f"- 申请人：{detail['applicant']}")
                if detail.get("ipc"):
                    lines.append(f"- IPC 分类号：{detail['ipc']}")
                if resolved_url:
                    lines.append(f"- 原始链接：{resolved_url}")
                if abstract_txt:
                    lines.append(f"\n## 摘要\n\n{abstract_txt}")
                if claims_txt:
                    lines.append(f"\n## 权利要求书\n\n{claims_txt}")
                md_body = "\n".join(lines).strip() + "\n"
                md_path.write_text(md_body, encoding="utf-8")
                return CNDownloadResult(
                    success=True,
                    status="archived",
                    source=self.source_id,
                    channel="carsi_patent_markdown",
                    file_path=str(md_path),
                    format="html",
                    title=resolved_title,
                    doi=resolved_doi,
                    url=referer,
                    attempts=attempts,
                    extra={
                        "publication_no": detail.get("publication_no", ""),
                        "applicant": detail.get("applicant", ""),
                        "ipc": detail.get("ipc", ""),
                        "markdown_chars": len(md_body),
                    },
                )

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel="carsi",
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_or_claims_found",
                error_detail="No patent specification PDF or structured text extracted from Patyee",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()

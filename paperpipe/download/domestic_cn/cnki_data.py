"""CNKI China Socioeconomic Big Data Research Platform (data.cnki.net) adapter."""

from __future__ import annotations

import html as _html
import json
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
    rewrite_webvpn_url,
)

CNKI_DATA_BASE_URL = "https://data.cnki.net/"
CNKI_DATA_CARSI_URL = "https://fsso.cnki.net/"


def parse_cnki_data_detail_page(
    html_text: str, base_url: str = CNKI_DATA_BASE_URL
) -> dict[str, Any]:
    """Parse data.cnki.net yearbook/statistical dataset page for PDF/table downloads and Markdown data."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.yearbook-title, h1.doc-title, .title-box h1, h1")
        if title_node:
            title = normalize_cn_title(title_node.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pdf_urls: list[str] = []
    data_export_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        abs_u = BaseCNAdapter._make_absolute(href, base_url)
        if any(m in label for m in (".pdf", "pdf下载", "下载pdf", "整本下载", "downloadpdf", "dflag=pdfdown")):
            pdf_urls.append(abs_u)
        elif any(m in label for m in (".xls", ".xlsx", ".csv", "excel下载", "导出数据", "exportexcel")):
            data_export_urls.append(abs_u)

    for pat in (r'["\'](?:pdfUrl|downUrl|pdfDownUrl)["\']\s*:\s*["\']([^"\']+)["\']',):
        for match in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(match.group(1)), base_url))

    # Extract structured statistical table rows for HTML-only indicator datasets
    table_lines: list[str] = []
    for table in soup.select("table.stat-table, table.data-table, table")[:2]:
        rows = table.find_all("tr")
        if not rows:
            continue
        for idx, tr in enumerate(rows[:40]):
            cells = [normalize_cn_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            if not any(cells):
                continue
            table_lines.append("| " + " | ".join(cells) + " |")
            if idx == 0:
                table_lines.append("| " + " | ".join(["---"] * len(cells)) + " |")

    summary_node = soup.select_one(".yearbook-summary, .data-summary, .abstract, .desc")
    summary_text = normalize_cn_text(summary_node.get_text("\n", strip=True)) if summary_node else ""
    yearbook_node = soup.select_one(".yearbook-source, .source-name, .meta-source")
    yearbook_source = (
        normalize_cn_text(yearbook_node.get_text(" ", strip=True)) if yearbook_node else (meta.get("journal") or "")
    )

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    deduped_exports = list(dict.fromkeys(u for u in data_export_urls if u))
    has_content = bool(deduped_pdfs or table_lines or summary_text)
    is_carsi = looks_like_carsi_wayf(text, base_url)
    return {
        "title": title,
        "yearbook_source": yearbook_source,
        "year": meta.get("year"),
        "pdf_urls": deduped_pdfs,
        "data_export_urls": deduped_exports,
        "table_markdown": "\n".join(table_lines),
        "summary_text": summary_text,
        "carsi_entry": is_carsi,
        "is_login": (looks_like_login_page(text, base_url) or is_carsi) and not has_content,
        "no_entitlement": looks_like_no_entitlement(text) and not has_content,
    }


def load_gxu_carsi_cn_catalog() -> dict[str, Any]:
    """Load the official Guangxi University Chinese CARSI database catalog."""
    catalog_path = Path(__file__).resolve().parents[2] / "auth" / "data" / "gxu_carsi_cn_catalog.json"
    return json.loads(catalog_path.read_text(encoding="utf-8"))


class CNKIDataAdapter(BaseCNAdapter):
    """CNKI China Socioeconomic Big Data Research Platform (data.cnki.net) CARSI/WebVPN adapter."""

    source_id = "cnki_data"
    display_name = "CNKI中国经济社会大数据研究平台"
    domains = ("data.cnki.net",)
    carsi_login_url = CNKI_DATA_CARSI_URL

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
        webvpn_cookies: dict[str, str] | None = None,
    ) -> CNDownloadResult:
        """Download a data.cnki.net yearbook PDF or structured statistical table Markdown via CARSI/WebVPN."""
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
                error_detail="CNKIDataAdapter requires a data.cnki.net URL or pdf_url",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            channel_used = "carsi"
            detail: dict[str, Any] = {
                "title": resolved_title,
                "yearbook_source": "",
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
                "data_export_urls": [],
                "table_markdown": "",
                "summary_text": "",
            }
            referer = resolved_url or CNKI_DATA_BASE_URL

            if resolved_url:
                fetch_candidates: list[tuple[str, str, dict[str, str] | None]] = [
                    ("carsi", resolved_url, cookies),
                ]
                vpn_host = self.config.institution.webvpn_host.strip()
                if vpn_host:
                    fetch_candidates.append(
                        ("webvpn", rewrite_webvpn_url(resolved_url, vpn_host), webvpn_cookies or cookies)
                    )

                html_text = ""
                final_url = resolved_url
                last_err = ""
                for ch_name, fetch_url, ch_cookies in fetch_candidates:
                    try:
                        resp = self._http_get(
                            http_client,
                            fetch_url,
                            cookies=ch_cookies,
                            headers={"Referer": CNKI_DATA_BASE_URL},
                        )
                        html_text = decode_cn_response(resp)
                        final_url = str(resp.url)
                        channel_used = ch_name
                        attempts.append({"stage": f"detail_{ch_name}", "url": fetch_url, "status": resp.status_code})
                        break
                    except httpx.HTTPError as exc:
                        last_err = str(exc)
                        attempts.append({"stage": f"detail_{ch_name}", "url": fetch_url, "error": last_err})
                        continue

                if not html_text:
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=resolved_url,
                        error_code="network_error",
                        error_detail=last_err or "data.cnki.net unreachable on CARSI and WebVPN",
                        attempts=attempts,
                    )

                parsed = parse_cnki_data_detail_page(html_text, base_url=final_url)
                detail.update(parsed)
                if extra.get("pdf_url") and extra["pdf_url"] not in detail["pdf_urls"]:
                    detail["pdf_urls"].insert(0, str(extra["pdf_url"]))
                resolved_title = detail.get("title") or resolved_title
                referer = final_url

                if detail.get("is_login"):
                    return CNDownloadResult(
                        success=False,
                        status="needs_human_auth",
                        source=self.source_id,
                        channel=channel_used,
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=referer,
                        error_code="needs_human_auth",
                        error_detail="data.cnki.net requires Guangxi University CARSI or WebVPN authentication",
                        attempts=attempts,
                    )
                if detail.get("no_entitlement"):
                    return CNDownloadResult(
                        success=False,
                        status="no_entitlement",
                        source=self.source_id,
                        channel=channel_used,
                        format="none",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=referer,
                        error_code="no_entitlement",
                        error_detail="Institution has no entitlement for this CNKI Data yearbook/dataset",
                        attempts=attempts,
                    )

            for pdf_url in detail.get("pdf_urls") or []:
                dl_url = (
                    rewrite_webvpn_url(pdf_url, self.config.institution.webvpn_host.strip())
                    if channel_used == "webvpn" and self.config.institution.webvpn_host.strip()
                    else pdf_url
                )
                try:
                    fmt, saved_path, reason, status_code = self._download_pdf_url(
                        http_client,
                        dl_url,
                        out_path,
                        referer=referer,
                        cookies=webvpn_cookies if channel_used == "webvpn" else cookies,
                    )
                    attempts.append({"stage": "pdf", "url": dl_url, "status": status_code, "format": fmt, "reason": reason})
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel=channel_used,
                            file_path=str(saved_path),
                            format="pdf",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=dl_url,
                            attempts=attempts,
                            extra={
                                "yearbook_source": detail.get("yearbook_source", ""),
                                "data_export_urls": detail.get("data_export_urls", []),
                            },
                        )
                except httpx.HTTPError as exc:
                    attempts.append({"stage": "pdf", "url": dl_url, "error": str(exc)})

            # Structured statistical table / socioeconomic summary Markdown fallback (never fake PDF)
            table_md = str(detail.get("table_markdown") or "").strip()
            summary_txt = str(detail.get("summary_text") or "").strip()
            if table_md or summary_txt:
                md_path = out_path.with_suffix(".md")
                md_path.parent.mkdir(parents=True, exist_ok=True)
                sections = [f"# {resolved_title or 'CNKI 中国经济社会大数据报告'}"]
                if detail.get("yearbook_source"):
                    sections.append(f"- 来源年鉴：{detail['yearbook_source']}")
                if resolved_url:
                    sections.append(f"- 原始链接：{resolved_url}")
                if summary_txt:
                    sections.append(f"\n## 指标说明\n\n{summary_txt}")
                if table_md:
                    sections.append(f"\n## 统计数据表\n\n{table_md}")
                md_body = "\n".join(sections).strip() + "\n"
                md_path.write_text(md_body, encoding="utf-8")
                return CNDownloadResult(
                    success=True,
                    status="archived",
                    source=self.source_id,
                    channel=f"{channel_used}_table_markdown",
                    file_path=str(md_path),
                    format="html",
                    title=resolved_title,
                    doi=resolved_doi,
                    url=referer,
                    attempts=attempts,
                    extra={
                        "yearbook_source": detail.get("yearbook_source", ""),
                        "data_export_urls": detail.get("data_export_urls", []),
                        "markdown_chars": len(md_body),
                    },
                )

            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                channel=channel_used,
                format="none",
                title=resolved_title,
                doi=resolved_doi,
                url=referer,
                error_code="no_pdf_or_table_found",
                error_detail="No downloadable PDF or statistical table extracted from data.cnki.net",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()

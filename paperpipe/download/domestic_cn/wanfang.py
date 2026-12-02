"""Wanfang Data adapter (journal, dissertation, conference, patent, and tech report)."""

from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import CandidatePaper, PaperStatus

from .base import (
    BaseCNAdapter,
    CNDownloadResult,
    decode_cn_bytes,
    decode_cn_response,
    extract_citation_meta,
    looks_like_login_page,
    looks_like_no_entitlement,
    normalize_cn_title,
)

WANFANG_FSSO_URL = "https://fsso.wanfangdata.com.cn/"
WANFANG_DETAIL_BASE = "https://d.wanfangdata.com.cn"
WANFANG_GRPC_DETAIL_URL = "https://d.wanfangdata.com.cn/Detail.DetailService/getDetailInFormation"

_RESOURCE_TYPE_PREFIX = {
    "periodical": "perio_",
    "thesis": "thesis_",
    "degree": "thesis_",
    "conference": "conf_",
    "patent": "patent_",
    "tech": "tech_",
    "report": "tech_",
}

_URL_KIND_RE = re.compile(
    r"/(?P<kind>periodical|thesis|degree|conference|patent|tech)/(?P<id>[^/?#]+)",
    re.I,
)


def extract_wanfang_resource(url: str) -> tuple[str, str]:
    """Extract ``(kind, resource_id)`` from a Wanfang detail URL."""
    match = _URL_KIND_RE.search(url or "")
    if not match:
        return "", ""
    return match.group("kind").lower(), unquote(match.group("id"))


def build_wanfang_detail_frame(resource_id: str, resource_type: str = "Periodical") -> bytes:
    """Build a gRPC-web binary frame for Wanfang's ``getDetailInFormation`` endpoint."""

    def _varint(val: int) -> bytes:
        out = bytearray()
        while True:
            chunk = val & 0x7F
            val >>= 7
            if val:
                out.append(chunk | 0x80)
            else:
                out.append(chunk)
                return bytes(out)

    def _field(num: int, data: bytes) -> bytes:
        return bytes([(num << 3) | 2]) + _varint(len(data)) + data

    payload = b"".join(
        [
            _field(1, resource_type.encode("utf-8")),
            _field(2, resource_id.encode("utf-8")),
            _field(3, b"ONLINE_READ"),
            _field(3, b"DOWNLOAD"),
        ]
    )
    return b"\x00" + len(payload).to_bytes(4, "big") + payload


def _read_varint(buf: bytes, index: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while index < len(buf):
        b = buf[index]
        index += 1
        value |= (b & 0x7F) << shift
        if not (b & 0x80):
            return value, index
        shift += 7
        if shift > 63:
            break
    raise ValueError("truncated varint")


def _proto_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    fields: list[tuple[int, int, Any]] = []
    idx = 0
    while idx < len(buf):
        key, idx = _read_varint(buf, idx)
        num, wire = key >> 3, key & 0x07
        if num <= 0:
            break
        if wire == 0:
            val, idx = _read_varint(buf, idx)
        elif wire == 2:
            length, idx = _read_varint(buf, idx)
            val = buf[idx : idx + length]
            idx += length
        elif wire == 5:
            val = buf[idx : idx + 4]
            idx += 4
        elif wire == 1:
            val = buf[idx : idx + 8]
            idx += 8
        else:
            break
        fields.append((num, wire, val))
    return fields


def _find_proto_message(buf: bytes, target: int, depth: int = 0) -> bytes | None:
    if depth > 3:
        return None
    try:
        fields = _proto_fields(buf)
    except ValueError:
        return None
    for num, wire, val in fields:
        if num == target and wire == 2:
            return val
        if wire == 2:
            nested = _find_proto_message(val, target, depth + 1)
            if nested is not None:
                return nested
    return None


def parse_wanfang_detail_proto(data: bytes) -> dict[str, Any]:
    """Decode Wanfang gRPC-web protobuf response (field 103) into article metadata & file_id."""
    if not data:
        return {}
    payload = data[5:] if data[:1] == b"\x00" and len(data) >= 5 else data
    article = _find_proto_message(payload, 103)
    if article is None:
        return {}
    try:
        fields = _proto_fields(article)
    except ValueError:
        return {}

    result: dict[str, Any] = {}
    titles: list[str] = []
    authors: list[str] = []
    journals: list[str] = []
    for num, wire, val in fields:
        if wire == 0 and num == 33:
            result.setdefault("year", int(val))
            continue
        if wire != 2:
            continue
        text = decode_cn_bytes(val)
        if not text:
            continue
        if num == 1:
            result.setdefault("file_id", text)
        elif num == 2:
            titles.append(text)
        elif num == 3:
            authors.append(text)
        elif num == 20:
            result.setdefault("abstract", text)
        elif num == 24:
            journals.append(text)
        elif num == 41:
            result.setdefault("doi", text)
        elif num == 45:
            result.setdefault("issn", text)

    if titles:
        result["title"] = normalize_cn_title(titles[0])
    if journals:
        result["journal"] = journals[0]
    if authors:
        result["authors"] = authors
    return result


def parse_wanfang_detail_html(html_text: str, base_url: str = WANFANG_DETAIL_BASE) -> dict[str, Any]:
    """Parse Wanfang detail HTML (periodical/thesis/conference/patent/report) for metadata & PDF links."""
    text = html_text or ""
    meta = extract_citation_meta(text)
    soup = BeautifulSoup(text, "html.parser")

    kind, wf_id = extract_wanfang_resource(base_url)
    title = meta.get("title") or ""
    if not title:
        title_node = soup.select_one("h1.detail-title, .detailTitleCn, .title-cn, h1")
        if title_node:
            title = normalize_cn_title(title_node.get_text(" ", strip=True))
    if not title and soup.title:
        title = normalize_cn_title(soup.title.get_text(" ", strip=True))

    pdf_urls: list[str] = []
    if meta.get("pdf_url"):
        pdf_urls.append(BaseCNAdapter._make_absolute(meta["pdf_url"], base_url))

    # iframe downloadIframe / NewFulltext (two-hop download wrapper page)
    for iframe in soup.find_all("iframe", src=True):
        src = (iframe.get("src") or "").strip()
        if src and ("newfulltext" in src.lower() or "download" in src.lower() or ".pdf" in src.lower()):
            pdf_urls.insert(0, BaseCNAdapter._make_absolute(src, base_url))

    for anchor in soup.find_all("a", href=True):
        href = (anchor.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "#", "mailto:")):
            continue
        label = f"{href} {anchor.get_text(' ', strip=True)}".lower()
        if any(
            m in label
            for m in (
                "newfulltext",
                "file/download",
                ".pdf",
                "pdf下载",
                "下载pdf",
                "下载全文",
                "全文下载",
                "原文下载",
                "下载专利",
                "下载报告",
            )
        ):
            pdf_urls.append(BaseCNAdapter._make_absolute(href, base_url))

    # Embedded JSON/JS file_id or downloadUrl
    file_id = ""
    file_id_match = re.search(r'["\'](?:fileId|file_id|perioId)["\']\s*:\s*["\']([^"\']+)["\']', text, re.I)
    if file_id_match:
        file_id = file_id_match.group(1).strip()

    for pat in (
        r'["\'](?:pdfUrl|pdf_url|downloadUrl|fulltextUrl)["\']\s*:\s*["\']([^"\']+)["\']',
        r'data-pdf-url\s*=\s*["\']([^"\']+)["\']',
    ):
        for m in re.finditer(pat, text, re.I):
            pdf_urls.append(BaseCNAdapter._make_absolute(_html.unescape(m.group(1)), base_url))

    deduped_pdfs = list(dict.fromkeys(u for u in pdf_urls if u))
    return {
        "title": title,
        "authors": meta.get("authors") or [],
        "journal": meta.get("journal") or "",
        "year": meta.get("year"),
        "doi": meta.get("doi") or "",
        "kind": kind or "periodical",
        "wanfang_id": wf_id,
        "file_id": file_id,
        "pdf_urls": deduped_pdfs,
        "is_login": looks_like_login_page(text, base_url) and not deduped_pdfs,
        "no_entitlement": looks_like_no_entitlement(text) and not deduped_pdfs,
    }


class WanfangAdapter(BaseCNAdapter):
    """Wanfang Data downloader supporting HTML/CARSI/two-hop/gRPC-web PDF extraction."""

    source_id = "wanfang"
    display_name = "万方数据"
    domains = (
        "wanfangdata.com.cn",
        "d.wanfangdata.com.cn",
        "fsso.wanfangdata.com.cn",
        "oss.wanfangdata.com.cn",
    )

    def _resolve_landing_url(self, doi: str, title: str, url: str, extra: dict[str, Any]) -> str:
        if url:
            return url
        wf_id = str(extra.get("wanfang_id") or "").strip()
        wf_kind = str(extra.get("wanfang_kind") or "periodical").strip()
        if wf_id:
            return f"{WANFANG_DETAIL_BASE}/{wf_kind}/{wf_id}"
        if doi:
            return f"https://doi.org/{doi}"
        return ""

    def _resolve_two_hop_pdf(
        self,
        client: httpx.Client,
        file_id: str,
        kind: str,
        cookies: dict[str, str] | None,
    ) -> str:
        if not file_id:
            return ""
        prefix = _RESOURCE_TYPE_PREFIX.get(kind, "perio_")
        dl_id = file_id if "_" in file_id else f"{prefix}{file_id}"
        page_url = f"https://oss.wanfangdata.com.cn/file/download/{dl_id}.aspx"
        resp = self._http_get(client, page_url, cookies=cookies)
        if resp.status_code >= 400:
            return ""
        parsed = parse_wanfang_detail_html(decode_cn_response(resp), base_url=str(resp.url))
        return parsed["pdf_urls"][0] if parsed["pdf_urls"] else ""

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
        use_carsi_probe: bool = False,
    ) -> CNDownloadResult:
        """Download full-text PDF from Wanfang across periodical/thesis/conference/patent/report."""
        resolved_doi, resolved_title, resolved_url, extra = self._unpack_target(
            target, doi=doi, title=title, url=url
        )
        landing_url = self._resolve_landing_url(resolved_doi, resolved_title, resolved_url, extra)
        out_path = Path(output_path)
        attempts: list[dict[str, Any]] = []

        if not landing_url and not extra.get("file_id") and not extra.get("pdf_url"):
            return CNDownloadResult(
                success=False,
                status="failed",
                source=self.source_id,
                title=resolved_title,
                doi=resolved_doi,
                error_code="missing_target",
                error_detail="Wanfang download requires URL, wanfang_id, or DOI",
            )

        http_client, should_close = self._resolve_client(client)
        try:
            if use_carsi_probe:
                try:
                    probe = self._http_get(http_client, WANFANG_FSSO_URL, cookies=cookies)
                    attempts.append(
                        {"channel": "carsi", "stage": "fsso_probe", "url": WANFANG_FSSO_URL, "status": f"http_{probe.status_code}"}
                    )
                except Exception as exc:
                    attempts.append(
                        {"channel": "carsi", "stage": "fsso_probe", "url": WANFANG_FSSO_URL, "status": "error", "detail": str(exc)}
                    )

            detail: dict[str, Any] = {
                "title": resolved_title,
                "doi": resolved_doi,
                "kind": str(extra.get("wanfang_kind") or "periodical"),
                "wanfang_id": str(extra.get("wanfang_id") or ""),
                "file_id": str(extra.get("file_id") or ""),
                "pdf_urls": [extra["pdf_url"]] if extra.get("pdf_url") else [],
            }
            referer = landing_url or WANFANG_DETAIL_BASE

            if landing_url:
                try:
                    resp = self._http_get(http_client, landing_url, cookies=cookies)
                    referer = str(resp.url)
                    if resp.status_code >= 400:
                        attempts.append(
                            {"channel": "wanfang", "stage": "landing", "url": landing_url, "status": "error", "error_code": f"http_{resp.status_code}"}
                        )
                        return CNDownloadResult(
                            success=False,
                            status="failed",
                            source=self.source_id,
                            channel="wanfang",
                            title=resolved_title,
                            doi=resolved_doi,
                            url=landing_url,
                            error_code=f"http_{resp.status_code}",
                            error_detail=f"Wanfang landing returned HTTP {resp.status_code}",
                            attempts=attempts,
                        )
                    if resp.content.lstrip().startswith(b"%PDF-"):
                        fmt, saved_path, reason = self._save_validated_binary(
                            resp.content,
                            out_path,
                            content_type=resp.headers.get("content-type", ""),
                            content_disposition=resp.headers.get("content-disposition", ""),
                            final_url=referer,
                        )
                        if fmt == "pdf" and saved_path:
                            attempts.append({"channel": "wanfang", "stage": "direct_pdf", "url": referer, "status": "success"})
                            return CNDownloadResult(
                                success=True,
                                status="archived",
                                source=self.source_id,
                                channel="wanfang",
                                file_path=str(saved_path),
                                format="pdf",
                                title=resolved_title,
                                doi=resolved_doi,
                                url=referer,
                                attempts=attempts,
                            )

                    parsed = parse_wanfang_detail_html(decode_cn_response(resp), base_url=referer)
                    detail.update({k: v for k, v in parsed.items() if v})
                    if parsed.get("is_login"):
                        attempts.append(
                            {"channel": "wanfang", "stage": "landing", "url": referer, "status": "needs_human_auth", "error_code": "login_required"}
                        )
                        return CNDownloadResult(
                            success=False,
                            status="needs_human_auth",
                            source=self.source_id,
                            channel="wanfang",
                            title=detail.get("title", resolved_title),
                            doi=detail.get("doi", resolved_doi),
                            url=referer,
                            error_code="needs_human_auth",
                            error_detail="Wanfang requires CARSI or campus IP login",
                            attempts=attempts,
                        )
                    if parsed.get("no_entitlement"):
                        attempts.append(
                            {"channel": "wanfang", "stage": "landing", "url": referer, "status": "no_entitlement", "error_code": "no_entitlement"}
                        )
                        return CNDownloadResult(
                            success=False,
                            status="no_entitlement",
                            source=self.source_id,
                            channel="wanfang",
                            title=detail.get("title", resolved_title),
                            doi=detail.get("doi", resolved_doi),
                            url=referer,
                            error_code="no_entitlement",
                            error_detail="Wanfang reports no institutional entitlement",
                            attempts=attempts,
                        )
                except Exception as exc:
                    attempts.append(
                        {"channel": "wanfang", "stage": "landing", "url": landing_url, "status": "error", "error_code": "transport_error", "detail": str(exc)}
                    )
                    return CNDownloadResult(
                        success=False,
                        status="failed",
                        source=self.source_id,
                        channel="wanfang",
                        title=resolved_title,
                        doi=resolved_doi,
                        url=landing_url,
                        error_code="transport_error",
                        error_detail=str(exc),
                        attempts=attempts,
                    )

            pdf_urls: list[str] = list(detail.get("pdf_urls") or [])
            if not pdf_urls and detail.get("wanfang_id") and not detail.get("file_id"):
                # Optional gRPC-web fallback when SPA HTML doesn't embed file_id
                try:
                    grpc_resp = self._http_post(
                        http_client,
                        WANFANG_GRPC_DETAIL_URL,
                        content=build_wanfang_detail_frame(detail["wanfang_id"]),
                        cookies=cookies,
                        headers={
                            "Content-Type": "application/grpc-web+proto",
                            "x-grpc-web": "1",
                            "Referer": referer,
                        },
                    )
                    if grpc_resp.status_code < 400:
                        grpc_meta = parse_wanfang_detail_proto(grpc_resp.content)
                        if grpc_meta.get("file_id"):
                            detail["file_id"] = grpc_meta["file_id"]
                        if grpc_meta.get("title") and not detail.get("title"):
                            detail["title"] = grpc_meta["title"]
                except Exception:
                    pass

            if not pdf_urls and detail.get("file_id"):
                try:
                    hop_url = self._resolve_two_hop_pdf(
                        http_client, str(detail["file_id"]), str(detail.get("kind") or "periodical"), cookies
                    )
                    if hop_url:
                        pdf_urls.append(hop_url)
                except Exception as exc:
                    attempts.append({"channel": "wanfang", "stage": "two_hop", "status": "error", "detail": str(exc)})

            saw_auth = False
            for pdf_url in pdf_urls:
                try:
                    fmt, saved_path, reason, status_code = self._download_pdf_url(
                        http_client, pdf_url, out_path, referer=referer, cookies=cookies
                    )
                    attempts.append(
                        {"channel": "wanfang", "stage": "pdf_download", "url": pdf_url, "status": reason, "http_status": status_code}
                    )
                    if fmt == "pdf" and saved_path is not None:
                        return CNDownloadResult(
                            success=True,
                            status="archived",
                            source=self.source_id,
                            channel="wanfang",
                            file_path=str(saved_path),
                            format="pdf",
                            title=str(detail.get("title") or resolved_title),
                            doi=str(detail.get("doi") or resolved_doi),
                            url=referer,
                            attempts=attempts,
                            extra={
                                "wanfang_id": detail.get("wanfang_id", ""),
                                "file_id": detail.get("file_id", ""),
                                "kind": detail.get("kind", ""),
                            },
                        )
                    if reason == "needs_human_auth":
                        saw_auth = True
                except Exception as exc:
                    attempts.append(
                        {"channel": "wanfang", "stage": "pdf_download", "url": pdf_url, "status": "error", "detail": str(exc)}
                    )

            final_status: PaperStatus = "needs_human_auth" if saw_auth else "failed"
            return CNDownloadResult(
                success=False,
                status=final_status,
                source=self.source_id,
                channel="wanfang",
                format="none",
                title=str(detail.get("title") or resolved_title),
                doi=str(detail.get("doi") or resolved_doi),
                url=referer,
                error_code="needs_human_auth" if saw_auth else "no_pdf_found",
                error_detail="Wanfang download failed to produce a valid PDF",
                attempts=attempts,
            )
        finally:
            if should_close:
                http_client.close()


__all__ = [
    "WANFANG_DETAIL_BASE",
    "WANFANG_FSSO_URL",
    "WanfangAdapter",
    "build_wanfang_detail_frame",
    "extract_wanfang_resource",
    "parse_wanfang_detail_html",
    "parse_wanfang_detail_proto",
]

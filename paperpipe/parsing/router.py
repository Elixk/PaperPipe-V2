"""Tiered PDF parsing router: local pymupdf4llm + optional remote Docling/DeepDoc with graceful fallback."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pymupdf
import pymupdf4llm
from pydantic import BaseModel

from paperpipe.core.config import RemoteParserConfig

MIN_VALID_PDF_BYTES = 4096
MAX_FULL_MD_BYTES = 35 * 1024 * 1024
MAX_LARGE_PDF_MD_PAGES = 40
DEFAULT_SCANNED_CHARS_PER_PAGE = 80.0


def is_valid_pdf_file(path: Path, *, min_bytes: int = MIN_VALID_PDF_BYTES) -> bool:
    """Validate PDF signature, minimum size, non-HTML payload, and PyMuPDF page readability."""
    try:
        p = Path(path)
        if not p.is_file():
            return False
        size = p.stat().st_size
        if size < min_bytes:
            return False
        head = p.read_bytes()[:64]
        head_lower = head.lstrip().lower()
        if head_lower.startswith((b"<!doctype", b"<html", b"<?xml", b"<head", b"<body")):
            return False
        if not head.startswith(b"%PDF-"):
            return False
        doc = pymupdf.open(str(p))
        try:
            return len(doc) > 0
        finally:
            doc.close()
    except (OSError, RuntimeError, ValueError):
        return False


class PDFInspection(BaseModel):
    """Structural PDF characteristics used for complexity-based routing."""

    pages: int
    size_bytes: int
    total_chars: int
    avg_chars_per_page: float
    is_scanned: bool
    image_pages: int = 0


class ParseResult(BaseModel):
    """Output of TieredParsingRouter including parser provenance and fallback details."""

    markdown: str
    parser_used: str
    policy_applied: str
    routed_to_remote: bool
    fallback_used: bool = False
    fallback_reason: str = ""
    pages: int
    size_bytes: int
    avg_chars_per_page: float
    is_scanned: bool
    md_chars: int
    md_truncated: bool = False


def inspect_pdf(
    pdf_path: Path,
    *,
    scanned_chars_threshold: float = DEFAULT_SCANNED_CHARS_PER_PAGE,
) -> PDFInspection:
    """Inspect page count, file size, and extractable text density per page."""
    p = Path(pdf_path)
    if not p.is_file():
        raise FileNotFoundError(f"PDF file not found: {p}")
    size_bytes = p.stat().st_size
    doc = pymupdf.open(str(p))
    try:
        pages = len(doc)
        if pages <= 0:
            raise ValueError(f"PDF has zero pages: {p}")
        total_chars = 0
        image_pages = 0
        for page in doc:
            txt = (page.get_text("text") or "").strip()
            total_chars += len(txt)
            if page.get_images():
                image_pages += 1
    finally:
        doc.close()

    avg_chars = total_chars / pages if pages > 0 else 0.0
    is_scanned = avg_chars < scanned_chars_threshold
    return PDFInspection(
        pages=pages,
        size_bytes=size_bytes,
        total_chars=total_chars,
        avg_chars_per_page=round(avg_chars, 2),
        is_scanned=is_scanned,
        image_pages=image_pages,
    )


class TieredParsingRouter:
    """Route PDF parsing across local ``pymupdf4llm`` and remote Docling/DeepDoc endpoints."""

    def __init__(
        self,
        cfg: RemoteParserConfig | None = None,
        *,
        client: httpx.Client | None = None,
        scanned_chars_threshold: float = DEFAULT_SCANNED_CHARS_PER_PAGE,
        max_full_md_bytes: int = MAX_FULL_MD_BYTES,
        max_large_pdf_md_pages: int = MAX_LARGE_PDF_MD_PAGES,
    ) -> None:
        self.cfg = cfg or RemoteParserConfig()
        self._client = client
        self.scanned_chars_threshold = scanned_chars_threshold
        self.max_full_md_bytes = max_full_md_bytes
        self.max_large_pdf_md_pages = max_large_pdf_md_pages

    def inspect(self, pdf_path: Path) -> PDFInspection:
        return inspect_pdf(pdf_path, scanned_chars_threshold=self.scanned_chars_threshold)

    def should_route_remote(self, inspection: PDFInspection) -> tuple[bool, str]:
        policy = (self.cfg.route_policy or "local_only").strip().lower()
        if policy == "local_only":
            return False, "policy_local_only"
        if not self.cfg.enabled or not self.cfg.endpoint_url.strip():
            return False, "remote_parser_disabled_or_unconfigured"
        if policy == "remote_first":
            return True, "policy_remote_first"
        if policy == "complexity":
            if inspection.pages >= self.cfg.complexity_min_pages:
                return True, f"complexity_pages>={self.cfg.complexity_min_pages}"
            if inspection.size_bytes >= self.cfg.complexity_min_bytes:
                return True, f"complexity_bytes>={self.cfg.complexity_min_bytes}"
            if self.cfg.route_scanned_pdfs and inspection.is_scanned:
                return True, "complexity_scanned_pdf"
            return False, "below_complexity_thresholds"
        return False, f"unknown_policy_{policy}"

    def parse(
        self,
        pdf_path: Path | str,
        *,
        client: httpx.Client | None = None,
    ) -> ParseResult:
        p = Path(pdf_path)
        inspection = self.inspect(p)
        policy = (self.cfg.route_policy or "local_only").strip().lower()
        use_remote, route_reason = self.should_route_remote(inspection)

        if use_remote:
            provider = self._resolve_provider()
            try:
                md_text = self._parse_remote(p, provider=provider, client=client)
                return ParseResult(
                    markdown=md_text,
                    parser_used=provider,
                    policy_applied=f"{policy}:{route_reason}",
                    routed_to_remote=True,
                    fallback_used=False,
                    fallback_reason="",
                    pages=inspection.pages,
                    size_bytes=inspection.size_bytes,
                    avg_chars_per_page=inspection.avg_chars_per_page,
                    is_scanned=inspection.is_scanned,
                    md_chars=len(md_text),
                    md_truncated=False,
                )
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as exc:
                md_text, md_truncated = self._parse_local(p, inspection)
                return ParseResult(
                    markdown=md_text,
                    parser_used="pymupdf4llm",
                    policy_applied=f"{policy}:{route_reason}",
                    routed_to_remote=False,
                    fallback_used=True,
                    fallback_reason=f"remote_{provider}_failed: {exc}",
                    pages=inspection.pages,
                    size_bytes=inspection.size_bytes,
                    avg_chars_per_page=inspection.avg_chars_per_page,
                    is_scanned=inspection.is_scanned,
                    md_chars=len(md_text),
                    md_truncated=md_truncated,
                )

        md_text, md_truncated = self._parse_local(p, inspection)
        return ParseResult(
            markdown=md_text,
            parser_used="pymupdf4llm",
            policy_applied=f"{policy}:{route_reason}",
            routed_to_remote=False,
            fallback_used=False,
            fallback_reason="",
            pages=inspection.pages,
            size_bytes=inspection.size_bytes,
            avg_chars_per_page=inspection.avg_chars_per_page,
            is_scanned=inspection.is_scanned,
            md_chars=len(md_text),
            md_truncated=md_truncated,
        )

    def _resolve_provider(self) -> str:
        prov = (self.cfg.provider or "docling").strip().lower()
        if prov == "auto":
            if "deepdoc" in self.cfg.endpoint_url.lower():
                return "deepdoc"
            return "docling"
        if prov in ("docling", "deepdoc"):
            return prov
        return "docling"

    def _resolve_remote_url(self, provider: str) -> str:
        raw = self.cfg.endpoint_url.strip()
        parsed = urlparse(raw)
        if not parsed.path or parsed.path == "/":
            base = raw.rstrip("/")
            suffix = "/api/v1/parse" if provider == "deepdoc" else "/v1/convert/file"
            return f"{base}{suffix}"
        return raw

    def _parse_remote(
        self,
        pdf_path: Path,
        *,
        provider: str,
        client: httpx.Client | None = None,
    ) -> str:
        url = self._resolve_remote_url(provider)
        headers: dict[str, str] = {}
        api_key = self.cfg.resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.cfg.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            pdf_bytes = pdf_path.read_bytes()
            files = {"file": (pdf_path.name, pdf_bytes, "application/pdf")}
            data = {"provider": provider, "to_formats": "md"}
            resp = active_client.post(url, headers=headers, files=files, data=data)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if "json" in ctype or resp.text.lstrip().startswith("{"):
                payload = resp.json()
                md = self._extract_markdown_from_payload(payload)
            else:
                md = resp.text
        finally:
            if owns_client:
                active_client.close()

        cleaned = (md or "").strip()
        if not cleaned:
            raise ValueError(f"Empty markdown returned by remote {provider} parser")
        return cleaned

    @staticmethod
    def _extract_markdown_from_payload(payload: Any) -> str:
        if not isinstance(payload, dict):
            return ""
        doc = payload.get("document")
        if isinstance(doc, dict):
            for key in ("md_content", "markdown", "text", "content"):
                val = doc.get(key)
                if isinstance(val, str) and val.strip():
                    return val
        data = payload.get("data")
        if isinstance(data, dict):
            for key in ("md_content", "markdown", "text", "content"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val
            chunks = data.get("chunks")
            if isinstance(chunks, list):
                joined = _join_chunks(chunks)
                if joined:
                    return joined
        for key in ("md_content", "markdown", "text", "content"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val
        chunks = payload.get("chunks")
        if isinstance(chunks, list):
            return _join_chunks(chunks)
        return ""

    def _parse_local(self, pdf_path: Path, inspection: PDFInspection) -> tuple[str, bool]:
        truncated = (
            inspection.size_bytes > self.max_full_md_bytes
            and inspection.pages > self.max_large_pdf_md_pages
        )
        page_indices = list(range(self.max_large_pdf_md_pages)) if truncated else None
        if truncated:
            md_text = pymupdf4llm.to_markdown(str(pdf_path), pages=page_indices)
        else:
            md_text = pymupdf4llm.to_markdown(str(pdf_path))

        # Some single-block layout PDFs are filtered out by layout heuristics; retain plain text if present.
        if not md_text.strip() and inspection.total_chars > 0:
            doc = pymupdf.open(str(pdf_path))
            try:
                indices = page_indices if page_indices is not None else range(len(doc))
                chunks: list[str] = []
                for idx in indices:
                    txt = (doc[idx].get_text("text") or "").strip()
                    if txt:
                        chunks.append(txt)
                md_text = "\n\n".join(chunks)
            finally:
                doc.close()

        return md_text, truncated


def _join_chunks(chunks: list[Any]) -> str:
    parts: list[str] = []
    for ch in chunks:
        if isinstance(ch, str) and ch.strip():
            parts.append(ch.strip())
        elif isinstance(ch, dict):
            for key in ("markdown", "text", "content"):
                val = ch.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
                    break
    return "\n\n".join(parts)


__all__ = [
    "DEFAULT_SCANNED_CHARS_PER_PAGE",
    "MAX_FULL_MD_BYTES",
    "MAX_LARGE_PDF_MD_PAGES",
    "MIN_VALID_PDF_BYTES",
    "PDFInspection",
    "ParseResult",
    "TieredParsingRouter",
    "inspect_pdf",
    "is_valid_pdf_file",
]

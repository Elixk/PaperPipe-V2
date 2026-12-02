"""Strict PDF validation guard rejecting HTML login pages, previews, and corrupt files."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

try:
    import pymupdf
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore[no-redef]

MIN_VALID_PDF_BYTES = 4096

_HTML_PREFIX_RE = re.compile(
    r"^\s*(?:<!doctype\s+html|<html\b|<head\b|<body\b|<script\b|<xml\b|<\?xml\b|\{)",
    re.IGNORECASE,
)
_HTML_INLINE_MARKERS = (
    b"<!doctype html",
    b"<html",
    b"<head>",
    b"<body>",
)
_LOGIN_CHALLENGE_MARKERS = (
    "institutional login",
    "sign in to",
    "shibboleth",
    "openathens",
    "just a moment",
    "attention required",
    "checking your browser",
    "cf-browser-verification",
    "challenges.cloudflare.com",
    "access denied",
    "captcha",
    "统一身份认证",
    "请稍候",
)


@dataclass(frozen=True)
class PDFValidationResult:
    """Structured result from PDF integrity and anti-spoof validation."""

    valid: bool
    reason: str
    pages: int = 0
    size_bytes: int = 0

    def __bool__(self) -> bool:
        return self.valid


def is_html_or_login_bytes(data: bytes) -> bool:
    """Return True if raw payload looks like HTML, JSON, XML, or a login/challenge page."""
    if not data:
        return False
    stripped = data.lstrip(b"\xef\xbb\xbf \t\r\n")
    head_bytes = stripped[:4096]
    head_lower = head_bytes.lower()
    if any(marker in head_lower for marker in _HTML_INLINE_MARKERS):
        return True
    try:
        head_text = head_bytes.decode("utf-8", errors="ignore")
    except Exception:
        head_text = ""
    if _HTML_PREFIX_RE.match(head_text):
        return True
    if not stripped.startswith(b"%PDF-"):
        lower_text = head_text.lower()
        if any(marker in lower_text for marker in _LOGIN_CHALLENGE_MARKERS):
            return True
    return False


def check_pdf_bytes(
    data: bytes,
    *,
    min_bytes: int = MIN_VALID_PDF_BYTES,
) -> PDFValidationResult:
    """Validate raw PDF bytes strictly (%PDF- header, size threshold, non-HTML, PyMuPDF pages > 0)."""
    if not isinstance(data, (bytes, bytearray)):
        return PDFValidationResult(valid=False, reason="invalid_type", size_bytes=0)
    raw = bytes(data)
    size = len(raw)
    if size < min_bytes:
        if is_html_or_login_bytes(raw):
            return PDFValidationResult(valid=False, reason="html_or_login_page", size_bytes=size)
        return PDFValidationResult(valid=False, reason="too_small", size_bytes=size)

    if is_html_or_login_bytes(raw):
        return PDFValidationResult(valid=False, reason="html_or_login_page", size_bytes=size)

    if not raw.startswith(b"%PDF-"):
        return PDFValidationResult(valid=False, reason="missing_pdf_header", size_bytes=size)

    try:
        with pymupdf.open(stream=raw, filetype="pdf") as doc:
            if getattr(doc, "needs_pass", False):
                return PDFValidationResult(valid=False, reason="encrypted_pdf", size_bytes=size)
            page_count = int(len(doc))
            if page_count <= 0:
                return PDFValidationResult(valid=False, reason="zero_pages", pages=0, size_bytes=size)
            # Touch first page to verify page tree integrity
            _ = doc[0]
            return PDFValidationResult(valid=True, reason="ok", pages=page_count, size_bytes=size)
    except Exception:
        return PDFValidationResult(valid=False, reason="pymupdf_open_failed", size_bytes=size)


def validate_pdf_bytes(
    data: bytes,
    *,
    min_bytes: int = MIN_VALID_PDF_BYTES,
) -> bool:
    """Return True iff raw bytes form a genuine, non-empty, readable PDF above min_bytes."""
    return check_pdf_bytes(data, min_bytes=min_bytes).valid


def check_pdf_file(
    path: Path | str,
    *,
    min_bytes: int = MIN_VALID_PDF_BYTES,
) -> PDFValidationResult:
    """Validate an on-disk PDF file strictly using header, HTML guard, size, and PyMuPDF."""
    target = Path(path)
    try:
        if not target.is_file():
            return PDFValidationResult(valid=False, reason="missing_file")
        size = int(target.stat().st_size)
        if size < min_bytes:
            head = target.read_bytes()[:4096]
            if is_html_or_login_bytes(head):
                return PDFValidationResult(valid=False, reason="html_or_login_page", size_bytes=size)
            return PDFValidationResult(valid=False, reason="too_small", size_bytes=size)
        with target.open("rb") as fh:
            head = fh.read(8192)
        if is_html_or_login_bytes(head):
            return PDFValidationResult(valid=False, reason="html_or_login_page", size_bytes=size)
        if not head.startswith(b"%PDF-"):
            return PDFValidationResult(valid=False, reason="missing_pdf_header", size_bytes=size)
        with pymupdf.open(target) as doc:
            if getattr(doc, "needs_pass", False):
                return PDFValidationResult(valid=False, reason="encrypted_pdf", size_bytes=size)
            page_count = int(len(doc))
            if page_count <= 0:
                return PDFValidationResult(valid=False, reason="zero_pages", pages=0, size_bytes=size)
            _ = doc[0]
            return PDFValidationResult(valid=True, reason="ok", pages=page_count, size_bytes=size)
    except OSError:
        return PDFValidationResult(valid=False, reason="os_error")
    except Exception:
        return PDFValidationResult(valid=False, reason="pymupdf_open_failed")


def is_valid_pdf_file(
    path: Path | str,
    *,
    min_bytes: int = MIN_VALID_PDF_BYTES,
) -> bool:
    """Return True iff path points to a genuine readable PDF file meeting size and structural checks."""
    return check_pdf_file(path, min_bytes=min_bytes).valid


def write_validated_pdf(
    data: bytes,
    target: Path | str,
    *,
    min_bytes: int = MIN_VALID_PDF_BYTES,
) -> PDFValidationResult:
    """Validate PDF bytes and atomically write them to target only when valid."""
    res = check_pdf_bytes(data, min_bytes=min_bytes)
    if not res.valid:
        return res
    dest = Path(target)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
    try:
        tmp.write_bytes(data)
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return res


__all__ = [
    "MIN_VALID_PDF_BYTES",
    "PDFValidationResult",
    "check_pdf_bytes",
    "check_pdf_file",
    "is_html_or_login_bytes",
    "is_valid_pdf_file",
    "validate_pdf_bytes",
    "write_validated_pdf",
]

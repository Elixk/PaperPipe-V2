"""Tiered PDF parsing router and supplementary information (SI) downloader."""

from .router import (
    DEFAULT_SCANNED_CHARS_PER_PAGE,
    MAX_FULL_MD_BYTES,
    MAX_LARGE_PDF_MD_PAGES,
    MIN_VALID_PDF_BYTES,
    ParseResult,
    PDFInspection,
    TieredParsingRouter,
    inspect_pdf,
    is_valid_pdf_file,
)
from .supplements import (
    ALLOWED_SI_EXTENSIONS,
    SupplementDownloader,
    SupplementItem,
    SupplementOutcome,
    safe_supplement_path,
)

__all__ = [
    "ALLOWED_SI_EXTENSIONS",
    "DEFAULT_SCANNED_CHARS_PER_PAGE",
    "MAX_FULL_MD_BYTES",
    "MAX_LARGE_PDF_MD_PAGES",
    "MIN_VALID_PDF_BYTES",
    "PDFInspection",
    "ParseResult",
    "SupplementDownloader",
    "SupplementItem",
    "SupplementOutcome",
    "TieredParsingRouter",
    "inspect_pdf",
    "is_valid_pdf_file",
    "safe_supplement_path",
]

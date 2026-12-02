"""Legal-only Open Access PDF racing, integrity guard, and final-version deduplication."""

from .dedup import (
    PDFCandidate,
    deduplicate_pdf_files,
    infer_host_type,
    normalize_pdf_version,
    pick_best_pdf,
)
from .pdf_guard import (
    MIN_VALID_PDF_BYTES,
    PDFValidationResult,
    check_pdf_bytes,
    check_pdf_file,
    is_html_or_login_bytes,
    is_valid_pdf_file,
    validate_pdf_bytes,
    write_validated_pdf,
)
from .racing import LEGAL_OA_SOURCES, OARaceResult, OARacingEngine

__all__ = [
    "LEGAL_OA_SOURCES",
    "MIN_VALID_PDF_BYTES",
    "OARaceResult",
    "OARacingEngine",
    "PDFCandidate",
    "PDFValidationResult",
    "check_pdf_bytes",
    "check_pdf_file",
    "deduplicate_pdf_files",
    "infer_host_type",
    "is_html_or_login_bytes",
    "is_valid_pdf_file",
    "normalize_pdf_version",
    "pick_best_pdf",
    "validate_pdf_bytes",
    "write_validated_pdf",
]

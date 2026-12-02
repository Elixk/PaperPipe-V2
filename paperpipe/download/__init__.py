"""Download engines: legal OA racing, 46+ international publishers, domestic CN stack, and 5-tier router."""

from __future__ import annotations

from .router import DownloadRouter, MIN_VALID_PDF_BYTES, is_valid_pdf_file, pick_best_pdf

__all__ = [
    "DownloadRouter",
    "MIN_VALID_PDF_BYTES",
    "is_valid_pdf_file",
    "pick_best_pdf",
]

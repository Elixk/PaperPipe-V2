"""Backward-compatible V1 top-level re-export for paperpipe.download.router."""

from __future__ import annotations

from .download.router import DownloadRouter, MIN_VALID_PDF_BYTES, is_valid_pdf_file, pick_best_pdf

__all__ = ["DownloadRouter", "MIN_VALID_PDF_BYTES", "is_valid_pdf_file", "pick_best_pdf"]

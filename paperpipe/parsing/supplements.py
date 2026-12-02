"""Safe supplementary information (SI) validation and downloader with path-traversal protection."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from pydantic import BaseModel

ALLOWED_SI_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".xlsx", ".csv", ".zip"})
_DEFAULT_MAX_SI_BYTES = 100 * 1024 * 1024
_HTML_SNIFF_PREFIXES = (b"<!doctype", b"<html", b"<head", b"<body", b"<script")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")


class SupplementItem(BaseModel):
    """Descriptor for one supplementary file to fetch."""

    url: str
    filename: str = ""
    title: str = ""


class SupplementOutcome(BaseModel):
    """Result of validating and downloading one supplementary material file."""

    url: str
    filename: str = ""
    ok: bool
    saved_path: str = ""
    size_bytes: int = 0
    sha256: str = ""
    error_code: str = ""
    error_detail: str = ""


def _fully_unquote(raw: str) -> str:
    prev = raw
    for _ in range(3):
        nxt = unquote(prev)
        if nxt == prev:
            break
        prev = nxt
    return prev


def safe_supplement_path(
    paper_dir: Path | str,
    filename: str,
    *,
    allowed_extensions: frozenset[str] | set[str] = ALLOWED_SI_EXTENSIONS,
) -> Path:
    """Resolve ``<paper_dir>/supplements/<filename>`` while strictly blocking path traversal.

    Raises ``ValueError`` on empty names, traversal markers, directory separators,
    null bytes, Windows drive letters, or unsupported SI file extensions.
    """
    raw = _fully_unquote(filename).strip()
    if not raw or "\x00" in raw:
        raise ValueError("Invalid empty or null-byte supplement filename")
    if "/" in raw or "\\" in raw or ":" in raw or ".." in raw:
        raise ValueError(f"Path traversal or separator rejected in filename: {filename!r}")
    if raw in (".", ".."):
        raise ValueError(f"Invalid relative path token in filename: {filename!r}")

    stem_safe = _SAFE_FILENAME_RE.sub("_", raw).strip("._")
    ext = Path(raw).suffix.lower()
    if not ext or ext not in {e.lower() for e in allowed_extensions}:
        raise ValueError(
            f"Unsupported SI file extension {ext!r}; allowed: {sorted(allowed_extensions)}"
        )

    # Preserve sanitized stem + validated lowercase extension
    stem = _SAFE_FILENAME_RE.sub("_", Path(raw).stem).strip("._-") or "supplement"
    clean_name = f"{stem[:120]}{ext}"
    if not stem_safe:
        clean_name = f"supplement{ext}"

    supplements_dir = (Path(paper_dir) / "supplements").resolve()
    target = (supplements_dir / clean_name).resolve()
    if target.parent != supplements_dir or not target.is_relative_to(supplements_dir):
        raise ValueError(f"Resolved path escapes supplements directory: {target}")
    return target


def _extract_filename_from_url(url: str) -> str:
    parsed = urlparse(url)
    decoded_path = _fully_unquote(parsed.path or "")
    for seg in decoded_path.replace("\\", "/").split("/"):
        if seg == "..":
            raise ValueError(f"Path traversal segment '..' rejected in URL: {url!r}")
    name = decoded_path.rstrip("/").rsplit("/", 1)[-1]
    return name


def _validate_si_payload(data: bytes, ext: str, content_type: str) -> tuple[bool, str, str]:
    if not data:
        return False, "empty_payload", "Downloaded supplement is empty"
    head_lower = data[:128].lstrip().lower()
    if any(head_lower.startswith(prefix) for prefix in _HTML_SNIFF_PREFIXES):
        return False, "html_not_binary", f"Received HTML instead of {ext} supplement"
    if "text/html" in content_type.lower() and ext != ".csv":
        return False, "html_content_type", f"Unexpected text/html response for {ext}"
    if ext == ".pdf" and not data.startswith(b"%PDF-"):
        return False, "invalid_pdf_magic", "Supplement .pdf missing %PDF- header"
    if ext in (".zip", ".docx", ".xlsx") and not data.startswith(b"PK"):
        return False, "invalid_zip_magic", f"Supplement {ext} missing PK zip header"
    return True, "", ""


class SupplementDownloader:
    """Validate and download supplementary materials into ``<paper_dir>/supplements/``."""

    def __init__(
        self,
        *,
        allowed_extensions: frozenset[str] | set[str] = ALLOWED_SI_EXTENSIONS,
        max_bytes: int = _DEFAULT_MAX_SI_BYTES,
        timeout_sec: float = 45.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.allowed_extensions = frozenset(e.lower() for e in allowed_extensions)
        self.max_bytes = max_bytes
        self.timeout_sec = timeout_sec
        self._client = client

    def download_one(
        self,
        paper_dir: Path | str,
        url: str,
        *,
        filename: str = "",
        client: httpx.Client | None = None,
    ) -> SupplementOutcome:
        raw_url = url.strip()
        parsed_url = urlparse(raw_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            return SupplementOutcome(
                url=raw_url,
                filename=filename,
                ok=False,
                error_code="invalid_url",
                error_detail="Supplement URL must be http(s)",
            )

        try:
            candidate_name = filename.strip() if filename.strip() else _extract_filename_from_url(raw_url)
            dest = safe_supplement_path(
                paper_dir, candidate_name, allowed_extensions=self.allowed_extensions
            )
        except ValueError as exc:
            return SupplementOutcome(
                url=raw_url,
                filename=filename,
                ok=False,
                error_code="path_traversal_or_extension_blocked",
                error_detail=str(exc),
            )

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.get(
                raw_url,
                headers={"User-Agent": "PaperPipe/2.0 (https://github.com/Elixk/PaperPipe-V2)"},
            )
            resp.raise_for_status()
            data = resp.content
            if len(data) > self.max_bytes:
                return SupplementOutcome(
                    url=raw_url,
                    filename=dest.name,
                    ok=False,
                    error_code="file_too_large",
                    error_detail=f"Size {len(data)} exceeds limit {self.max_bytes}",
                )
            ctype = resp.headers.get("content-type") or ""
            ok_payload, err_code, err_detail = _validate_si_payload(data, dest.suffix.lower(), ctype)
            if not ok_payload:
                return SupplementOutcome(
                    url=raw_url,
                    filename=dest.name,
                    ok=False,
                    error_code=err_code,
                    error_detail=err_detail,
                )

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = dest.parent / f".{dest.name}.tmp"
            tmp_path.write_bytes(data)
            tmp_path.replace(dest)

            digest = hashlib.sha256(data).hexdigest()
            return SupplementOutcome(
                url=raw_url,
                filename=dest.name,
                ok=True,
                saved_path=str(dest),
                size_bytes=len(data),
                sha256=digest,
            )
        except (httpx.HTTPError, OSError, ValueError) as exc:
            return SupplementOutcome(
                url=raw_url,
                filename=dest.name,
                ok=False,
                error_code="download_failed",
                error_detail=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if owns_client:
                active_client.close()

    def download_many(
        self,
        paper_dir: Path | str,
        items: Sequence[SupplementItem | str | tuple[str, str]],
        *,
        client: httpx.Client | None = None,
    ) -> list[SupplementOutcome]:
        outcomes: list[SupplementOutcome] = []
        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            for item in items:
                if isinstance(item, SupplementItem):
                    u, fn = item.url, item.filename
                elif isinstance(item, tuple):
                    u, fn = item[0], item[1] if len(item) > 1 else ""
                else:
                    u, fn = str(item), ""
                outcomes.append(self.download_one(paper_dir, u, filename=fn, client=active_client))
        finally:
            if owns_client:
                active_client.close()
        return outcomes


__all__ = [
    "ALLOWED_SI_EXTENSIONS",
    "SupplementDownloader",
    "SupplementItem",
    "SupplementOutcome",
    "safe_supplement_path",
]

"""V1-compatible four-piece paper archiver (PDF + Markdown + metadata.json + citation.bib) and V1 importer."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pymupdf

from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import (
    PaperRecord,
    canonicalize_arxiv_id,
    canonicalize_doi,
    make_canonical_id,
    safe_path_token,
    utc_now_iso,
)
from paperpipe.parsing.router import (
    MAX_FULL_MD_BYTES,
    MAX_LARGE_PDF_MD_PAGES,
    TieredParsingRouter,
    is_valid_pdf_file,
)


@dataclass
class ArchivedAsset:
    pdf_path: Path
    md_path: Path
    meta_path: Path
    bib_path: Path
    sha256: str
    pages: int
    size_bytes: int
    md_chars: int
    md_truncated: bool = False
    parser_used: str = "pymupdf4llm"
    fallback_used: bool = False
    fallback_reason: str = ""
    supplements: list[str] = field(default_factory=list)


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _bib_escape(value: str) -> str:
    return value.replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def build_bibtex(paper: PaperRecord) -> str:
    """Generate a deterministic BibTeX entry matching PaperPipe-V1."""
    first_author = "unknown"
    if paper.authors:
        tokens = re.findall(r"[A-Za-z]+", paper.authors[0])
        if tokens:
            first_author = tokens[-1].lower()
    year_str = str(paper.year or "nd")
    key_tail = safe_path_token(paper.canonical_id, 18)
    cite_key = f"{first_author}{year_str}_{key_tail}"
    authors_str = " and ".join(_bib_escape(a) for a in paper.authors) if paper.authors else "Unknown"
    lines = [
        f"@article{{{cite_key},",
        f"  title = {{{_bib_escape(paper.title or paper.canonical_id)}}},",
        f"  author = {{{authors_str}}},",
    ]
    if paper.journal:
        lines.append(f"  journal = {{{_bib_escape(paper.journal)}}},")
    if paper.year:
        lines.append(f"  year = {{{paper.year}}},")
    if paper.doi:
        lines.append(f"  doi = {{{paper.doi}}},")
    if paper.url:
        lines.append(f"  url = {{{paper.url}}},")
    lines.append("}")
    return "\n".join(lines) + "\n"


class PaperArchiver:
    """Standardized RAG-ready archiver 100% backward-compatible with PaperPipe-V1."""

    def __init__(
        self,
        library_dir: Path | str,
        parser_router: TieredParsingRouter | None = None,
    ) -> None:
        self.library_dir = Path(library_dir)
        self.library_dir.mkdir(parents=True, exist_ok=True)
        self.parser_router = parser_router or TieredParsingRouter()

    def archive(
        self,
        paper: PaperRecord,
        source_pdf: Path | str,
        *,
        channel: str = "unknown",
        supplements: Sequence[Path | str] | None = None,
    ) -> ArchivedAsset:
        src = Path(source_pdf)
        if not is_valid_pdf_file(src):
            raise ValueError(f"Invalid PDF file: {src}")

        topic_dir = safe_path_token(paper.topic_slug or "ad-hoc", 48)
        year_dir = str(paper.year) if paper.year else "unknown_year"
        item_dir = self.library_dir / topic_dir / year_dir / paper.canonical_id
        item_dir.mkdir(parents=True, exist_ok=True)

        pdf_dest = item_dir / "paper.pdf"
        tmp_pdf = item_dir / ".paper.pdf.tmp"
        shutil.copy2(src, tmp_pdf)
        tmp_pdf.replace(pdf_dest)

        sha256 = compute_sha256(pdf_dest)
        size_bytes = pdf_dest.stat().st_size

        parse_res = self.parser_router.parse(pdf_dest)
        md_text = parse_res.markdown
        pages = parse_res.pages
        md_truncated = parse_res.md_truncated

        md_dest = item_dir / "paper.md"
        md_dest.write_text(md_text, encoding="utf-8")

        bib_dest = item_dir / "citation.bib"
        bib_dest.write_text(build_bibtex(paper), encoding="utf-8")

        supp_list = [str(s) for s in (supplements if supplements is not None else paper.supplements)]

        meta_dest = item_dir / "metadata.json"
        meta_payload: dict[str, Any] = {
            "schema_version": 1,
            "canonical_id": paper.canonical_id,
            "doi": paper.doi,
            "arxiv_id": paper.arxiv_id,
            "title": paper.title,
            "authors": paper.authors,
            "abstract": paper.abstract,
            "journal": paper.journal,
            "year": paper.year,
            "published_date": paper.published_date,
            "language": paper.language,
            "url": paper.url,
            "oa_url": paper.oa_url,
            "topic_slug": paper.topic_slug,
            "discovery_source": paper.discovery_source,
            "download_channel": channel,
            "llm_score": paper.llm_score,
            "llm_reason": paper.llm_reason,
            "tags": paper.tags,
            "sha256": sha256,
            "pages": pages,
            "size_bytes": size_bytes,
            "md_chars": len(md_text),
            "md_truncated": md_truncated,
            "files": {
                "pdf": "paper.pdf",
                "markdown": "paper.md",
                "bibtex": "citation.bib",
                "metadata": "metadata.json",
            },
            "archived_at": utc_now_iso(),
            # V2 backward-compatible additive fields
            "citation_count": paper.citation_count,
            "impact_factor": paper.impact_factor,
            "jcr_quartile": paper.jcr_quartile,
            "cas_tier": paper.cas_tier,
            "parser_used": parse_res.parser_used,
            "fallback_used": parse_res.fallback_used,
            "fallback_reason": parse_res.fallback_reason,
            "supplements": supp_list,
            "structured_meta": paper.structured_meta,
        }
        meta_dest.write_text(
            json.dumps(meta_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        return ArchivedAsset(
            pdf_path=pdf_dest,
            md_path=md_dest,
            meta_path=meta_dest,
            bib_path=bib_dest,
            sha256=sha256,
            pages=pages,
            size_bytes=size_bytes,
            md_chars=len(md_text),
            md_truncated=md_truncated,
            parser_used=parse_res.parser_used,
            fallback_used=parse_res.fallback_used,
            fallback_reason=parse_res.fallback_reason,
            supplements=supp_list,
        )

    def import_v1_library(
        self, db: PaperPipeDB, library_dir: Path | str | None = None
    ) -> dict[str, Any]:
        return import_v1_library(library_dir or self.library_dir, db)


def _infer_topic_and_year(lib_root: Path, item_dir: Path) -> tuple[str, int | None]:
    try:
        rel_parts = item_dir.relative_to(lib_root).parts
    except ValueError:
        rel_parts = ()
    topic_slug = rel_parts[0] if len(rel_parts) >= 3 else "ad-hoc"
    year_val: int | None = None
    if len(rel_parts) >= 3 and re.fullmatch(r"\d{4}", rel_parts[1]):
        year_val = int(rel_parts[1])
    return topic_slug, year_val


def _pdf_page_count(pdf_path: Path) -> int:
    try:
        doc = pymupdf.open(str(pdf_path))
        try:
            return len(doc)
        finally:
            doc.close()
    except (OSError, RuntimeError, ValueError):
        return 0


def import_v1_library(library_dir: Path | str, db: PaperPipeDB) -> dict[str, Any]:
    """Read-only scan and import of a PaperPipe-V1 four-piece library into SQLite.

    Never modifies source files on disk and never triggers network downloads.
    """
    lib_root = Path(library_dir)
    if not lib_root.is_dir():
        return {
            "library_dir": str(lib_root),
            "scanned": 0,
            "imported": 0,
            "updated": 0,
            "skipped_existing": 0,
            "errors": [f"Library directory not found: {lib_root}"],
            "canonical_ids": [],
            "topics": [],
        }

    meta_files = sorted(lib_root.rglob("metadata.json"))
    scanned = 0
    imported = 0
    updated = 0
    skipped_existing = 0
    errors: list[str] = []
    canonical_ids: list[str] = []
    topics_seen: set[str] = set()

    for meta_path in meta_files:
        item_dir = meta_path.parent
        scanned += 1
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                errors.append(f"{meta_path}: metadata.json is not a JSON object")
                continue
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            errors.append(f"{meta_path}: failed to parse JSON ({exc})")
            continue

        files_map = raw.get("files") if isinstance(raw.get("files"), dict) else {}
        pdf_path = item_dir / str(files_map.get("pdf") or "paper.pdf")
        md_path = item_dir / str(files_map.get("markdown") or "paper.md")
        bib_path = item_dir / str(files_map.get("bibtex") or "citation.bib")

        if not pdf_path.is_file():
            errors.append(f"{item_dir}: missing paper.pdf")
            continue

        inferred_topic, inferred_year = _infer_topic_and_year(lib_root, item_dir)
        doi = canonicalize_doi(raw.get("doi"))
        arxiv_id = canonicalize_arxiv_id(raw.get("arxiv_id"))
        title = str(raw.get("title") or "").strip()

        cid = str(raw.get("canonical_id") or "").strip()
        if not cid:
            if doi or arxiv_id or title:
                cid = make_canonical_id(doi=doi, arxiv_id=arxiv_id, title=title)
            else:
                cid = item_dir.name

        topic_slug = str(raw.get("topic_slug") or inferred_topic or "ad-hoc").strip()
        topics_seen.add(topic_slug)

        year_raw = raw.get("year")
        try:
            year_int = int(year_raw) if year_raw is not None else inferred_year
        except (TypeError, ValueError):
            year_int = inferred_year

        sha256 = str(raw.get("sha256") or "").strip() or compute_sha256(pdf_path)
        size_bytes = int(raw.get("size_bytes") or pdf_path.stat().st_size)
        pages = int(raw.get("pages") or 0) or _pdf_page_count(pdf_path)
        md_chars = int(raw.get("md_chars") or 0)
        if md_chars == 0 and md_path.is_file():
            md_chars = len(md_path.read_text(encoding="utf-8", errors="replace"))

        supp_dir = item_dir / "supplements"
        supp_files: list[str] = list(raw.get("supplements") or [])
        if not supp_files and supp_dir.is_dir():
            supp_files = sorted(str(p) for p in supp_dir.iterdir() if p.is_file())

        existing = db.get_paper(cid)
        if (
            existing is not None
            and existing.status == "archived"
            and existing.sha256 == sha256
            and existing.pdf_path == str(pdf_path)
        ):
            skipped_existing += 1
            canonical_ids.append(cid)
            continue

        rec = PaperRecord(
            canonical_id=cid,
            doi=doi,
            arxiv_id=arxiv_id,
            title=title or cid,
            authors=[str(a) for a in (raw.get("authors") or []) if str(a).strip()],
            abstract=str(raw.get("abstract") or ""),
            journal=str(raw.get("journal") or ""),
            year=year_int,
            published_date=str(raw.get("published_date") or ""),
            url=str(raw.get("url") or ""),
            oa_url=str(raw.get("oa_url") or ""),
            language=str(raw.get("language") or "en"),
            discovery_source=str(raw.get("discovery_source") or "v1_import"),
            topic_slug=topic_slug,
            status="archived",
            llm_score=raw.get("llm_score"),
            llm_reason=str(raw.get("llm_reason") or ""),
            tags=[str(t) for t in (raw.get("tags") or []) if str(t).strip()],
            download_channel=str(raw.get("download_channel") or "v1_import"),
            pdf_path=str(pdf_path),
            md_path=str(md_path) if md_path.is_file() else "",
            meta_path=str(meta_path),
            bib_path=str(bib_path) if bib_path.is_file() else "",
            sha256=sha256,
            pages=pages,
            size_bytes=size_bytes,
            md_chars=md_chars,
            citation_count=raw.get("citation_count"),
            impact_factor=raw.get("impact_factor"),
            jcr_quartile=str(raw.get("jcr_quartile") or ""),
            cas_tier=raw.get("cas_tier"),
            parser_used=str(raw.get("parser_used") or "pymupdf4llm"),
            supplements=supp_files,
            structured_meta=(
                raw.get("structured_meta")
                if isinstance(raw.get("structured_meta"), dict)
                else {}
            ),
            created_at=str(raw.get("archived_at") or utc_now_iso()),
            updated_at=utc_now_iso(),
        )
        db.upsert_archived_record(rec)
        canonical_ids.append(cid)
        if existing is None:
            imported += 1
        else:
            updated += 1

    return {
        "library_dir": str(lib_root),
        "scanned": scanned,
        "imported": imported,
        "updated": updated,
        "skipped_existing": skipped_existing,
        "errors": errors,
        "canonical_ids": canonical_ids,
        "topics": sorted(topics_seen),
    }


__all__ = [
    "MAX_FULL_MD_BYTES",
    "MAX_LARGE_PDF_MD_PAGES",
    "ArchivedAsset",
    "PaperArchiver",
    "build_bibtex",
    "compute_sha256",
    "import_v1_library",
]

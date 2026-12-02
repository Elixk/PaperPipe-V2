"""Canonical final-version PDF deduplication across multiple OA candidates."""

from __future__ import annotations

import contextlib
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .pdf_guard import check_pdf_bytes, check_pdf_file

_VERSION_RANK = {
    "publishedversion": 4,
    "acceptedversion": 3,
    "": 2,
    "submittedversion": 1,
}

_HOST_RANK = {
    "publisher": 3,
    "repository": 2,
    "preprint": 1,
    "": 0,
}

_PREPRINT_DOMAINS = (
    "arxiv.org",
    "biorxiv.org",
    "medrxiv.org",
    "chemrxiv.org",
    "researchsquare.com",
    "preprints.org",
    "eprint.iacr.org",
    "ssrn.com",
)
_PREPRINT_SOURCES = (
    "arxiv",
    "arxiv_pdf",
    "biorxiv",
    "biorxiv_oa",
    "medrxiv",
    "medrxiv_oa",
    "iacr",
)
_REPOSITORY_DOMAINS = (
    "zenodo.org",
    "hal.science",
    "archives-ouvertes.fr",
    "ncbi.nlm.nih.gov",
    "europepmc.org",
    "core.ac.uk",
    "openaire.eu",
    "ncpssd.cn",
    "figshare.com",
    "osf.io",
)
_REPOSITORY_SOURCES = (
    "pmc",
    "pmc_oa",
    "europepmc",
    "europepmc_oa",
    "core",
    "core_oa",
    "openaire",
    "openaire_oa",
    "zenodo",
    "zenodo_oa",
    "hal",
    "hal_oa",
    "ncpssd",
    "ncpssd_oa",
)
_PUBLISHER_DOMAINS = (
    "plos.org",
    "mdpi.com",
    "frontiersin.org",
    "copernicus.org",
    "nature.com",
    "springer.com",
    "sciencedirect.com",
    "wiley.com",
    "ieee.org",
    "acm.org",
    "oup.com",
    "science.org",
    "pnas.org",
    "tandfonline.com",
    "sagepub.com",
    "acs.org",
    "rsc.org",
    "aps.org",
    "iop.org",
    "aip.org",
    "chndoi.org",
    "doaj.org",
)
_PUBLISHER_SOURCES = (
    "plos_oa",
    "mdpi_oa",
    "frontiers_oa",
    "copernicus_oa",
    "crossref_links",
    "publisher_html_meta",
    "chndoi_oa",
    "doaj_oa",
    "publisher",
)


@dataclass
class PDFCandidate:
    """Candidate PDF artifact with provenance and version metadata for deduplication."""

    path: Path | None = None
    url: str = ""
    source: str = ""
    version: str = ""
    host_type: str = ""
    size_bytes: int = 0
    pages: int = 0
    data: bytes | None = None
    verified_pdf: bool | None = None

    def __post_init__(self) -> None:
        if self.path is not None and not isinstance(self.path, Path):
            self.path = Path(self.path)


def infer_host_type(host_type: str = "", url: str = "", source: str = "", filename: str = "") -> str:
    """Normalize or infer host_type ('publisher' | 'repository' | 'preprint')."""
    norm = (host_type or "").strip().lower()
    if norm in ("publisher", "journal"):
        return "publisher"
    if norm in ("repository", "repo", "institutional"):
        return "repository"
    if norm in ("preprint", "preprint_server"):
        return "preprint"

    src = (source or "").strip().lower()
    if src in _PREPRINT_SOURCES:
        return "preprint"
    if src in _REPOSITORY_SOURCES:
        return "repository"
    if src in _PUBLISHER_SOURCES:
        return "publisher"

    host = (urlparse(url).hostname or "").lower() if url else ""
    if host:
        if any(host == d or host.endswith(f".{d}") for d in _PREPRINT_DOMAINS):
            return "preprint"
        if any(host == d or host.endswith(f".{d}") for d in _REPOSITORY_DOMAINS):
            return "repository"
        if any(host == d or host.endswith(f".{d}") for d in _PUBLISHER_DOMAINS):
            return "publisher"

    fname = (filename or "").lower()
    if any(tag in fname for tag in ("arxiv", "biorxiv", "medrxiv", "preprint", "submitted")):
        return "preprint"
    if any(tag in fname for tag in ("zenodo", "hal", "pmc", "europepmc", "core", "openaire", "repository")):
        return "repository"
    if any(tag in fname for tag in ("plos", "mdpi", "frontiers", "copernicus", "publisher", "published")):
        return "publisher"
    return ""


def normalize_pdf_version(
    version: str = "",
    *,
    host_type: str = "",
    source: str = "",
    filename: str = "",
) -> str:
    """Normalize OA version tag to publishedVersion / acceptedVersion / submittedVersion / ''."""
    raw = (version or "").strip().lower().replace("_", "").replace("-", "")
    if raw in ("publishedversion", "published", "vor", "versionofrecord", "final"):
        return "publishedVersion"
    if raw in ("acceptedversion", "accepted", "am", "authormanuscript", "postprint"):
        return "acceptedVersion"
    if raw in ("submittedversion", "submitted", "preprint", "workingpaper", "ao"):
        return "submittedVersion"

    fname = (filename or "").lower()
    if "published" in fname:
        return "publishedVersion"
    if "accepted" in fname:
        return "acceptedVersion"
    if "submitted" in fname or "preprint" in fname:
        return "submittedVersion"

    inferred_host = infer_host_type(host_type=host_type, source=source, filename=filename)
    if inferred_host == "preprint":
        return "submittedVersion"
    return ""


def _candidate_rank(cand: PDFCandidate) -> tuple[int, int, int, int]:
    fname = cand.path.name if cand.path else ""
    htype = infer_host_type(cand.host_type, cand.url, cand.source, fname)
    ver = normalize_pdf_version(cand.version, host_type=htype, source=cand.source, filename=fname)
    v_score = _VERSION_RANK.get(ver.lower(), 2)
    h_score = _HOST_RANK.get(htype, 0)
    return (v_score, h_score, int(cand.pages or 0), int(cand.size_bytes or 0))


def _coerce_candidate(item: PDFCandidate | Path | str) -> PDFCandidate:
    if isinstance(item, PDFCandidate):
        return item
    p = Path(item)
    fname = p.stem.lower()
    src = fname.rsplit("__", 1)[-1] if "__" in fname else ""
    htype = infer_host_type(source=src, filename=fname)
    ver = normalize_pdf_version(host_type=htype, source=src, filename=fname)
    return PDFCandidate(path=p, source=src, version=ver, host_type=htype)


def pick_best_pdf(candidates: Sequence[PDFCandidate | Path | str]) -> PDFCandidate | None:
    """Select the single canonical PDF candidate after filtering corrupt/fake PDFs.

    Priority order:
      1. Version: publishedVersion > acceptedVersion > unspecified > submittedVersion
      2. Provenance: publisher > repository > preprint
      3. Completeness: larger page count, then larger file size
    """
    valid_list: list[PDFCandidate] = []
    for raw in candidates:
        cand = _coerce_candidate(raw)
        if cand.verified_pdf is False:
            continue
        if cand.path is not None:
            res = check_pdf_file(cand.path)
            if not res.valid:
                continue
            cand.verified_pdf = True
            if cand.pages <= 0:
                cand.pages = res.pages
            if cand.size_bytes <= 0:
                cand.size_bytes = res.size_bytes
        elif cand.data is not None:
            res = check_pdf_bytes(cand.data)
            if not res.valid:
                continue
            cand.verified_pdf = True
            if cand.pages <= 0:
                cand.pages = res.pages
            if cand.size_bytes <= 0:
                cand.size_bytes = res.size_bytes
        valid_list.append(cand)

    if not valid_list:
        return None
    valid_list.sort(key=_candidate_rank, reverse=True)
    return valid_list[0]


def deduplicate_pdf_files(
    paths: Sequence[Path | str | PDFCandidate],
    *,
    output_path: Path | str | None = None,
    remove_invalid: bool = True,
) -> Path | None:
    """Keep only the single canonical published-version PDF and delete all duplicate/corrupt files."""
    coerced = [_coerce_candidate(item) for item in paths]
    winner = pick_best_pdf(coerced)
    winner_path = winner.path if (winner is not None and winner.path is not None) else None
    winner_resolved = winner_path.resolve() if winner_path is not None else None

    for cand in coerced:
        if cand.path is None:
            continue
        p = cand.path
        if winner_resolved is not None and p.exists() and p.resolve() == winner_resolved:
            continue
        if winner_resolved is None and not remove_invalid:
            continue
        with contextlib.suppress(OSError):
            p.unlink(missing_ok=True)

    if winner_path is None:
        return None

    if output_path is not None:
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.resolve() != winner_path.resolve():
            shutil.move(str(winner_path), str(dest))
        return dest
    return winner_path


__all__ = [
    "PDFCandidate",
    "deduplicate_pdf_files",
    "infer_host_type",
    "normalize_pdf_version",
    "pick_best_pdf",
]

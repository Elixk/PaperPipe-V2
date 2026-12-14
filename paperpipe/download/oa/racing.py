"""22-source legal-only Open Access PDF racing engine with hard zero-Tor invariant."""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse, urlsplit

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import (
    CandidatePaper,
    DownloadOutcome,
    PaperRecord,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_chinese_doi,
    is_chinese_text,
    make_canonical_id,
    safe_path_token,
)

from .dedup import (
    PDFCandidate,
    deduplicate_pdf_files,
    infer_host_type,
    normalize_pdf_version,
    pick_best_pdf,
)
from .pdf_guard import check_pdf_bytes, write_validated_pdf

logger = logging.getLogger(__name__)

DEFAULT_OA_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LEGAL_OA_SOURCES: tuple[str, ...] = (
    "direct_oa_url",
    "arxiv_pdf",
    "unpaywall",
    "openalex_oa",
    "europepmc_oa",
    "pmc_oa",
    "semantic_scholar_oa",
    "crossref_links",
    "openaire_oa",
    "core_oa",
    "biorxiv_oa",
    "medrxiv_oa",
    "zenodo_oa",
    "hal_oa",
    "doaj_oa",
    "plos_oa",
    "mdpi_oa",
    "frontiers_oa",
    "copernicus_oa",
    "ncpssd_oa",
    "chndoi_oa",
    "publisher_html_meta",
)

_PLOS_JOURNAL_MAP = {
    "journal.pone": "plosone",
    "journal.pbio": "plosbiology",
    "journal.pmed": "plosmedicine",
    "journal.pgen": "plosgenetics",
    "journal.ppat": "plospathogens",
    "journal.pcbi": "ploscompbiol",
    "journal.pntd": "plosntds",
    "journal.pclm": "climate",
    "journal.pdig": "digitalhealth",
    "journal.pgph": "globalpublichealth",
    "journal.pstr": "sustainabilitytransformation",
    "journal.pwat": "water",
}

_COPERNICUS_DOI_RE = re.compile(
    r"^10\.5194/(?P<journal>[a-z0-9]+)-(?P<volume>\d+)-(?P<page>.+)-(?P<year>\d{4})$",
    re.IGNORECASE,
)

_CN_AGGREGATOR_HOSTS = (
    "cnki.net",
    "cnki.com.cn",
    "chndoi.org",
    "wanfangdata.com.cn",
    "cqvip.com",
    "ncpssd.cn",
    "ncpssd.org",
)

_HTML_NEGATIVE_MARKERS = (
    "supplement",
    "supplementary",
    "figure",
    "cover",
    "logo",
    "advert",
    "banner",
    "qrcode",
)

_PDF_URL_MARKERS = (
    ".pdf",
    "/pdf",
    "/epdf",
    "/pdfft",
    "/pdfdirect",
    "attachtype=pdf",
    "downloadarticlefile",
    "type=printable",
    "format=pdf",
    "download=true",
)


@dataclass
class OARaceResult:
    """Result from a legal-only OA racing attempt with single deduplicated PDF path."""

    success: bool
    pdf_path: str = ""
    channel: str = ""
    version: str = ""
    host_type: str = ""
    legal_only: bool = True
    strategy: str = "legal_only"
    warnings: list[str] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    error_code: str = ""
    error_detail: str = ""

    def to_download_outcome(self) -> DownloadOutcome:
        return DownloadOutcome(
            success=self.success,
            status="downloading" if self.success else "failed",
            channel=f"oa:{self.channel}" if self.channel else "",
            pdf_path=self.pdf_path,
            error_code=self.error_code,
            error_detail=self.error_detail,
            attempts=list(self.attempts),
        )


def _is_plausible_pdf_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    combined = (parsed.path + "?" + parsed.query).lower()
    if any(bad in combined for bad in ("/data-providers/", "/providers/", "/journals/", "/subjects/")):
        return False
    if any(marker in combined for marker in _PDF_URL_MARKERS):
        return True
    return bool(("hal.science" in host or "archives-ouvertes" in host) and parsed.path.lower().endswith("/document"))


def _extract_pdf_links_from_html(html_text: str, base_url: str, *, cn_mode: bool = False) -> list[str]:
    """Extract ordered candidate PDF URLs from publisher or Chinese journal landing HTML."""
    if not html_text:
        return []
    scored: list[tuple[int, str]] = []
    soup = BeautifulSoup(html_text, "html.parser")

    for meta in soup.find_all("meta"):
        key = str(meta.get("name") or meta.get("property") or meta.get("itemprop") or "").strip().lower()
        content = str(meta.get("content") or "").strip()
        if content and ("citation_pdf_url" in key or key.endswith("pdf_url") or key == "pdf_url"):
            scored.append((0, urljoin(base_url, content)))

    for node in soup.find_all(["a", "link", "iframe", "embed", "object"]):
        raw = str(node.get("href") or node.get("src") or node.get("data") or "").strip()
        if not raw or raw.lower().startswith(("javascript:", "mailto:", "#")):
            continue
        label = " ".join(
            [
                raw,
                node.get_text(" ", strip=True),
                str(node.get("title") or ""),
                str(node.get("aria-label") or ""),
            ]
        ).lower()
        if any(neg in label for neg in _HTML_NEGATIVE_MARKERS):
            continue
        abs_url = urljoin(base_url, raw.replace("&amp;", "&"))
        if cn_mode and ("attachtype=pdf" in label or "downloadarticlefile" in label):
            scored.append((1, abs_url))
            continue
        if node.get("data-pdf-url"):
            scored.append((1, urljoin(base_url, str(node["data-pdf-url"]))))
        ctype = str(node.get("type") or "").lower()
        if "pdf" in ctype or _is_plausible_pdf_url(abs_url) or (
            cn_mode and any(k in label for k in ("pdf下载", "下载pdf", "全文下载", "原文下载", "下载全文"))
        ):
            scored.append((2 if abs_url.lower().endswith(".pdf") else 3, abs_url))

    for match in re.finditer(r'data-pdf[^=]*=["\']([^"\']+)["\']', html_text, re.IGNORECASE):
        scored.append((2, urljoin(base_url, match.group(1))))

    seen: set[str] = set()
    ordered: list[str] = []
    for _, candidate in sorted(scored, key=lambda pair: pair[0]):
        if candidate.startswith(("http://", "https://")) and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def _coerce_paper_fields(paper: CandidatePaper | PaperRecord | str) -> dict[str, Any]:
    if isinstance(paper, str):
        raw = paper.strip()
        arxiv_id = canonicalize_arxiv_id(raw)
        doi = "" if arxiv_id else canonicalize_doi(raw)
        url = raw if raw.startswith(("http://", "https://")) and not doi and not arxiv_id else ""
        cid = make_canonical_id(doi or None, arxiv_id or None, raw or "paper")
        return {
            "canonical_id": cid,
            "doi": doi,
            "arxiv_id": arxiv_id,
            "title": "",
            "url": url,
            "oa_url": "",
        }
    doi = canonicalize_doi(paper.doi)
    arxiv_id = canonicalize_arxiv_id(paper.arxiv_id)
    if not arxiv_id and doi.startswith("10.48550/arxiv."):
        arxiv_id = canonicalize_arxiv_id(doi.split("10.48550/arxiv.", 1)[1])
    return {
        "canonical_id": paper.canonical_id() if isinstance(paper, CandidatePaper) else paper.canonical_id,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "title": (paper.title or "").strip(),
        "url": (paper.url or "").strip(),
        "oa_url": (paper.oa_url or "").strip(),
    }


@dataclass
class _SourceOutcome:
    source: str
    attempt: dict[str, Any]
    candidate: PDFCandidate | None = None


class OARacingEngine:
    """Concurrent 22-source legal Open Access PDF racing and canonical deduplication engine."""

    LEGAL_SOURCES: tuple[str, ...] = LEGAL_OA_SOURCES

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
        allow_tor: bool = False,
        strategy: str = "legal_only",
        max_workers: int = 6,
        timeout_sec: float = 20.0,
    ) -> None:
        self.config = config
        self._client = client
        self.max_workers = max(1, int(max_workers))
        self.timeout_sec = float(timeout_sec)

        # Hard invariant: strictly lock legal_only=True, zero Tor, zero grey channels.
        self.legal_only: bool = True
        self.allow_tor: bool = False
        self.strategy: str = "legal_only"
        self._init_warnings: list[str] = self._enforce_legal_policy(allow_tor=allow_tor, strategy=strategy)

        self._handlers: dict[str, Callable[[httpx.Client, dict[str, Any], Path], _SourceOutcome]] = {
            "direct_oa_url": self._try_direct_oa_url,
            "arxiv_pdf": self._try_arxiv_pdf,
            "unpaywall": self._try_unpaywall,
            "openalex_oa": self._try_openalex_oa,
            "europepmc_oa": self._try_europepmc_oa,
            "pmc_oa": self._try_pmc_oa,
            "semantic_scholar_oa": self._try_semantic_scholar_oa,
            "crossref_links": self._try_crossref_links,
            "openaire_oa": self._try_openaire_oa,
            "core_oa": self._try_core_oa,
            "biorxiv_oa": self._try_biorxiv_oa,
            "medrxiv_oa": self._try_medrxiv_oa,
            "zenodo_oa": self._try_zenodo_oa,
            "hal_oa": self._try_hal_oa,
            "doaj_oa": self._try_doaj_oa,
            "plos_oa": self._try_plos_oa,
            "mdpi_oa": self._try_mdpi_oa,
            "frontiers_oa": self._try_frontiers_oa,
            "copernicus_oa": self._try_copernicus_oa,
            "ncpssd_oa": self._try_ncpssd_oa,
            "chndoi_oa": self._try_chndoi_oa,
            "publisher_html_meta": self._try_publisher_html_meta,
        }

    def _enforce_legal_policy(self, *, allow_tor: bool, strategy: str) -> list[str]:
        warnings: list[str] = []
        if self.config is not None and not getattr(self.config, "legal_only", True):
            msg = "Policy override: config.legal_only=False ignored; OARacingEngine enforces legal_only=True (zero Tor)."
            logger.warning(msg)
            warnings.append(msg)
        if allow_tor:
            msg = "Policy override: allow_tor=True rejected; forced fallback to legal_only=True (zero Tor)."
            logger.warning(msg)
            warnings.append(msg)
        norm_strategy = (strategy or "legal_only").strip().lower()
        if norm_strategy != "legal_only":
            msg = (
                f"Policy override: strategy={strategy!r} rejected; "
                "forced fallback to strategy='legal_only' (zero grey sources)."
            )
            logger.warning(msg)
            warnings.append(msg)
        return warnings

    @property
    def sources(self) -> list[str]:
        """Return the ordered list of all 22 registered legal OA sources."""
        return list(self._handlers.keys())

    def list_sources(self) -> list[str]:
        return list(self._handlers.keys())

    def _unpaywall_email(self) -> str:
        if self.config and self.config.unpaywall_email:
            return self.config.unpaywall_email.strip()
        for env_name in ("PAPERPIPE_EMAIL", "UNPAYWALL_EMAIL", "CROSSREF_MAILTO"):
            val = os.environ.get(env_name, "").strip()
            if val:
                return val
        return ""

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "User-Agent": DEFAULT_OA_USER_AGENT,
            "Accept": "application/json,application/pdf,text/html;q=0.9,*/*;q=0.8",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def _download_pdf_candidate(
        self,
        client: httpx.Client,
        url: str,
        temp_path: Path,
        source: str,
        *,
        version: str = "",
        host_type: str = "",
        headers: dict[str, str] | None = None,
    ) -> tuple[bool, PDFCandidate | None, str]:
        try:
            resp = client.get(
                url,
                headers=self._headers({"Accept": "application/pdf,*/*;q=0.8", **(headers or {})}),
            )
        except Exception as exc:
            return False, None, f"request_error:{type(exc).__name__}:{exc}"

        if resp.status_code >= 400:
            return False, None, f"http_{resp.status_code}"

        res = write_validated_pdf(resp.content, temp_path)
        if not res.valid:
            return False, None, res.reason

        htype = infer_host_type(host_type=host_type, url=url, source=source)
        ver = normalize_pdf_version(version, host_type=htype, source=source)
        cand = PDFCandidate(
            path=temp_path,
            url=url,
            source=source,
            version=ver,
            host_type=htype,
            size_bytes=res.size_bytes,
            pages=res.pages,
            verified_pdf=True,
        )
        return True, cand, "ok"

    def _attempt(
        self,
        source: str,
        ok: bool,
        status: str,
        *,
        url: str = "",
        version: str = "",
        host_type: str = "",
        detail: str = "",
        t0: float = 0.0,
    ) -> dict[str, Any]:
        return {
            "source": source,
            "ok": ok,
            "status": status,
            "url": url,
            "version": version,
            "host_type": host_type,
            "detail": detail,
            "duration_ms": round((time.monotonic() - t0) * 1000, 2) if t0 else 0.0,
        }

    # --- 22 Legal OA Channel Handlers ---

    def _try_direct_oa_url(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        url = info["oa_url"]
        if not url:
            return _SourceOutcome("direct_oa_url", self._attempt("direct_oa_url", False, "skipped_no_oa_url", t0=t0))
        ok, cand, detail = self._download_pdf_candidate(client, url, tmp_path, "direct_oa_url")
        return _SourceOutcome(
            "direct_oa_url",
            self._attempt(
                "direct_oa_url",
                ok,
                "ok" if ok else detail,
                url=url,
                version=cand.version if cand else "",
                host_type=cand.host_type if cand else "",
                detail=detail,
                t0=t0,
            ),
            cand,
        )

    def _try_arxiv_pdf(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        arxiv_id = info["arxiv_id"]
        if not arxiv_id:
            return _SourceOutcome("arxiv_pdf", self._attempt("arxiv_pdf", False, "skipped_no_arxiv_id", t0=t0))
        url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        ok, cand, detail = self._download_pdf_candidate(
            client, url, tmp_path, "arxiv_pdf", version="submittedVersion", host_type="preprint"
        )
        return _SourceOutcome(
            "arxiv_pdf",
            self._attempt(
                "arxiv_pdf",
                ok,
                "ok" if ok else detail,
                url=url,
                version="submittedVersion",
                host_type="preprint",
                detail=detail,
                t0=t0,
            ),
            cand,
        )

    def _try_unpaywall(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        email = self._unpaywall_email()
        if not doi:
            return _SourceOutcome("unpaywall", self._attempt("unpaywall", False, "skipped_no_doi", t0=t0))
        if not email:
            return _SourceOutcome("unpaywall", self._attempt("unpaywall", False, "skipped_no_email", t0=t0))
        api_url = f"https://api.unpaywall.org/v2/{quote(doi, safe='')}?email={quote(email)}"
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("unpaywall", self._attempt("unpaywall", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("unpaywall", self._attempt("unpaywall", False, f"http_{resp.status_code}", url=api_url, t0=t0))

        payload = resp.json() or {}
        locations: list[dict[str, Any]] = []
        best = payload.get("best_oa_location")
        if isinstance(best, dict):
            locations.append(best)
        for loc in payload.get("oa_locations") or []:
            if isinstance(loc, dict):
                locations.append(loc)

        ver_order = {"publishedversion": 0, "acceptedversion": 1, "submittedversion": 2}
        candidates: list[tuple[int, int, str, str, str]] = []
        seen_urls: set[str] = set()
        for loc in locations:
            pdf_url = str(loc.get("url_for_pdf") or "").strip()
            if not pdf_url or pdf_url in seen_urls:
                continue
            seen_urls.add(pdf_url)
            ver = normalize_pdf_version(str(loc.get("version") or ""))
            htype = infer_host_type(str(loc.get("host_type") or ""), url=pdf_url, source="unpaywall")
            v_rank = ver_order.get(ver.lower(), 3)
            h_rank = 0 if htype == "publisher" else (1 if htype == "repository" else 2)
            candidates.append((v_rank, h_rank, pdf_url, ver, htype))

        candidates.sort(key=lambda item: (item[0], item[1]))
        last_detail = "no_oa_locations"
        for _, _, pdf_url, ver, htype in candidates[:4]:
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "unpaywall", version=ver, host_type=htype
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "unpaywall",
                    self._attempt(
                        "unpaywall", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("unpaywall", self._attempt("unpaywall", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_openalex_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("openalex_oa", self._attempt("openalex_oa", False, "skipped_no_doi", t0=t0))
        api_url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='')}"
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("openalex_oa", self._attempt("openalex_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("openalex_oa", self._attempt("openalex_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        data = resp.json() or {}
        oa = data.get("open_access") or {}
        best = data.get("best_oa_location") or {}
        primary = data.get("primary_location") or {}
        pdf_urls = [
            str(u).strip()
            for u in (best.get("pdf_url"), primary.get("pdf_url"), oa.get("oa_url"))
            if u and str(u).strip()
        ]
        ver = str(best.get("version") or primary.get("version") or "")
        last_detail = "no_oa_pdf"
        for pdf_url in dict.fromkeys(pdf_urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "openalex_oa", version=ver
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "openalex_oa",
                    self._attempt(
                        "openalex_oa", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("openalex_oa", self._attempt("openalex_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_europepmc_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("europepmc_oa", self._attempt("europepmc_oa", False, "skipped_no_doi", t0=t0))
        api_url = (
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
            f"?query={quote(f'DOI:{doi}')}&format=json&pageSize=3&resultType=core"
        )
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("europepmc_oa", self._attempt("europepmc_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("europepmc_oa", self._attempt("europepmc_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        results = ((resp.json() or {}).get("resultList") or {}).get("result") or []
        urls: list[str] = []
        for rec in results:
            if not isinstance(rec, dict):
                continue
            ft = (rec.get("fullTextUrlList") or {}).get("fullTextUrl") or []
            if isinstance(ft, dict):
                ft = [ft]
            for entry in ft:
                if not isinstance(entry, dict):
                    continue
                u = str(entry.get("url") or "").strip()
                style = str(entry.get("documentStyle") or "").lower()
                if u and not u.startswith("ftp://") and (style == "pdf" or _is_plausible_pdf_url(u)):
                    urls.append(u)
        last_detail = "no_pdf_url"
        for pdf_url in dict.fromkeys(urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "europepmc_oa", host_type="repository"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "europepmc_oa",
                    self._attempt(
                        "europepmc_oa", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("europepmc_oa", self._attempt("europepmc_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_pmc_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("pmc_oa", self._attempt("pmc_oa", False, "skipped_no_doi", t0=t0))
        conv_url = f"https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/?ids={quote(doi, safe='')}&format=json"
        try:
            resp = client.get(conv_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("pmc_oa", self._attempt("pmc_oa", False, "request_error", url=conv_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("pmc_oa", self._attempt("pmc_oa", False, f"http_{resp.status_code}", url=conv_url, t0=t0))
        pmcid = ""
        for rec in (resp.json() or {}).get("records") or []:
            if isinstance(rec, dict) and rec.get("pmcid"):
                pmcid = str(rec["pmcid"]).strip()
                break
        if not pmcid:
            return _SourceOutcome("pmc_oa", self._attempt("pmc_oa", False, "no_pmcid", url=conv_url, t0=t0))
        pdf_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/pdf/"
        ok, cand, detail = self._download_pdf_candidate(
            client, pdf_url, tmp_path, "pmc_oa", version="publishedVersion", host_type="repository"
        )
        return _SourceOutcome(
            "pmc_oa",
            self._attempt(
                "pmc_oa", ok, "ok" if ok else detail, url=pdf_url, version="publishedVersion", host_type="repository", detail=detail, t0=t0
            ),
            cand,
        )

    def _try_semantic_scholar_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("semantic_scholar_oa", self._attempt("semantic_scholar_oa", False, "skipped_no_doi", t0=t0))
        api_url = (
            f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi, safe='')}"
            "?fields=openAccessPdf,externalIds"
        )
        headers = self._headers()
        s2_key = os.environ.get("SEMANTIC_SCHOLAR_API_KEY", "").strip()
        if s2_key:
            headers["x-api-key"] = s2_key
        try:
            resp = client.get(api_url, headers=headers)
        except Exception as exc:
            return _SourceOutcome("semantic_scholar_oa", self._attempt("semantic_scholar_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("semantic_scholar_oa", self._attempt("semantic_scholar_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        payload = resp.json() or {}
        candidates: list[str] = []
        oa_pdf = payload.get("openAccessPdf")
        if isinstance(oa_pdf, dict) and oa_pdf.get("url"):
            candidates.append(str(oa_pdf["url"]).strip())
        ext = payload.get("externalIds") or {}
        if isinstance(ext, dict) and ext.get("ArXiv"):
            aid = canonicalize_arxiv_id(str(ext["ArXiv"]))
            if aid:
                candidates.append(f"https://arxiv.org/pdf/{aid}.pdf")
        last_detail = "no_oa_pdf"
        for pdf_url in dict.fromkeys(candidates):
            ok, cand, detail = self._download_pdf_candidate(client, pdf_url, tmp_path, "semantic_scholar_oa")
            if ok and cand is not None:
                return _SourceOutcome(
                    "semantic_scholar_oa",
                    self._attempt(
                        "semantic_scholar_oa", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("semantic_scholar_oa", self._attempt("semantic_scholar_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_crossref_links(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("crossref_links", self._attempt("crossref_links", False, "skipped_no_doi", t0=t0))
        api_url = f"https://api.crossref.org/works/{quote(doi, safe='')}"
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("crossref_links", self._attempt("crossref_links", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("crossref_links", self._attempt("crossref_links", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        msg = (resp.json() or {}).get("message") or {}
        links = msg.get("link") or []
        if isinstance(links, dict):
            links = [links]
        last_detail = "no_pdf_link"
        for link in links:
            if not isinstance(link, dict):
                continue
            ctype = str(link.get("content-type") or "").lower()
            lurl = str(link.get("URL") or "").strip()
            if lurl and ("pdf" in ctype or lurl.lower().endswith(".pdf")):
                ok, cand, detail = self._download_pdf_candidate(
                    client, lurl, tmp_path, "crossref_links", host_type="publisher"
                )
                if ok and cand is not None:
                    return _SourceOutcome(
                        "crossref_links",
                        self._attempt(
                            "crossref_links", True, "ok", url=lurl, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                        ),
                        cand,
                    )
                last_detail = detail
        return _SourceOutcome("crossref_links", self._attempt("crossref_links", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    @staticmethod
    def _extract_openaire_v3_urls(payload: dict[str, Any], doi: str, *, limit: int = 5) -> list[str]:
        """Extract verified OA URLs from OpenAIRE Graph v3 (MIT instsci-v0.2.0 adapted)."""
        def _doi_key(val: str) -> str:
            s = str(val or "").strip()
            if s.lower().startswith(("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/")):
                s = unquote(urlsplit(s).path.lstrip("/"))
            return s.lower()

        target = _doi_key(doi)
        products = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(products, list):
            return []
        pdf_urls: list[str] = []
        other_urls: list[str] = []
        seen: set[str] = set()
        for product in products:
            if not isinstance(product, dict):
                continue
            pids = product.get("pids") or []
            if not isinstance(pids, list) or not any(
                isinstance(pid, dict)
                and str(pid.get("scheme", "")).lower() == "doi"
                and _doi_key(str(pid.get("value", ""))) == target
                for pid in pids
            ):
                continue
            for instance in product.get("instances") or []:
                if not isinstance(instance, dict):
                    continue
                access = instance.get("accessRight") or {}
                if not isinstance(access, dict):
                    continue
                if access.get("code") != "c_abf2" and str(access.get("label", "")).lower() not in {"open", "open access"}:
                    continue
                for raw in instance.get("urls") or []:
                    if not isinstance(raw, str):
                        continue
                    url = raw.strip()
                    try:
                        parsed = urlsplit(url)
                    except ValueError:
                        continue
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                        continue
                    if parsed.hostname.lower() in {"doi.org", "dx.doi.org"} or url in seen:
                        continue
                    seen.add(url)
                    if unquote(parsed.path).lower().endswith(".pdf"):
                        pdf_urls.append(url)
                    else:
                        other_urls.append(url)
        return (pdf_urls + other_urls)[: max(0, limit)]

    def _try_openaire_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("openaire_oa", self._attempt("openaire_oa", False, "skipped_no_doi", t0=t0))

        urls: list[str] = []
        v3_url = f"https://api.openaire.eu/graph/v3/research-products?pid={quote(doi, safe='')}&type=publication&pageSize=10"
        api_url = v3_url
        v3_error = ""
        try:
            resp_v3 = client.get(v3_url, headers=self._headers())
            if resp_v3.status_code == 200:
                urls.extend(self._extract_openaire_v3_urls(resp_v3.json() or {}, doi))
            else:
                v3_error = f"http_{resp_v3.status_code}"
        except Exception as exc:
            v3_error = f"request_error:{type(exc).__name__}"

        # Legacy OpenAIRE search endpoint fallback (preserves backward compatibility)
        if not urls:
            legacy_url = f"https://api.openaire.eu/search/publications?doi={quote(doi, safe='')}&format=json"
            api_url = legacy_url
            try:
                resp = client.get(legacy_url, headers=self._headers())
            except Exception as exc:
                return _SourceOutcome("openaire_oa", self._attempt("openaire_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
            if resp.status_code >= 400:
                detail = v3_error or f"http_{resp.status_code}"
                return _SourceOutcome("openaire_oa", self._attempt("openaire_oa", False, f"http_{resp.status_code}", url=api_url, detail=detail, t0=t0))
            data = resp.json() or {}
            results = ((data.get("response") or {}).get("results") or {}).get("result") or []
            if isinstance(results, dict):
                results = [results]
            for pub in results:
                if not isinstance(pub, dict):
                    continue
                main = ((pub.get("metadata") or {}).get("oaf:entity") or {}).get("oaf:result") or {}
                access = main.get("bestaccessright") or {}
                if isinstance(access, dict) and access.get("classid") and access.get("classid") != "OPEN":
                    continue
                children = (main.get("children") or {}).get("result") or []
                if isinstance(children, dict):
                    children = [children]
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    inst = child.get("instance") or {}
                    if isinstance(inst, dict):
                        u_obj = inst.get("url")
                        if isinstance(u_obj, dict) and u_obj.get("$"):
                            urls.append(str(u_obj["$"]).strip())
                        wr = inst.get("webresource")
                        if isinstance(wr, dict) and isinstance(wr.get("url"), dict) and wr["url"].get("$"):
                            urls.append(str(wr["url"]["$"]).strip())

        last_detail = "no_openaire_pdf"
        for pdf_url in dict.fromkeys(u for u in urls if u.startswith(("http://", "https://"))):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "openaire_oa", host_type="repository"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "openaire_oa",
                    self._attempt(
                        "openaire_oa", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("openaire_oa", self._attempt("openaire_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_core_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("core_oa", self._attempt("core_oa", False, "skipped_no_doi", t0=t0))
        core_q = quote(f'doi:"{doi}"')
        api_url = f"https://api.core.ac.uk/v3/search/works?q={core_q}&limit=5"
        headers = self._headers()
        core_key = os.environ.get("CORE_API_KEY", "").strip()
        if core_key:
            headers["Authorization"] = f"Bearer {core_key}"
        try:
            resp = client.get(api_url, headers=headers)
        except Exception as exc:
            return _SourceOutcome("core_oa", self._attempt("core_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("core_oa", self._attempt("core_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        urls: list[str] = []
        for item in (resp.json() or {}).get("results") or []:
            if not isinstance(item, dict):
                continue
            if item.get("downloadUrl"):
                urls.append(str(item["downloadUrl"]).strip())
            for ft in item.get("fullTextUrls") or []:
                if isinstance(ft, str) and ft.strip():
                    urls.append(ft.strip())
        last_detail = "no_core_pdf"
        for pdf_url in dict.fromkeys(u for u in urls if _is_plausible_pdf_url(u)):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "core_oa", host_type="repository"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "core_oa",
                    self._attempt("core_oa", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("core_oa", self._attempt("core_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_rxiv_oa(
        self, client: httpx.Client, info: dict[str, Any], tmp_path: Path, *, server: str, source_name: str
    ) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi or not doi.startswith("10.1101/"):
            return _SourceOutcome(source_name, self._attempt(source_name, False, "skipped_not_rxiv_doi", t0=t0))
        api_url = f"https://api.biorxiv.org/details/{server}/{quote(doi, safe='/')}"
        version = "1"
        try:
            meta = client.get(api_url, headers=self._headers())
            if meta.status_code == 200:
                coll = (meta.json() or {}).get("collection") or []
                if isinstance(coll, list) and coll and isinstance(coll[-1], dict):
                    version = str(coll[-1].get("version") or "1").strip()
        except Exception:
            pass
        pdf_url = f"https://www.{server}.org/content/{doi}v{version}.full.pdf"
        ok, cand, detail = self._download_pdf_candidate(
            client,
            pdf_url,
            tmp_path,
            source_name,
            version="submittedVersion",
            host_type="preprint",
            headers={"Referer": f"https://www.{server}.org/"},
        )
        return _SourceOutcome(
            source_name,
            self._attempt(
                source_name,
                ok,
                "ok" if ok else detail,
                url=pdf_url,
                version="submittedVersion",
                host_type="preprint",
                detail=detail,
                t0=t0,
            ),
            cand,
        )

    def _try_biorxiv_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        return self._try_rxiv_oa(client, info, tmp_path, server="biorxiv", source_name="biorxiv_oa")

    def _try_medrxiv_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        return self._try_rxiv_oa(client, info, tmp_path, server="medrxiv", source_name="medrxiv_oa")

    def _try_zenodo_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("zenodo_oa", self._attempt("zenodo_oa", False, "skipped_no_doi", t0=t0))
        if doi.startswith("10.5281/zenodo."):
            rec_id = doi.split("10.5281/zenodo.", 1)[1].split("/")[0]
            api_url = f"https://zenodo.org/api/records/{quote(rec_id)}"
        else:
            zenodo_q = quote(f'doi:"{doi}"')
            api_url = f"https://zenodo.org/api/records?q={zenodo_q}"
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("zenodo_oa", self._attempt("zenodo_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("zenodo_oa", self._attempt("zenodo_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        payload = resp.json() or {}
        records = [payload] if "files" in payload else ((payload.get("hits") or {}).get("hits") or [])
        pdf_urls: list[str] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            for fobj in rec.get("files") or []:
                if not isinstance(fobj, dict):
                    continue
                key = str(fobj.get("key") or fobj.get("filename") or "").lower()
                ftype = str(fobj.get("type") or "").lower()
                links = fobj.get("links") or {}
                furl = str(links.get("self") or links.get("download") or fobj.get("self") or "").strip()
                if furl and (key.endswith(".pdf") or ftype == "pdf"):
                    pdf_urls.append(furl)
        last_detail = "no_zenodo_pdf"
        for pdf_url in dict.fromkeys(pdf_urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "zenodo_oa", version="publishedVersion", host_type="repository"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "zenodo_oa",
                    self._attempt(
                        "zenodo_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="repository", detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("zenodo_oa", self._attempt("zenodo_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_hal_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("hal_oa", self._attempt("hal_oa", False, "skipped_no_doi", t0=t0))
        hal_q = quote(f'doiId_s:"{doi}"')
        api_url = (
            "https://api.archives-ouvertes.fr/search/"
            f"?q={hal_q}&fl=docid,uri_s,fileMain_s,files_s&wt=json"
        )
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("hal_oa", self._attempt("hal_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("hal_oa", self._attempt("hal_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        docs = ((resp.json() or {}).get("response") or {}).get("docs") or []
        pdf_urls: list[str] = []
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            if doc.get("fileMain_s"):
                pdf_urls.append(str(doc["fileMain_s"]).strip())
            for f in doc.get("files_s") or []:
                if isinstance(f, str) and f.strip():
                    pdf_urls.append(f.strip())
            if doc.get("uri_s"):
                pdf_urls.append(f"{str(doc['uri_s']).rstrip('/')}/document")
        last_detail = "no_hal_pdf"
        for pdf_url in dict.fromkeys(pdf_urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "hal_oa", host_type="repository"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "hal_oa",
                    self._attempt("hal_oa", True, "ok", url=pdf_url, version=cand.version, host_type="repository", detail="ok", t0=t0),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("hal_oa", self._attempt("hal_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_doaj_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi:
            return _SourceOutcome("doaj_oa", self._attempt("doaj_oa", False, "skipped_no_doi", t0=t0))
        api_url = f"https://doaj.org/api/v2/search/articles/doi:{quote(doi, safe='')}"
        try:
            resp = client.get(api_url, headers=self._headers())
        except Exception as exc:
            return _SourceOutcome("doaj_oa", self._attempt("doaj_oa", False, "request_error", url=api_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("doaj_oa", self._attempt("doaj_oa", False, f"http_{resp.status_code}", url=api_url, t0=t0))
        urls: list[str] = []
        for item in (resp.json() or {}).get("results") or []:
            if not isinstance(item, dict):
                continue
            bib = item.get("bibjson") or {}
            for link in bib.get("link") or []:
                if not isinstance(link, dict):
                    continue
                lurl = str(link.get("url") or "").strip()
                ltype = str(link.get("type") or "").lower()
                if lurl and (ltype == "fulltext" or _is_plausible_pdf_url(lurl)):
                    urls.append(lurl)
        last_detail = "no_doaj_pdf"
        for pdf_url in dict.fromkeys(urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "doaj_oa", version="publishedVersion", host_type="publisher"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "doaj_oa",
                    self._attempt(
                        "doaj_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="publisher", detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("doaj_oa", self._attempt("doaj_oa", False, last_detail, url=api_url, detail=last_detail, t0=t0))

    def _try_plos_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi or not doi.startswith("10.1371/"):
            return _SourceOutcome("plos_oa", self._attempt("plos_oa", False, "skipped_not_plos_doi", t0=t0))
        suffix = doi.split("10.1371/", 1)[1]
        journal = "plosone"
        for prefix, slug in _PLOS_JOURNAL_MAP.items():
            if suffix.startswith(prefix):
                journal = slug
                break
        pdf_url = f"https://journals.plos.org/{journal}/article/file?id={doi}&type=printable"
        ok, cand, detail = self._download_pdf_candidate(
            client, pdf_url, tmp_path, "plos_oa", version="publishedVersion", host_type="publisher"
        )
        return _SourceOutcome(
            "plos_oa",
            self._attempt(
                "plos_oa", ok, "ok" if ok else detail, url=pdf_url, version="publishedVersion", host_type="publisher", detail=detail, t0=t0
            ),
            cand,
        )

    def _try_mdpi_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi or not doi.startswith("10.3390/"):
            return _SourceOutcome("mdpi_oa", self._attempt("mdpi_oa", False, "skipped_not_mdpi_doi", t0=t0))
        article_id = doi.split("10.3390/", 1)[1]
        candidate_urls: list[str] = []
        if info["url"] and "mdpi.com" in info["url"].lower():
            base = info["url"].rstrip("/")
            candidate_urls.append(base if base.endswith("/pdf") else f"{base}/pdf")
        landing = info["url"] or f"https://doi.org/{doi}"
        try:
            page = client.get(landing, headers=self._headers({"Accept": "text/html,application/xhtml+xml"}))
            if page.status_code < 400:
                candidate_urls.extend(_extract_pdf_links_from_html(page.text, str(page.url)))
        except Exception:
            pass
        candidate_urls.append(f"https://www.mdpi.com/{article_id}/pdf")
        last_detail = "mdpi_pdf_failed"
        for pdf_url in dict.fromkeys(candidate_urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "mdpi_oa", version="publishedVersion", host_type="publisher"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "mdpi_oa",
                    self._attempt(
                        "mdpi_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="publisher", detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("mdpi_oa", self._attempt("mdpi_oa", False, last_detail, url=landing, detail=last_detail, t0=t0))

    def _try_frontiers_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi or not doi.startswith("10.3389/"):
            return _SourceOutcome("frontiers_oa", self._attempt("frontiers_oa", False, "skipped_not_frontiers_doi", t0=t0))
        pdf_url = f"https://www.frontiersin.org/articles/{doi}/pdf"
        ok, cand, detail = self._download_pdf_candidate(
            client, pdf_url, tmp_path, "frontiers_oa", version="publishedVersion", host_type="publisher"
        )
        return _SourceOutcome(
            "frontiers_oa",
            self._attempt(
                "frontiers_oa", ok, "ok" if ok else detail, url=pdf_url, version="publishedVersion", host_type="publisher", detail=detail, t0=t0
            ),
            cand,
        )

    def _try_copernicus_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not doi or not doi.startswith("10.5194/"):
            return _SourceOutcome("copernicus_oa", self._attempt("copernicus_oa", False, "skipped_not_copernicus_doi", t0=t0))
        match = _COPERNICUS_DOI_RE.match(doi)
        candidate_urls: list[str] = []
        if match:
            journal = match.group("journal").lower()
            suffix = doi.split("/", 1)[1].lower()
            candidate_urls.append(
                f"https://{journal}.copernicus.org/articles/{match.group('volume')}/{match.group('page')}/{match.group('year')}/{suffix}.pdf"
            )
        if info["url"] and "copernicus.org" in info["url"].lower():
            try:
                page = client.get(info["url"], headers=self._headers({"Accept": "text/html"}))
                if page.status_code < 400:
                    candidate_urls.extend(_extract_pdf_links_from_html(page.text, str(page.url)))
            except Exception:
                pass
        last_detail = "copernicus_pdf_failed"
        for pdf_url in dict.fromkeys(candidate_urls):
            ok, cand, detail = self._download_pdf_candidate(
                client, pdf_url, tmp_path, "copernicus_oa", version="publishedVersion", host_type="publisher"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "copernicus_oa",
                    self._attempt(
                        "copernicus_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="publisher", detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("copernicus_oa", self._attempt("copernicus_oa", False, last_detail, detail=last_detail, t0=t0))

    def _try_ncpssd_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        title = info["title"]
        if not (is_chinese_doi(doi) or is_chinese_text(title)):
            return _SourceOutcome("ncpssd_oa", self._attempt("ncpssd_oa", False, "skipped_not_cn_paper", t0=t0))
        if not title:
            return _SourceOutcome("ncpssd_oa", self._attempt("ncpssd_oa", False, "skipped_no_title", t0=t0))
        search_url = "https://www.ncpssd.cn/searchHandler/search"
        escaped_title = re.sub(r"\s+", " ", title.replace("\\", " ").replace('"', " ")).strip()
        form_data = {
            "search": f'(IKTE="{escaped_title}")',
            "pageNum": "1",
            "pageSize": "10",
            "sort": "synUpdateType|DESC,date|DESC,ik_subject|DESC,id|DESC",
            "sType": "0",
            "ajaxKeys": "",
            "customShowCondition": "",
        }
        try:
            resp = client.post(
                search_url,
                data=form_data,
                headers=self._headers(
                    {
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                        "X-Requested-With": "XMLHttpRequest",
                        "Origin": "https://www.ncpssd.cn",
                        "Referer": "https://www.ncpssd.cn/Literature/articlelist",
                    }
                ),
            )
        except Exception as exc:
            return _SourceOutcome("ncpssd_oa", self._attempt("ncpssd_oa", False, "request_error", url=search_url, detail=str(exc), t0=t0))
        if resp.status_code >= 400:
            return _SourceOutcome("ncpssd_oa", self._attempt("ncpssd_oa", False, f"http_{resp.status_code}", url=search_url, t0=t0))
        rows = ((resp.json() or {}).get("data") or {}).get("rows") or []
        last_detail = "no_ncpssd_pdf"
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_doi = canonicalize_doi(str(row.get("doi") or ""))
            if row_doi and doi and row_doi != doi:
                continue
            pdf_url = str(row.get("pdfurl") or "").strip()
            if not pdf_url.startswith(("http://", "https://")):
                continue
            ok, cand, detail = self._download_pdf_candidate(
                client,
                pdf_url,
                tmp_path,
                "ncpssd_oa",
                version="publishedVersion",
                host_type="repository",
                headers={"Referer": "https://www.ncpssd.cn/"},
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "ncpssd_oa",
                    self._attempt(
                        "ncpssd_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="repository", detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome("ncpssd_oa", self._attempt("ncpssd_oa", False, last_detail, url=search_url, detail=last_detail, t0=t0))

    def _try_chndoi_oa(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        doi = info["doi"]
        if not is_chinese_doi(doi):
            return _SourceOutcome("chndoi_oa", self._attempt("chndoi_oa", False, "skipped_not_cn_doi", t0=t0))
        handle_url = f"https://doi.org/api/handles/{quote(doi, safe='/._-()')}"
        landing_urls: list[str] = []
        try:
            hresp = client.get(handle_url, headers=self._headers())
            if hresp.status_code == 200:
                for val in (hresp.json() or {}).get("values") or []:
                    if not isinstance(val, dict):
                        continue
                    data_val = (val.get("data") or {}).get("value")
                    if isinstance(data_val, str) and data_val.startswith(("http://", "https://")):
                        landing_urls.append(data_val)
        except Exception:
            pass
        if not landing_urls:
            landing_urls.append(f"https://doi.org/{doi}")

        last_detail = "no_chndoi_journal_pdf"
        for landing in dict.fromkeys(landing_urls):
            host = (urlparse(landing).hostname or "").lower()
            if any(host == ag or host.endswith(f".{ag}") for ag in _CN_AGGREGATOR_HOSTS):
                continue
            try:
                page = client.get(landing, headers=self._headers({"Accept": "text/html,application/xhtml+xml"}))
            except Exception as exc:
                last_detail = str(exc)
                continue
            if page.status_code >= 400:
                last_detail = f"http_{page.status_code}"
                continue
            for pdf_url in _extract_pdf_links_from_html(page.text, str(page.url), cn_mode=True)[:3]:
                ok, cand, detail = self._download_pdf_candidate(
                    client,
                    pdf_url,
                    tmp_path,
                    "chndoi_oa",
                    version="publishedVersion",
                    host_type="publisher",
                    headers={"Referer": str(page.url)},
                )
                if ok and cand is not None:
                    return _SourceOutcome(
                        "chndoi_oa",
                        self._attempt(
                            "chndoi_oa", True, "ok", url=pdf_url, version="publishedVersion", host_type="publisher", detail="ok", t0=t0
                        ),
                        cand,
                    )
                last_detail = detail
        return _SourceOutcome("chndoi_oa", self._attempt("chndoi_oa", False, last_detail, url=handle_url, detail=last_detail, t0=t0))

    def _try_publisher_html_meta(self, client: httpx.Client, info: dict[str, Any], tmp_path: Path) -> _SourceOutcome:
        t0 = time.monotonic()
        landing = info["url"] or (f"https://doi.org/{info['doi']}" if info["doi"] else "")
        if not landing:
            return _SourceOutcome("publisher_html_meta", self._attempt("publisher_html_meta", False, "skipped_no_landing_url", t0=t0))
        try:
            page = client.get(landing, headers=self._headers({"Accept": "text/html,application/xhtml+xml"}))
        except Exception as exc:
            return _SourceOutcome(
                "publisher_html_meta",
                self._attempt("publisher_html_meta", False, "request_error", url=landing, detail=str(exc), t0=t0),
            )
        if page.status_code >= 400:
            return _SourceOutcome(
                "publisher_html_meta",
                self._attempt("publisher_html_meta", False, f"http_{page.status_code}", url=landing, t0=t0),
            )
        # Direct PDF served at landing URL
        if check_pdf_bytes(page.content).valid:
            ok, cand, detail = self._download_pdf_candidate(
                client, str(page.url or landing), tmp_path, "publisher_html_meta", host_type="publisher"
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "publisher_html_meta",
                    self._attempt(
                        "publisher_html_meta", True, "ok", url=cand.url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )

        pdf_links = _extract_pdf_links_from_html(page.text, str(page.url or landing))
        last_detail = "no_pdf_meta_links"
        for pdf_url in pdf_links[:3]:
            ok, cand, detail = self._download_pdf_candidate(
                client,
                pdf_url,
                tmp_path,
                "publisher_html_meta",
                host_type="publisher",
                headers={"Referer": str(page.url or landing)},
            )
            if ok and cand is not None:
                return _SourceOutcome(
                    "publisher_html_meta",
                    self._attempt(
                        "publisher_html_meta", True, "ok", url=pdf_url, version=cand.version, host_type=cand.host_type, detail="ok", t0=t0
                    ),
                    cand,
                )
            last_detail = detail
        return _SourceOutcome(
            "publisher_html_meta",
            self._attempt("publisher_html_meta", False, last_detail, url=landing, detail=last_detail, t0=t0),
        )

    # --- Race Orchestration ---

    def download(
        self,
        paper: CandidatePaper | PaperRecord | str,
        output_dir: Path | str,
        *,
        sources: Sequence[str] | None = None,
        allow_tor: bool = False,
        strategy: str = "legal_only",
        client: httpx.Client | None = None,
        filename: str | None = None,
        max_workers: int | None = None,
    ) -> OARaceResult:
        """Concurrently race legal OA sources, validate PDFs, and deduplicate to one canonical file."""
        info = _coerce_paper_fields(paper)
        out_path_arg = Path(output_dir)
        if out_path_arg.suffix.lower() == ".pdf" and filename is None:
            dest_dir = out_path_arg.parent
            dest_name = out_path_arg.name
        else:
            dest_dir = out_path_arg
            safe_id = safe_path_token(info["canonical_id"], max_len=64)
            dest_name = filename or f"{safe_id}.pdf"
        dest_dir.mkdir(parents=True, exist_ok=True)
        final_pdf_path = dest_dir / dest_name

        warnings = list(self._init_warnings)
        warnings.extend(self._enforce_legal_policy(allow_tor=allow_tor, strategy=strategy))

        attempts: list[dict[str, Any]] = []
        if warnings:
            attempts.append(
                {
                    "source": "policy_guard",
                    "ok": False,
                    "status": "forced_legal_only",
                    "detail": "; ".join(warnings),
                }
            )

        requested = list(sources) if sources is not None else list(self._handlers.keys())
        active_sources: list[str] = []
        for sname in dict.fromkeys(requested):
            key = str(sname).strip().lower()
            if key in self._handlers:
                active_sources.append(key)
            else:
                msg = f"Blocked non-legal or unsupported OA source: {sname!r}"
                warnings.append(msg)
                attempts.append(
                    {"source": str(sname), "ok": False, "status": "blocked_or_unsupported", "detail": msg}
                )

        if not active_sources:
            return OARaceResult(
                success=False,
                legal_only=True,
                strategy="legal_only",
                warnings=warnings,
                attempts=attempts,
                error_code="no_legal_sources",
                error_detail="No supported legal OA sources selected.",
            )

        race_dir = dest_dir / f".oa_race_{safe_path_token(info['canonical_id'], 40)}_{os.getpid()}"
        race_dir.mkdir(parents=True, exist_ok=True)

        workers = min(max(1, int(max_workers or self.max_workers)), len(active_sources))
        owned_client = client is None and self._client is None
        active_client = (
            client
            or self._client
            or httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
        )

        outcomes: list[_SourceOutcome] = []
        try:
            def _run_source(sname: str) -> _SourceOutcome:
                tmp = race_dir / f"{safe_path_token(info['canonical_id'], 32)}__{sname}.pdf"
                handler = self._handlers[sname]
                try:
                    return handler(active_client, info, tmp)
                except Exception as exc:
                    return _SourceOutcome(
                        sname,
                        self._attempt(sname, False, "handler_error", detail=f"{type(exc).__name__}: {exc}"),
                    )

            if workers == 1:
                for sname in active_sources:
                    outcomes.append(_run_source(sname))
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    fut_map = {pool.submit(_run_source, sname): sname for sname in active_sources}
                    for fut in as_completed(fut_map):
                        outcomes.append(fut.result())
        finally:
            if owned_client:
                active_client.close()

        order_index = {name: idx for idx, name in enumerate(active_sources)}
        outcomes.sort(key=lambda o: order_index.get(o.source, 999))
        candidates: list[PDFCandidate] = []
        for out in outcomes:
            attempts.append(out.attempt)
            if out.candidate is not None:
                candidates.append(out.candidate)

        try:
            winner_cand = pick_best_pdf(candidates)
            winner_path = deduplicate_pdf_files(candidates, output_path=final_pdf_path)
            if winner_path is None or winner_cand is None:
                return OARaceResult(
                    success=False,
                    legal_only=True,
                    strategy="legal_only",
                    warnings=warnings,
                    attempts=attempts,
                    error_code="oa_not_available",
                    error_detail="All legal OA channels failed or returned invalid/non-PDF responses.",
                )

            return OARaceResult(
                success=True,
                pdf_path=str(winner_path),
                channel=winner_cand.source,
                version=winner_cand.version,
                host_type=winner_cand.host_type,
                legal_only=True,
                strategy="legal_only",
                warnings=warnings,
                attempts=attempts,
            )
        finally:
            shutil.rmtree(race_dir, ignore_errors=True)

    def race(
        self,
        paper: CandidatePaper | PaperRecord | str,
        output_dir: Path | str,
        *,
        sources: Sequence[str] | None = None,
        allow_tor: bool = False,
        strategy: str = "legal_only",
        client: httpx.Client | None = None,
        filename: str | None = None,
        max_workers: int | None = None,
    ) -> OARaceResult:
        """Alias for download()."""
        return self.download(
            paper,
            output_dir,
            sources=sources,
            allow_tor=allow_tor,
            strategy=strategy,
            client=client,
            filename=filename,
            max_workers=max_workers,
        )


__all__ = [
    "LEGAL_OA_SOURCES",
    "OARaceResult",
    "OARacingEngine",
]

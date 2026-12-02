"""Base classes, metadata normalization, and deduplication for international discovery."""

from __future__ import annotations

import html
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import (
    CandidatePaper,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_chinese_text,
    normalize_title,
)

DEFAULT_USER_AGENT = "PaperPipe-V2/2.0 (https://github.com/Elixk/PaperPipe-V2)"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_DOI_IN_TEXT_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2}|2100)\b")


class DiscoveryError(RuntimeError):
    """Base error for international academic discovery sources."""


class SourceConfigError(DiscoveryError):
    """Raised when a source requires credentials or configuration that is missing."""


class SourceBlockedError(DiscoveryError):
    """Raised when a remote source returns an anti-bot challenge or hard rate block."""


def strip_html_tags(text: str | None) -> str:
    """Remove HTML/XML markup and collapse whitespace."""
    if not text:
        return ""
    unescaped = html.unescape(str(text))
    cleaned = _HTML_TAG_RE.sub(" ", unescaped)
    return _WS_RE.sub(" ", cleaned).strip()


def clean_text(text: str | None) -> str:
    """Collapse arbitrary whitespace in plain text."""
    if not text:
        return ""
    return _WS_RE.sub(" ", html.unescape(str(text))).strip()


def parse_year(value: Any) -> int | None:
    """Extract a 4-digit publication year from an int or date string."""
    if isinstance(value, int) and 1900 <= value <= 2100:
        return value
    if isinstance(value, float) and 1900 <= int(value) <= 2100:
        return int(value)
    if value is None:
        return None
    m = _YEAR_RE.search(str(value))
    if not m:
        return None
    year = int(m.group(1))
    return year if 1900 <= year <= 2100 else None


def parse_authors_list(raw: Any) -> list[str]:
    """Normalize author lists or delimited strings into clean names."""
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                name = (
                    item.get("display_name")
                    or item.get("full_name")
                    or item.get("fullName")
                    or item.get("displayName")
                    or item.get("name")
                    or item.get("creator")
                    or ""
                )
                if not name and (item.get("given") or item.get("family")):
                    name = f"{item.get('given', '')} {item.get('family', '')}".strip()
                cleaned = clean_text(str(name))
            else:
                cleaned = clean_text(str(item))
            if cleaned:
                out.append(cleaned)
        return out
    if isinstance(raw, str):
        sep = ";" if ";" in raw else ","
        return [clean_text(part) for part in raw.split(sep) if clean_text(part)]
    return []


def extract_doi_from_text(text: str | None) -> str:
    """Extract and canonicalize the first DOI present in free text."""
    if not text:
        return ""
    m = _DOI_IN_TEXT_RE.search(str(text))
    if not m:
        return ""
    return canonicalize_doi(m.group(1).rstrip(").,;"))


def infer_language(title: str | None, default: str = "en") -> str:
    """Infer 'zh' when title contains CJK characters, else return default."""
    if is_chinese_text(title):
        return "zh"
    return (default or "en").strip() or "en"


def reconstruct_openalex_abstract(inverted_index: Mapping[str, Sequence[int]] | None) -> str:
    """Reconstruct plain-text abstract from an OpenAlex abstract_inverted_index map."""
    if not inverted_index or not isinstance(inverted_index, Mapping):
        return ""
    pos_map: dict[int, str] = {}
    for word, positions in inverted_index.items():
        if not isinstance(positions, (list, tuple)):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pos_map[pos] = str(word)
    if not pos_map:
        return ""
    return clean_text(" ".join(pos_map[idx] for idx in sorted(pos_map)))


def _merge_source_labels(existing: str, incoming: str) -> str:
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in (existing, incoming):
        for part in str(raw or "").split(","):
            tok = part.strip()
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return ",".join(tokens)


def merge_candidates(candidates: Sequence[CandidatePaper]) -> list[CandidatePaper]:
    """Deduplicate and merge candidates while preserving V1 richest-metadata semantics.

    Merges exact canonical_id matches as well as cross-source matches sharing DOI,
    arXiv ID, or non-trivial normalized title (when identifiers do not conflict).
    Keeps the longer abstract, fills missing oa_url/url/journal/issn/year/authors,
    takes the higher citation count, and combines discovery_source labels.
    """
    merged: list[CandidatePaper] = []
    cid_idx: dict[str, int] = {}
    doi_idx: dict[str, int] = {}
    arxiv_idx: dict[str, int] = {}
    title_idx: dict[str, int] = {}

    for item in candidates:
        if not (item.doi or item.arxiv_id or item.title.strip()):
            continue

        c = item.model_copy(deep=True)
        c_cid = c.canonical_id()
        c_doi = canonicalize_doi(c.doi)
        c_arxiv = canonicalize_arxiv_id(c.arxiv_id)
        c_title = normalize_title(c.title)

        target_pos: int | None = None
        if c_cid in cid_idx:
            target_pos = cid_idx[c_cid]
        elif c_doi and c_doi in doi_idx:
            target_pos = doi_idx[c_doi]
        elif c_arxiv and c_arxiv in arxiv_idx:
            cand_pos = arxiv_idx[c_arxiv]
            cur_doi = canonicalize_doi(merged[cand_pos].doi)
            if not (c_doi and cur_doi and c_doi != cur_doi):
                target_pos = cand_pos
        elif len(c_title) >= 8 and c_title in title_idx:
            cand_pos = title_idx[c_title]
            cur = merged[cand_pos]
            cur_doi = canonicalize_doi(cur.doi)
            cur_arxiv = canonicalize_arxiv_id(cur.arxiv_id)
            doi_conflict = bool(c_doi and cur_doi and c_doi != cur_doi)
            arxiv_conflict = bool(c_arxiv and cur_arxiv and c_arxiv != cur_arxiv)
            if not doi_conflict and not arxiv_conflict:
                target_pos = cand_pos

        if target_pos is None:
            idx = len(merged)
            merged.append(c)
            cid_idx[c_cid] = idx
            if c_doi:
                doi_idx[c_doi] = idx
            if c_arxiv:
                arxiv_idx[c_arxiv] = idx
            if len(c_title) >= 8:
                title_idx.setdefault(c_title, idx)
            continue

        cur = merged[target_pos]
        if not cur.doi and c.doi:
            cur.doi = c_doi or c.doi
        if not cur.arxiv_id and c.arxiv_id:
            cur.arxiv_id = c_arxiv or c.arxiv_id
        if len(c.title.strip()) > len(cur.title.strip()):
            cur.title = c.title.strip()
        if len(c.abstract) > len(cur.abstract):
            cur.abstract = c.abstract
        if not cur.oa_url and c.oa_url:
            cur.oa_url = c.oa_url
        if not cur.url and c.url:
            cur.url = c.url
        if not cur.journal and c.journal:
            cur.journal = c.journal
        if not cur.issn and c.issn:
            cur.issn = c.issn
        if not cur.year and c.year:
            cur.year = c.year
        if not cur.published_date and c.published_date:
            cur.published_date = c.published_date
        if not cur.authors and c.authors:
            cur.authors = list(c.authors)
        if c.citation_count is not None and (
            cur.citation_count is None or c.citation_count > cur.citation_count
        ):
            cur.citation_count = c.citation_count
        if cur.metrics is None and c.metrics is not None:
            cur.metrics = c.metrics
        if cur.document_type == "article" and c.document_type and c.document_type != "article":
            cur.document_type = c.document_type
        if c.discovery_source:
            cur.discovery_source = _merge_source_labels(cur.discovery_source, c.discovery_source)
        if c.extra:
            for k, v in c.extra.items():
                cur.extra.setdefault(k, v)

        # Register any newly enriched secondary keys for subsequent candidates.
        cid_idx[cur.canonical_id()] = target_pos
        merged_doi = canonicalize_doi(cur.doi)
        if merged_doi:
            doi_idx.setdefault(merged_doi, target_pos)
        merged_arxiv = canonicalize_arxiv_id(cur.arxiv_id)
        if merged_arxiv:
            arxiv_idx.setdefault(merged_arxiv, target_pos)
        merged_title = normalize_title(cur.title)
        if len(merged_title) >= 8:
            title_idx.setdefault(merged_title, target_pos)

    return merged


class BaseInternationalSource(ABC):
    """Abstract base class for pure-Python international literature discovery sources."""

    name: str = ""
    display_name: str = ""
    base_url: str = ""
    source_kind: str = "official_api"
    requires_api_key: bool = False
    api_key_env: str = ""
    fallback_key_envs: tuple[str, ...] = ()

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        api_key: str | None = None,
        timeout: float = 20.0,
        mailto: str | None = None,
    ) -> None:
        self.config = config
        self._api_key = (api_key or "").strip()
        self.timeout = float(timeout)
        self.mailto = (
            mailto
            or (config.unpaywall_email if config else "")
            or os.environ.get("CROSSREF_MAILTO", "").strip()
            or os.environ.get("PAPERPIPE_EMAIL", "").strip()
        )

    def resolve_api_key(self) -> str:
        """Resolve an API key or credential from explicit argument or environment."""
        if self._api_key:
            return self._api_key
        for env_name in (self.api_key_env, *self.fallback_key_envs):
            if env_name:
                val = os.environ.get(env_name, "").strip()
                if val:
                    return val
        return ""

    def is_configured(self) -> bool:
        """Return True if credentials are not required or a non-empty credential exists."""
        return (not self.requires_api_key) or bool(self.resolve_api_key())

    def _default_headers(self) -> dict[str, str]:
        ua = DEFAULT_USER_AGENT
        if self.mailto:
            ua = f"{DEFAULT_USER_AGENT} (mailto:{self.mailto})"
        return {"User-Agent": ua, "Accept": "application/json"}

    def _request(
        self,
        method: str,
        url: str,
        *,
        client: httpx.Client | None = None,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
    ) -> httpx.Response:
        merged_headers = self._default_headers()
        if headers:
            merged_headers.update(headers)
        if client is not None:
            return client.request(
                method,
                url,
                params=params,
                headers=merged_headers,
                json=json,
            )
        with httpx.Client(timeout=self.timeout, follow_redirects=True) as owned:
            return owned.request(
                method,
                url,
                params=params,
                headers=merged_headers,
                json=json,
            )

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        """Execute a search query against this source and return CandidatePapers."""

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        """Fetch metadata for a single DOI when supported by the source."""
        cleaned = canonicalize_doi(doi)
        if not cleaned:
            return None
        results = self.search(cleaned, max_results=3, client=client)
        for item in results:
            if canonicalize_doi(item.doi) == cleaned:
                return item
        return results[0] if results else None

"""Core domain models, identifier canonicalization, and V1-compatible schemas."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

PaperStatus = Literal[
    "discovered",
    "screened_out",
    "queued",
    "downloading",
    "archived",
    "no_entitlement",
    "needs_human_auth",
    "deferred_window",
    "failed",
]

_DOI_PREFIX_RE = re.compile(r"^https?://(?:dx\.)?doi\.org/", re.I)
_ARXIV_VER_RE = re.compile(r"v\d+$", re.I)
_ARXIV_PREFIX_RE = re.compile(r"^(?:https?://arxiv\.org/(?:abs|pdf)/|arxiv:)", re.I)
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")

_CN_DOI_PREFIXES = (
    "10.3969/",
    "10.12074/",
    "10.11975/",
    "10.12133/",
    "10.1360/",
    "10.13430/",
    "10.11861/",
    "10.13331/",
    "10.16423/",
)
_CN_DOI_MARKERS = (
    "/j.cnki",
    "/b.cnki",
    ".cnki.",
    "/j.issn.",
    "/b.issn.",
    "/j.aas.",
    "/sp.j.",
    "/cjstp.",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonicalize_doi(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = _DOI_PREFIX_RE.sub("", raw.strip()).strip().strip(".")
    if cleaned.lower().startswith("doi:"):
        cleaned = cleaned[4:].strip()
    return cleaned.lower()


def canonicalize_arxiv_id(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = _ARXIV_PREFIX_RE.sub("", raw.strip()).strip()
    if cleaned.lower().endswith(".pdf"):
        cleaned = cleaned[:-4]
    cleaned = _ARXIV_VER_RE.sub("", cleaned)
    if re.fullmatch(r"\d{4}\.\d{4,5}", cleaned) or re.fullmatch(
        r"[a-z-]+/\d{7}", cleaned, re.I
    ):
        return cleaned.lower()
    return ""


def normalize_title(raw: str | None) -> str:
    if not raw:
        return ""
    lowered = raw.strip().lower()
    return re.sub(r"[\s\W_]+", "", lowered, flags=re.UNICODE)


def is_chinese_text(text: str | None) -> bool:
    return bool(text and _CJK_RE.search(text))


PUBLIC_OA_CHANNEL_EXACT: frozenset[str] = frozenset({"chrome_oa", "direct", "enriched_oa"})
PUBLIC_OA_CHANNEL_PREFIXES: tuple[str, ...] = ("oa:", "scansci:")
INSTITUTIONAL_CHANNEL_EXACT: frozenset[str] = frozenset({"carsi", "webvpn", "ezproxy"})
INSTITUTIONAL_CHANNEL_PREFIXES: tuple[str, ...] = ("carsi:", "webvpn:", "ezproxy:", "institutional:")


def classify_delivery_channel(
    channel: str | None,
) -> Literal["public_oa", "institutional", "disallowed"]:
    """Classify a paper's ``download_channel`` for CropCanon file delivery."""
    raw = str(channel or "").strip()
    if not raw:
        return "disallowed"
    if raw in PUBLIC_OA_CHANNEL_EXACT or raw.startswith(PUBLIC_OA_CHANNEL_PREFIXES):
        return "public_oa"
    if raw in INSTITUTIONAL_CHANNEL_EXACT or raw.startswith(INSTITUTIONAL_CHANNEL_PREFIXES):
        return "institutional"
    return "disallowed"


def is_approved_delivery_channel(
    channel: str | None, *, allow_institutional: bool = False
) -> bool:
    """Return True if ``channel`` is permitted for CropCanon delivery under policy."""
    kind = classify_delivery_channel(channel)
    if kind == "public_oa":
        return True
    if kind == "institutional":
        return bool(allow_institutional)
    return False


def is_chinese_doi(doi: str | None) -> bool:
    d = canonicalize_doi(doi)
    if not d:
        return False
    if any(d.startswith(p) for p in _CN_DOI_PREFIXES):
        return True
    return any(m in d for m in _CN_DOI_MARKERS)


def safe_path_token(value: str, max_len: int = 80) -> str:
    slug = _SAFE_SLUG_RE.sub("_", value.lower()).strip("._-")
    if not slug:
        slug = "item"
    return slug[:max_len]


def make_canonical_id(
    doi: str | None = None,
    arxiv_id: str | None = None,
    title: str | None = None,
) -> str:
    """Deterministic, filesystem-safe canonical identifier matching PaperPipe-V1."""
    c_doi = canonicalize_doi(doi)
    if c_doi:
        digest = hashlib.sha1(c_doi.encode("utf-8")).hexdigest()[:8]
        prefix = safe_path_token(c_doi.replace("/", "_"), max_len=64)
        return f"doi_{prefix}_{digest}"

    c_arxiv = canonicalize_arxiv_id(arxiv_id)
    if c_arxiv:
        return f"arxiv_{safe_path_token(c_arxiv, max_len=40)}"

    norm_t = normalize_title(title)
    if norm_t:
        digest = hashlib.sha1(norm_t.encode("utf-8")).hexdigest()[:12]
        return f"title_{digest}"

    raise ValueError("At least one of doi, arxiv_id, or title is required")


class JournalMetrics(BaseModel):
    journal: str = ""
    issn: str = ""
    impact_factor: float | None = None
    jcr_quartile: str = ""  # Q1 | Q2 | Q3 | Q4
    cas_tier: int | None = None  # 1 | 2 | 3 | 4
    cas_top: bool = False
    ccf_rank: str = ""  # A | B | C
    ei_indexed: bool = False
    cssci: bool = False
    pku_core: bool = False
    source: str = ""


class TopicCreate(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(..., min_length=1, max_length=120)
    description: str = ""
    queries: list[str] = Field(default_factory=list)
    rss_urls: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=lambda: ["arxiv", "openalex", "crossref"])
    max_per_query: int = Field(default=10, ge=1, le=50)
    min_score: float = Field(default=6.0, ge=0.0, le=10.0)
    year_from: int | None = Field(default=None, ge=1900, le=2100)
    enabled: bool = True
    schedule_hours: int = Field(default=24, ge=1, le=720)
    # V2 optional extensions (all defaulted for 100% V1 backward compatibility)
    rss_boolean_filter: str = ""
    min_if: float | None = Field(default=None, ge=0.0)
    jcr_quartiles: list[str] = Field(default_factory=list)
    cas_tiers: list[int] = Field(default_factory=list)
    allowed_languages: list[str] = Field(default_factory=list)
    exclude_journals: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    discipline_profile: str = ""
    enable_snowball: bool = False
    snowball_depth: int = Field(default=1, ge=1, le=3)
    lookback_days: int | None = Field(default=None, ge=1, le=366)
    max_pages: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def validate_window(self) -> "TopicCreate":
        if self.lookback_days and (self.rss_urls or not self.sources or not any(q.strip() for q in self.queries)
                                   or set(self.sources) - {"openalex", "crossref"}):
            raise ValueError("lookback_days requires queries and only openalex/crossref sources, without RSS")
        return self


class Topic(TopicCreate):
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class CandidatePaper(BaseModel):
    doi: str = ""
    arxiv_id: str = ""
    title: str = ""
    authors: list[str] = Field(default_factory=list)
    abstract: str = ""
    journal: str = ""
    issn: str = ""
    year: int | None = None
    published_date: str = ""
    url: str = ""
    oa_url: str = ""
    language: str = "en"
    discovery_source: str = ""
    citation_count: int | None = None
    document_type: str = "article"  # article | dissertation | conference | report | standard
    metrics: JournalMetrics | None = None
    extra: dict[str, Any] = Field(default_factory=dict)

    def canonical_id(self) -> str:
        return make_canonical_id(self.doi, self.arxiv_id, self.title)


class PaperRecord(BaseModel):
    canonical_id: str
    doi: str = ""
    arxiv_id: str = ""
    title: str = ""
    authors: list[str] = Field(default_factory=list)
    abstract: str = ""
    journal: str = ""
    year: int | None = None
    published_date: str = ""
    url: str = ""
    oa_url: str = ""
    language: str = "en"
    discovery_source: str = ""
    topic_slug: str = "ad-hoc"
    status: PaperStatus = "discovered"
    llm_score: float | None = None
    llm_reason: str = ""
    tags: list[str] = Field(default_factory=list)
    download_channel: str = ""
    error_code: str = ""
    error_detail: str = ""
    pdf_path: str = ""
    md_path: str = ""
    meta_path: str = ""
    bib_path: str = ""
    sha256: str = ""
    pages: int = 0
    size_bytes: int = 0
    md_chars: int = 0
    synced_targets: list[str] = Field(default_factory=list)
    # V2 optional enriched fields
    citation_count: int | None = None
    impact_factor: float | None = None
    jcr_quartile: str = ""
    cas_tier: int | None = None
    parser_used: str = ""
    supplements: list[str] = Field(default_factory=list)
    structured_meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


class ScreeningResult(BaseModel):
    canonical_id: str
    score: float = Field(ge=0.0, le=10.0)
    keep: bool
    reason: str = ""
    tags: list[str] = Field(default_factory=list)
    structured_meta: dict[str, Any] = Field(default_factory=dict)


class DownloadOutcome(BaseModel):
    success: bool
    status: PaperStatus
    channel: str = ""
    pdf_path: str = ""
    error_code: str = ""
    error_detail: str = ""
    entitlement_key: str = ""
    next_window_at: str = ""
    supplements: list[str] = Field(default_factory=list)
    attempts: list[dict[str, Any]] = Field(default_factory=list)


class RunRecord(BaseModel):
    run_id: str
    topic_slug: str
    trigger: str = "manual"
    status: Literal["running", "completed", "failed"] = "running"
    discovered_count: int = 0
    screened_pass_count: int = 0
    downloaded_count: int = 0
    skipped_existing: int = 0
    failed_count: int = 0
    needs_auth_count: int = 0
    deferred_window_count: int = 0
    summary: dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default_factory=utc_now_iso)
    finished_at: str = ""


class SyncRecord(BaseModel):
    canonical_id: str
    sink_name: str
    remote_document_id: str = ""
    remote_dataset_id: str = ""
    status: Literal["pending", "synced", "parsing", "ready", "failed", "quarantined"] = "synced"
    content_sha256: str = ""
    detail: str = ""
    synced_at: str = Field(default_factory=utc_now_iso)
    retry_at: int = 0
    failures: int = 0


class AuthChallengeTask(BaseModel):
    task_id: str
    channel: Literal["carsi", "webvpn", "cnki_roaming", "publisher_captcha"]
    institution: str = ""
    publisher: str = ""
    identifier: str = ""
    reason: str = ""
    action_url: str = ""
    status: Literal["pending", "in_progress", "resolved", "dismissed"] = "pending"
    created_at: str = Field(default_factory=utc_now_iso)
    resolved_at: str = ""


class PublisherHealthRecord(BaseModel):
    publisher_id: str
    name: str
    category: Literal["international_builtin", "international_gxu_new", "domestic_cn", "oa", "generic"]
    channel: str = "carsi"
    attempts: int = 0
    successes: int = 0
    no_entitlements: int = 0
    auth_required: int = 0
    failures: int = 0
    last_status: str = "untested"
    last_checked_at: str = ""
    note: str = ""


class CitationEdge(BaseModel):
    source_id: str
    target_id: str
    direction: Literal["reference", "citation"]
    depth: int = 1
    source_engine: str = ""
    created_at: str = Field(default_factory=utc_now_iso)

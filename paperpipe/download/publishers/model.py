"""Declarative publisher profile & single-journal rule models.

Aligned with ``paperpipe/download/publishers/schema.json`` (MIT PaperSearch-v0.6.1
origin, extended with optional V2 fields for GXU CARSI gap coverage).
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, ClassVar
from urllib.parse import quote

BUILTIN_34_KEYS: frozenset[str] = frozenset(
    {
        "acm",
        "acs",
        "aha-journals",
        "aip",
        "ams",
        "annual-reviews",
        "aps",
        "asce",
        "bmj",
        "copernicus",
        "dovepress",
        "elsevier",
        "frontiers",
        "ieee",
        "iop",
        "jama",
        "karger",
        "lww",
        "mdpi",
        "nejm",
        "neurology",
        "optica",
        "oxfordacademic",
        "plos",
        "pnas",
        "royalsocietypublishing",
        "rsc",
        "sage",
        "science",
        "springer",
        "taylor-francis",
        "thieme",
        "wiley",
        "world-scientific",
    }
)

GXU_M2_NEW_KEYS: frozenset[str] = frozenset(
    {
        "proquest-pqdt",
        "emerald",
        "ebscohost",
        "webofscience",
        "cambridge-core",
        "asm",
        "asme",
        "ice-virtual-library",
        "jstor",
        "informs",
        "global-science-press",
        "sciengine",
    }
)


@dataclass(frozen=True)
class PdfSourcePathTemplate:
    """Route a publisher landing/source URL path to a PDF path."""

    domain: str
    path_prefix: str
    path_template: str


@dataclass(frozen=True)
class SingleJournalRule:
    """Direct routing & extraction rule for an individual journal."""

    rule_id: str
    name: str
    aliases: tuple[str, ...] = ()
    issns: tuple[str, ...] = ()
    doi_prefixes: tuple[str, ...] = ()
    url_patterns: tuple[str, ...] = ()
    publisher_key: str = ""
    preferred_channel: str = "carsi"
    article_url_template: str = ""
    pdf_url_templates: tuple[str, ...] = ()
    carsi_entry_url: str = ""
    no_entitlement_markers: tuple[str, ...] = ()
    note: str = ""

    def matches(
        self,
        *,
        journal: str = "",
        issn: str = "",
        url: str = "",
        doi: str = "",
    ) -> bool:
        norm_issn = issn.strip().upper().replace("-", "")
        if norm_issn and any(i.strip().upper().replace("-", "") == norm_issn for i in self.issns):
            return True

        norm_journal = " ".join(journal.strip().lower().split())
        if norm_journal:
            names = {self.name.lower(), *(a.lower() for a in self.aliases)}
            if norm_journal in names or any(n in norm_journal for n in names if len(n) >= 6):
                return True

        norm_doi = doi.strip().lower()
        if norm_doi and any(
            norm_doi == p.lower() or norm_doi.startswith(p.lower().rstrip("/") + "/")
            for p in self.doi_prefixes
        ):
            return True

        norm_url = url.strip().lower()
        if norm_url and any(pat.lower() in norm_url for pat in self.url_patterns):
            return True

        return False


@dataclass(frozen=True)
class PublisherProfile:
    """Declarative rules for a publisher-specific download workflow."""

    name: str
    article_url_template: str
    pdf_url_templates: tuple[str, ...]
    success_url_markers: tuple[str, ...]
    auth_url_markers: tuple[str, ...]
    sso_text_markers: tuple[str, ...]
    auth_title_markers: tuple[str, ...] = field(default_factory=tuple)
    aliases: tuple[str, ...] = field(default_factory=tuple)
    doi_prefixes: tuple[str, ...] = field(default_factory=tuple)
    sample_dois: tuple[str, ...] = field(default_factory=tuple)
    base_domains: tuple[str, ...] = field(default_factory=tuple)
    pdf_source_path_templates: tuple[PdfSourcePathTemplate, ...] = field(default_factory=tuple)
    pdf_url_markers: tuple[str, ...] = (
        "/doi/pdf/",
        "/doi/epdf/",
        "/pdf/",
        "/pdf",
        "pdf",
    )
    pdf_link_text_markers: tuple[str, ...] = ("pdf",)
    supplementary_url_markers: tuple[str, ...] = (
        "suppl_file",
        "suppdata",
        "supporting-information",
        "supplementary",
    )
    institution_input_selectors: tuple[str, ...] = field(default_factory=tuple)
    institution_result_selectors: tuple[str, ...] = field(default_factory=tuple)
    platform: str = "generic"
    tier: str = "builtin_34"
    category: str = "journal"
    carsi_entry_url: str = ""
    reader_trap_markers: tuple[str, ...] = field(default_factory=tuple)
    no_entitlement_markers: tuple[str, ...] = field(default_factory=tuple)
    single_journal_rules: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    # Registry stem key assigned at load time (not part of JSON schema)
    key: str = ""
    generic: ClassVar[bool] = False

    def article_url(self, doi: str, **extra: str) -> str:
        doi_suffix = doi.split("/", 1)[-1] if "/" in doi else doi
        values = {
            "doi": doi,
            "doi_quoted": quote(doi, safe=""),
            "doi_suffix": doi_suffix,
            "doi_suffix_quoted": quote(doi_suffix, safe=""),
            **extra,
        }
        try:
            return self.article_url_template.format(**values)
        except KeyError:
            return f"https://doi.org/{doi}" if doi else self.article_url_template

    def pdf_urls(self, doi: str, **extra: str) -> list[str]:
        doi_suffix = doi.split("/", 1)[-1] if "/" in doi else doi
        values = {
            "doi": doi,
            "doi_quoted": quote(doi, safe=""),
            "doi_suffix": doi_suffix,
            "doi_suffix_quoted": quote(doi_suffix, safe=""),
            **extra,
        }
        urls: list[str] = []
        for template in self.pdf_url_templates:
            try:
                formatted = template.format(**values)
                if "{" not in formatted:
                    urls.append(formatted)
            except KeyError:
                continue
        return urls

    def metadata_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "tier": self.tier,
            "category": self.category,
            "platform": self.platform,
            "doi_prefixes": list(self.doi_prefixes),
            "base_domains": list(self.base_domains),
            "carsi_entry_url": self.carsi_entry_url,
            "generic": self.generic,
        }


PROFILE_JSON_FIELDS: frozenset[str] = frozenset(
    f.name for f in fields(PublisherProfile) if f.name != "key"
)
PROFILE_REQUIRED_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "article_url_template",
        "pdf_url_templates",
        "base_domains",
        "doi_prefixes",
        "success_url_markers",
        "auth_url_markers",
        "sso_text_markers",
    }
)

__all__ = [
    "BUILTIN_34_KEYS",
    "GXU_M2_NEW_KEYS",
    "PROFILE_JSON_FIELDS",
    "PROFILE_REQUIRED_FIELDS",
    "PdfSourcePathTemplate",
    "PublisherProfile",
    "SingleJournalRule",
]

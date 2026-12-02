"""Generic run-time ``SiteProfile`` fallback for unconfigured publisher domains.

Adapted from MIT-licensed PaperSearch-v0.6.1/school/publishers/site.py.
Skips resolver intermediaries (doi.org, crossref.org, handle.net), IP addresses,
direct PDF links, ClinicalKey, and major Chinese aggregator domains (handled by
``paperpipe/download/domestic_cn/``).
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import urlparse

from .model import PublisherProfile

SITE_PREFIX = "site:"

GENERIC_AUTH_URL_MARKERS = ("login.openathens.net", "/saml/", "/sso/", "/login")
GENERIC_SSO_TEXT_MARKERS = (
    "access through your institution",
    "institutional login",
    "openathens",
    "log in through your institution",
    "log in via an institution",
    "sign in through your institution",
)
GENERIC_SUPPLEMENTARY_URL_MARKERS = (
    "supplementary",
    "suppl_file",
    "supporting-information",
    "suppdata",
    "/suppl/",
)

_NOT_A_SITE = frozenset({"doi.org", "crossref.org", "handle.net"})
_UNSUPPORTED_SITES = re.compile(
    r"clinicalkey\.[a-z]{2,3}(?:\.[a-z]{2})?|cnki\.net|cnki\.com\.cn|wanfangdata\.com\.cn|cqvip\.com"
)
_DOI_PREFIX = re.compile(r"10\.\d{4,9}")
_SECOND_LEVEL = frozenset(
    {
        "ac",
        "co",
        "com",
        "edu",
        "gov",
        "net",
        "org",
        "ad",
        "ed",
        "go",
        "gr",
        "lg",
        "ne",
        "or",
        "pe",
        "re",
        "gob",
        "gv",
        "mil",
        "nhs",
        "nic",
        "ltd",
        "plc",
        "res",
        "sch",
    }
)


def registrable_domain(host: str) -> str:
    """Compute registrable domain (e.g. ``sub.example.edu.cn`` -> ``example.edu.cn``)."""
    labels = [label for label in str(host or "").lower().strip(".").split(".") if label]
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL and len(labels[-1]) == 2:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


@dataclass(frozen=True)
class SiteProfile(PublisherProfile):
    """A runtime fallback profile constructed for an unconfigured publisher site."""

    generic: ClassVar[bool] = True


def site_profile(doi: str, landing_url: str) -> SiteProfile | None:
    """Build a ``SiteProfile`` for ``landing_url`` or ``None`` if ineligible."""
    raw_doi = str(doi or "").strip()
    prefix = raw_doi.lower().split("/", 1)[0]
    if "/" not in raw_doi or not _DOI_PREFIX.fullmatch(prefix):
        return None

    try:
        parsed = urlparse(str(landing_url or "").strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None

    if (
        parsed.scheme not in ("http", "https")
        or not host
        or "." not in host
        or parsed.username
        or parsed.password
    ):
        return None

    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass

    if parsed.path.lower().endswith(".pdf"):
        return None

    domain = registrable_domain(host)
    if not domain or domain in _NOT_A_SITE or _UNSUPPORTED_SITES.fullmatch(domain):
        return None

    return SiteProfile(
        key=SITE_PREFIX + domain,
        name=SITE_PREFIX + domain,
        article_url_template="https://doi.org/{doi}",
        pdf_url_templates=(),
        success_url_markers=(),
        auth_url_markers=GENERIC_AUTH_URL_MARKERS,
        sso_text_markers=GENERIC_SSO_TEXT_MARKERS,
        doi_prefixes=(prefix,),
        base_domains=(domain,),
        supplementary_url_markers=GENERIC_SUPPLEMENTARY_URL_MARKERS,
        tier="custom",
        category="journal",
    )


__all__ = [
    "GENERIC_AUTH_URL_MARKERS",
    "GENERIC_SSO_TEXT_MARKERS",
    "GENERIC_SUPPLEMENTARY_URL_MARKERS",
    "SITE_PREFIX",
    "SiteProfile",
    "registrable_domain",
    "site_profile",
]

"""Elsevier Retrieval API FULL XML -> Content Object EID -> MAIN PDF direct route.

Pure-Python MIT module cleanly adapted from MIT ``instsci-v0.2.0/instsci/sources/elsevier_api.py``.
Uses ``ELSEVIER_API_KEY`` (and optional ``ELSEVIER_INST_TOKEN``) to fetch the main article
PDF via Elsevier's XML object-eid API without encountering browser Cloudflare challenges,
strictly rejecting supplementary attachments and single-page preview PDFs.
"""

from __future__ import annotations

import logging
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote

import httpx

from ..oa.pdf_guard import check_pdf_bytes

logger = logging.getLogger(__name__)

ELSEVIER_API_BASE = "https://api.elsevier.com/content"
ELSEVIER_OBJECT_API = f"{ELSEVIER_API_BASE}/object/eid"
MIN_ELSEVIER_PDF_BYTES = 10_000

_EID_RE = re.compile(r"\b1-s2\.0-[A-Za-z0-9]+(?:-[A-Za-z0-9_.]+)?(?:\.pdf)?\b", re.IGNORECASE)
_SUPPLEMENT_HINTS = (
    "supplement",
    "supplementary",
    "mmc",
    "appendix",
    "graphical",
    "thumbnail",
    "image",
    "figure",
)
_MAIN_HINTS = ("main", "web-pdf", "full-text", "fulltext", "pdf", "attachment")


def resolve_elsevier_credentials(
    api_key: str = "",
    inst_token: str = "",
) -> tuple[str, str]:
    """Read Elsevier API key & optional institutional token from explicit args or env."""
    key = (api_key or os.environ.get("ELSEVIER_API_KEY", "")).strip()
    token = (inst_token or os.environ.get("ELSEVIER_INST_TOKEN", "")).strip()
    return key, token


def _candidate_context(el: ET.Element, parent_map: dict[ET.Element, ET.Element]) -> str:
    parts: list[str] = []
    cur: ET.Element | None = el
    for _ in range(3):
        if cur is None:
            break
        parts.append(cur.tag.split("}")[-1].lower())
        for k, v in cur.attrib.items():
            parts.append(f"{k.split('}')[-1].lower()}={str(v).lower()}")
        cur = parent_map.get(cur)
    return " ".join(parts)


def extract_main_pdf_eids(xml_text: str) -> list[str]:
    """Extract likely MAIN PDF Content Object EIDs from Elsevier FULL XML, excluding supplements."""
    try:
        root = ET.fromstring(xml_text)
    except (ET.ParseError, TypeError):
        return []

    parent_map = {child: parent for parent in root.iter() for child in parent}
    scored: list[tuple[int, str]] = []

    for el in root.iter():
        ctx = _candidate_context(el, parent_map)
        values = list(el.attrib.values())
        if el.text:
            values.append(el.text)
        for val in values:
            for raw_eid in _EID_RE.findall(val or ""):
                eid = raw_eid.strip()
                low_eid = eid.lower()
                hay = f"{ctx} {low_eid}"
                if any(h in hay for h in _SUPPLEMENT_HINTS):
                    continue
                if not low_eid.endswith(".pdf") and "pdf" not in hay and "attachment-eid" not in ctx:
                    continue
                score = 0
                if "main" in low_eid:
                    score += 80
                if low_eid.endswith(".pdf"):
                    score += 40
                if "attachment-eid" in ctx or "object" in ctx:
                    score += 30
                if any(h in hay for h in _MAIN_HINTS):
                    score += 20
                scored.append((score, eid))

    scored.sort(key=lambda item: item[0], reverse=True)
    ordered: list[str] = []
    for _, eid in scored:
        if eid not in ordered:
            ordered.append(eid)
    return ordered


def _pdf_page_count(pdf_bytes: bytes) -> int | None:
    try:
        import pymupdf

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            return len(doc)
        finally:
            doc.close()
    except Exception:
        return None


def fetch_elsevier_api_pdf(
    doi: str,
    *,
    api_key: str = "",
    inst_token: str = "",
    client: httpx.Client | None = None,
    timeout_sec: float = 30.0,
) -> tuple[bytes | None, str]:
    """Download the main article PDF via Elsevier FULL XML -> object-eid route.

    Returns ``(pdf_bytes, detail)``; returns ``(None, reason)`` when no API key is
    configured or no entitled full-text PDF object is available.
    """
    key, token = resolve_elsevier_credentials(api_key, inst_token)
    if not key:
        return None, "elsevier_api_key_not_configured"
    clean_doi = (doi or "").strip()
    if not clean_doi:
        return None, "missing_doi"

    headers_xml = {"X-ELS-APIKey": key, "Accept": "application/xml"}
    headers_pdf = {"X-ELS-APIKey": key, "Accept": "application/pdf"}
    if token:
        headers_xml["X-ELS-Insttoken"] = token
        headers_pdf["X-ELS-Insttoken"] = token

    own_client = client is None
    http = client or httpx.Client(timeout=timeout_sec, follow_redirects=True)
    try:
        xml_url = f"{ELSEVIER_API_BASE}/article/doi/{quote(clean_doi, safe='')}?view=FULL"
        resp = http.get(xml_url, headers=headers_xml)
        if resp.status_code in (401, 403):
            return None, f"elsevier_api_http_{resp.status_code}"
        if resp.status_code != 200:
            return None, f"elsevier_api_xml_http_{resp.status_code}"

        eids = extract_main_pdf_eids(resp.text)
        if not eids:
            return None, "elsevier_api_no_main_pdf_eid"

        for eid in eids[:3]:
            obj_url = f"{ELSEVIER_OBJECT_API}/{quote(eid, safe='')}"
            obj_resp = http.get(obj_url, headers=headers_pdf)
            if obj_resp.status_code != 200:
                continue
            body = obj_resp.content or b""
            if len(body) < MIN_ELSEVIER_PDF_BYTES or not check_pdf_bytes(body):
                continue
            pages = _pdf_page_count(body)
            if pages == 1:
                logger.info("Rejecting 1-page Elsevier API preview for %s (%s)", clean_doi, eid)
                continue
            return body, f"elsevier_api:{eid}"
        return None, "elsevier_api_object_not_valid_pdf"
    except httpx.HTTPError as exc:
        return None, f"elsevier_api_error:{type(exc).__name__}"
    finally:
        if own_client:
            http.close()


__all__ = [
    "ELSEVIER_API_BASE",
    "ELSEVIER_OBJECT_API",
    "MIN_ELSEVIER_PDF_BYTES",
    "extract_main_pdf_eids",
    "fetch_elsevier_api_pdf",
    "resolve_elsevier_credentials",
]

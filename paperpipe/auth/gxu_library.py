"""Guangxi University (GXU) Library unified catalog for journals, e-books, newspapers, and CARSI rules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_DATA_PATH = Path(__file__).resolve().parent / "data" / "gxu_library_resources.json"


@dataclass(frozen=True)
class GxuLibraryResource:
    """Normalized Guangxi University Library resource entry."""

    id: str
    name: str
    resource_type: str
    subtypes: tuple[str, ...]
    language: str
    access_modes: tuple[str, ...]
    domains: tuple[str, ...]
    carsi_entry_url: str = ""
    publisher_key: str = ""
    adapter_id: str = ""
    url_patterns: tuple[str, ...] = ()
    notes: str = ""

    def matches_url(self, url: str) -> bool:
        parsed = urlparse(url or "")
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return any(host == d or host.endswith(f".{d}") for d in self.domains)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "resource_type": self.resource_type,
            "subtypes": list(self.subtypes),
            "language": self.language,
            "access_modes": list(self.access_modes),
            "domains": list(self.domains),
            "carsi_entry_url": self.carsi_entry_url,
            "publisher_key": self.publisher_key,
            "adapter_id": self.adapter_id,
            "url_patterns": list(self.url_patterns),
            "notes": self.notes,
        }


@lru_cache(maxsize=1)
def load_gxu_library_resources() -> dict[str, Any]:
    """Load the official verified Guangxi University Library resource manifest."""
    return json.loads(_DATA_PATH.read_text(encoding="utf-8"))


def list_gxu_resources(
    *,
    resource_type: str = "all",
    access_mode: str = "all",
    language: str = "all",
) -> list[GxuLibraryResource]:
    """Filter active GXU Library resources by type (journal|ebook|newspaper), access mode, or language."""
    raw = load_gxu_library_resources()
    rtype = (resource_type or "all").strip().lower()
    amode = (access_mode or "all").strip().lower()
    lang = (language or "all").strip().lower()

    items: list[GxuLibraryResource] = []
    for entry in raw.get("resources", []):
        res = GxuLibraryResource(
            id=str(entry.get("id") or ""),
            name=str(entry.get("name") or ""),
            resource_type=str(entry.get("resource_type") or "journal"),
            subtypes=tuple(str(x) for x in entry.get("subtypes", ())),
            language=str(entry.get("language") or "en"),
            access_modes=tuple(str(x).lower() for x in entry.get("access_modes", ())),
            domains=tuple(str(x).lower() for x in entry.get("domains", ())),
            carsi_entry_url=str(entry.get("carsi_entry_url") or ""),
            publisher_key=str(entry.get("publisher_key") or ""),
            adapter_id=str(entry.get("adapter_id") or ""),
            url_patterns=tuple(str(x) for x in entry.get("url_patterns", ())),
            notes=str(entry.get("notes") or ""),
        )
        if rtype != "all":
            if res.resource_type != rtype and rtype not in res.subtypes:
                continue
        if amode != "all" and amode not in res.access_modes:
            continue
        if lang != "all" and res.language.lower() != lang:
            continue
        items.append(res)
    return items


def list_gxu_discontinued() -> list[dict[str, Any]]:
    """Return the official 2026 discontinued database list from GXU Library."""
    raw = load_gxu_library_resources()
    return [dict(item) for item in raw.get("discontinued_2026", [])]


def resolve_gxu_resource_by_url(url: str) -> GxuLibraryResource | None:
    """Match an article, e-book, or newspaper URL against active GXU Library subscriptions."""
    raw_url = (url or "").strip()
    if not raw_url:
        return None
    low_url = raw_url.lower()
    matches = [res for res in list_gxu_resources() if res.matches_url(raw_url)]
    if not matches:
        return None
    # Rank by longest matching URL pattern so specific endpoints (e.g. EBSCO defaultdb=nfh or CNKI CCND) win
    best: GxuLibraryResource = matches[0]
    best_len = -1
    for res in matches:
        pat_len = max((len(pat) for pat in res.url_patterns if len(pat) > 2 and pat.lower() in low_url), default=0)
        if pat_len > best_len:
            best_len = pat_len
            best = res
    return best


def find_gxu_discontinued_by_url(url: str) -> dict[str, Any] | None:
    """Return the discontinued notice dict if ``url`` belongs to a GXU 2026 discontinued database."""
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return None
    for item in list_gxu_discontinued():
        domains = [str(d).lower() for d in item.get("domains", ())]
        if any(host == d or host.endswith(f".{d}") for d in domains):
            return item
    return None


def gxu_library_summary() -> dict[str, Any]:
    """Compact summary counts for doctor/API/CLI reporting."""
    raw = load_gxu_library_resources()
    all_res = list_gxu_resources()
    return {
        "institution": raw.get("institution", "广西大学"),
        "verified_date": raw.get("verified_date", ""),
        "carsi_ds_url": raw.get("carsi_ds_url", ""),
        "webvpn_host": raw.get("webvpn_host", ""),
        "access_rules": raw.get("access_rules", {}),
        "counts": {
            "total_active": len(all_res),
            "journals": len(list_gxu_resources(resource_type="journal")),
            "ebooks": len(list_gxu_resources(resource_type="ebook")),
            "newspapers": len(list_gxu_resources(resource_type="newspaper")),
            "carsi_capable": len(list_gxu_resources(access_mode="carsi")),
            "discontinued_2026": len(raw.get("discontinued_2026", [])),
        },
    }


__all__ = [
    "GxuLibraryResource",
    "find_gxu_discontinued_by_url",
    "gxu_library_summary",
    "list_gxu_discontinued",
    "list_gxu_resources",
    "load_gxu_library_resources",
    "resolve_gxu_resource_by_url",
]

"""Global academic identity federation & CARSI school IdP registry.

Adapted from MIT-licensed PaperSearch-v0.6.1/school (federations & carsi_schools).
Loads all 7 builtin federations (CARSI, OpenAthens, GakuNin, HKAF, KAFE, SGAF,
SIFULAN) plus the curated CARSI member directory containing Guangxi University.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

_BUILTIN_FED_DIR = Path(__file__).resolve().parent / "builtin"
_CARSI_SCHOOLS_PATH = Path(__file__).resolve().parent / "carsi_schools.json"
_IDPSELECT_GROUP_RE = re.compile(r"IdPList\[\d+\]\s*=\s*")


@dataclass(frozen=True)
class Federation:
    """Descriptor for an academic identity federation or identity service."""

    code: str
    name: str
    country: str
    registration_authorities: tuple[str, ...]
    chooser_labels: tuple[str, ...]
    chooser_pattern: re.Pattern[str]
    discovery_hosts: tuple[str, ...] = ()
    service_domains: tuple[str, ...] = ()
    metadata_url: str = ""
    member_list: str = ""
    kind: str = "federation"
    secondary: bool = False
    openathens_entries: bool = False
    without_school: bool = False
    school_login_pages: tuple[str, ...] = ()

    def matches(self, label: str) -> bool:
        return bool(self.chooser_pattern.search(" ".join(str(label or "").split())))

    def option_among(self, labels: Iterable[str]) -> str | None:
        hits = [label for label in labels if self.matches(label)]
        return hits[0] if len(hits) == 1 else None

    def on_discovery_page(self, url: str) -> bool:
        host = (urlparse(url or "").hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.discovery_hosts)


@dataclass(frozen=True)
class CarsiSchool:
    """One CARSI member university IdP record."""

    entity_id: str
    name: str
    name_en: str
    domain: str
    idp_host: str = ""
    code: str = ""
    pinyin: str = ""
    province: str = ""
    aliases: tuple[str, ...] = field(default_factory=tuple)

    def summary(self) -> dict[str, str]:
        return {
            "code": self.code,
            "name": self.name,
            "name_en": self.name_en,
            "domain": self.domain,
            "idp_host": self.idp_host,
            "entity_id": self.entity_id,
            "province": self.province,
        }


def _load_federation(path: Path) -> Federation:
    data = json.loads(path.read_text(encoding="utf-8"))
    code = str(data["code"]).strip().lower()
    if code != path.stem:
        raise ValueError(f"{path.name}: code {code!r} differs from file stem")
    labels = tuple(str(label) for label in (data.get("chooser_labels") or ()))
    pattern = re.compile(str(data["chooser_pattern"]), re.I)
    return Federation(
        code=code,
        name=str(data["name"]),
        country=str(data.get("country") or "").upper(),
        registration_authorities=tuple(
            str(ra).rstrip("/").lower() for ra in (data.get("registration_authorities") or ())
        ),
        chooser_labels=labels,
        chooser_pattern=pattern,
        discovery_hosts=tuple(str(h).lower() for h in (data.get("discovery_hosts") or ())),
        service_domains=tuple(str(h).lower() for h in (data.get("service_domains") or ())),
        metadata_url=str(data.get("metadata_url") or ""),
        member_list=str(data.get("member_list") or ""),
        kind=str(data.get("kind") or "federation"),
        secondary=bool(data.get("secondary")),
        openathens_entries=bool(data.get("openathens_entries")),
        without_school=bool(data.get("without_school")),
        school_login_pages=tuple(str(t) for t in (data.get("school_login_pages") or ())),
    )


@lru_cache(maxsize=4)
def load_federations(directory: Path = _BUILTIN_FED_DIR) -> tuple[Federation, ...]:
    """Load all builtin federations sorted with CARSI first."""
    found = [_load_federation(path) for path in sorted(Path(directory).glob("*.json"))]
    return tuple(sorted(found, key=lambda f: (f.code != "carsi", f.code)))


def parse_idpselect_js(text: str) -> list[CarsiSchool]:
    """Parse CARSI ``idpselect.js`` (``IdPList[n]=[{...}];``) into ``CarsiSchool`` items."""
    decoder = json.JSONDecoder()
    schools: list[CarsiSchool] = []
    for match in _IDPSELECT_GROUP_RE.finditer(text):
        rows, _ = decoder.raw_decode(text, match.end())
        for row in rows:
            entity_id = str(row.get("entityID") or "").strip()
            name = str(row.get("IdP_CN") or "").strip()
            if not entity_id or not name:
                continue
            idp_host = (urlparse(entity_id).hostname or "").lower()
            domain = str(row.get("dns") or "").strip().lower()
            schools.append(
                CarsiSchool(
                    entity_id=entity_id,
                    name=name,
                    name_en=str(row.get("IdP_EN") or "").strip(),
                    domain=domain,
                    idp_host=idp_host,
                    pinyin=str(row.get("IdP_CN_PY") or "").strip(),
                )
            )
    if not schools:
        raise ValueError("No CARSI schools found in idpselect.js payload")
    return schools


@lru_cache(maxsize=4)
def load_carsi_schools(path: Path = _CARSI_SCHOOLS_PATH) -> tuple[CarsiSchool, ...]:
    """Load builtin CARSI university catalog from ``carsi_schools.json``."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    schools: list[CarsiSchool] = []
    for item in raw.get("schools") or []:
        entity_id = str(item.get("entity_id") or "").strip()
        idp_host = str(item.get("idp_host") or urlparse(entity_id).hostname or "").strip().lower()
        schools.append(
            CarsiSchool(
                entity_id=entity_id,
                name=str(item.get("name") or "").strip(),
                name_en=str(item.get("name_en") or "").strip(),
                domain=str(item.get("domain") or "").strip().lower(),
                idp_host=idp_host,
                code=str(item.get("code") or "").strip().lower(),
                pinyin=str(item.get("pinyin") or "").strip(),
                province=str(item.get("province") or "").strip(),
                aliases=tuple(str(a).strip() for a in (item.get("aliases") or ()) if str(a).strip()),
            )
        )
    return tuple(schools)


def _norm_key(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").casefold())


class FederationRegistry:
    """Lookup facade over the 7 global federations and CARSI school catalog."""

    def __init__(
        self,
        federation_dir: Path = _BUILTIN_FED_DIR,
        carsi_schools_path: Path = _CARSI_SCHOOLS_PATH,
    ) -> None:
        self._federations = load_federations(federation_dir)
        self._by_code = {f.code: f for f in self._federations}
        self._schools = load_carsi_schools(carsi_schools_path)

    def list_federations(self) -> list[Federation]:
        return list(self._federations)

    def federation_codes(self) -> list[str]:
        return [f.code for f in self._federations]

    def by_code(self, code: str | None) -> Federation | None:
        return self._by_code.get(str(code or "").strip().lower())

    def by_registration_authority(self, authority: str) -> Federation | None:
        key = str(authority or "").strip().rstrip("/").lower()
        return next((f for f in self._federations if key in f.registration_authorities), None)

    def match_chooser_label(self, label: str) -> Federation | None:
        return next((f for f in self._federations if f.matches(label)), None)

    def on_discovery_page(self, url: str) -> bool:
        return any(f.on_discovery_page(url) for f in self._federations)

    def service_domains(self) -> tuple[str, ...]:
        return tuple(d for f in self._federations for d in f.service_domains)

    def list_carsi_schools(self) -> list[CarsiSchool]:
        return list(self._schools)

    def find_carsi_schools(self, query: str) -> tuple[list[CarsiSchool], list[CarsiSchool]]:
        """Return ``(exact_matches, partial_matches)`` for a CARSI school query."""
        raw = str(query or "").strip()
        if not raw:
            return [], []
        by_eid = [s for s in self._schools if s.entity_id.lower() == raw.lower()]
        if by_eid:
            return by_eid, []

        key = _norm_key(raw)
        host = raw.lower().removeprefix("www.")
        if not key:
            return [], []

        exact: list[CarsiSchool] = []
        partial: list[CarsiSchool] = []
        for s in self._schools:
            exact_keys = {
                _norm_key(s.code),
                _norm_key(s.name),
                _norm_key(s.name_en),
                _norm_key(s.pinyin),
                *(_norm_key(a) for a in s.aliases),
            } - {""}
            exact_hosts = {s.domain, s.idp_host, s.domain.split(".")[0]} - {""}
            if key in exact_keys or host in exact_hosts:
                exact.append(s)
                continue
            haystack = (
                _norm_key(s.name),
                _norm_key(s.name_en),
                _norm_key(s.pinyin),
                *(_norm_key(a) for a in s.aliases),
            )
            if any(key in h for h in haystack if h) or (host and (host in s.domain or host in s.idp_host)):
                partial.append(s)
        partial.sort(key=lambda s: (len(s.name), s.name))
        return exact, partial

    def resolve_carsi_school(self, query: str) -> CarsiSchool | None:
        """Resolve a single unambiguous CARSI school or return ``None``."""
        exact, partial = self.find_carsi_schools(query)
        if len(exact) == 1:
            return exact[0]
        if not exact and len(partial) == 1:
            return partial[0]
        return None


__all__ = [
    "CarsiSchool",
    "Federation",
    "FederationRegistry",
    "load_carsi_schools",
    "load_federations",
    "parse_idpselect_js",
]

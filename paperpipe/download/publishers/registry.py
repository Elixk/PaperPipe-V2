"""Publisher profile & single-journal rule registry with strict jsonschema validation.

Loads all builtin JSON profiles from ``builtin/*.json`` (34 MIT baseline +
12 GXU M2 gap profiles = 46 total), validates every file against ``schema.json``,
and resolves routing via single-journal rules, DOI prefixes, URL domains, aliases,
and runtime ``SiteProfile`` fallback.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import jsonschema

from .model import (
    BUILTIN_34_KEYS,
    GXU_M2_NEW_KEYS,
    PROFILE_JSON_FIELDS,
    PROFILE_REQUIRED_FIELDS,
    PdfSourcePathTemplate,
    PublisherProfile,
    SingleJournalRule,
)
from .site import site_profile

BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.json"
JOURNAL_RULES_PATH = Path(__file__).resolve().parent / "journal_rules.json"

_KEY_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")

_JOURNAL_PLATFORMS: dict[str, str] = {
    "10.1136/ard-": "elsevier",
    "10.1182/blood.": "elsevier",
    "10.1182/bloodadvances.": "elsevier",
}


class BuiltinProfileError(ValueError):
    """Raised when a builtin profile violates schema.json or conflicts with another."""


@dataclass(frozen=True)
class RoutingDecision:
    """Resolved publisher profile and/or single-journal rule for a paper target."""

    profile: PublisherProfile | None
    journal_rule: SingleJournalRule | None = None
    adapter_key: str = ""
    channel_hint: str = "carsi"
    is_site_fallback: bool = False


@lru_cache(maxsize=4)
def load_profile_schema(schema_path: Path = SCHEMA_PATH) -> dict[str, Any]:
    return json.loads(Path(schema_path).read_text(encoding="utf-8"))


def _validate_nonempty_strings(items: Any, where: str) -> tuple[str, ...]:
    if not isinstance(items, list) or any(not isinstance(x, str) or not x.strip() for x in items):
        raise BuiltinProfileError(f"{where}: expected an array of non-empty strings")
    return tuple(items)


def _infer_tier(key: str, explicit_tier: Any) -> str:
    if isinstance(explicit_tier, str) and explicit_tier.strip():
        return explicit_tier.strip()
    if key in BUILTIN_34_KEYS:
        return "builtin_34"
    if key in GXU_M2_NEW_KEYS:
        return "gxu_m2_new"
    return "custom"


def profile_from_mapping(
    raw: Any,
    where: str,
    *,
    key: str = "",
) -> PublisherProfile:
    if not isinstance(raw, dict):
        raise BuiltinProfileError(f"{where}: profile must be a JSON object")

    unknown = set(raw) - PROFILE_JSON_FIELDS
    missing = PROFILE_REQUIRED_FIELDS - set(raw)
    if unknown or missing:
        raise BuiltinProfileError(
            f"{where}: unknown fields {sorted(unknown)} / missing fields {sorted(missing)}"
        )

    list_string_fields = {
        "pdf_url_templates",
        "base_domains",
        "doi_prefixes",
        "success_url_markers",
        "auth_url_markers",
        "sso_text_markers",
        "auth_title_markers",
        "aliases",
        "sample_dois",
        "pdf_url_markers",
        "pdf_link_text_markers",
        "supplementary_url_markers",
        "institution_input_selectors",
        "institution_result_selectors",
        "reader_trap_markers",
        "no_entitlement_markers",
    }

    kwargs: dict[str, Any] = {"key": key}
    for field_name, val in raw.items():
        if field_name in list_string_fields:
            kwargs[field_name] = _validate_nonempty_strings(val, f"{where}.{field_name}")
        elif field_name == "pdf_source_path_templates":
            if not isinstance(val, list):
                raise BuiltinProfileError(f"{where}.pdf_source_path_templates: expected array")
            routes: list[PdfSourcePathTemplate] = []
            for item in val:
                if not isinstance(item, dict) or set(item) != {
                    "domain",
                    "path_prefix",
                    "path_template",
                }:
                    raise BuiltinProfileError(
                        f"{where}.pdf_source_path_templates: expected domain/path_prefix/path_template"
                    )
                routes.append(
                    PdfSourcePathTemplate(
                        domain=str(item["domain"]),
                        path_prefix=str(item["path_prefix"]),
                        path_template=str(item["path_template"]),
                    )
                )
            kwargs[field_name] = tuple(routes)
        elif field_name == "single_journal_rules":
            if not isinstance(val, list) or any(not isinstance(r, dict) for r in val):
                raise BuiltinProfileError(f"{where}.single_journal_rules: expected array of objects")
            kwargs[field_name] = tuple(val)
        elif field_name in ("carsi_entry_url", "platform", "tier", "category"):
            if not isinstance(val, str):
                raise BuiltinProfileError(f"{where}.{field_name}: expected string")
            kwargs[field_name] = val.strip()
        else:
            if not isinstance(val, str) or not val.strip():
                raise BuiltinProfileError(f"{where}.{field_name}: expected non-empty string")
            kwargs[field_name] = val

    kwargs["tier"] = _infer_tier(key, kwargs.get("tier"))
    return PublisherProfile(**kwargs)


def load_builtin_profiles(
    directory: Path = BUILTIN_DIR,
    *,
    schema_path: Path = SCHEMA_PATH,
) -> dict[str, PublisherProfile]:
    """Load and jsonschema-validate all builtin profiles in ``directory``."""
    schema = load_profile_schema(schema_path)
    validator = jsonschema.Draft202012Validator(schema)

    profiles: dict[str, PublisherProfile] = {}
    seen_names: dict[str, str] = {}
    seen_prefixes: dict[str, str] = {}

    for path in sorted(Path(directory).glob("*.json")):
        key = path.stem
        if not _KEY_RE.fullmatch(key) or len(key) > 80:
            raise BuiltinProfileError(
                f"{path.name}: file stem must be lowercase hyphen-separated"
            )
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BuiltinProfileError(f"{path.name}: failed to parse JSON ({exc})") from exc

        errors = sorted(validator.iter_errors(document), key=lambda e: list(e.path))
        if errors:
            first = errors[0]
            raise BuiltinProfileError(f"{path.name}: schema validation failed: {first.message}")

        profile = profile_from_mapping(document["profile"], path.name, key=key)
        for alias in (key, profile.name, *profile.aliases):
            folded = alias.casefold()
            if folded in seen_names and seen_names[folded] != key:
                raise BuiltinProfileError(
                    f"{path.name}: name/alias {alias!r} conflicts with {seen_names[folded]}"
                )
            seen_names[folded] = key

        for prefix in profile.doi_prefixes:
            if prefix in seen_prefixes and seen_prefixes[prefix] != key:
                raise BuiltinProfileError(
                    f"{path.name}: DOI prefix {prefix!r} conflicts with {seen_prefixes[prefix]}"
                )
            seen_prefixes[prefix] = key

        profiles[key] = profile

    if not profiles:
        raise BuiltinProfileError(f"No builtin publisher profiles found in {directory}")
    return profiles


def load_single_journal_rules(
    rules_path: Path = JOURNAL_RULES_PATH,
) -> tuple[SingleJournalRule, ...]:
    """Load single-journal direct routing rules from ``journal_rules.json``."""
    path = Path(rules_path)
    if not path.is_file():
        return ()
    raw = json.loads(path.read_text(encoding="utf-8"))
    rules: list[SingleJournalRule] = []
    for item in raw.get("rules") or []:
        if not isinstance(item, dict):
            continue
        rules.append(
            SingleJournalRule(
                rule_id=str(item.get("rule_id") or "").strip(),
                name=str(item.get("name") or "").strip(),
                aliases=tuple(str(x) for x in (item.get("aliases") or ())),
                issns=tuple(str(x) for x in (item.get("issns") or ())),
                doi_prefixes=tuple(str(x) for x in (item.get("doi_prefixes") or ())),
                url_patterns=tuple(str(x) for x in (item.get("url_patterns") or ())),
                publisher_key=str(item.get("publisher_key") or "").strip(),
                preferred_channel=str(item.get("preferred_channel") or "carsi").strip(),
                article_url_template=str(item.get("article_url_template") or "").strip(),
                pdf_url_templates=tuple(str(x) for x in (item.get("pdf_url_templates") or ())),
                carsi_entry_url=str(item.get("carsi_entry_url") or "").strip(),
                no_entitlement_markers=tuple(
                    str(x) for x in (item.get("no_entitlement_markers") or ())
                ),
                note=str(item.get("note") or "").strip(),
            )
        )
    return tuple(rules)


class PublisherRegistry:
    """Unified registry for 46 builtin publishers, single-journal rules, and SiteProfile fallback."""

    def __init__(
        self,
        builtin_dir: Path = BUILTIN_DIR,
        *,
        schema_path: Path = SCHEMA_PATH,
        journal_rules_path: Path = JOURNAL_RULES_PATH,
    ) -> None:
        self.profiles: dict[str, PublisherProfile] = load_builtin_profiles(
            builtin_dir, schema_path=schema_path
        )
        self.journal_rules: tuple[SingleJournalRule, ...] = load_single_journal_rules(
            journal_rules_path
        )
        self._aliases: dict[str, PublisherProfile] = {}
        for key, profile in self.profiles.items():
            for alias in (key, profile.name, *profile.aliases):
                self._aliases[alias.strip().lower()] = profile

    def list_all_profiles(self, *, tier: str | None = None) -> list[PublisherProfile]:
        items = [self.profiles[k] for k in sorted(self.profiles)]
        if tier is not None:
            return [p for p in items if p.tier == tier]
        return items

    def list_keys(self, *, tier: str | None = None) -> list[str]:
        return [p.key for p in self.list_all_profiles(tier=tier)]

    def tier_summary(self) -> dict[str, list[str]]:
        return {
            "builtin_34": self.list_keys(tier="builtin_34"),
            "gxu_m2_new": self.list_keys(tier="gxu_m2_new"),
            "custom": self.list_keys(tier="custom"),
        }

    def list_profile_metadata(self) -> list[dict[str, Any]]:
        return [p.metadata_dict() for p in self.list_all_profiles()]

    def get_profile(self, name_or_key: str) -> PublisherProfile:
        key = str(name_or_key or "").strip().lower()
        profile = self._aliases.get(key)
        if profile is None:
            available = ", ".join(self.list_keys())
            raise ValueError(f"Unknown publisher profile {name_or_key!r}. Available: {available}")
        return profile

    def resolve_by_doi(self, doi: str) -> PublisherProfile | None:
        normalized = str(doi or "").strip().lower()
        if not normalized:
            return None
        for prefix, key in _JOURNAL_PLATFORMS.items():
            if normalized.startswith(prefix) and key in self.profiles:
                return self.profiles[key]
        for profile in self.profiles.values():
            if any(
                normalized == prefix.lower()
                or normalized.startswith(prefix.lower().rstrip("/") + "/")
                for prefix in profile.doi_prefixes
            ):
                return profile
        return None

    def resolve_by_url(self, url: str) -> PublisherProfile | None:
        try:
            parsed = urlparse(str(url or "").strip())
            host = (parsed.hostname or "").lower()
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            return None
        for profile in self.profiles.values():
            if any(host == dom or host.endswith(f".{dom}") for dom in profile.base_domains):
                return profile
            for marker in profile.success_url_markers:
                marker_url = urlparse(marker if "://" in marker else "//" + marker)
                domain = (marker_url.hostname or "").lower()
                if (
                    domain
                    and (host == domain or host.endswith("." + domain))
                    and parsed.path.lower().startswith(marker_url.path.lower())
                ):
                    return profile
        return None

    def resolve_single_journal_rule(
        self,
        *,
        journal: str = "",
        issn: str = "",
        url: str = "",
        doi: str = "",
    ) -> SingleJournalRule | None:
        for rule in self.journal_rules:
            if rule.matches(journal=journal, issn=issn, url=url, doi=doi):
                return rule
        return None

    def _rule_to_profile(self, rule: SingleJournalRule) -> PublisherProfile:
        if rule.publisher_key and rule.publisher_key in self.profiles:
            return self.profiles[rule.publisher_key]
        domains: list[str] = []
        for candidate in (rule.article_url_template, *rule.pdf_url_templates, *rule.url_patterns):
            parsed = urlparse(candidate if "://" in candidate else f"https://{candidate}")
            host = (parsed.hostname or "").lower()
            if host and "." in host and host not in domains:
                domains.append(host)
        return PublisherProfile(
            key=rule.publisher_key or rule.rule_id,
            name=rule.name,
            article_url_template=rule.article_url_template or "https://doi.org/{doi}",
            pdf_url_templates=rule.pdf_url_templates,
            base_domains=tuple(domains),
            doi_prefixes=rule.doi_prefixes,
            success_url_markers=tuple(domains),
            auth_url_markers=("/action/ssostart", "/login", "/saml/", "/sso/", "wayf"),
            sso_text_markers=("institutional login", "access through your institution"),
            aliases=rule.aliases,
            tier="custom",
            category="journal",
            carsi_entry_url=rule.carsi_entry_url,
            no_entitlement_markers=rule.no_entitlement_markers,
        )

    def route(
        self,
        *,
        doi: str = "",
        url: str = "",
        journal: str = "",
        issn: str = "",
        allow_site_fallback: bool = True,
    ) -> RoutingDecision:
        """Route a paper target via single-journal rule -> DOI -> URL -> SiteProfile fallback."""
        rule = self.resolve_single_journal_rule(journal=journal, issn=issn, url=url, doi=doi)
        if rule is not None:
            profile = self._rule_to_profile(rule)
            return RoutingDecision(
                profile=profile,
                journal_rule=rule,
                adapter_key=rule.rule_id or profile.key,
                channel_hint=rule.preferred_channel or "carsi",
                is_site_fallback=False,
            )

        profile = self.resolve_by_doi(doi) or self.resolve_by_url(url)
        if profile is not None:
            return RoutingDecision(
                profile=profile,
                journal_rule=None,
                adapter_key=profile.key,
                channel_hint="carsi",
                is_site_fallback=False,
            )

        if allow_site_fallback and doi and url:
            fallback = site_profile(doi, url)
            if fallback is not None:
                return RoutingDecision(
                    profile=fallback,
                    journal_rule=None,
                    adapter_key=fallback.key,
                    channel_hint="carsi",
                    is_site_fallback=True,
                )

        return RoutingDecision(profile=None)


_DEFAULT_REGISTRY: PublisherRegistry | None = None


def default_registry() -> PublisherRegistry:
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        _DEFAULT_REGISTRY = PublisherRegistry()
    return _DEFAULT_REGISTRY


def list_all_profiles(*, tier: str | None = None) -> list[PublisherProfile]:
    return default_registry().list_all_profiles(tier=tier)


def get_publisher_profile(
    name: str, *, profiles: Mapping[str, PublisherProfile] | None = None
) -> PublisherProfile:
    if profiles is None:
        return default_registry().get_profile(name)
    key = str(name or "").strip().lower()
    if key in profiles:
        return profiles[key]
    for p in profiles.values():
        if key in (a.lower() for a in (p.name, *p.aliases)):
            return p
    raise ValueError(f"Unknown publisher profile {name!r}")


def infer_publisher_profile(doi: str) -> PublisherProfile | None:
    return default_registry().resolve_by_doi(doi)


def infer_publisher_profile_from_url(url: str) -> PublisherProfile | None:
    return default_registry().resolve_by_url(url)


__all__ = [
    "BUILTIN_DIR",
    "BuiltinProfileError",
    "JOURNAL_RULES_PATH",
    "PublisherRegistry",
    "RoutingDecision",
    "SCHEMA_PATH",
    "default_registry",
    "get_publisher_profile",
    "infer_publisher_profile",
    "infer_publisher_profile_from_url",
    "list_all_profiles",
    "load_builtin_profiles",
    "load_profile_schema",
    "load_single_journal_rules",
]

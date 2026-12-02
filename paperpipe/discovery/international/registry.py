"""Registry and concurrent multi-source orchestrator for international discovery."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx

from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import CandidatePaper

from .base import BaseInternationalSource, DiscoveryError, merge_candidates
from .sources import ALL_INTERNATIONAL_SOURCE_CLASSES

SOURCE_ALIASES: dict[str, str] = {
    "semantic": "semantic_scholar",
    "semanticscholar": "semantic_scholar",
    "s2": "semantic_scholar",
    "webofscience": "wos",
    "web_of_science": "wos",
    "googlescholar": "google_scholar",
    "scholar": "google_scholar",
    "pubmed_central": "pmc",
    "europe_pmc": "europepmc",
    "elsevier": "sciencedirect",
}


class InternationalDiscoveryRegistry:
    """Registry managing all 23 international discovery connectors and deduplication."""

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        api_keys: Mapping[str, str] | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.config = config
        self._sources: dict[str, BaseInternationalSource] = {}
        keys = dict(api_keys or {})
        for cls in ALL_INTERNATIONAL_SOURCE_CLASSES:
            instance = cls(
                config=config,
                api_key=keys.get(cls.name),
                timeout=timeout,
            )
            self._sources[instance.name] = instance

    def resolve_name(self, name: str) -> str:
        """Resolve canonical source ID from name or alias."""
        key = (name or "").strip().lower().replace("-", "_")
        return SOURCE_ALIASES.get(key, key)

    def register(self, source: BaseInternationalSource, name: str | None = None) -> None:
        """Register or override a discovery source instance."""
        canonical = self.resolve_name(name or source.name)
        if not canonical:
            raise ValueError("Source name must be non-empty")
        self._sources[canonical] = source

    def has(self, name: str) -> bool:
        return self.resolve_name(name) in self._sources

    def get(self, name: str) -> BaseInternationalSource:
        canonical = self.resolve_name(name)
        if canonical not in self._sources:
            raise KeyError(f"Unknown international discovery source: {name!r}")
        return self._sources[canonical]

    def list_sources(self) -> list[str]:
        """Return all registered canonical source IDs in registration order."""
        return list(self._sources.keys())

    def list_configured_sources(self, *, include_scholar: bool = False) -> list[str]:
        """Return sources ready to query (no missing API key)."""
        out: list[str] = []
        for name, src in self._sources.items():
            if not include_scholar and name == "google_scholar":
                continue
            if src.is_configured():
                out.append(name)
        return out

    def search_source(
        self,
        name: str,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        """Run a search against a single registered source."""
        source = self.get(name)
        return source.search(
            query,
            max_results=max_results,
            year_from=year_from,
            client=client,
            **kwargs,
        )

    def search(
        self,
        query: str,
        *,
        sources: Sequence[str] | None = None,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        deduplicate: bool = True,
        max_workers: int = 4,
        **kwargs: Any,
    ) -> tuple[list[CandidatePaper], list[str]]:
        """Query multiple international sources in parallel and merge results."""
        target_names = (
            [self.resolve_name(s) for s in sources if str(s).strip()]
            if sources is not None
            else self.list_configured_sources()
        )
        # Preserve order while deduplicating source names
        unique_names = list(dict.fromkeys(target_names))
        collected: list[CandidatePaper] = []
        warnings: list[str] = []

        valid_targets: list[tuple[str, BaseInternationalSource]] = []
        for sname in unique_names:
            if not self.has(sname):
                warnings.append(f"Unknown international source skipped: {sname}")
                continue
            valid_targets.append((sname, self.get(sname)))

        if not valid_targets:
            return [], warnings

        def _run_one(sname: str, src: BaseInternationalSource) -> list[CandidatePaper]:
            return src.search(
                query,
                max_results=max_results,
                year_from=year_from,
                client=client,
                **kwargs,
            )

        workers = min(max(1, int(max_workers)), len(valid_targets))
        if workers == 1:
            for sname, src in valid_targets:
                try:
                    collected.extend(_run_one(sname, src))
                except (DiscoveryError, httpx.HTTPError, ValueError) as exc:
                    warnings.append(f"{sname}: {exc}")
                except Exception as exc:
                    warnings.append(f"{sname}: {type(exc).__name__}: {exc}")
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {
                    pool.submit(_run_one, sname, src): sname
                    for sname, src in valid_targets
                }
                for fut in as_completed(future_map):
                    sname = future_map[fut]
                    try:
                        collected.extend(fut.result())
                    except (DiscoveryError, httpx.HTTPError, ValueError) as exc:
                        warnings.append(f"{sname}: {exc}")
                    except Exception as exc:
                        warnings.append(f"{sname}: {type(exc).__name__}: {exc}")

        if deduplicate:
            return merge_candidates(collected), warnings
        return collected, warnings

    def get_by_doi(
        self,
        doi: str,
        *,
        sources: Sequence[str] | None = None,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        """Query configured DOI-capable sources and merge available metadata."""
        target_names = (
            [self.resolve_name(s) for s in sources]
            if sources is not None
            else [
                s
                for s in ("openalex", "crossref", "semantic_scholar", "europepmc", "unpaywall", "arxiv")
                if self.has(s) and self.get(s).is_configured()
            ]
        )
        found: list[CandidatePaper] = []
        for sname in target_names:
            if not self.has(sname):
                continue
            try:
                paper = self.get(sname).get_by_doi(doi, client=client)
                if paper is not None:
                    found.append(paper)
            except Exception:
                continue
        if not found:
            return None
        return merge_candidates(found)[0]

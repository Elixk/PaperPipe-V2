"""Unified multi-source discovery engine combining international, domestic CN, RSS, and discipline routing."""

from __future__ import annotations

import httpx

from ..core.config import PaperPipeConfig
from ..core.db import PaperPipeDB
from ..core.models import CandidatePaper, Topic
from .domestic_cn.searchers import DomesticCNDiscoveryRegistry
from .international import (
    InternationalDiscoveryRegistry,
    merge_candidates,
    reconstruct_openalex_abstract,
)
from .metrics import JournalMetricsEngine, recommend_sources_for_discipline
from .rss import RSSMonitor


class DiscoveryEngine:
    """Orchestrates pure-Python international (23), domestic CN (8), and RSS boolean discovery."""

    def __init__(
        self,
        cfg: PaperPipeConfig,
        *,
        db: PaperPipeDB | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.intl_registry = InternationalDiscoveryRegistry(cfg)
        self.cn_registry = DomesticCNDiscoveryRegistry(cfg)
        self.rss_monitor = RSSMonitor(cfg)
        self.metrics_engine = JournalMetricsEngine(db=db, cfg=cfg, client=client)
        self._client = client

    def list_all_sources(self) -> dict[str, list[str]]:
        return {
            "international": self.intl_registry.list_sources(),
            "domestic_cn": self.cn_registry.list_sources(),
        }

    def discover_topic(
        self,
        topic: Topic,
        *,
        client: httpx.Client | None = None,
    ) -> tuple[list[CandidatePaper], list[str]]:
        active_client = client or self._client
        warnings: list[str] = []
        raw_candidates: list[CandidatePaper] = []

        selected_sources = list(topic.sources)
        if not selected_sources and topic.discipline_profile:
            profile = recommend_sources_for_discipline(topic.discipline_profile, fallback_general=True)
            selected_sources = [*profile.preferred_sources, *profile.domestic_cn_sources]

        cn_names = set(self.cn_registry.list_sources())
        intl_sources = [s for s in selected_sources if s.lower() not in cn_names]
        cn_sources = [s for s in selected_sources if s.lower() in cn_names]

        for query in topic.queries:
            q = query.strip()
            if not q:
                continue
            if intl_sources:
                cands, warns = self.intl_registry.search(
                    q,
                    sources=intl_sources,
                    max_results=topic.max_per_query,
                    year_from=topic.year_from,
                    client=active_client,
                    deduplicate=False,
                )
                raw_candidates.extend(cands)
                warnings.extend(warns)

            if cn_sources:
                try:
                    cn_cands = self.cn_registry.search(
                        q,
                        sources=cn_sources,
                        max_per_source=topic.max_per_query,
                        year_from=topic.year_from,
                        deduplicate=False,
                        client=active_client,
                    )
                    raw_candidates.extend(cn_cands)
                except Exception as exc:
                    warnings.append(f"domestic_cn_search_error:{exc}")

        if topic.rss_urls:
            for url in topic.rss_urls:
                try:
                    items, warn = self.rss_monitor.fetch_feed(
                        url,
                        boolean_filter=topic.rss_boolean_filter or None,
                        client=active_client,
                        limit=topic.max_per_query * 2,
                    )
                    raw_candidates.extend(items)
                    if warn:
                        warnings.append(warn)
                except Exception as exc:
                    warnings.append(f"rss_error:{url}:{exc}")

        merged = merge_candidates(raw_candidates)
        for cand in merged:
            if cand.journal and cand.metrics is None:
                m = self.metrics_engine.lookup(
                    cand.journal,
                    issn=cand.issn,
                    use_cache=True,
                    allow_remote=False,
                )
                if m is not None:
                    cand.metrics = m

        return merged, warnings

    def lookup_metadata_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        return self.intl_registry.get_by_doi(doi, client=client or self._client)


__all__ = [
    "DiscoveryEngine",
    "merge_candidates",
    "reconstruct_openalex_abstract",
]

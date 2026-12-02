"""Pure-Python multi-source discovery subsystem."""

from __future__ import annotations

from .engine import DiscoveryEngine, merge_candidates, reconstruct_openalex_abstract
from .international.registry import InternationalDiscoveryRegistry
from .metrics import DISCIPLINE_PROFILES, JournalMetricsEngine, recommend_sources_for_discipline
from .rss import BooleanExpression, RSSMonitor, evaluate_boolean_filter
from .snowball import CitationSnowballer, SnowballResult
from .wos_carsi import WoSCarsiClient

__all__ = [
    "BooleanExpression",
    "CitationSnowballer",
    "DISCIPLINE_PROFILES",
    "DiscoveryEngine",
    "InternationalDiscoveryRegistry",
    "JournalMetricsEngine",
    "RSSMonitor",
    "SnowballResult",
    "WoSCarsiClient",
    "evaluate_boolean_filter",
    "merge_candidates",
    "reconstruct_openalex_abstract",
    "recommend_sources_for_discipline",
]

"""Domestic Chinese academic literature searchers and unified discovery registry."""

from .searchers import (
    AiritiSearcher,
    BaseCNSearcher,
    CEISearcher,
    ChaoxingSearcher,
    CNKIDataSearcher,
    CNKISearcher,
    DomesticCNDiscoveryRegistry,
    PatyeeSearcher,
    PishuSearcher,
    RDFYBKSearcher,
    VIPSearcher,
    WanfangSearcher,
    merge_cn_candidates,
)

__all__ = [
    "AiritiSearcher",
    "BaseCNSearcher",
    "CEISearcher",
    "CNKIDataSearcher",
    "CNKISearcher",
    "ChaoxingSearcher",
    "DomesticCNDiscoveryRegistry",
    "PatyeeSearcher",
    "PishuSearcher",
    "RDFYBKSearcher",
    "VIPSearcher",
    "WanfangSearcher",
    "merge_cn_candidates",
]

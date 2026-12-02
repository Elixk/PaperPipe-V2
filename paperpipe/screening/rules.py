"""Deterministic rule-based pre-filtering for PaperPipe-V2."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, TypeVar

from pydantic import BaseModel, Field

from paperpipe.core.models import (
    CandidatePaper,
    PaperRecord,
    Topic,
    TopicCreate,
    is_chinese_text,
)
from paperpipe.discovery.metrics import JournalMetricsEngine, normalize_journal_key

PaperT = TypeVar("PaperT", CandidatePaper, PaperRecord)

_LANG_ALIASES = {
    "english": "en",
    "eng": "en",
    "chinese": "zh",
    "zho": "zh",
    "chi": "zh",
    "cn": "zh",
}


def _normalize_lang(raw: str | None) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return ""
    if s in _LANG_ALIASES:
        return _LANG_ALIASES[s]
    if "-" in s:
        s = s.split("-", 1)[0]
    elif "_" in s:
        s = s.split("_", 1)[0]
    return _LANG_ALIASES.get(s, s)


def _paper_id(paper: CandidatePaper | PaperRecord) -> str:
    if isinstance(paper, PaperRecord):
        return paper.canonical_id
    return paper.canonical_id()


class FilterRules(BaseModel):
    """Explicit screening rule set (compatible with TopicCreate / Topic fields)."""

    year_from: int | None = None
    cas_tiers: list[int] = Field(default_factory=list)
    jcr_quartiles: list[str] = Field(default_factory=list)
    min_if: float | None = None
    allowed_languages: list[str] = Field(default_factory=list)
    exclude_journals: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    require_known_metrics: bool = False

    @classmethod
    def from_topic(
        cls, topic: Topic | TopicCreate, *, require_known_metrics: bool = False
    ) -> FilterRules:
        return cls(
            year_from=topic.year_from,
            cas_tiers=list(topic.cas_tiers),
            jcr_quartiles=list(topic.jcr_quartiles),
            min_if=topic.min_if,
            allowed_languages=list(topic.allowed_languages),
            exclude_journals=list(topic.exclude_journals),
            exclude_keywords=list(topic.exclude_keywords),
            require_known_metrics=require_known_metrics,
        )


class RuleRejectionReason(BaseModel):
    """Structured rejection detail for one failed filter criterion."""

    rule: str
    detail: str
    actual: Any = None
    expected: Any = None


class RuleDecision(BaseModel):
    """Evaluation outcome for a single candidate or paper record."""

    canonical_id: str
    passed: bool
    reasons: list[RuleRejectionReason] = Field(default_factory=list)

    @property
    def reason_summary(self) -> str:
        if not self.reasons:
            return "passed"
        return "; ".join(f"{r.rule}: {r.detail}" for r in self.reasons)


class RuleFilterBatchResult(BaseModel):
    """Batch filtering outcome preserving passed items and structured rejection decisions."""

    passed: list[Any] = Field(default_factory=list)
    rejected: list[Any] = Field(default_factory=list)
    decisions: list[RuleDecision] = Field(default_factory=list)


class RulePreFilter:
    """Fast deterministic pre-filter on year, CAS tier, JCR quartile, IF, language, and blacklists."""

    def __init__(
        self,
        *,
        metrics_engine: JournalMetricsEngine | None = None,
        require_known_metrics: bool = False,
    ) -> None:
        self.metrics_engine = metrics_engine
        self.require_known_metrics = require_known_metrics

    def _extract_metrics(
        self, paper: CandidatePaper | PaperRecord
    ) -> tuple[int | None, str, float | None]:
        cas_tier: int | None = None
        jcr_quartile = ""
        impact_factor: float | None = None

        if isinstance(paper, PaperRecord):
            cas_tier = paper.cas_tier
            jcr_quartile = (paper.jcr_quartile or "").strip().upper()
            impact_factor = paper.impact_factor
        else:
            if paper.metrics is not None:
                cas_tier = paper.metrics.cas_tier
                jcr_quartile = (paper.metrics.jcr_quartile or "").strip().upper()
                impact_factor = paper.metrics.impact_factor

        if (
            self.metrics_engine is not None
            and paper.journal
            and (cas_tier is None or not jcr_quartile or impact_factor is None)
        ):
            issn = paper.issn if isinstance(paper, CandidatePaper) else ""
            looked_up = self.metrics_engine.lookup(
                paper.journal, issn=issn, allow_remote=False
            )
            if looked_up is not None:
                if cas_tier is None:
                    cas_tier = looked_up.cas_tier
                if not jcr_quartile:
                    jcr_quartile = (looked_up.jcr_quartile or "").strip().upper()
                if impact_factor is None:
                    impact_factor = looked_up.impact_factor

        return cas_tier, jcr_quartile, impact_factor

    def evaluate(
        self,
        paper: CandidatePaper | PaperRecord,
        rules: FilterRules | Topic | TopicCreate | None = None,
        *,
        year_from: int | None = None,
        cas_tiers: Sequence[int] | None = None,
        jcr_quartiles: Sequence[str] | None = None,
        min_if: float | None = None,
        allowed_languages: Sequence[str] | None = None,
        exclude_journals: Sequence[str] | None = None,
        exclude_keywords: Sequence[str] | None = None,
        require_known_metrics: bool | None = None,
    ) -> RuleDecision:
        if isinstance(rules, (Topic, TopicCreate)):
            eff = FilterRules.from_topic(
                rules,
                require_known_metrics=(
                    self.require_known_metrics
                    if require_known_metrics is None
                    else require_known_metrics
                ),
            )
        elif isinstance(rules, FilterRules):
            eff = rules.model_copy(deep=True)
            if require_known_metrics is not None:
                eff.require_known_metrics = require_known_metrics
        else:
            eff = FilterRules(
                year_from=year_from,
                cas_tiers=list(cas_tiers or []),
                jcr_quartiles=list(jcr_quartiles or []),
                min_if=min_if,
                allowed_languages=list(allowed_languages or []),
                exclude_journals=list(exclude_journals or []),
                exclude_keywords=list(exclude_keywords or []),
                require_known_metrics=(
                    self.require_known_metrics
                    if require_known_metrics is None
                    else require_known_metrics
                ),
            )

        reasons: list[RuleRejectionReason] = []
        cid = _paper_id(paper)

        # 1. Year floor
        if eff.year_from is not None:
            if paper.year is not None and paper.year < eff.year_from:
                reasons.append(
                    RuleRejectionReason(
                        rule="year_from",
                        detail=f"Publication year {paper.year} is earlier than {eff.year_from}",
                        actual=paper.year,
                        expected=f">={eff.year_from}",
                    )
                )
            elif paper.year is None and eff.require_known_metrics:
                reasons.append(
                    RuleRejectionReason(
                        rule="year_from",
                        detail=f"Publication year missing; requires >={eff.year_from}",
                        actual=None,
                        expected=f">={eff.year_from}",
                    )
                )

        # 2. Language filter
        if eff.allowed_languages:
            allowed_langs = {_normalize_lang(lang) for lang in eff.allowed_languages if _normalize_lang(lang)}
            raw_lang = paper.language or ("zh" if is_chinese_text(paper.title) else "en")
            actual_lang = _normalize_lang(raw_lang)
            if allowed_langs and actual_lang not in allowed_langs:
                reasons.append(
                    RuleRejectionReason(
                        rule="allowed_languages",
                        detail=f"Language {actual_lang!r} not in allowed {sorted(allowed_langs)}",
                        actual=actual_lang,
                        expected=sorted(allowed_langs),
                    )
                )

        # 3. Journal blacklist
        if eff.exclude_journals and paper.journal.strip():
            norm_j = normalize_journal_key(paper.journal)
            for blk in eff.exclude_journals:
                norm_blk = normalize_journal_key(blk)
                if not norm_blk:
                    continue
                if norm_j == norm_blk or (len(norm_blk) >= 3 and norm_blk in norm_j):
                    reasons.append(
                        RuleRejectionReason(
                            rule="exclude_journals",
                            detail=f"Journal {paper.journal!r} matched blacklist entry {blk!r}",
                            actual=paper.journal,
                            expected=f"not {blk!r}",
                        )
                    )
                    break

        # 4. Keyword blacklist (title, abstract, tags)
        if eff.exclude_keywords:
            tags_blob = " ".join(paper.tags) if isinstance(paper, PaperRecord) else ""
            haystack = f"{paper.title}\n{paper.abstract}\n{tags_blob}".lower()
            matched_kws = [
                kw.strip()
                for kw in eff.exclude_keywords
                if kw.strip() and kw.strip().lower() in haystack
            ]
            if matched_kws:
                reasons.append(
                    RuleRejectionReason(
                        rule="exclude_keywords",
                        detail=f"Matched blacklisted keyword(s): {', '.join(matched_kws)}",
                        actual=matched_kws,
                        expected="none of excluded keywords",
                    )
                )

        # 5. Journal metrics thresholds (CAS tier, JCR quartile, Impact Factor)
        cas_tier, jcr_quartile, impact_factor = self._extract_metrics(paper)

        if eff.cas_tiers:
            allowed_cas = [int(t) for t in eff.cas_tiers]
            if cas_tier is not None:
                if cas_tier not in allowed_cas:
                    reasons.append(
                        RuleRejectionReason(
                            rule="cas_tiers",
                            detail=f"CAS tier {cas_tier} not in allowed {allowed_cas}",
                            actual=cas_tier,
                            expected=allowed_cas,
                        )
                    )
            elif eff.require_known_metrics:
                reasons.append(
                    RuleRejectionReason(
                        rule="cas_tiers",
                        detail=f"CAS tier missing; requires one of {allowed_cas}",
                        actual=None,
                        expected=allowed_cas,
                    )
                )

        if eff.jcr_quartiles:
            allowed_jcr = [q.strip().upper() for q in eff.jcr_quartiles if q.strip()]
            if jcr_quartile:
                if jcr_quartile not in allowed_jcr:
                    reasons.append(
                        RuleRejectionReason(
                            rule="jcr_quartiles",
                            detail=f"JCR quartile {jcr_quartile!r} not in allowed {allowed_jcr}",
                            actual=jcr_quartile,
                            expected=allowed_jcr,
                        )
                    )
            elif eff.require_known_metrics:
                reasons.append(
                    RuleRejectionReason(
                        rule="jcr_quartiles",
                        detail=f"JCR quartile missing; requires one of {allowed_jcr}",
                        actual=None,
                        expected=allowed_jcr,
                    )
                )

        if eff.min_if is not None:
            if impact_factor is not None:
                if impact_factor < eff.min_if:
                    reasons.append(
                        RuleRejectionReason(
                            rule="min_if",
                            detail=f"Impact Factor {impact_factor:.2f} < minimum {eff.min_if:.2f}",
                            actual=impact_factor,
                            expected=f">={eff.min_if}",
                        )
                    )
            elif eff.require_known_metrics:
                reasons.append(
                    RuleRejectionReason(
                        rule="min_if",
                        detail=f"Impact Factor missing; requires >={eff.min_if:.2f}",
                        actual=None,
                        expected=f">={eff.min_if}",
                    )
                )

        return RuleDecision(canonical_id=cid, passed=len(reasons) == 0, reasons=reasons)

    def filter_papers(
        self,
        papers: Sequence[PaperT],
        rules: FilterRules | Topic | TopicCreate | None = None,
        **kwargs: Any,
    ) -> RuleFilterBatchResult:
        """Filter a batch of papers, returning passed items, rejected items, and structured decisions."""
        passed: list[PaperT] = []
        rejected: list[PaperT] = []
        decisions: list[RuleDecision] = []
        for paper in papers:
            dec = self.evaluate(paper, rules, **kwargs)
            decisions.append(dec)
            if dec.passed:
                passed.append(paper)
            else:
                rejected.append(paper)
        return RuleFilterBatchResult(passed=passed, rejected=rejected, decisions=decisions)


__all__ = [
    "FilterRules",
    "RuleDecision",
    "RuleFilterBatchResult",
    "RulePreFilter",
    "RuleRejectionReason",
]

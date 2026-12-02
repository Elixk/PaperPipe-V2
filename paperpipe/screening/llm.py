"""OpenAI-compatible LLM relevance screening and structured metadata extraction."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

import httpx

from paperpipe.core.config import LLMConfig
from paperpipe.core.models import CandidatePaper, PaperRecord, ScreeningResult, Topic

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9\u4e00-\u9fff]{2,}", re.IGNORECASE)

SYSTEM_PROMPT = """你是一名科研文献筛选与信息抽取专家，负责根据用户的主题需求，对候选学术论文的标题与摘要做相关性打分并抽取结构化元数据。
请严格仅输出 JSON 数组（不要输出任何额外解释文本），数组每个元素结构为：
{
  "canonical_id": "原样返回的 canonical_id",
  "score": 0到10的浮点数（>=8高度直接相关，6-7.9中等相关，0-5.9弱相关或无关）,
  "reason": "不超过40字的简明理由",
  "tags": ["1到4个精炼领域标签"],
  "methods": ["论文采用的主要算法/实验方法或模型名称"],
  "datasets": ["论文使用或构建的数据集/试验样地/观测平台"],
  "key_findings": ["1到3条核心发现或关键指标结论"]
}"""


def _extract_json_array(raw: str) -> list[dict[str, Any]]:
    text = raw.strip()
    m = _FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    start_arr = text.find("[")
    end_arr = text.rfind("]")
    start_obj = text.find("{")
    end_obj = text.rfind("}")

    if start_arr >= 0 and end_arr > start_arr and (start_obj < 0 or start_arr < start_obj):
        text = text[start_arr : end_arr + 1]
    elif start_obj >= 0 and end_obj > start_obj:
        text = text[start_obj : end_obj + 1]

    parsed = json.loads(text)
    if isinstance(parsed, dict):
        for v in parsed.values():
            if isinstance(v, list):
                return [item for item in v if isinstance(item, dict)]
        if "canonical_id" in parsed or "score" in parsed:
            return [parsed]
        return []
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _normalize_str_list(raw: Any, *, limit: int = 8) -> list[str]:
    if isinstance(raw, str):
        items = [s.strip() for s in re.split(r"[,;；、\n]+", raw) if s.strip()]
        return items[:limit]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            s = str(item).strip()
            if s and s not in out:
                out.append(s)
            if len(out) >= limit:
                break
        return out
    return []


def _paper_cid(paper: CandidatePaper | PaperRecord) -> str:
    if isinstance(paper, PaperRecord):
        return paper.canonical_id
    return paper.canonical_id()


class LLMScreener:
    """OpenAI-compatible ``/chat/completions`` batch screener with structured metadata extraction."""

    def __init__(
        self,
        llm_cfg: LLMConfig,
        *,
        client: httpx.Client | None = None,
        fallback_on_missing_key: bool = True,
    ) -> None:
        self.llm_cfg = llm_cfg
        self._client = client
        self.fallback_on_missing_key = fallback_on_missing_key

    def screen_batch(
        self,
        topic: Topic,
        papers: Sequence[CandidatePaper | PaperRecord],
        *,
        client: httpx.Client | None = None,
        fallback_on_missing_key: bool | None = None,
    ) -> tuple[list[ScreeningResult], str]:
        if not papers:
            return [], ""

        use_fallback = (
            self.fallback_on_missing_key
            if fallback_on_missing_key is None
            else fallback_on_missing_key
        )
        api_key = self.llm_cfg.resolve_api_key()
        if not api_key:
            if use_fallback:
                return (
                    self._heuristic_fallback_batch(topic, papers),
                    "api_key_missing: degraded to rule/keyword heuristic screening",
                )
            return [], "api_key_missing"

        results: list[ScreeningResult] = []
        warnings: list[str] = []
        batch_size = max(1, int(self.llm_cfg.batch_size))

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(
                timeout=self.llm_cfg.timeout_sec,
                follow_redirects=True,
            )
            owns_client = True

        try:
            for i in range(0, len(papers), batch_size):
                chunk = list(papers[i : i + batch_size])
                chunk_res, warn = self._call_llm_chunk(
                    topic, chunk, api_key, client=active_client
                )
                results.extend(chunk_res)
                if warn:
                    warnings.append(warn)
        finally:
            if owns_client:
                active_client.close()

        return results, "; ".join(warnings)

    def _call_llm_chunk(
        self,
        topic: Topic,
        chunk: list[CandidatePaper | PaperRecord],
        api_key: str,
        *,
        client: httpx.Client,
    ) -> tuple[list[ScreeningResult], str]:
        items = [
            {
                "canonical_id": _paper_cid(p),
                "title": p.title[:260],
                "journal": p.journal[:120],
                "year": p.year,
                "abstract": p.abstract[:1200],
            }
            for p in chunk
        ]
        user_content = json.dumps(
            {
                "topic_name": topic.name,
                "topic_description": topic.description or ", ".join(topic.queries),
                "min_score": topic.min_score,
                "papers": items,
            },
            ensure_ascii=False,
        )

        endpoint = self.llm_cfg.base_url.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"

        payload = {
            "model": self.llm_cfg.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.1,
            "max_tokens": 2048,
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            content = (
                ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            )
            parsed = _extract_json_array(content)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            return [], f"LLM screening failed: {exc}"

        by_id = {str(x.get("canonical_id", "")): x for x in parsed}
        out: list[ScreeningResult] = []
        for p in chunk:
            cid = _paper_cid(p)
            entry = by_id.get(cid)
            if not entry:
                continue
            try:
                score = float(entry.get("score", 0.0))
            except (TypeError, ValueError):
                score = 0.0
            score = max(0.0, min(10.0, score))

            tags = _normalize_str_list(entry.get("tags"), limit=6)
            methods = _normalize_str_list(entry.get("methods"), limit=8)
            datasets = _normalize_str_list(entry.get("datasets"), limit=8)
            key_findings = _normalize_str_list(entry.get("key_findings"), limit=6)

            structured_meta: dict[str, Any] = {
                "methods": methods,
                "datasets": datasets,
                "key_findings": key_findings,
                "tags": tags,
            }
            out.append(
                ScreeningResult(
                    canonical_id=cid,
                    score=score,
                    keep=score >= topic.min_score,
                    reason=str(entry.get("reason") or "")[:200],
                    tags=tags,
                    structured_meta=structured_meta,
                )
            )
        return out, ""

    @staticmethod
    def _heuristic_fallback_batch(
        topic: Topic, papers: Sequence[CandidatePaper | PaperRecord]
    ) -> list[ScreeningResult]:
        """Explainable zero-crash fallback when no LLM API key is configured."""
        topic_blob = " ".join([topic.name, topic.description, *topic.queries]).lower()
        topic_tokens = {tok for tok in _TOKEN_RE.findall(topic_blob) if len(tok) >= 2}

        out: list[ScreeningResult] = []
        for p in papers:
            cid = _paper_cid(p)
            text = f"{p.title} {p.abstract} {p.journal}".lower()
            matched = sorted(tok for tok in topic_tokens if tok in text)
            if topic_tokens:
                ratio = len(matched) / min(len(topic_tokens), 6)
                score = round(min(10.0, max(2.0, 3.0 + ratio * 7.0)), 2) if matched else 2.0
            else:
                score = round(float(topic.min_score), 2)

            keep = score >= topic.min_score
            reason = (
                f"未配置 LLM API Key，已降级为规则启发式评估"
                f"（命中关键词 {len(matched)} 项：{', '.join(matched[:4])}）"
                if matched
                else "未配置 LLM API Key，已降级为规则启发式评估（未命中主题关键词）"
            )
            tags = matched[:3] if matched else ["unscreened_fallback"]
            out.append(
                ScreeningResult(
                    canonical_id=cid,
                    score=score,
                    keep=keep,
                    reason=reason[:200],
                    tags=tags,
                    structured_meta={
                        "methods": [],
                        "datasets": [],
                        "key_findings": [],
                        "tags": tags,
                        "fallback_mode": "rule_heuristic",
                        "matched_keywords": matched[:8],
                    },
                )
            )
        return out


__all__ = ["SYSTEM_PROMPT", "LLMScreener"]

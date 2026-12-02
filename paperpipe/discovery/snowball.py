"""Multi-round citation snowballing (forward cited-by & backward references) for PaperPipe-V2."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import (
    CandidatePaper,
    CitationEdge,
    canonicalize_arxiv_id,
    canonicalize_doi,
    is_chinese_text,
    make_canonical_id,
)

logger = logging.getLogger(__name__)

_DEFAULT_UA = "PaperPipe/2.0 (https://github.com/Elixk/PaperPipe-V2)"
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def _reconstruct_openalex_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    if not inverted_index or not isinstance(inverted_index, dict):
        return ""
    pos_map: dict[int, str] = {}
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                pos_map[pos] = word
    if not pos_map:
        return ""
    return " ".join(pos_map[i] for i in sorted(pos_map))


def _coerce_year(val: Any) -> int | None:
    if isinstance(val, int) and 1800 <= val <= 2100:
        return val
    if isinstance(val, str):
        m = _YEAR_RE.search(val)
        if m:
            return int(m.group(1))
    return None


def _merge_candidate(existing: CandidatePaper, incoming: CandidatePaper) -> CandidatePaper:
    """Enrich an existing CandidatePaper with missing fields from another engine."""
    if not existing.doi and incoming.doi:
        existing.doi = incoming.doi
    if not existing.arxiv_id and incoming.arxiv_id:
        existing.arxiv_id = incoming.arxiv_id
    if len(incoming.title) > len(existing.title):
        existing.title = incoming.title
    if len(incoming.abstract) > len(existing.abstract):
        existing.abstract = incoming.abstract
    if not existing.oa_url and incoming.oa_url:
        existing.oa_url = incoming.oa_url
    if not existing.url and incoming.url:
        existing.url = incoming.url
    if not existing.journal and incoming.journal:
        existing.journal = incoming.journal
    if not existing.issn and incoming.issn:
        existing.issn = incoming.issn
    if not existing.year and incoming.year:
        existing.year = incoming.year
    if not existing.published_date and incoming.published_date:
        existing.published_date = incoming.published_date
    if not existing.authors and incoming.authors:
        existing.authors = list(incoming.authors)
    if (
        incoming.citation_count is not None
        and (existing.citation_count is None or incoming.citation_count > existing.citation_count)
    ):
        existing.citation_count = incoming.citation_count
    if incoming.discovery_source:
        existing_sources = [s.strip() for s in existing.discovery_source.split(",") if s.strip()]
        for src in incoming.discovery_source.split(","):
            src_clean = src.strip()
            if src_clean and src_clean not in existing_sources:
                existing_sources.append(src_clean)
        existing.discovery_source = ",".join(existing_sources)
    if incoming.extra:
        merged_extra = dict(existing.extra)
        for k, v in incoming.extra.items():
            if k not in merged_extra or not merged_extra[k]:
                merged_extra[k] = v
        existing.extra = merged_extra
    return existing


class SnowballResult(BaseModel):
    """Structured outcome of multi-round citation snowballing."""

    seeds: list[str] = Field(default_factory=list)
    seed_canonical_ids: list[str] = Field(default_factory=list)
    depth: int = 1
    discovered: list[CandidatePaper] = Field(default_factory=list)
    edges: list[CitationEdge] = Field(default_factory=list)
    raw_found_count: int = 0
    duplicates_removed: int = 0
    deduplicated_count: int = 0
    new_edges_count: int = 0
    engines_used: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @property
    def unique_count(self) -> int:
        return len(self.discovered)


class CitationSnowballer:
    """Recursive forward (cited-by) and backward (references) citation miner.

    Combines OpenAlex, Semantic Scholar, and Crossref with canonical DOI/arXiv/title
    deduplication and SQLite ``citation_edges`` persistence.
    """

    SUPPORTED_ENGINES = ("openalex", "semantic_scholar", "crossref")

    def __init__(
        self,
        *,
        db: PaperPipeDB | None = None,
        mailto: str = "",
        s2_api_key: str = "",
        timeout_sec: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.db = db
        self.mailto = mailto.strip()
        self.s2_api_key = s2_api_key.strip() or os.environ.get("S2_API_KEY", "").strip()
        self.timeout_sec = timeout_sec
        self._client = client

    def _headers(self, *, for_s2: bool = False) -> dict[str, str]:
        ua = f"{_DEFAULT_UA} (mailto:{self.mailto})" if self.mailto else _DEFAULT_UA
        headers = {"User-Agent": ua, "Accept": "application/json"}
        if for_s2 and self.s2_api_key:
            headers["x-api-key"] = self.s2_api_key
        return headers

    def snowball(
        self,
        seed_dois: str | Sequence[str],
        *,
        depth: int = 1,
        direction: Literal["both", "citations", "references"] = "both",
        max_per_node: int = 25,
        engines: Sequence[str] | None = None,
        db: PaperPipeDB | None = None,
        client: httpx.Client | None = None,
        persist_candidates_topic: str | None = None,
    ) -> SnowballResult:
        """Mine citations and/or references recursively up to ``depth`` rounds (1..3)."""
        eff_depth = max(1, min(3, int(depth)))
        eff_limit = max(1, min(200, int(max_per_node)))
        eff_db = db if db is not None else self.db
        raw_seeds = [seed_dois] if isinstance(seed_dois, str) else list(seed_dois)

        norm_seeds: list[str] = []
        for s in raw_seeds:
            c_doi = canonicalize_doi(s)
            if c_doi and c_doi not in norm_seeds:
                norm_seeds.append(c_doi)

        if not norm_seeds:
            return SnowballResult(depth=eff_depth, warnings=["no_valid_seed_dois"])

        selected_engines = [
            e.lower().strip()
            for e in (engines or self.SUPPORTED_ENGINES)
            if e.lower().strip() in self.SUPPORTED_ENGINES
        ]
        if not selected_engines:
            selected_engines = list(self.SUPPORTED_ENGINES)

        seed_cids = {make_canonical_id(doi=d) for d in norm_seeds}
        existing_db_edges: set[tuple[str, str, str]] = set()
        if eff_db is not None:
            existing_db_edges = {
                (e.source_id, e.target_id, e.direction) for e in eff_db.list_citation_edges()
            }

        discovered_map: dict[str, CandidatePaper] = {}
        observed_edges: dict[tuple[str, str, str], CitationEdge] = {}
        warnings: list[str] = []
        raw_found = 0
        duplicates_removed = 0
        new_edges_count = 0

        # Frontier entries: (canonical_id, doi, extra_ids)
        frontier: list[tuple[str, str, dict[str, Any]]] = [
            (make_canonical_id(doi=d), d, {}) for d in norm_seeds
        ]
        visited_nodes: set[str] = set()

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            for current_depth in range(1, eff_depth + 1):
                next_frontier_cids: list[str] = []
                for parent_cid, parent_doi, parent_extra in frontier:
                    if parent_cid in visited_nodes:
                        continue
                    visited_nodes.add(parent_cid)

                    if not parent_doi and not parent_extra.get("s2_paper_id") and not parent_extra.get("openalex_id"):
                        continue

                    neighbors: list[tuple[Literal["reference", "citation"], CandidatePaper, str]] = []
                    for eng in selected_engines:
                        try:
                            eng_items = self._fetch_neighbors_for_engine(
                                active_client,
                                engine=eng,
                                doi=parent_doi,
                                extra=parent_extra,
                                direction=direction,
                                limit=eff_limit,
                            )
                            neighbors.extend(eng_items)
                        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                            warnings.append(f"{eng}({parent_doi or parent_cid}): {exc}")

                    for edge_dir, cand, eng_name in neighbors:
                        if not (cand.doi or cand.arxiv_id or cand.title.strip()):
                            continue
                        target_cid = cand.canonical_id()
                        if target_cid == parent_cid:
                            continue

                        edge_key = (parent_cid, target_cid, edge_dir)
                        if edge_key not in observed_edges:
                            edge = CitationEdge(
                                source_id=parent_cid,
                                target_id=target_cid,
                                direction=edge_dir,
                                depth=current_depth,
                                source_engine=eng_name,
                            )
                            observed_edges[edge_key] = edge
                            if eff_db is not None:
                                eff_db.add_citation_edge(edge)
                                if edge_key not in existing_db_edges:
                                    existing_db_edges.add(edge_key)
                                    new_edges_count += 1
                            else:
                                new_edges_count += 1

                        if target_cid in seed_cids:
                            duplicates_removed += 1
                            continue

                        raw_found += 1
                        if target_cid in discovered_map:
                            _merge_candidate(discovered_map[target_cid], cand)
                            duplicates_removed += 1
                        else:
                            discovered_map[target_cid] = cand
                            if current_depth < eff_depth and target_cid not in visited_nodes:
                                next_frontier_cids.append(target_cid)

                frontier = [
                    (cid, discovered_map[cid].doi, dict(discovered_map[cid].extra))
                    for cid in next_frontier_cids
                    if cid in discovered_map
                ]
                if not frontier:
                    break
        finally:
            if owns_client:
                active_client.close()

        discovered_list = list(discovered_map.values())
        if eff_db is not None and persist_candidates_topic:
            for cand in discovered_list:
                eff_db.upsert_candidate(cand, persist_candidates_topic)

        return SnowballResult(
            seeds=norm_seeds,
            seed_canonical_ids=[make_canonical_id(doi=d) for d in norm_seeds],
            depth=eff_depth,
            discovered=discovered_list,
            edges=list(observed_edges.values()),
            raw_found_count=raw_found,
            duplicates_removed=duplicates_removed,
            deduplicated_count=duplicates_removed,
            new_edges_count=new_edges_count,
            engines_used=selected_engines,
            warnings=warnings,
        )

    def _fetch_neighbors_for_engine(
        self,
        client: httpx.Client,
        *,
        engine: str,
        doi: str,
        extra: dict[str, Any],
        direction: Literal["both", "citations", "references"],
        limit: int,
    ) -> list[tuple[Literal["reference", "citation"], CandidatePaper, str]]:
        if engine == "openalex":
            return self._fetch_openalex(client, doi=doi, extra=extra, direction=direction, limit=limit)
        if engine == "semantic_scholar":
            return self._fetch_s2(client, doi=doi, extra=extra, direction=direction, limit=limit)
        if engine == "crossref":
            return self._fetch_crossref(client, doi=doi, direction=direction, limit=limit)
        return []

    # ---------------- OpenAlex ----------------

    def _fetch_openalex(
        self,
        client: httpx.Client,
        *,
        doi: str,
        extra: dict[str, Any],
        direction: Literal["both", "citations", "references"],
        limit: int,
    ) -> list[tuple[Literal["reference", "citation"], CandidatePaper, str]]:
        work_urls: list[str] = []
        oa_id = str(extra.get("openalex_id") or "").strip()
        if doi:
            work_urls.append(f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/:')}")
        if oa_id:
            short_id = oa_id.rsplit("/", 1)[-1]
            work_urls.append(f"https://api.openalex.org/works/{quote(short_id, safe='')}")
        if not work_urls:
            return []

        params: dict[str, Any] = {}
        if self.mailto:
            params["mailto"] = self.mailto

        work: dict[str, Any] | None = None
        for work_url in work_urls:
            resp = client.get(work_url, headers=self._headers(), params=params)
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            candidate_work = resp.json()
            if isinstance(candidate_work, dict):
                work = candidate_work
                break
        if not work:
            return []

        short_work_id = str(work.get("id") or oa_id).rsplit("/", 1)[-1]
        out: list[tuple[Literal["reference", "citation"], CandidatePaper, str]] = []

        if direction in ("both", "citations") and short_work_id:
            cites_params = {"filter": f"cites:{short_work_id}", "per-page": limit}
            if self.mailto:
                cites_params["mailto"] = self.mailto
            c_resp = client.get("https://api.openalex.org/works", headers=self._headers(), params=cites_params)
            if c_resp.status_code != 404:
                c_resp.raise_for_status()
                c_data = c_resp.json()
                for item in (c_data.get("results") or [])[:limit]:
                    cand = self._parse_openalex_work(item)
                    if cand is not None:
                        out.append(("citation", cand, "openalex"))

        if direction in ("both", "references"):
            ref_ids = [
                str(r).rsplit("/", 1)[-1]
                for r in (work.get("referenced_works") or [])
                if str(r).strip()
            ][:limit]
            if ref_ids:
                for start in range(0, len(ref_ids), 25):
                    chunk = ref_ids[start : start + 25]
                    ref_params = {"filter": f"openalex:{'|'.join(chunk)}", "per-page": len(chunk)}
                    if self.mailto:
                        ref_params["mailto"] = self.mailto
                    r_resp = client.get(
                        "https://api.openalex.org/works", headers=self._headers(), params=ref_params
                    )
                    if r_resp.status_code == 404:
                        continue
                    r_resp.raise_for_status()
                    r_data = r_resp.json()
                    for item in r_data.get("results") or []:
                        cand = self._parse_openalex_work(item)
                        if cand is not None:
                            out.append(("reference", cand, "openalex"))

        return out

    @staticmethod
    def _parse_openalex_work(w: dict[str, Any]) -> CandidatePaper | None:
        if not isinstance(w, dict):
            return None
        doi = canonicalize_doi(w.get("doi"))
        ids = w.get("ids") or {}
        arxiv_id = canonicalize_arxiv_id(ids.get("arxiv") if isinstance(ids, dict) else "")
        title = str(w.get("title") or w.get("display_name") or "").strip()
        if not (doi or arxiv_id or title):
            return None

        primary = w.get("primary_location") or {}
        source = primary.get("source") or {}
        oa_info = w.get("open_access") or {}
        best_oa = w.get("best_oa_location") or {}
        oa_url = str(
            best_oa.get("pdf_url")
            or primary.get("pdf_url")
            or oa_info.get("oa_url")
            or ""
        ).strip()
        authors = [
            str((a.get("author") or {}).get("display_name") or "").strip()
            for a in (w.get("authorships") or [])
            if isinstance(a, dict) and (a.get("author") or {}).get("display_name")
        ]
        issns = source.get("issn") or []
        issn_l = str(source.get("issn_l") or (issns[0] if issns else "") or "").strip()
        abstract = _reconstruct_openalex_abstract(w.get("abstract_inverted_index"))
        return CandidatePaper(
            doi=doi,
            arxiv_id=arxiv_id,
            title=title,
            authors=authors,
            abstract=abstract,
            journal=str(source.get("display_name") or "").strip(),
            issn=issn_l,
            year=_coerce_year(w.get("publication_year")),
            published_date=str(w.get("publication_date") or "").strip(),
            url=str(primary.get("landing_page_url") or w.get("doi") or w.get("id") or "").strip(),
            oa_url=oa_url,
            language="zh" if is_chinese_text(title) else str(w.get("language") or "en"),
            discovery_source="openalex:snowball",
            citation_count=w.get("cited_by_count"),
            extra={"openalex_id": str(w.get("id") or "").strip()},
        )

    # ---------------- Semantic Scholar ----------------

    def _fetch_s2(
        self,
        client: httpx.Client,
        *,
        doi: str,
        extra: dict[str, Any],
        direction: Literal["both", "citations", "references"],
        limit: int,
    ) -> list[tuple[Literal["reference", "citation"], CandidatePaper, str]]:
        paper_ref = ""
        if doi:
            paper_ref = f"DOI:{quote(doi, safe='/')}"
        elif extra.get("s2_paper_id"):
            paper_ref = quote(str(extra["s2_paper_id"]), safe="")
        else:
            return []

        fields = (
            "title,authors,year,abstract,citationCount,externalIds,"
            "openAccessPdf,venue,publicationDate"
        )
        out: list[tuple[Literal["reference", "citation"], CandidatePaper, str]] = []

        endpoints: list[tuple[Literal["reference", "citation"], str, str]] = []
        if direction in ("both", "citations"):
            endpoints.append(("citation", "citations", "citingPaper"))
        if direction in ("both", "references"):
            endpoints.append(("reference", "references", "citedPaper"))

        for edge_dir, path_seg, wrapper_key in endpoints:
            url = f"https://api.semanticscholar.org/graph/v1/paper/{paper_ref}/{path_seg}"
            resp = client.get(
                url,
                headers=self._headers(for_s2=True),
                params={"fields": fields, "limit": limit},
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            payload = resp.json()
            for entry in (payload.get("data") or [])[:limit]:
                if not isinstance(entry, dict):
                    continue
                paper_obj = entry.get(wrapper_key)
                if not isinstance(paper_obj, dict):
                    paper_obj = entry.get("paper") if isinstance(entry.get("paper"), dict) else entry
                cand = self._parse_s2_paper(paper_obj)
                if cand is not None:
                    out.append((edge_dir, cand, "semantic_scholar"))
        return out

    @staticmethod
    def _parse_s2_paper(p: dict[str, Any]) -> CandidatePaper | None:
        if not isinstance(p, dict):
            return None
        ext = p.get("externalIds") if isinstance(p.get("externalIds"), dict) else {}
        doi = canonicalize_doi(ext.get("DOI") or p.get("doi"))
        arxiv_id = canonicalize_arxiv_id(ext.get("ArXiv") or p.get("arxiv_id"))
        title = str(p.get("title") or "").strip()
        if not (doi or arxiv_id or title):
            return None
        authors = [
            str(a.get("name") or "").strip()
            for a in (p.get("authors") or [])
            if isinstance(a, dict) and a.get("name")
        ]
        oa_pdf = p.get("openAccessPdf") if isinstance(p.get("openAccessPdf"), dict) else {}
        oa_url = str(oa_pdf.get("url") or "").strip()
        s2_id = str(p.get("paperId") or "").strip()
        return CandidatePaper(
            doi=doi,
            arxiv_id=arxiv_id,
            title=title,
            authors=authors,
            abstract=str(p.get("abstract") or "").strip(),
            journal=str(p.get("venue") or "").strip(),
            year=_coerce_year(p.get("year")),
            published_date=str(p.get("publicationDate") or "").strip(),
            url=str(p.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
            oa_url=oa_url,
            language="zh" if is_chinese_text(title) else "en",
            discovery_source="semantic_scholar:snowball",
            citation_count=p.get("citationCount"),
            extra={"s2_paper_id": s2_id} if s2_id else {},
        )

    # ---------------- Crossref ----------------

    def _fetch_crossref(
        self,
        client: httpx.Client,
        *,
        doi: str,
        direction: Literal["both", "citations", "references"],
        limit: int,
    ) -> list[tuple[Literal["reference", "citation"], CandidatePaper, str]]:
        # Crossref exposes backward references directly in message.reference;
        # forward cited-by lists are not served by the public REST /works endpoint.
        if not doi or direction == "citations":
            return []

        url = f"https://api.crossref.org/works/{quote(doi, safe='/')}"
        params = {"mailto": self.mailto} if self.mailto else {}
        resp = client.get(url, headers=self._headers(), params=params)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        payload = resp.json()
        msg = payload.get("message") if isinstance(payload, dict) else {}
        if not isinstance(msg, dict):
            return []

        out: list[tuple[Literal["reference", "citation"], CandidatePaper, str]] = []
        for ref in (msg.get("reference") or [])[:limit]:
            if not isinstance(ref, dict):
                continue
            ref_doi = canonicalize_doi(ref.get("DOI"))
            title = str(ref.get("article-title") or ref.get("volume-title") or "").strip()
            if not title and ref.get("unstructured") and ref_doi:
                title = str(ref.get("unstructured")).strip()[:200]
            if not (ref_doi or title):
                continue
            author_raw = str(ref.get("author") or "").strip()
            authors = [author_raw] if author_raw else []
            out.append(
                (
                    "reference",
                    CandidatePaper(
                        doi=ref_doi,
                        title=title or ref_doi,
                        authors=authors,
                        journal=str(ref.get("journal-title") or "").strip(),
                        year=_coerce_year(ref.get("year")),
                        url=f"https://doi.org/{ref_doi}" if ref_doi else "",
                        language="zh" if is_chinese_text(title) else "en",
                        discovery_source="crossref:snowball",
                    ),
                    "crossref",
                )
            )
        return out


__all__ = ["CitationSnowballer", "SnowballResult"]

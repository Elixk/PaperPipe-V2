"""Web of Science CARSI discovery, record/citation parsing, and JCR metric exporter.

Supports live CARSI-authenticated ``httpx`` sessions (guarded by ``CarsiWindowGuard``
and ``CarsiBroker``) as well as deterministic offline HTML/JSON fixture parsing.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

from paperpipe.auth.carsi_broker import CarsiBroker
from paperpipe.core.config import PaperPipeConfig
from paperpipe.core.models import (
    CandidatePaper,
    CitationEdge,
    JournalMetrics,
    canonicalize_doi,
    make_canonical_id,
)

_WOS_FIELD_TAG_RE = re.compile(r"\b(?:TS|TI|AU|SO|PY|DO|IS|VL|PG|DT|UT)=", re.I)
_UID_RE = re.compile(r"(WOS:[A-Z0-9]+)", re.I)


@dataclass
class WoSRecord:
    """Structured Web of Science bibliographic + JCR + citation record."""

    uid: str
    title: str
    authors: list[str] = field(default_factory=list)
    journal: str = ""
    issn: str = ""
    year: int | None = None
    volume: str = ""
    issue: str = ""
    pages: str = ""
    doi: str = ""
    abstract: str = ""
    document_type: str = "article"
    citation_count: int = 0
    impact_factor: float | None = None
    jcr_quartile: str = ""
    jcr_rank: str = ""
    jcr_category: str = ""
    url: str = ""
    references: list[dict[str, str]] = field(default_factory=list)
    citing_articles: list[dict[str, str]] = field(default_factory=list)

    def to_journal_metrics(self) -> JournalMetrics | None:
        if not (self.journal or self.issn or self.impact_factor is not None or self.jcr_quartile):
            return None
        return JournalMetrics(
            journal=self.journal,
            issn=self.issn,
            impact_factor=self.impact_factor,
            jcr_quartile=self.jcr_quartile,
            source="wos_jcr",
        )

    def to_candidate_paper(self) -> CandidatePaper:
        return CandidatePaper(
            doi=canonicalize_doi(self.doi),
            title=self.title,
            authors=list(self.authors),
            abstract=self.abstract,
            journal=self.journal,
            issn=self.issn,
            year=self.year,
            url=self.url or (f"https://www.webofscience.com/wos/woscc/full-record/{self.uid}" if self.uid else ""),
            discovery_source="wos_carsi",
            citation_count=self.citation_count,
            document_type=self.document_type or "article",
            metrics=self.to_journal_metrics(),
            extra={
                "wos_uid": self.uid,
                "volume": self.volume,
                "issue": self.issue,
                "pages": self.pages,
                "jcr_rank": self.jcr_rank,
                "jcr_category": self.jcr_category,
                "references_count": len(self.references),
                "citing_count": len(self.citing_articles),
            },
        )


@dataclass
class WoSSearchResult:
    """Result envelope returned by ``WoSCarsiClient.search``."""

    query: str
    total: int = 0
    records: list[WoSRecord] = field(default_factory=list)
    candidates: list[CandidatePaper] = field(default_factory=list)
    status: Literal["ok", "deferred_window", "needs_human_auth", "error"] = "ok"
    next_open_at: str = ""
    detail: str = ""


def _clean(val: Any) -> str:
    return " ".join(str(val or "").split()).strip()


def _parse_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    m = re.search(r"\d+", str(val))
    return int(m.group(0)) if m else None


def _parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    m = re.search(r"\d+(?:\.\d+)?", str(val))
    return float(m.group(0)) if m else None


def _normalize_quartile(raw: Any) -> str:
    m = re.search(r"Q([1-4])", str(raw or "").upper())
    return f"Q{m.group(1)}" if m else ""


def _looks_like_wos_login(url: str, html_text: str) -> bool:
    u_low = (url or "").lower()
    if any(tok in u_low for tok in ("access.clarivate.com", "/login", "/saml", "/sso", "idp.", "shibboleth")):
        return True
    h_low = (html_text or "")[:10000].lower()
    return (
        'type="password"' in h_low
        or "institutional sign in" in h_low
        or "china cernet federation" in h_low
        or "shibboleth authentication request" in h_low
    )


class WoSCarsiClient:
    """Web of Science search, full-record/citation extraction, and JCR exporter via CARSI."""

    BASE_URL = "https://www.webofscience.com"
    SEARCH_URL = "https://www.webofscience.com/api/wosnx/core/runQuerySearch"

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        broker: CarsiBroker | None = None,
    ) -> None:
        self.config = config
        if broker is not None:
            self.broker = broker
        elif config is not None:
            self.broker = CarsiBroker(config)
        else:
            self.broker = None

    @staticmethod
    def build_wos_query(
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        author: str = "",
        journal: str = "",
        doi: str = "",
    ) -> str:
        """Build a Web of Science field-tagged query string."""
        parts: list[str] = []
        raw_q = _clean(query)
        if raw_q:
            if _WOS_FIELD_TAG_RE.search(raw_q):
                parts.append(raw_q)
            else:
                safe_q = raw_q.replace('"', "")
                parts.append(f"TS=({safe_q})")
        if year_from is not None and year_to is not None:
            parts.append(f"PY=({year_from}-{year_to})")
        elif year_from is not None:
            parts.append(f"PY=({year_from}-2100)")
        elif year_to is not None:
            parts.append(f"PY=(1900-{year_to})")
        if author.strip():
            parts.append(f"AU=({author.strip()})")
        if journal.strip():
            parts.append(f"SO=({journal.strip()})")
        if doi.strip():
            parts.append(f'DO="{canonicalize_doi(doi)}"')
        return " AND ".join(parts)

    def parse_search_json(
        self,
        payload: str | dict[str, Any],
        *,
        query: str = "",
    ) -> WoSSearchResult:
        """Parse Web of Science JSON search payload (Starter API or WoS Web JSON)."""
        data = json.loads(payload) if isinstance(payload, str) else payload
        if not isinstance(data, dict):
            return WoSSearchResult(query=query, status="error", detail="invalid_json_payload")

        hits = data.get("hits") or data.get("records") or data.get("Data") or []
        records: list[WoSRecord] = []
        for item in hits:
            if not isinstance(item, dict):
                continue
            uid = _clean(item.get("uid") or item.get("ut") or "")
            title = _clean(item.get("title") or "")
            if not title:
                continue

            names = item.get("names") or {}
            raw_authors = (
                names.get("authors")
                if isinstance(names, dict)
                else None
            ) or item.get("authors") or []
            authors: list[str] = []
            for a in raw_authors:
                if isinstance(a, dict):
                    n = _clean(a.get("displayName") or a.get("name"))
                else:
                    n = _clean(a)
                if n:
                    authors.append(n)

            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            journal = _clean(source.get("sourceTitle") or item.get("journal") or "")
            issn = _clean(source.get("issn") or item.get("issn") or "")
            year = _parse_int(source.get("publishYear") or item.get("year"))
            volume = _clean(source.get("volume") or item.get("volume") or "")
            issue = _clean(source.get("issue") or item.get("issue") or "")
            pages = _clean(source.get("pages") or item.get("pages") or "")

            identifiers = item.get("identifiers") if isinstance(item.get("identifiers"), dict) else {}
            doi = canonicalize_doi(_clean(identifiers.get("doi") or item.get("doi") or ""))

            cit_count = 0
            cits = item.get("citations")
            if isinstance(cits, list) and cits and isinstance(cits[0], dict):
                cit_count = int(cits[0].get("citingArticlesCount") or cits[0].get("count") or 0)
            elif item.get("citation_count") is not None:
                cit_count = int(item.get("citation_count") or 0)

            jcr = item.get("jcr") or item.get("journalMetrics") or {}
            if not isinstance(jcr, dict):
                jcr = {}

            url = _clean(
                item.get("url")
                or (f"{self.BASE_URL}/wos/woscc/full-record/{uid}" if uid else "")
            )
            records.append(
                WoSRecord(
                    uid=uid,
                    title=title,
                    authors=authors,
                    journal=journal,
                    issn=issn,
                    year=year,
                    volume=volume,
                    issue=issue,
                    pages=pages,
                    doi=doi,
                    abstract=_clean(item.get("abstract") or ""),
                    document_type=_clean((item.get("types") or ["article"])[0]).lower(),
                    citation_count=cit_count,
                    impact_factor=_parse_float(jcr.get("impact_factor") or jcr.get("jif")),
                    jcr_quartile=_normalize_quartile(jcr.get("quartile") or jcr.get("jcr_quartile")),
                    jcr_rank=_clean(jcr.get("rank") or ""),
                    jcr_category=_clean(jcr.get("category") or ""),
                    url=url,
                    references=list(item.get("references") or []),
                    citing_articles=list(item.get("citing_articles") or []),
                )
            )

        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        total = int(meta.get("total") or data.get("total") or len(records))
        return WoSSearchResult(
            query=query,
            total=total,
            records=records,
            candidates=[r.to_candidate_paper() for r in records],
            status="ok",
        )

    def parse_search_html(
        self,
        html_text: str,
        *,
        base_url: str = BASE_URL,
        query: str = "",
    ) -> WoSSearchResult:
        """Parse Web of Science HTML search results page into ``WoSSearchResult``."""
        if _looks_like_wos_login("", html_text):
            return WoSSearchResult(
                query=query,
                status="needs_human_auth",
                detail="Web of Science returned CARSI/Clarivate login gate",
            )

        soup = BeautifulSoup(html_text or "", "html.parser")
        total_node = soup.select_one("[data-total-results], .results-total, .search-results-count")
        total_parsed = _parse_int(
            total_node.get("data-total-results") if total_node and total_node.has_attr("data-total-results")
            else (total_node.get_text(" ", strip=True) if total_node else "")
        )

        record_nodes = soup.select(
            "article.wos-record, div.search-results-item, [data-ut], .record-summary"
        )
        records: list[WoSRecord] = []
        for node in record_nodes:
            title_el = node.select_one("a.title, .record-title, h2, h3")
            title = _clean(title_el.get_text(" ", strip=True) if title_el else "")
            if not title:
                continue

            uid = _clean(node.get("data-ut") or "")
            href = str(title_el.get("href") or "") if title_el else ""
            if not uid and href:
                m = _UID_RE.search(href)
                if m:
                    uid = m.group(1)

            authors = [
                _clean(a.get_text(" ", strip=True))
                for a in node.select(".author-name, [data-author]")
                if _clean(a.get_text(" ", strip=True))
            ]
            if not authors:
                auth_line = node.select_one(".authors")
                if auth_line:
                    authors = [_clean(x) for x in auth_line.get_text(" ", strip=True).split(";") if _clean(x)]

            journal_el = node.select_one(".source-title, .journal-title")
            journal = _clean(journal_el.get_text(" ", strip=True) if journal_el else "")
            issn_el = node.select_one(".issn, [data-issn]")
            issn = _clean(
                (issn_el.get("data-issn") if issn_el and issn_el.has_attr("data-issn") else "")
                or (issn_el.get_text(" ", strip=True).replace("ISSN:", "") if issn_el else "")
            )
            year_el = node.select_one(".pub-year, [data-year]")
            year = _parse_int(
                year_el.get("data-year") if year_el and year_el.has_attr("data-year")
                else (year_el.get_text(" ", strip=True) if year_el else node.get_text(" ", strip=True))
            )
            vol_el = node.select_one(".volume")
            iss_el = node.select_one(".issue")
            pages_el = node.select_one(".pages")

            doi_raw = _clean(node.get("data-doi") or "")
            if not doi_raw:
                doi_el = node.select_one(".doi, a[href*='doi.org/']")
                doi_raw = _clean(
                    (doi_el.get("href") if doi_el and doi_el.has_attr("href") else "")
                    or (doi_el.get_text(" ", strip=True) if doi_el else "")
                )
            doi = canonicalize_doi(doi_raw)

            cit_el = node.select_one(".times-cited, [data-citations]")
            cit_count = _parse_int(
                cit_el.get("data-citations") if cit_el and cit_el.has_attr("data-citations")
                else (cit_el.get_text(" ", strip=True) if cit_el else "")
            ) or 0

            if_el = node.select_one(".jcr-if, [data-jif]")
            impact_factor = _parse_float(
                if_el.get("data-jif") if if_el and if_el.has_attr("data-jif")
                else (if_el.get_text(" ", strip=True) if if_el else "")
            )
            q_el = node.select_one(".jcr-quartile, [data-quartile]")
            quartile = _normalize_quartile(
                q_el.get("data-quartile") if q_el and q_el.has_attr("data-quartile")
                else (q_el.get_text(" ", strip=True) if q_el else "")
            )
            rank_el = node.select_one(".jcr-rank")
            cat_el = node.select_one(".jcr-category")
            abs_el = node.select_one(".abstract")

            rec_url = urljoin(base_url, href) if href else (
                f"{base_url.rstrip('/')}/wos/woscc/full-record/{uid}" if uid else ""
            )
            records.append(
                WoSRecord(
                    uid=uid,
                    title=title,
                    authors=authors,
                    journal=journal,
                    issn=issn,
                    year=year,
                    volume=_clean(vol_el.get_text(" ", strip=True) if vol_el else ""),
                    issue=_clean(iss_el.get_text(" ", strip=True) if iss_el else ""),
                    pages=_clean(pages_el.get_text(" ", strip=True) if pages_el else ""),
                    doi=doi,
                    abstract=_clean(abs_el.get_text(" ", strip=True) if abs_el else ""),
                    citation_count=cit_count,
                    impact_factor=impact_factor,
                    jcr_quartile=quartile,
                    jcr_rank=_clean(rank_el.get_text(" ", strip=True) if rank_el else ""),
                    jcr_category=_clean(cat_el.get_text(" ", strip=True) if cat_el else ""),
                    url=rec_url,
                )
            )

        return WoSSearchResult(
            query=query,
            total=total_parsed if total_parsed is not None else len(records),
            records=records,
            candidates=[r.to_candidate_paper() for r in records],
            status="ok",
        )

    def parse_record_html(self, html_text: str, *, page_url: str = "") -> WoSRecord:
        """Parse a Web of Science full-record HTML page including JCR & references/citing lists."""
        soup = BeautifulSoup(html_text or "", "html.parser")
        uid_meta = soup.select_one('meta[name="wos_uid"], [data-ut]')
        uid = _clean(
            uid_meta.get("content") if uid_meta and uid_meta.has_attr("content")
            else (uid_meta.get("data-ut") if uid_meta and uid_meta.has_attr("data-ut") else "")
        )
        if not uid and page_url:
            m = _UID_RE.search(page_url)
            if m:
                uid = m.group(1)

        title_el = soup.select_one("h1.record-title, h1, meta[name='citation_title']")
        title = _clean(
            title_el.get("content") if title_el and title_el.name == "meta"
            else (title_el.get_text(" ", strip=True) if title_el else "")
        )
        authors = [
            _clean(m.get("content"))
            for m in soup.select('meta[name="citation_author"]')
            if _clean(m.get("content"))
        ] or [
            _clean(a.get_text(" ", strip=True))
            for a in soup.select(".author-name, .authors .author")
            if _clean(a.get_text(" ", strip=True))
        ]

        journal_meta = soup.select_one('meta[name="citation_journal_title"], .source-title')
        journal = _clean(
            journal_meta.get("content") if journal_meta and journal_meta.name == "meta"
            else (journal_meta.get_text(" ", strip=True) if journal_meta else "")
        )
        issn_meta = soup.select_one('meta[name="citation_issn"], .issn, [data-issn]')
        issn = _clean(
            issn_meta.get("content") if issn_meta and issn_meta.name == "meta"
            else (
                issn_meta.get("data-issn") if issn_meta and issn_meta.has_attr("data-issn")
                else (issn_meta.get_text(" ", strip=True).replace("ISSN:", "") if issn_meta else "")
            )
        )
        doi_meta = soup.select_one('meta[name="citation_doi"], .doi')
        doi = canonicalize_doi(
            _clean(
                doi_meta.get("content") if doi_meta and doi_meta.name == "meta"
                else (doi_meta.get_text(" ", strip=True) if doi_meta else "")
            )
        )
        year_meta = soup.select_one('meta[name="citation_publication_date"], .pub-year')
        year = _parse_int(
            year_meta.get("content") if year_meta and year_meta.name == "meta"
            else (year_meta.get_text(" ", strip=True) if year_meta else "")
        )

        abs_el = soup.select_one(".abstract, #abstract")
        cit_el = soup.select_one(".times-cited, [data-citations]")
        if_el = soup.select_one(".jcr-if, [data-jif]")
        q_el = soup.select_one(".jcr-quartile, [data-quartile]")
        rank_el = soup.select_one(".jcr-rank")
        cat_el = soup.select_one(".jcr-category")
        vol_el = soup.select_one(".volume")
        iss_el = soup.select_one(".issue")
        pages_el = soup.select_one(".pages")

        def _extract_linked_items(selectors: str) -> list[dict[str, str]]:
            items: list[dict[str, str]] = []
            for el in soup.select(selectors):
                item_title = _clean(
                    (el.select_one(".ref-title, .title") or el).get_text(" ", strip=True)
                )
                item_doi = canonicalize_doi(_clean(el.get("data-doi") or ""))
                item_uid = _clean(el.get("data-ut") or "")
                item_year = _clean(el.get("data-year") or "")
                item_journal = _clean(
                    (el.select_one(".ref-journal, .source-title") or el).get_text(" ", strip=True)
                    if el.select_one(".ref-journal, .source-title")
                    else ""
                )
                items.append(
                    {
                        "uid": item_uid,
                        "doi": item_doi,
                        "title": item_title,
                        "journal": item_journal,
                        "year": item_year,
                    }
                )
            return items

        references = _extract_linked_items("#references .reference-item, [data-role='reference']")
        citing_articles = _extract_linked_items("#citing-articles .citing-item, [data-role='citing']")

        return WoSRecord(
            uid=uid,
            title=title,
            authors=authors,
            journal=journal,
            issn=issn,
            year=year,
            volume=_clean(vol_el.get_text(" ", strip=True) if vol_el else ""),
            issue=_clean(iss_el.get_text(" ", strip=True) if iss_el else ""),
            pages=_clean(pages_el.get_text(" ", strip=True) if pages_el else ""),
            doi=doi,
            abstract=_clean(abs_el.get_text(" ", strip=True) if abs_el else ""),
            citation_count=_parse_int(
                cit_el.get("data-citations") if cit_el and cit_el.has_attr("data-citations")
                else (cit_el.get_text(" ", strip=True) if cit_el else "")
            ) or len(citing_articles),
            impact_factor=_parse_float(
                if_el.get("data-jif") if if_el and if_el.has_attr("data-jif")
                else (if_el.get_text(" ", strip=True) if if_el else "")
            ),
            jcr_quartile=_normalize_quartile(
                q_el.get("data-quartile") if q_el and q_el.has_attr("data-quartile")
                else (q_el.get_text(" ", strip=True) if q_el else "")
            ),
            jcr_rank=_clean(rank_el.get_text(" ", strip=True) if rank_el else ""),
            jcr_category=_clean(cat_el.get_text(" ", strip=True) if cat_el else ""),
            url=page_url or (f"{self.BASE_URL}/wos/woscc/full-record/{uid}" if uid else ""),
            references=references,
            citing_articles=citing_articles,
        )

    @staticmethod
    def extract_citation_edges(record: WoSRecord, *, depth: int = 1) -> list[CitationEdge]:
        """Build ``CitationEdge`` objects from a record's references & citing articles."""
        source_id = make_canonical_id(doi=record.doi, title=record.title or record.uid)
        edges: list[CitationEdge] = []
        for ref in record.references:
            if not (ref.get("doi") or ref.get("title") or ref.get("uid")):
                continue
            target_id = make_canonical_id(doi=ref.get("doi"), title=ref.get("title") or ref.get("uid"))
            edges.append(
                CitationEdge(
                    source_id=source_id,
                    target_id=target_id,
                    direction="reference",
                    depth=depth,
                    source_engine="wos_carsi",
                )
            )
        for cit in record.citing_articles:
            if not (cit.get("doi") or cit.get("title") or cit.get("uid")):
                continue
            target_id = make_canonical_id(doi=cit.get("doi"), title=cit.get("title") or cit.get("uid"))
            edges.append(
                CitationEdge(
                    source_id=source_id,
                    target_id=target_id,
                    direction="citation",
                    depth=depth,
                    source_engine="wos_carsi",
                )
            )
        return edges

    @staticmethod
    def extract_jcr_metrics(records: Sequence[WoSRecord]) -> list[JournalMetrics]:
        """Deduplicate and extract ``JournalMetrics`` from parsed WoS records."""
        seen: set[str] = set()
        metrics: list[JournalMetrics] = []
        for rec in records:
            m = rec.to_journal_metrics()
            if m is None:
                continue
            key = (m.issn or m.journal).strip().lower()
            if key and key not in seen:
                seen.add(key)
                metrics.append(m)
        return metrics

    def search(
        self,
        query: str,
        *,
        max_results: int = 20,
        year_from: int | None = None,
        year_to: int | None = None,
        author: str = "",
        journal: str = "",
        doi: str = "",
        client: httpx.Client | None = None,
        now: datetime | None = None,
        fixture_html: str | None = None,
        fixture_json: str | dict[str, Any] | None = None,
    ) -> WoSSearchResult:
        """Search Web of Science via offline fixture or CARSI-authenticated HTTP session."""
        wos_query = self.build_wos_query(
            query,
            year_from=year_from,
            year_to=year_to,
            author=author,
            journal=journal,
            doi=doi,
        )
        if fixture_json is not None:
            return self.parse_search_json(fixture_json, query=wos_query)
        if fixture_html is not None:
            return self.parse_search_html(fixture_html, query=wos_query)

        if self.broker is not None:
            win = self.broker.check_window(now)
            if not win.allowed:
                return WoSSearchResult(
                    query=wos_query,
                    status="deferred_window",
                    next_open_at=win.next_open_at,
                    detail=win.reason,
                )

        search_url = f"{self.BASE_URL}/wos/woscc/summary?q={quote(wos_query)}&limit={max_results}"
        own_client = client is None
        http = client if client is not None else httpx.Client(
            trust_env=False,
            follow_redirects=True,
            timeout=20.0,
        )
        try:
            if self.broker is not None:
                wos_store = self.broker._cookie_store("webofscience")
                if not wos_store.apply_to_client(http):
                    self.broker._cookie_store("carsi").apply_to_client(http)
            resp = http.get(search_url)
        except httpx.HTTPError as exc:
            return WoSSearchResult(
                query=wos_query,
                status="error",
                detail=f"wos_http_error: {type(exc).__name__}",
            )
        finally:
            if own_client:
                http.close()

        if resp.status_code in (401, 403) or _looks_like_wos_login(str(resp.url), resp.text):
            if self.broker is not None:
                self.broker.register_challenge(
                    publisher="webofscience",
                    identifier=wos_query,
                    reason="Web of Science CARSI session expired or unauthenticated",
                    action_url=str(resp.url) or search_url,
                )
            return WoSSearchResult(
                query=wos_query,
                status="needs_human_auth",
                detail=f"Redirected to login at {resp.url}",
            )

        ct = resp.headers.get("content-type", "").lower()
        if "json" in ct or resp.text.lstrip().startswith("{"):
            return self.parse_search_json(resp.text, query=wos_query)
        return self.parse_search_html(resp.text, base_url=str(resp.url), query=wos_query)

    @staticmethod
    def export_csv(records: Sequence[WoSRecord]) -> str:
        buf = io.StringIO()
        fieldnames = [
            "uid",
            "title",
            "authors",
            "journal",
            "issn",
            "year",
            "volume",
            "issue",
            "pages",
            "doi",
            "citation_count",
            "impact_factor",
            "jcr_quartile",
            "jcr_rank",
            "jcr_category",
            "url",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for r in records:
            writer.writerow(
                {
                    "uid": r.uid,
                    "title": r.title,
                    "authors": "; ".join(r.authors),
                    "journal": r.journal,
                    "issn": r.issn,
                    "year": r.year or "",
                    "volume": r.volume,
                    "issue": r.issue,
                    "pages": r.pages,
                    "doi": r.doi,
                    "citation_count": r.citation_count,
                    "impact_factor": r.impact_factor if r.impact_factor is not None else "",
                    "jcr_quartile": r.jcr_quartile,
                    "jcr_rank": r.jcr_rank,
                    "jcr_category": r.jcr_category,
                    "url": r.url,
                }
            )
        return buf.getvalue()

    @staticmethod
    def export_json(records: Sequence[WoSRecord]) -> str:
        payload = [asdict(r) for r in records]
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def export_bibtex(records: Sequence[WoSRecord]) -> str:
        entries: list[str] = []
        for idx, r in enumerate(records, start=1):
            first_author = re.sub(r"[^a-zA-Z0-9]+", "", (r.authors[0].split(",")[0] if r.authors else "wos"))
            cite_key = f"{first_author.lower() or 'wos'}{r.year or 'nd'}_{idx}"
            lines = [
                f"@article{{{cite_key},",
                f"  title = {{{r.title}}},",
            ]
            if r.authors:
                lines.append(f"  author = {{{' and '.join(r.authors)}}},")
            if r.journal:
                lines.append(f"  journal = {{{r.journal}}},")
            if r.year:
                lines.append(f"  year = {{{r.year}}},")
            if r.volume:
                lines.append(f"  volume = {{{r.volume}}},")
            if r.issue:
                lines.append(f"  number = {{{r.issue}}},")
            if r.pages:
                lines.append(f"  pages = {{{r.pages}}},")
            if r.doi:
                lines.append(f"  doi = {{{r.doi}}},")
            if r.issn:
                lines.append(f"  issn = {{{r.issn}}},")
            notes: list[str] = [f"Times Cited: {r.citation_count}"]
            if r.impact_factor is not None:
                notes.append(f"JCR IF: {r.impact_factor}")
            if r.jcr_quartile:
                notes.append(f"JCR Quartile: {r.jcr_quartile}")
            if r.uid:
                notes.append(f"WoS UT: {r.uid}")
            lines.append(f"  note = {{{'; '.join(notes)}}},")
            lines.append("}")
            entries.append("\n".join(lines))
        return "\n\n".join(entries)

    def export_records(
        self,
        records: Sequence[WoSRecord],
        fmt: Literal["csv", "json", "bibtex"],
    ) -> str:
        fmt_low = fmt.strip().lower()
        if fmt_low == "csv":
            return self.export_csv(records)
        if fmt_low == "json":
            return self.export_json(records)
        if fmt_low in ("bibtex", "bib"):
            return self.export_bibtex(records)
        raise ValueError(f"Unsupported export format: {fmt!r}")


__all__ = [
    "WoSCarsiClient",
    "WoSRecord",
    "WoSSearchResult",
]

"""Pure-Python httpx searchers for 8 major domestic Chinese academic databases."""

from __future__ import annotations

import json
import re
import ssl
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.config import PaperPipeConfig, load_config
from paperpipe.core.models import CandidatePaper, canonicalize_doi
from paperpipe.download.domestic_cn.base import (
    CHROME_UA,
    create_legacy_tls_context,
    decode_cn_response,
    normalize_cn_text,
    normalize_cn_title,
    title_match_key,
    traditional_to_simplified,
)

_YEAR_RE = re.compile(r"(19|20)\d{2}")


def _extract_year(raw: Any) -> int | None:
    if isinstance(raw, int):
        return raw if 1900 <= raw <= 2100 else None
    m = _YEAR_RE.search(str(raw or ""))
    return int(m.group(0)) if m else None


def _split_authors(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [normalize_cn_text(str(a)) for a in raw if str(a).strip()]
    text = normalize_cn_text(str(raw or ""))
    if not text:
        return []
    return [part.strip() for part in re.split(r"[;；,、/]+", text) if part.strip()]


def _abs_url(href: str, base_url: str) -> str:
    cleaned = (href or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    return urljoin(base_url, cleaned)


def merge_cn_candidates(candidates: list[CandidatePaper]) -> list[CandidatePaper]:
    """Deduplicate and enrich domestic Chinese candidates across multiple searchers."""
    merged: list[CandidatePaper] = []
    by_doi: dict[str, int] = {}
    by_title: dict[str, int] = {}

    for cand in candidates:
        c_doi = canonicalize_doi(cand.doi)
        t_key = title_match_key(cand.title)
        idx: int | None = None
        if c_doi and c_doi in by_doi:
            idx = by_doi[c_doi]
        elif t_key and t_key in by_title:
            idx = by_title[t_key]

        if idx is None:
            new_idx = len(merged)
            merged.append(cand.model_copy(deep=True))
            if c_doi:
                by_doi[c_doi] = new_idx
            if t_key:
                by_title[t_key] = new_idx
            continue

        cur = merged[idx]
        if len(cand.abstract) > len(cur.abstract):
            cur.abstract = cand.abstract
        if not cur.doi and c_doi:
            cur.doi = c_doi
            by_doi[c_doi] = idx
        if not cur.oa_url and cand.oa_url:
            cur.oa_url = cand.oa_url
        if not cur.url and cand.url:
            cur.url = cand.url
        if not cur.journal and cand.journal:
            cur.journal = cand.journal
        if not cur.issn and cand.issn:
            cur.issn = cand.issn
        if cur.year is None and cand.year is not None:
            cur.year = cand.year
        if not cur.authors and cand.authors:
            cur.authors = list(cand.authors)
        if cand.discovery_source:
            existing_sources = [s for s in cur.discovery_source.split("+") if s]
            for s in cand.discovery_source.split("+"):
                if s and s not in existing_sources:
                    existing_sources.append(s)
            cur.discovery_source = "+".join(existing_sources)
        for k, v in cand.extra.items():
            cur.extra.setdefault(k, v)

    return merged


class BaseCNSearcher(ABC):
    """Base class for pure-Python ``httpx`` domestic Chinese database searchers."""

    source_id: str = "cn_base"
    display_name: str = "中文库"
    domains: tuple[str, ...] = ()
    document_types: tuple[str, ...] = ("article",)
    uses_legacy_tls: bool = False

    def __init__(
        self,
        config: PaperPipeConfig | None = None,
        *,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.config = config or load_config()
        self._injected_client = client
        self.timeout = float(timeout)
        self.ssl_context: ssl.SSLContext | None = (
            create_legacy_tls_context() if self.uses_legacy_tls else None
        )

    def _build_client(self) -> httpx.Client:
        verify: bool | ssl.SSLContext = (
            (self.ssl_context or create_legacy_tls_context()) if self.uses_legacy_tls else True
        )
        return httpx.Client(
            headers={
                "User-Agent": CHROME_UA,
                "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            follow_redirects=True,
            timeout=self.timeout,
            trust_env=False,
            verify=verify,
        )

    def _resolve_client(self, client: httpx.Client | None = None) -> tuple[httpx.Client, bool]:
        if client is not None:
            return client, False
        if self._injected_client is not None:
            return self._injected_client, False
        return self._build_client(), True

    @staticmethod
    def _filter_results(
        items: list[CandidatePaper],
        *,
        year_from: int | None,
        max_results: int,
    ) -> list[CandidatePaper]:
        filtered: list[CandidatePaper] = []
        for item in items:
            if year_from is not None and item.year is not None and item.year < year_from:
                continue
            filtered.append(item)
            if len(filtered) >= max_results:
                break
        return filtered

    @abstractmethod
    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        """Parse raw HTML or JSON payload into :class:`CandidatePaper` entries."""

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        """Execute search query against the target Chinese database."""


class CNKISearcher(BaseCNSearcher):
    """中国知网 (CNKI) searcher supporting both Brief HTML tables/cards and JSON search responses."""

    source_id = "cnki"
    display_name = "中国知网 CNKI"
    domains = ("kns.cnki.net", "search.cnki.net", "cnki.net")
    document_types = ("article", "dissertation", "conference")

    _DBCODE_MAP = {
        "CJFD": "article",
        "CJFQ": "article",
        "CDFD": "dissertation",
        "CMFD": "dissertation",
        "CDMD": "dissertation",
        "CPFD": "conference",
        "IPFD": "conference",
    }

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        db_param = "CDMD" if doc_type == "dissertation" else ("CPFD" if doc_type == "conference" else "SCDB")
        search_url = f"https://kns.cnki.net/kns8s/Brief/GetGridTableHtml?kw={quote(cleaned)}&dbPrefix={db_param}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://kns.cnki.net/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = (
                (payload.get("data") or {}).get("rows")
                or payload.get("rows")
                or payload.get("articles")
                or []
            )
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or row.get("Title") or ""))
                if not title:
                    continue
                dbcode = str(row.get("dbcode") or row.get("DbCode") or "CJFD").upper()
                filename = str(row.get("filename") or row.get("FileName") or "")
                url = str(row.get("url") or "")
                if not url and filename:
                    url = f"https://kns.cnki.net/kcms2/article/abstract?dbcode={dbcode}&filename={filename}"
                results.append(
                    CandidatePaper(
                        doi=canonicalize_doi(str(row.get("doi") or "")),
                        title=title,
                        authors=_split_authors(row.get("authors") or row.get("Author") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("journal") or row.get("Source") or "")),
                        year=_extract_year(row.get("year") or row.get("PublishTime")),
                        published_date=str(row.get("PublishTime") or row.get("published_date") or ""),
                        url=_abs_url(url, base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type=self._DBCODE_MAP.get(dbcode, "article"),
                        extra={"filename": filename, "dbcode": dbcode},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        rows = soup.select("table.result-table-list tbody tr, .result-table-list tr, div.list-item")
        for row in rows:
            title_a = row.select_one("a.fz14, td.name a, .title a, a[href*='filename=']")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            fn_match = re.search(r"filename=([A-Za-z0-9_.-]+)", href, re.I)
            db_match = re.search(r"dbcode=([A-Za-z0-9_]+)", href, re.I)
            dbcode = (db_match.group(1) if db_match else "CJFD").upper()
            author_el = row.select_one("td.author, .author")
            source_el = row.select_one("td.source, .source")
            date_el = row.select_one("td.date, .date")
            data_el = row.select_one("td.data, .dbtype")
            abs_el = row.select_one(".abstract, p.brief")
            doi_el = row.get("data-doi") or ""
            if data_el and ("硕" in data_el.get_text() or "博" in data_el.get_text()):
                doc_type = "dissertation"
            elif data_el and "会议" in data_el.get_text():
                doc_type = "conference"
            else:
                doc_type = self._DBCODE_MAP.get(dbcode, "article")

            pub_date = normalize_cn_text(date_el.get_text(" ", strip=True)) if date_el else ""
            results.append(
                CandidatePaper(
                    doi=canonicalize_doi(str(doi_el)),
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(source_el.get_text(" ", strip=True)) if source_el else "",
                    year=_extract_year(pub_date),
                    published_date=pub_date,
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type=doc_type,
                    extra={"filename": fn_match.group(1) if fn_match else "", "dbcode": dbcode},
                )
            )
            if len(results) >= max_results:
                break
        return results


class WanfangSearcher(BaseCNSearcher):
    """万方数据检索器（期刊 / 学位 / 会议 / 专利 / 报告）。"""

    source_id = "wanfang"
    display_name = "万方数据"
    domains = ("s.wanfangdata.com.cn", "d.wanfangdata.com.cn", "wanfangdata.com.cn")
    document_types = ("article", "dissertation", "conference", "patent", "report")

    _TYPE_MAP = {
        "periodical": "article",
        "期刊": "article",
        "article": "article",
        "thesis": "dissertation",
        "degree": "dissertation",
        "学位": "dissertation",
        "dissertation": "dissertation",
        "conference": "conference",
        "会议": "conference",
        "patent": "patent",
        "专利": "patent",
        "tech": "report",
        "report": "report",
        "科技报告": "report",
        "报告": "report",
    }

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        wf_type = (doc_type or "all").strip().lower()
        search_url = f"https://s.wanfangdata.com.cn/paper?q={quote(cleaned)}&type={quote(wf_type)}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            if doc_type and doc_type.lower() != "all":
                target_type = self._TYPE_MAP.get(doc_type.lower(), doc_type.lower())
                typed = [it for it in items if it.document_type == target_type]
                if typed:
                    items = typed
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://s.wanfangdata.com.cn/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = (
                payload.get("hits")
                or payload.get("records")
                or (payload.get("data") or {}).get("rows")
                or payload.get("data")
                or []
            )
            if isinstance(rows, dict):
                rows = rows.get("list") or rows.get("records") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("Title") or row.get("title") or ""))
                if not title:
                    continue
                res_type = str(row.get("ResourceType") or row.get("resourceType") or row.get("type") or "periodical")
                wf_id = str(row.get("Id") or row.get("id") or "")
                kind_slug = res_type.lower() if res_type.lower() in ("periodical", "thesis", "conference", "patent", "tech") else "periodical"
                url = str(row.get("url") or (f"https://d.wanfangdata.com.cn/{kind_slug}/{wf_id}" if wf_id else ""))
                results.append(
                    CandidatePaper(
                        doi=canonicalize_doi(str(row.get("Doi") or row.get("doi") or "")),
                        title=title,
                        authors=_split_authors(row.get("Creator") or row.get("authors") or ""),
                        abstract=normalize_cn_text(str(row.get("Abstract") or row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("PeriodicalTitle") or row.get("journal") or "")),
                        year=_extract_year(row.get("PublishYear") or row.get("year")),
                        published_date=str(row.get("PublishDate") or row.get("PublishYear") or ""),
                        url=_abs_url(url, base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type=self._TYPE_MAP.get(res_type.lower(), "article"),
                        extra={"wanfang_id": wf_id, "wanfang_kind": kind_slug, "resource_type": res_type},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        cards = soup.select(".normal-list, .search-result-item, div.item-card")
        for card in cards:
            title_a = card.select_one("a.title, .title a, h3 a, a[href*='d.wanfangdata.com.cn']")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            kind_raw = str(card.get("data-type") or "")
            if not kind_raw:
                m_kind = re.search(r"/(periodical|thesis|conference|patent|tech)/", href, re.I)
                kind_raw = m_kind.group(1) if m_kind else "periodical"
            id_match = re.search(r"/(?:periodical|thesis|conference|patent|tech)/([^/?#]+)", href, re.I)
            author_el = card.select_one(".author, .authors")
            journal_el = card.select_one(".periodical, .journal, .source")
            year_el = card.select_one(".year, .date")
            abs_el = card.select_one(".abstract, .summary")
            results.append(
                CandidatePaper(
                    doi=canonicalize_doi(str(card.get("data-doi") or "")),
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(journal_el.get_text(" ", strip=True)) if journal_el else "",
                    year=_extract_year(year_el.get_text(" ", strip=True) if year_el else ""),
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type=self._TYPE_MAP.get(kind_raw.lower(), "article"),
                    extra={"wanfang_id": id_match.group(1) if id_match else "", "wanfang_kind": kind_raw.lower()},
                )
            )
            if len(results) >= max_results:
                break
        return results


class VIPSearcher(BaseCNSearcher):
    """维普中文期刊检索器，支持兼容旧 TLS cipher 的 SSLContext 与 2026 新版/旧版维普页面。"""

    source_id = "vip"
    display_name = "维普中文期刊"
    domains = ("www.cqvip.com", "qikan.cqvip.com", "cqvip.com")
    document_types = ("article",)
    uses_legacy_tls = True

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.cqvip.com/search?q={quote(cleaned)}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.cqvip.com/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = (
                (payload.get("data") or {}).get("records")
                or payload.get("list")
                or payload.get("records")
                or []
            )
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or row.get("Title") or ""))
                if not title:
                    continue
                vip_id = str(row.get("id") or row.get("articleId") or "")
                url = str(row.get("url") or (f"https://www.cqvip.com/doc/journal/{vip_id}" if vip_id else ""))
                results.append(
                    CandidatePaper(
                        doi=canonicalize_doi(str(row.get("doi") or "")),
                        title=title,
                        authors=_split_authors(row.get("authors") or row.get("writer") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("journal") or row.get("journalName") or "")),
                        year=_extract_year(row.get("year") or row.get("publishYear")),
                        url=_abs_url(url, base_url),
                        oa_url=_abs_url(str(row.get("pdfUrl") or row.get("pdf_url") or ""), base_url)
                        if (row.get("pdfUrl") or row.get("pdf_url"))
                        else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="article",
                        extra={"vip_id": vip_id, "layout": "modern_2026_json"},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        # Support both 2026 modern VIP (.article-item) and classic VIP (dl / tr)
        items = soup.select(".article-item, .doc-item, dl.article-list, .search-list dl")
        for node in items:
            title_a = node.select_one("a.article-title, dt a, .title a, a[href*='/doc/journal/'], a[href*='Detail?id=']")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            id_match = re.search(r"(?:/doc/journal/|id=)(\d+)", href)
            vip_id = str(node.get("data-id") or (id_match.group(1) if id_match else ""))
            author_el = node.select_one(".meta-authors, .author, .writer")
            journal_el = node.select_one(".meta-journal, .journal, .source")
            year_el = node.select_one(".meta-year, .year, .date")
            abs_el = node.select_one(".meta-abstract, .abstract, dd.abstract")
            pdf_el = node.select_one("a[data-pdf-url], a.btn-download-pdf")
            pdf_url = ""
            if pdf_el:
                pdf_url = _abs_url(str(pdf_el.get("data-pdf-url") or pdf_el.get("href") or ""), base_url)
            layout = "modern_2026" if "article-item" in " ".join(node.get("class", [])) or "/doc/journal/" in href else "classic"
            results.append(
                CandidatePaper(
                    doi=canonicalize_doi(str(node.get("data-doi") or "")),
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(journal_el.get_text(" ", strip=True)) if journal_el else "",
                    year=_extract_year(year_el.get_text(" ", strip=True) if year_el else ""),
                    url=href,
                    oa_url=pdf_url,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="article",
                    extra={"vip_id": vip_id, "layout": layout},
                )
            )
            if len(results) >= max_results:
                break
        return results


class ChaoxingSearcher(BaseCNSearcher):
    """超星发现 / 百链 / 读秀 (zhizhen.com / blyun.com / duxiu.com) 检索器。"""

    source_id = "chaoxing"
    display_name = "超星发现/百链/读秀"
    domains = ("www.zhizhen.com", "ss.zhizhen.com", "www.blyun.com", "www.duxiu.com")
    document_types = ("article", "dissertation", "conference")

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.zhizhen.com/s?sw={quote(cleaned)}&pagesize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.zhizhen.com/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("list") or payload.get("rows") or (payload.get("data") or {}).get("list") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or ""))
                if not title:
                    continue
                results.append(
                    CandidatePaper(
                        doi=canonicalize_doi(str(row.get("doi") or "")),
                        title=title,
                        authors=_split_authors(row.get("authors") or row.get("author") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("journal") or "")),
                        year=_extract_year(row.get("year")),
                        url=_abs_url(str(row.get("url") or ""), base_url),
                        oa_url=_abs_url(str(row.get("pdfUrl") or ""), base_url) if row.get("pdfUrl") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type=str(row.get("document_type") or "article"),
                        extra={
                            "dxid": str(row.get("dxid") or ""),
                            "ssid": str(row.get("ssid") or ""),
                            "access_mode": str(row.get("access_mode") or "fulltext"),
                        },
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        for item in soup.select("div.list_item, li.data_li, .s_item"):
            title_a = item.select_one("a.px16, .book_title a, .title a, h3 a")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            item_text = item.get_text(" ", strip=True)
            access_mode = "fulltext"
            if "文献传递" in item_text:
                access_mode = "literature_delivery"
            elif "试读" in item_text:
                access_mode = "trial_preview"
            dx_input = item.select_one("input[name='dxid'], input[name='ssid']")
            dxid = str(item.get("data-dxid") or (dx_input.get("value") if dx_input else "") or "")
            author_el = item.select_one(".author, .creator")
            journal_el = item.select_one(".journal, .source, .publish")
            year_el = item.select_one(".year, .date")
            results.append(
                CandidatePaper(
                    doi=canonicalize_doi(str(item.get("data-doi") or "")),
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    journal=normalize_cn_text(journal_el.get_text(" ", strip=True)) if journal_el else "",
                    year=_extract_year((year_el.get_text(" ", strip=True) if year_el else item_text)),
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="dissertation" if "学位" in item_text else "article",
                    extra={"dxid": dxid, "access_mode": access_mode},
                )
            )
            if len(results) >= max_results:
                break
        return results


class AiritiSearcher(BaseCNSearcher):
    """台湾学术文献数据库 (airitilibrary.cn) 检索器。"""

    source_id = "airiti"
    display_name = "台湾学术文献数据库 Airiti"
    domains = ("www.airitilibrary.cn", "airitilibrary.cn", "www.airitilibrary.com")
    document_types = ("article", "dissertation", "conference")

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.airitilibrary.cn/Search/alDetailedMesh?SearchField={quote(cleaned)}&PageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.airitilibrary.cn/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("items") or payload.get("rows") or (payload.get("data") or {}).get("rows") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                trad = normalize_cn_title(str(row.get("title") or ""))
                if not trad:
                    continue
                simp = traditional_to_simplified(trad)
                docid = str(row.get("docid") or row.get("DocID") or "")
                url = str(row.get("url") or (f"https://www.airitilibrary.cn/Publication/alDetailedMesh?docid={docid}" if docid else ""))
                results.append(
                    CandidatePaper(
                        doi=canonicalize_doi(str(row.get("doi") or "")),
                        title=simp,
                        authors=_split_authors(row.get("authors") or ""),
                        abstract=traditional_to_simplified(normalize_cn_text(str(row.get("abstract") or ""))),
                        journal=traditional_to_simplified(normalize_cn_text(str(row.get("journal") or ""))),
                        year=_extract_year(row.get("year")),
                        url=_abs_url(url, base_url),
                        language="zh",
                        discovery_source=self.source_id,
                        document_type=str(row.get("document_type") or "article"),
                        extra={"docid": docid, "traditional_title": trad, "simplified_title": simp},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        for item in soup.select(".searchResultItem, .result-item, div.docItem"):
            title_a = item.select_one("a[href*='docid='], a[href*='DocID='], .title a, h3 a")
            if not title_a:
                continue
            trad = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not trad:
                continue
            simp = traditional_to_simplified(trad)
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            doc_m = re.search(r"(?:docid|DocID)=([A-Za-z0-9_-]+)", href, re.I)
            author_el = item.select_one(".author, .authors")
            journal_el = item.select_one(".journal, .source, .publication")
            year_el = item.select_one(".year, .date")
            results.append(
                CandidatePaper(
                    doi=canonicalize_doi(str(item.get("data-doi") or "")),
                    title=simp,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    journal=traditional_to_simplified(normalize_cn_text(journal_el.get_text(" ", strip=True)))
                    if journal_el
                    else "",
                    year=_extract_year(year_el.get_text(" ", strip=True) if year_el else ""),
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="dissertation" if "學位" in item.get_text() or "学位" in item.get_text() else "article",
                    extra={
                        "docid": doc_m.group(1) if doc_m else "",
                        "traditional_title": trad,
                        "simplified_title": simp,
                    },
                )
            )
            if len(results) >= max_results:
                break
        return results


class RDFYBKSearcher(BaseCNSearcher):
    """人大复印报刊资料全文库 (rdfybk.com) 检索器。"""

    source_id = "rdfybk"
    display_name = "人大复印报刊资料全文库"
    domains = ("www.rdfybk.com", "ipub.rdfybk.com", "rdfybk.com")
    document_types = ("article",)

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.rdfybk.com/qw/search?kw={quote(cleaned)}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.rdfybk.com/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("rows") or (payload.get("data") or {}).get("rows") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or ""))
                if not title:
                    continue
                art_id = str(row.get("id") or "")
                url = str(row.get("url") or (f"https://www.rdfybk.com/qw/detail?id={art_id}" if art_id else ""))
                results.append(
                    CandidatePaper(
                        title=title,
                        authors=_split_authors(row.get("authors") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("journal") or row.get("reprint_journal") or "")),
                        year=_extract_year(row.get("year")),
                        url=_abs_url(url, base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="article",
                        extra={"rdfybk_id": art_id, "topic_code": str(row.get("topic_code") or "")},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        for item in soup.select(".article-list-item, tr.tr_item, .search-item"):
            title_a = item.select_one("a[href*='/qw/detail'], .title a, td.title a")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            id_m = re.search(r"[?&]id=([A-Za-z0-9_-]+)", href)
            author_el = item.select_one(".author, td.author")
            journal_el = item.select_one(".journal, .source, .reprint-journal")
            year_el = item.select_one(".year, .date")
            abs_el = item.select_one(".abstract, .brief")
            results.append(
                CandidatePaper(
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(journal_el.get_text(" ", strip=True)) if journal_el else "",
                    year=_extract_year(year_el.get_text(" ", strip=True) if year_el else ""),
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="article",
                    extra={"rdfybk_id": str(item.get("data-article-id") or (id_m.group(1) if id_m else ""))},
                )
            )
            if len(results) >= max_results:
                break
        return results


class PishuSearcher(BaseCNSearcher):
    """皮书数据库 (pishu.com.cn) 检索器。"""

    source_id = "pishu"
    display_name = "皮书数据库"
    domains = ("www.pishu.com.cn", "pishu.com.cn")
    document_types = ("report",)

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.pishu.com.cn/skwx_ps/search?Keyword={quote(cleaned)}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.pishu.com.cn/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("rows") or (payload.get("data") or {}).get("rows") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or ""))
                if not title:
                    continue
                cid = str(row.get("content_id") or row.get("contentId") or "")
                url = str(row.get("url") or (f"https://www.pishu.com.cn/skwx_ps/initDatabaseDetail?contentId={cid}" if cid else ""))
                results.append(
                    CandidatePaper(
                        title=title,
                        authors=_split_authors(row.get("authors") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or "")),
                        journal=normalize_cn_text(str(row.get("book_title") or row.get("series") or "皮书数据库")),
                        year=_extract_year(row.get("year")),
                        url=_abs_url(url, base_url),
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="report",
                        extra={"content_id": cid, "book_title": str(row.get("book_title") or "")},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        for item in soup.select(".pishu-item, li.result-item, .search-list li"):
            title_a = item.select_one("a[href*='initDatabaseDetail'], a[href*='bookdetail'], .title a, h3 a")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            cid_m = re.search(r"contentId=([A-Za-z0-9_-]+)", href, re.I)
            author_el = item.select_one(".author")
            book_el = item.select_one(".book-name, .source")
            year_el = item.select_one(".year, .date")
            abs_el = item.select_one(".abstract, .summary")
            results.append(
                CandidatePaper(
                    title=title,
                    authors=_split_authors(author_el.get_text(";", strip=True) if author_el else ""),
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(book_el.get_text(" ", strip=True)) if book_el else "皮书数据库",
                    year=_extract_year(year_el.get_text(" ", strip=True) if year_el else ""),
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="report",
                    extra={"content_id": cid_m.group(1) if cid_m else ""},
                )
            )
            if len(results) >= max_results:
                break
        return results


class CEISearcher(BaseCNSearcher):
    """中经网系列 (cei.cn) 研究报告检索器。"""

    source_id = "cei"
    display_name = "中经网系列 CEI"
    domains = ("www.cei.cn", "cei.cn")
    document_types = ("report",)

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        cleaned = normalize_cn_text(query)
        if not cleaned:
            return []
        search_url = f"https://www.cei.cn/search?q={quote(cleaned)}&pageSize={max_results}"

        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(search_url)
            if resp.status_code >= 400:
                return []
            text = decode_cn_response(resp)
            try:
                payload: str | dict[str, Any] = json.loads(text)
            except ValueError:
                payload = text
            items = self.parse_results(payload, base_url=str(resp.url), max_results=max_results * 2)
            return self._filter_results(items, year_from=year_from, max_results=max_results)
        except Exception:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: str | dict[str, Any],
        *,
        base_url: str = "https://www.cei.cn/",
        max_results: int = 10,
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("rows") or (payload.get("data") or {}).get("rows") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or ""))
                if not title:
                    continue
                pub_date = str(row.get("published_date") or row.get("date") or "")
                results.append(
                    CandidatePaper(
                        title=title,
                        authors=_split_authors(row.get("authors") or row.get("source") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or row.get("summary") or "")),
                        journal=normalize_cn_text(str(row.get("column") or "中经网研究报告")),
                        year=_extract_year(row.get("year") or pub_date),
                        published_date=pub_date,
                        url=_abs_url(str(row.get("url") or ""), base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="report",
                        extra={"cei_report_id": str(row.get("id") or "")},
                    )
                )
                if len(results) >= max_results:
                    break
            return results

        soup = BeautifulSoup(str(payload or ""), "html.parser")
        for item in soup.select(".cei-report-item, ul.news_list li, .report-list li"):
            title_a = item.select_one("a[href]")
            if not title_a:
                continue
            title = normalize_cn_title(title_a.get_text(" ", strip=True))
            if not title:
                continue
            href = _abs_url(str(title_a.get("href") or ""), base_url)
            date_el = item.select_one(".date, .time, span")
            cat_el = item.select_one(".category, .column")
            abs_el = item.select_one(".summary, .abstract, p")
            pub_date = normalize_cn_text(date_el.get_text(" ", strip=True)) if date_el else ""
            results.append(
                CandidatePaper(
                    title=title,
                    abstract=normalize_cn_text(abs_el.get_text(" ", strip=True)) if abs_el else "",
                    journal=normalize_cn_text(cat_el.get_text(" ", strip=True)) if cat_el else "中经网研究报告",
                    year=_extract_year(pub_date),
                    published_date=pub_date,
                    url=href,
                    language="zh",
                    discovery_source=self.source_id,
                    document_type="report",
                    extra={"cei_report_id": str(item.get("data-id") or "")},
                )
            )
            if len(results) >= max_results:
                break
        return results


class CNKIDataSearcher(BaseCNSearcher):
    """CNKI China Socioeconomic Big Data Research Platform (data.cnki.net) searcher."""

    source_id = "cnki_data"
    display_name = "CNKI中国经济社会大数据研究平台"
    base_url = "https://data.cnki.net"
    search_url = "https://data.cnki.net/api/search/yearbook"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        _ = doc_type
        q = normalize_cn_text(query)
        if not q:
            return []
        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(
                self.search_url,
                params={"q": q, "pageSize": max(1, min(max_results, 30))},
            )
            if resp.status_code >= 400:
                return []
            payload: Any
            try:
                payload = resp.json()
            except ValueError:
                payload = decode_cn_response(resp)
            items = self.parse_results(payload, max_results=max_results, base_url=str(resp.url))
            if year_from is not None:
                items = [c for c in items if c.year is None or c.year >= year_from]
            return items[:max_results]
        except httpx.HTTPError:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: Any,
        *,
        max_results: int = 10,
        base_url: str = "https://data.cnki.net/",
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("items") or payload.get("records") or payload.get("data") or []
            if isinstance(rows, dict):
                rows = rows.get("list") or rows.get("records") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or row.get("name") or ""))
                if not title:
                    continue
                yearbook = normalize_cn_text(str(row.get("yearbook") or row.get("source") or "CNKI经济社会大数据"))
                pub_year = _extract_year(row.get("year") or row.get("published_date"))
                results.append(
                    CandidatePaper(
                        title=title,
                        authors=_split_authors(row.get("authors") or row.get("publisher") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or row.get("summary") or "")),
                        journal=yearbook,
                        year=pub_year,
                        url=_abs_url(str(row.get("url") or ""), base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="report",
                        extra={"cnki_data_id": str(row.get("id") or "")},
                    )
                )
                if len(results) >= max_results:
                    break
        return results


class PatyeeSearcher(BaseCNSearcher):
    """Patyee (壹专利检索分析数据库 www.patyee.com) CARSI patent searcher."""

    source_id = "patyee"
    display_name = "壹专利检索分析数据库"
    base_url = "https://www.patyee.com"
    search_url = "https://www.patyee.com/api/patent/search"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        client: httpx.Client | None = None,
    ) -> list[CandidatePaper]:
        _ = doc_type
        q = normalize_cn_text(query)
        if not q:
            return []
        http_client, should_close = self._resolve_client(client)
        try:
            resp = http_client.get(
                self.search_url,
                params={"q": q, "pageSize": max(1, min(max_results, 30))},
            )
            if resp.status_code >= 400:
                return []
            payload: Any
            try:
                payload = resp.json()
            except ValueError:
                payload = decode_cn_response(resp)
            items = self.parse_results(payload, max_results=max_results, base_url=str(resp.url))
            if year_from is not None:
                items = [c for c in items if c.year is None or c.year >= year_from]
            return items[:max_results]
        except httpx.HTTPError:
            return []
        finally:
            if should_close:
                http_client.close()

    def parse_results(
        self,
        payload: Any,
        *,
        max_results: int = 10,
        base_url: str = "https://www.patyee.com/",
    ) -> list[CandidatePaper]:
        results: list[CandidatePaper] = []
        if isinstance(payload, dict):
            rows = payload.get("patents") or payload.get("items") or payload.get("data") or []
            if isinstance(rows, dict):
                rows = rows.get("list") or rows.get("records") or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                title = normalize_cn_title(str(row.get("title") or row.get("ti") or ""))
                if not title:
                    continue
                pub_no = normalize_cn_text(str(row.get("publication_no") or row.get("pn") or ""))
                pub_date = str(row.get("published_date") or row.get("pd") or "")
                results.append(
                    CandidatePaper(
                        title=title,
                        authors=_split_authors(row.get("inventors") or row.get("applicant") or ""),
                        abstract=normalize_cn_text(str(row.get("abstract") or row.get("ab") or "")),
                        journal=normalize_cn_text(str(row.get("applicant") or "壹专利")),
                        year=_extract_year(row.get("year") or pub_date),
                        published_date=pub_date,
                        url=_abs_url(str(row.get("url") or ""), base_url),
                        oa_url=_abs_url(str(row.get("pdf_url") or ""), base_url) if row.get("pdf_url") else "",
                        language="zh",
                        discovery_source=self.source_id,
                        document_type="patent",
                        extra={
                            "publication_no": pub_no,
                            "ipc": normalize_cn_text(str(row.get("ipc") or "")),
                        },
                    )
                )
                if len(results) >= max_results:
                    break
        return results


class DomesticCNDiscoveryRegistry:
    """Unified registry and multi-source dispatcher for all 10 domestic Chinese academic searchers."""

    def __init__(self, config: PaperPipeConfig | None = None) -> None:
        self.config = config or load_config()
        self._searchers: dict[str, BaseCNSearcher] = {}
        for cls in (
            CNKISearcher,
            CNKIDataSearcher,
            WanfangSearcher,
            VIPSearcher,
            ChaoxingSearcher,
            AiritiSearcher,
            RDFYBKSearcher,
            PishuSearcher,
            CEISearcher,
            PatyeeSearcher,
        ):
            self.register(cls(self.config))

    def register(self, searcher: BaseCNSearcher) -> None:
        """Register or replace a domestic CN searcher by ``source_id``."""
        self._searchers[searcher.source_id] = searcher

    def list_sources(self) -> list[str]:
        """Return all registered Chinese database source IDs."""
        return list(self._searchers.keys())

    def get(self, source_id: str) -> BaseCNSearcher:
        """Retrieve a registered searcher by ID."""
        key = source_id.strip().lower()
        if key not in self._searchers:
            raise KeyError(f"Unknown domestic CN source: {source_id}")
        return self._searchers[key]

    def search(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        max_per_source: int = 10,
        doc_type: str = "",
        year_from: int | None = None,
        deduplicate: bool = True,
        client: httpx.Client | None = None,
        clients: dict[str, httpx.Client] | None = None,
    ) -> list[CandidatePaper]:
        """Search across selected (or all 10) Chinese academic databases and optionally deduplicate."""
        target_sources = [s.lower() for s in sources] if sources is not None else self.list_sources()
        collected: list[CandidatePaper] = []
        client_map = clients or {}

        for src_id in target_sources:
            searcher = self._searchers.get(src_id)
            if searcher is None:
                continue
            src_client = client_map.get(src_id) or client
            hits = searcher.search(
                query,
                max_results=max_per_source,
                doc_type=doc_type,
                year_from=year_from,
                client=src_client,
            )
            collected.extend(hits)

        if deduplicate:
            return merge_cn_candidates(collected)
        return collected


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

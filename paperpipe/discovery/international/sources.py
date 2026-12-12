"""Pure-Python implementations of 23 international academic discovery sources."""

from __future__ import annotations

import os
import re
import stat
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

from paperpipe.core.models import (
    CandidatePaper,
    canonicalize_arxiv_id,
    canonicalize_doi,
)

from .base import (
    BaseInternationalSource,
    SourceBlockedError,
    SourceConfigError,
    clean_text,
    extract_doi_from_text,
    infer_language,
    parse_authors_list,
    parse_year,
    reconstruct_openalex_abstract,
    strip_html_tags,
)

_YEAR_RANGE_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_ARXIV_PREFIX_SYNTAX_RE = re.compile(
    r"\b(?:all|ti|au|abs|co|jr|cat|rn|id):|\b(?:AND|OR|ANDNOT)\b",
    re.IGNORECASE,
)
_SCHOLAR_CHALLENGE_PATTERNS = (
    re.compile(r"our systems have detected unusual traffic", re.I),
    re.compile(r"unusual traffic from your computer network", re.I),
    re.compile(r"automated queries", re.I),
    re.compile(r"not a robot", re.I),
    re.compile(r"(?:g-recaptcha|hcaptcha|gs_captcha|captcha-form)", re.I),
    re.compile(r"/sorry(?:[/?]|$)", re.I),
)
_USENIX_TERMS = (
    "usenix",
    "osdi",
    "fast",
    "nsdi",
    "atc",
    "security symposium",
    "lisa",
    "srecon",
    "hotcloud",
    "hotstorage",
    "hotsec",
    "woot",
)
_OPEN_LICENSE_MARKERS = ("creativecommons.org", "opensource.org", "cc-by", "cc0")


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag).lower() in wanted:
            txt = "".join(child.itertext()).strip()
            if txt:
                return txt
    return ""


def _find_all_local(root: ET.Element, name: str) -> list[ET.Element]:
    target = name.lower()
    return [el for el in root.iter() if _local_tag(el.tag).lower() == target]


def _extract_crossref_year_and_date(item: dict[str, Any]) -> tuple[int | None, str]:
    for key in ("published-print", "published-online", "published", "created"):
        block = item.get(key)
        if not isinstance(block, dict):
            continue
        parts = block.get("date-parts") or []
        if parts and isinstance(parts[0], list) and parts[0]:
            segs = parts[0]
            year = parse_year(segs[0])
            if year:
                month = int(segs[1]) if len(segs) > 1 and isinstance(segs[1], int) else 1
                day = int(segs[2]) if len(segs) > 2 and isinstance(segs[2], int) else 1
                return year, f"{year:04d}-{month:02d}-{day:02d}"
    return None, ""


def _parse_crossref_item(
    item: dict[str, Any],
    *,
    source_name: str,
    url_override: str = "",
) -> CandidatePaper | None:
    doi = canonicalize_doi(item.get("DOI"))
    title_raw = item.get("title") or []
    title = strip_html_tags(title_raw[0] if isinstance(title_raw, list) and title_raw else str(title_raw or ""))
    if not (doi or title):
        return None
    if not title:
        title = doi

    authors = parse_authors_list(item.get("author") or [])
    abstract = strip_html_tags(item.get("abstract"))
    container = item.get("container-title") or []
    journal = strip_html_tags(container[0] if isinstance(container, list) and container else str(container or ""))
    issns = item.get("ISSN") or []
    issn = str(issns[0]).strip() if isinstance(issns, list) and issns else ""
    year, pub_date = _extract_crossref_year_and_date(item)

    licenses = [
        str(lic.get("URL") or "").lower()
        for lic in (item.get("license") or [])
        if isinstance(lic, dict)
    ]
    has_open_license = any(any(m in u for m in _OPEN_LICENSE_MARKERS) for u in licenses)

    pdf_links: list[str] = []
    for link in item.get("link") or []:
        if not isinstance(link, dict):
            continue
        ctype = str(link.get("content-type") or "").lower()
        lurl = str(link.get("URL") or "").strip()
        if lurl and ("pdf" in ctype or lurl.lower().endswith(".pdf")):
            pdf_links.append(lurl)

    oa_url = pdf_links[0] if (pdf_links and has_open_license) else ""
    landing_url = url_override or str(item.get("URL") or "").strip() or (f"https://doi.org/{doi}" if doi else "")
    cited = item.get("is-referenced-by-count")
    publication_type = str(item.get("type") or "")
    event = item.get("event") or {}

    return CandidatePaper(
        doi=doi,
        title=title,
        authors=authors,
        abstract=abstract,
        journal=journal,
        issn=issn,
        year=year,
        published_date=pub_date,
        url=landing_url,
        oa_url=oa_url,
        language=infer_language(title),
        discovery_source=source_name,
        document_type={"proceedings-article": "conference", "posted-content": "preprint"}.get(
            publication_type, "article"
        ),
        citation_count=int(cited) if isinstance(cited, (int, float)) else None,
        extra={
            "publisher": str(item.get("publisher") or ""),
            "type": publication_type,
            "venue_name": str(event.get("name") or "") if isinstance(event, dict) else "",
            "pdf_links": pdf_links,
            "has_open_license": has_open_license,
        },
    )


def _response_or_raise(resp: httpx.Response, source_name: str) -> None:
    if resp.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"{source_name} HTTP {resp.status_code}",
            request=resp.request,
            response=resp,
        )


class OpenAlexSource(BaseInternationalSource):
    name = "openalex"
    display_name = "OpenAlex"
    base_url = "https://api.openalex.org/works"
    api_key_env = "OPENALEX_API_KEY"

    def resolve_api_key(self) -> str:
        key = super().resolve_api_key()
        path = os.environ.get("OPENALEX_API_KEY_FILE")
        if not key and path:
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(path, flags), "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
                        raise SourceConfigError("Invalid OpenAlex key file")
                    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                        raise SourceConfigError("OpenAlex key file must be private")
                    key = handle.read(4097).decode("ascii").strip()
            except (OSError, UnicodeError):
                raise SourceConfigError("Cannot read OpenAlex key file") from None
            if not key:
                raise SourceConfigError("Empty OpenAlex key file")
        if key and not (key.isascii() and key.isprintable() and not any(c.isspace() for c in key)):
            raise SourceConfigError("Invalid OpenAlex key")
        return key

    def _default_headers(self) -> dict[str, str]:
        headers = super()._default_headers()
        if key := self.resolve_api_key():
            # URLs appear in HTTP client diagnostics and exception messages.
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def publication_page(self, query: str, start: str, end: str, page: int, size: int,
                         client: httpx.Client | None) -> tuple[list[CandidatePaper], int, int]:
        params = {
            "search.title_and_abstract": query, "per_page": size, "page": page,
            "filter": f"from_publication_date:{start},to_publication_date:{end},type:article|review,is_retracted:false",
        }
        if self.mailto:
            params["mailto"] = self.mailto
        response = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(response, self.name)
        body = response.json()
        works = body["results"]
        papers = []
        for work in works:
            if work.get("is_retracted") or work.get("type") not in ("article", "review"):
                continue
            item = self._parse_work(work)
            if item:
                locations = [work.get("best_oa_location"), work.get("primary_location"), *(work.get("locations") or [])]
                item.oa_url = next((loc["pdf_url"] for loc in locations if loc and loc.get("is_oa")
                                    and loc.get("pdf_url")), str((work.get("open_access") or {}).get("oa_url") or ""))
                papers.append(item)
        return papers, len(works), int(body["meta"]["count"])

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params: dict[str, Any] = {
            "search": query.strip(),
            "per-page": max(1, min(int(max_results), 200)),
        }
        if year_from:
            params["filter"] = f"from_publication_date:{int(year_from)}-01-01"
        if self.mailto:
            params["mailto"] = self.mailto

        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        data = resp.json() or {}
        out: list[CandidatePaper] = []
        for work in data.get("results") or []:
            parsed = self._parse_work(work)
            if parsed is not None:
                out.append(parsed)
        return out[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        clean_doi = canonicalize_doi(doi)
        if not clean_doi:
            return None
        params: dict[str, Any] = {}
        if self.mailto:
            params["mailto"] = self.mailto
        url = f"{self.base_url}/https://doi.org/{quote(clean_doi, safe='')}"
        resp = self._request("GET", url, client=client, params=params or None)
        if resp.status_code == 404:
            return None
        _response_or_raise(resp, self.name)
        return self._parse_work(resp.json() or {})

    def _parse_work(self, work: dict[str, Any]) -> CandidatePaper | None:
        title = clean_text(work.get("title") or work.get("display_name") or "")
        doi = canonicalize_doi(work.get("doi"))
        if not (title or doi):
            return None
        primary = work.get("primary_location") or {}
        best_oa = work.get("best_oa_location") or {}
        source = primary.get("source") or {}
        oa_info = work.get("open_access") or {}

        oa_url = str(
            primary.get("pdf_url")
            or best_oa.get("pdf_url")
            or oa_info.get("oa_url")
            or ""
        ).strip()
        landing = str(
            primary.get("landing_page_url")
            or work.get("id")
            or (f"https://doi.org/{doi}" if doi else "")
        ).strip()
        authors = [
            clean_text((a.get("author") or {}).get("display_name"))
            for a in (work.get("authorships") or [])
            if isinstance(a, dict) and (a.get("author") or {}).get("display_name")
        ]
        abstract = reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
        issn_list = source.get("issn") or []
        issn = str(source.get("issn_l") or (issn_list[0] if issn_list else "") or "").strip()
        pub_date = str(work.get("publication_date") or "").strip()
        year = parse_year(work.get("publication_year") or pub_date)
        cited = work.get("cited_by_count")
        document_type = str(work.get("type") or "")
        return CandidatePaper(
            doi=doi,
            title=title or doi,
            authors=authors,
            abstract=abstract,
            journal=clean_text(source.get("display_name")),
            issn=issn,
            year=year,
            published_date=pub_date,
            url=landing,
            oa_url=oa_url,
            language=infer_language(title, str(work.get("language") or "en")),
            discovery_source=self.name,
            document_type=(
                "preprint" if document_type == "preprint"
                else "conference" if source.get("type") == "conference" else "article"
            ),
            citation_count=int(cited) if isinstance(cited, (int, float)) else None,
            extra={
                "openalex_id": str(work.get("id") or ""),
                "is_oa": bool(oa_info.get("is_oa")),
                "oa_status": str(oa_info.get("oa_status") or ""),
            },
        )


class ArxivSource(BaseInternationalSource):
    name = "arxiv"
    display_name = "arXiv"
    base_url = "https://export.arxiv.org/api/query"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        q = query.strip()
        if not q:
            return []
        if not _ARXIV_PREFIX_SYNTAX_RE.search(q):
            terms = [t for t in q.split() if t]
            search_query = " AND ".join(f"all:{t}" for t in terms)
        else:
            search_query = q

        params = {
            "search_query": search_query,
            "start": 0,
            "max_results": max(1, min(int(max_results), 50)),
            "sortBy": str(kwargs.get("sort_by") or "relevance"),
            "sortOrder": str(kwargs.get("sort_order") or "descending"),
        }
        resp = self._request(
            "GET",
            self.base_url,
            client=client,
            params=params,
            headers={"Accept": "application/atom+xml,application/xml,text/xml"},
        )
        _response_or_raise(resp, self.name)
        papers = self._parse_atom(resp.text)
        if year_from:
            papers = [p for p in papers if p.year is None or p.year >= int(year_from)]
        return papers[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        arxiv_id = canonicalize_arxiv_id(doi)
        params: dict[str, Any]
        if arxiv_id:
            params = {"id_list": arxiv_id}
        else:
            clean_doi = canonicalize_doi(doi)
            if not clean_doi:
                return None
            params = {"search_query": f'all:"{clean_doi}"', "max_results": 5}
        resp = self._request(
            "GET",
            self.base_url,
            client=client,
            params=params,
            headers={"Accept": "application/atom+xml,application/xml,text/xml"},
        )
        _response_or_raise(resp, self.name)
        papers = self._parse_atom(resp.text)
        if arxiv_id:
            for p in papers:
                if canonicalize_arxiv_id(p.arxiv_id) == arxiv_id:
                    return p
        else:
            clean_doi = canonicalize_doi(doi)
            for p in papers:
                if canonicalize_doi(p.doi) == clean_doi:
                    return p
        return papers[0] if papers else None

    def _parse_atom(self, xml_text: str) -> list[CandidatePaper]:
        text = (xml_text or "").strip()
        if not text:
            return []
        root = ET.fromstring(text)
        out: list[CandidatePaper] = []
        for entry in _find_all_local(root, "entry"):
            id_raw = _find_child_text(entry, "id")
            arxiv_id = canonicalize_arxiv_id(id_raw)
            title = clean_text(_find_child_text(entry, "title"))
            if not (arxiv_id or title):
                continue
            abstract = clean_text(_find_child_text(entry, "summary"))
            published = _find_child_text(entry, "published")
            year = parse_year(published)
            doi = canonicalize_doi(_find_child_text(entry, "doi"))
            journal_ref = clean_text(_find_child_text(entry, "journal_ref"))

            authors: list[str] = []
            for author_el in [c for c in entry if _local_tag(c.tag).lower() == "author"]:
                aname = clean_text(_find_child_text(author_el, "name"))
                if aname:
                    authors.append(aname)

            pdf_url = ""
            abs_url = f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else id_raw
            for link_el in [c for c in entry if _local_tag(c.tag).lower() == "link"]:
                href = str(link_el.attrib.get("href") or "").strip()
                ltitle = str(link_el.attrib.get("title") or "").lower()
                ltype = str(link_el.attrib.get("type") or "").lower()
                if href and (ltitle == "pdf" or "pdf" in ltype):
                    pdf_url = href
            if not pdf_url and arxiv_id:
                pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

            out.append(
                CandidatePaper(
                    doi=doi,
                    arxiv_id=arxiv_id,
                    title=title,
                    authors=authors,
                    abstract=abstract,
                    journal=journal_ref or "arXiv",
                    year=year,
                    published_date=published,
                    url=abs_url,
                    oa_url=pdf_url,
                    language=infer_language(title),
                    discovery_source=self.name,
                    extra={"arxiv_id": arxiv_id, "journal_ref": journal_ref},
                )
            )
        return out


class CrossrefSource(BaseInternationalSource):
    name = "crossref"
    display_name = "Crossref"
    base_url = "https://api.crossref.org/works"

    def publication_page(self, query: str, start: str, end: str, page: int, size: int,
                         client: httpx.Client | None) -> tuple[list[CandidatePaper], int, int]:
        params = {
            "query.bibliographic": query, "rows": size, "offset": (page - 1) * size,
            "filter": f"from-pub-date:{start},until-pub-date:{end},type:journal-article",
        }
        if self.mailto:
            params["mailto"] = self.mailto
        response = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(response, self.name)
        message = response.json()["message"]
        items = message["items"]
        papers = []
        for item in items:
            # Don't turn a year-only print date into January 1 or use a deposit date.
            for field in ("published", "published-online", "published-print"):
                parts = (item.get(field) or {}).get("date-parts") or []
                if not parts or len(parts[0]) < 3:
                    continue
                try:
                    date = datetime(*parts[0][:3]).date().isoformat()
                except (ValueError, TypeError, OverflowError):
                    continue
                if start <= date <= end:
                    paper = _parse_crossref_item(item, source_name=self.name)
                    if paper:
                        paper.published_date, paper.year = date, int(date[:4])
                        papers.append(paper)
                    break
        return papers, len(items), int(message["total-results"])

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params: dict[str, Any] = {
            "query": query.strip(),
            "rows": max(1, min(int(max_results), 100)),
        }
        if self.mailto:
            params["mailto"] = self.mailto
        if year_from:
            params["filter"] = f"from-pub-date:{int(year_from)}"
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        items = ((resp.json() or {}).get("message") or {}).get("items") or []
        out: list[CandidatePaper] = []
        for item in items:
            if isinstance(item, dict):
                parsed = _parse_crossref_item(item, source_name=self.name)
                if parsed is not None:
                    out.append(parsed)
        return out[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        clean_doi = canonicalize_doi(doi)
        if not clean_doi:
            return None
        params = {"mailto": self.mailto} if self.mailto else None
        url = f"{self.base_url}/{quote(clean_doi, safe='')}"
        resp = self._request("GET", url, client=client, params=params)
        if resp.status_code == 404:
            return None
        _response_or_raise(resp, self.name)
        msg = (resp.json() or {}).get("message")
        return _parse_crossref_item(msg, source_name=self.name) if isinstance(msg, dict) else None


class ACMSource(BaseInternationalSource):
    name = "acm"
    display_name = "ACM Digital Library (via Crossref)"
    base_url = "https://api.crossref.org/works"
    source_kind = "metadata_proxy"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        filters = ["prefix:10.1145"]
        if year_from:
            filters.append(f"from-pub-date:{int(year_from)}")
        params: dict[str, Any] = {
            "query": query.strip(),
            "rows": max(1, min(int(max_results), 100)),
            "filter": ",".join(filters),
        }
        if self.mailto:
            params["mailto"] = self.mailto
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        items = ((resp.json() or {}).get("message") or {}).get("items") or []
        out: list[CandidatePaper] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            doi = canonicalize_doi(item.get("DOI"))
            acm_url = f"https://dl.acm.org/doi/{doi}" if doi else ""
            parsed = _parse_crossref_item(item, source_name=self.name, url_override=acm_url)
            if parsed is not None:
                out.append(parsed)
        return out[:max_results]


class SemanticScholarSource(BaseInternationalSource):
    name = "semantic_scholar"
    display_name = "Semantic Scholar"
    base_url = "https://api.semanticscholar.org/graph/v1"
    api_key_env = "SEMANTIC_SCHOLAR_API_KEY"
    _FIELDS = (
        "paperId,title,abstract,venue,year,citationCount,isOpenAccess,"
        "openAccessPdf,publicationDate,journal,authors,externalIds,url"
    )

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params: dict[str, Any] = {
            "query": query.strip(),
            "limit": max(1, min(int(max_results), 100)),
            "fields": self._FIELDS,
        }
        if year_from:
            params["year"] = f"{int(year_from)}-"
        headers: dict[str, str] = {}
        api_key = self.resolve_api_key()
        if api_key:
            headers["x-api-key"] = api_key
        resp = self._request(
            "GET",
            f"{self.base_url}/paper/search",
            client=client,
            params=params,
            headers=headers,
        )
        _response_or_raise(resp, self.name)
        items = (resp.json() or {}).get("data") or []
        out: list[CandidatePaper] = []
        for item in items:
            parsed = self._parse_item(item)
            if parsed is not None:
                out.append(parsed)
        return out[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        clean_doi = canonicalize_doi(doi)
        if not clean_doi:
            return None
        headers: dict[str, str] = {}
        api_key = self.resolve_api_key()
        if api_key:
            headers["x-api-key"] = api_key
        resp = self._request(
            "GET",
            f"{self.base_url}/paper/DOI:{quote(clean_doi, safe='')}",
            client=client,
            params={"fields": self._FIELDS},
            headers=headers,
        )
        if resp.status_code == 404:
            return None
        _response_or_raise(resp, self.name)
        return self._parse_item(resp.json() or {})

    def _parse_item(self, item: dict[str, Any]) -> CandidatePaper | None:
        title = clean_text(item.get("title"))
        ext = item.get("externalIds") or {}
        doi = canonicalize_doi(ext.get("DOI"))
        arxiv_id = canonicalize_arxiv_id(ext.get("ArXiv"))
        if not (title or doi or arxiv_id):
            return None
        oa_pdf = item.get("openAccessPdf") or {}
        pdf_url = str(oa_pdf.get("url") or "").strip() if isinstance(oa_pdf, dict) else ""
        if "arxiv.org/abs/" in pdf_url:
            aid = canonicalize_arxiv_id(pdf_url)
            if aid:
                pdf_url = f"https://arxiv.org/pdf/{aid}.pdf"
        if not pdf_url and arxiv_id:
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

        journal_obj = item.get("journal")
        journal = (
            clean_text(journal_obj.get("name"))
            if isinstance(journal_obj, dict)
            else clean_text(str(journal_obj or ""))
        ) or clean_text(item.get("venue"))
        pub_date = str(item.get("publicationDate") or "").strip()
        year = parse_year(item.get("year") or pub_date)
        cited = item.get("citationCount")
        paper_id = str(item.get("paperId") or "").strip()
        url = str(item.get("url") or "").strip() or (
            f"https://www.semanticscholar.org/paper/{paper_id}" if paper_id else ""
        )
        return CandidatePaper(
            doi=doi,
            arxiv_id=arxiv_id,
            title=title or doi or arxiv_id,
            authors=parse_authors_list(item.get("authors") or []),
            abstract=clean_text(item.get("abstract")),
            journal=journal,
            year=year,
            published_date=pub_date,
            url=url,
            oa_url=pdf_url,
            language=infer_language(title),
            discovery_source=self.name,
            citation_count=int(cited) if isinstance(cited, (int, float)) else None,
            extra={
                "s2_paper_id": paper_id,
                "is_open_access": bool(item.get("isOpenAccess")),
                "external_ids": ext,
            },
        )


def _extract_esearch_ids(resp: httpx.Response) -> list[str]:
    text = (resp.text or "").strip()
    if not text:
        return []
    if text.startswith("{"):
        payload = resp.json() or {}
        ids = (payload.get("esearchresult") or {}).get("idlist") or []
        return [str(i).strip() for i in ids if str(i).strip()]
    root = ET.fromstring(text)
    id_list = _find_all_local(root, "IdList")
    ids: list[str] = []
    for box in id_list:
        for child in box:
            if _local_tag(child.tag).lower() == "id" and (child.text or "").strip():
                ids.append(child.text.strip())
    return ids


class PubMedSource(BaseInternationalSource):
    name = "pubmed"
    display_name = "PubMed"
    base_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    api_key_env = "PUBMED_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        term = query.strip()
        if year_from:
            term = f"({term}) AND ({int(year_from)}:2100[pdat])"
        search_params: dict[str, Any] = {
            "db": "pubmed",
            "term": term,
            "retmax": max(1, min(int(max_results), 100)),
            "retmode": "xml",
        }
        api_key = self.resolve_api_key()
        if api_key:
            search_params["api_key"] = api_key
        resp = self._request(
            "GET",
            f"{self.base_url}/esearch.fcgi",
            client=client,
            params=search_params,
            headers={"Accept": "application/xml,application/json,text/xml"},
        )
        _response_or_raise(resp, self.name)
        pmids = _extract_esearch_ids(resp)
        if not pmids:
            return []

        fetch_params: dict[str, Any] = {
            "db": "pubmed",
            "id": ",".join(pmids[:max_results]),
            "retmode": "xml",
        }
        if api_key:
            fetch_params["api_key"] = api_key
        fresp = self._request(
            "GET",
            f"{self.base_url}/efetch.fcgi",
            client=client,
            params=fetch_params,
            headers={"Accept": "application/xml,text/xml"},
        )
        _response_or_raise(fresp, self.name)
        return self._parse_pubmed_xml(fresp.text)[:max_results]

    def _parse_pubmed_xml(self, xml_text: str) -> list[CandidatePaper]:
        text = (xml_text or "").strip()
        if not text:
            return []
        root = ET.fromstring(text)
        out: list[CandidatePaper] = []
        for art_wrap in _find_all_local(root, "PubmedArticle"):
            pmid = ""
            pmid_nodes = _find_all_local(art_wrap, "PMID")
            if pmid_nodes:
                pmid = clean_text("".join(pmid_nodes[0].itertext()))

            title_nodes = _find_all_local(art_wrap, "ArticleTitle")
            title = clean_text("".join(title_nodes[0].itertext())) if title_nodes else ""
            if not (title or pmid):
                continue

            abs_parts = [
                clean_text("".join(n.itertext()))
                for n in _find_all_local(art_wrap, "AbstractText")
            ]
            abstract = " ".join(p for p in abs_parts if p)

            authors: list[str] = []
            for author_el in _find_all_local(art_wrap, "Author"):
                coll = _find_child_text(author_el, "CollectiveName")
                if coll:
                    authors.append(clean_text(coll))
                    continue
                last = _find_child_text(author_el, "LastName")
                fore = _find_child_text(author_el, "ForeName") or _find_child_text(author_el, "Initials")
                full = f"{fore} {last}".strip() if (fore and last) else (last or fore)
                if full:
                    authors.append(clean_text(full))

            journal = ""
            issn = ""
            year: int | None = None
            journal_nodes = _find_all_local(art_wrap, "Journal")
            if journal_nodes:
                jn = journal_nodes[0]
                journal = clean_text(_find_child_text(jn, "Title") or _find_child_text(jn, "ISOAbbreviation"))
                issn = clean_text(_find_child_text(jn, "ISSN"))
                pubdate_nodes = _find_all_local(jn, "PubDate")
                if pubdate_nodes:
                    year = parse_year(
                        _find_child_text(pubdate_nodes[0], "Year")
                        or _find_child_text(pubdate_nodes[0], "MedlineDate")
                    )

            doi = ""
            pmcid = ""
            for aid in _find_all_local(art_wrap, "ArticleId"):
                id_type = str(aid.attrib.get("IdType") or "").lower()
                val = (aid.text or "").strip()
                if id_type == "doi" and not doi:
                    doi = canonicalize_doi(val)
                elif id_type in ("pmc", "pmcid") and not pmcid:
                    pmcid = val.upper() if val.upper().startswith("PMC") else f"PMC{val}"

            url = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else ""
            oa_url = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/pdf/" if pmcid else ""
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or pmid,
                    authors=authors,
                    abstract=abstract,
                    journal=journal,
                    issn=issn,
                    year=year,
                    url=url,
                    oa_url=oa_url,
                    language=infer_language(title),
                    discovery_source=self.name,
                    extra={"pmid": pmid, "pmcid": pmcid},
                )
            )
        return out


class EuropePMCSource(BaseInternationalSource):
    name = "europepmc"
    display_name = "Europe PMC"
    base_url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        q = query.strip()
        if year_from:
            q = f"({q}) AND PUB_YEAR:[{int(year_from)} TO 2100]"
        params = {
            "query": q,
            "pageSize": max(1, min(int(max_results), 100)),
            "format": "json",
            "resultType": "core",
        }
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        items = ((resp.json() or {}).get("resultList") or {}).get("result") or []
        out: list[CandidatePaper] = []
        for item in items:
            parsed = self._parse_item(item)
            if parsed is not None:
                out.append(parsed)
        return out[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        clean_doi = canonicalize_doi(doi)
        if not clean_doi:
            return None
        results = self.search(f"DOI:{clean_doi}", max_results=1, client=client)
        return results[0] if results else None

    def _parse_item(self, item: dict[str, Any]) -> CandidatePaper | None:
        title = strip_html_tags(item.get("title"))
        doi = canonicalize_doi(item.get("doi") or item.get("doiId"))
        if not (title or doi):
            return None
        authors = parse_authors_list(((item.get("authorList") or {}).get("author")) or [])
        abstract = strip_html_tags(item.get("abstractText"))
        year = parse_year(item.get("pubYear"))
        pmcid = str(item.get("pmcid") or "").strip()

        full_urls = (item.get("fullTextUrlList") or {}).get("fullTextUrl") or []
        if isinstance(full_urls, dict):
            full_urls = [full_urls]
        pdf_urls: list[str] = []
        html_urls: list[str] = []
        for u in full_urls:
            if not isinstance(u, dict):
                continue
            target = str(u.get("url") or "").strip()
            style = str(u.get("documentStyle") or "").lower()
            if not target or target.startswith("ftp://"):
                continue
            if style == "pdf" or target.lower().endswith(".pdf"):
                pdf_urls.append(target)
            elif style == "html":
                html_urls.append(target)
        if pmcid:
            pmc_norm = pmcid if pmcid.upper().startswith("PMC") else f"PMC{pmcid}"
            pdf_urls.append(f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmc_norm}/pdf/")

        landing = html_urls[0] if html_urls else (f"https://doi.org/{doi}" if doi else "")
        cited = item.get("citedByCount")
        return CandidatePaper(
            doi=doi,
            title=title or doi,
            authors=authors,
            abstract=abstract,
            journal=clean_text(item.get("journalTitle")),
            issn=str(item.get("journalISSN") or "").strip(),
            year=year,
            url=landing,
            oa_url=pdf_urls[0] if pdf_urls else "",
            language=infer_language(title),
            discovery_source=self.name,
            citation_count=int(cited) if isinstance(cited, (int, float)) else None,
            extra={
                "pmid": str(item.get("pmid") or ""),
                "pmcid": pmcid,
                "is_open_access": item.get("isOpenAccess") == "Y",
                "pdf_candidates": pdf_urls,
            },
        )


class PMCSource(BaseInternationalSource):
    name = "pmc"
    display_name = "PubMed Central"
    base_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        term = query.strip()
        if year_from:
            term = f"({term}) AND ({int(year_from)}:2100[pdat])"
        resp = self._request(
            "GET",
            f"{self.base_url}/esearch.fcgi",
            client=client,
            params={
                "db": "pmc",
                "term": term,
                "retmax": max(1, min(int(max_results), 100)),
                "retmode": "json",
            },
        )
        _response_or_raise(resp, self.name)
        ids = _extract_esearch_ids(resp)
        if not ids:
            return []
        sresp = self._request(
            "GET",
            f"{self.base_url}/esummary.fcgi",
            client=client,
            params={"db": "pmc", "id": ",".join(ids[:max_results]), "retmode": "json"},
        )
        _response_or_raise(sresp, self.name)
        result_map = (sresp.json() or {}).get("result") or {}
        out: list[CandidatePaper] = []
        for uid in ids[:max_results]:
            item = result_map.get(uid)
            if not isinstance(item, dict):
                continue
            title = clean_text(item.get("title"))
            if not title:
                continue
            doi = ""
            pmcid = f"PMC{uid}" if not str(uid).upper().startswith("PMC") else str(uid).upper()
            for aid in item.get("articleids") or []:
                if not isinstance(aid, dict):
                    continue
                itype = str(aid.get("idtype") or "").lower()
                val = str(aid.get("value") or "").strip()
                if itype == "doi" and not doi:
                    doi = canonicalize_doi(val)
                elif itype in ("pmc", "pmcid") and val:
                    pmcid = val.upper() if val.upper().startswith("PMC") else f"PMC{val}"
            pubdate = str(item.get("pubdate") or "").strip()
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    authors=parse_authors_list(item.get("authors") or []),
                    journal=clean_text(item.get("fulljournalname") or item.get("source")),
                    year=parse_year(pubdate),
                    published_date=pubdate,
                    url=f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/",
                    oa_url=f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/pdf/",
                    language=infer_language(title),
                    discovery_source=self.name,
                    extra={"pmcid": pmcid},
                )
            )
        return out


class _BaseRxivSource(BaseInternationalSource):
    server_name: str = "biorxiv"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        days = int(kwargs.get("days") or 30)
        end_dt = datetime.now(UTC).date()
        start_dt = end_dt - timedelta(days=days)
        if year_from and (int(year_from) > start_dt.year or (int(year_from) < start_dt.year and "days" not in kwargs)):
            start_str = f"{int(year_from)}-01-01"
        else:
            start_str = start_dt.isoformat()
        end_str = end_dt.isoformat()

        terms = [t.lower() for t in query.strip().split() if t and t != "*"]
        out: list[CandidatePaper] = []
        seen_dois: set[str] = set()
        cursor = 0
        for _ in range(5):
            url = f"{self.base_url}/{start_str}/{end_str}/{cursor}"
            resp = self._request("GET", url, client=client)
            _response_or_raise(resp, self.name)
            payload = resp.json() or {}
            collection = payload.get("collection") or []
            if not isinstance(collection, list) or not collection:
                break
            for item in collection:
                if not isinstance(item, dict):
                    continue
                haystack = " ".join(
                    [
                        str(item.get("title") or ""),
                        str(item.get("abstract") or ""),
                        str(item.get("authors") or ""),
                        str(item.get("category") or ""),
                    ]
                ).lower()
                if terms and not all(t in haystack for t in terms):
                    continue
                doi = canonicalize_doi(item.get("doi"))
                title = clean_text(item.get("title"))
                key = doi or title
                if not key or key in seen_dois:
                    continue
                seen_dois.add(key)
                version = str(item.get("version") or "1").strip()
                pub_date = str(item.get("date") or "").strip()
                year = parse_year(pub_date)
                if year_from and year and year < int(year_from):
                    continue
                base_web = f"https://www.{self.server_name}.org/content/{doi}v{version}"
                out.append(
                    CandidatePaper(
                        doi=doi,
                        title=title,
                        authors=parse_authors_list(item.get("authors") or ""),
                        abstract=clean_text(item.get("abstract")),
                        journal=self.server_name,
                        year=year,
                        published_date=pub_date,
                        url=base_web,
                        oa_url=f"{base_web}.full.pdf" if doi else "",
                        language=infer_language(title),
                        discovery_source=self.name,
                        extra={"version": version, "category": str(item.get("category") or "")},
                    )
                )
                if len(out) >= max_results:
                    return out
            cursor += len(collection)
            msg = (payload.get("messages") or [{}])[0]
            try:
                total = int(msg.get("total", 0))
            except (TypeError, ValueError):
                total = 0
            if total and cursor >= total:
                break
        return out[:max_results]


class BioRxivSource(_BaseRxivSource):
    name = "biorxiv"
    display_name = "bioRxiv"
    base_url = "https://api.biorxiv.org/details/biorxiv"
    server_name = "biorxiv"


class MedRxivSource(_BaseRxivSource):
    name = "medrxiv"
    display_name = "medRxiv"
    base_url = "https://api.biorxiv.org/details/medrxiv"
    server_name = "medrxiv"


class CORESource(BaseInternationalSource):
    name = "core"
    display_name = "CORE"
    base_url = "https://api.core.ac.uk/v3/search/works/"
    api_key_env = "CORE_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        clean_doi = canonicalize_doi(query) if "10." in query else ""
        q = f'doi:"{clean_doi}"' if clean_doi and query.strip().startswith(("10.", "http", "doi:")) else query.strip()
        params: dict[str, Any] = {
            "q": q,
            "limit": max(1, min(int(max_results), 100)),
            "offset": 0,
        }
        if year_from:
            params["q"] = f"({q}) AND yearPublished>={int(year_from)}"
        headers: dict[str, str] = {}
        api_key = self.resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        resp = self._request("GET", self.base_url, client=client, params=params, headers=headers)
        if resp.status_code in (401, 403) and not api_key:
            return []
        _response_or_raise(resp, self.name)
        results = (resp.json() or {}).get("results") or []
        out: list[CandidatePaper] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            title = clean_text(item.get("title"))
            doi = canonicalize_doi(item.get("doi"))
            if not (title or doi):
                continue
            dl_url = str(item.get("downloadUrl") or "").strip()
            if not dl_url:
                for u in item.get("fullTextUrls") or []:
                    if isinstance(u, str) and "pdf" in u.lower():
                        dl_url = u.strip()
                        break
            repo = item.get("repository") or {}
            pub_date = str(item.get("publishedDate") or "").strip()
            year = parse_year(item.get("yearPublished") or pub_date)
            cited = item.get("citationCount")
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or doi,
                    authors=parse_authors_list(item.get("authors") or []),
                    abstract=clean_text(item.get("abstract")),
                    journal=clean_text(repo.get("name")) if isinstance(repo, dict) else "",
                    year=year,
                    published_date=pub_date,
                    url=str(item.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
                    oa_url=dl_url,
                    language=infer_language(title, str(item.get("language") or "en")),
                    discovery_source=self.name,
                    citation_count=int(cited) if isinstance(cited, (int, float)) else None,
                    extra={"core_id": str(item.get("id") or "")},
                )
            )
        return out[:max_results]


class OpenAIRESource(BaseInternationalSource):
    name = "openaire"
    display_name = "OpenAIRE"
    base_url = "https://api.openaire.eu/search/researchProducts"
    api_key_env = "OPENAIRE_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        clean_doi = canonicalize_doi(query) if query.strip().lower().startswith(("10.", "http", "doi:")) else ""
        params: dict[str, Any] = {"page": 1, "size": max(1, min(int(max_results), 100))}
        if clean_doi:
            params["doi"] = clean_doi
        else:
            params["keywords"] = query.strip().replace("/", " ")
        headers: dict[str, str] = {"Accept": "application/xml,application/json,text/xml"}
        api_key = self.resolve_api_key()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        resp = self._request("GET", self.base_url, client=client, params=params, headers=headers)
        _response_or_raise(resp, self.name)
        text = (resp.text or "").strip()
        if not text:
            return []
        if text.startswith("{"):
            papers = self._parse_json(resp.json() or {})
        else:
            papers = self._parse_xml(text)
        if year_from:
            papers = [p for p in papers if p.year is None or p.year >= int(year_from)]
        return papers[:max_results]

    def _parse_xml(self, xml_text: str) -> list[CandidatePaper]:
        root = ET.fromstring(xml_text)
        results_boxes = _find_all_local(root, "results")
        if results_boxes:
            result_nodes = [
                child
                for box in results_boxes
                for child in box
                if _local_tag(child.tag).lower() == "result"
            ]
        else:
            result_nodes = [child for child in root if _local_tag(child.tag).lower() == "result"]
        if not result_nodes:
            result_nodes = _find_all_local(root, "oaf:result")

        out: list[CandidatePaper] = []
        for node in result_nodes:
            title = clean_text(_find_text_recursive(node, "title", "maintitle"))
            if not title:
                continue
            authors = _find_all_texts_recursive(node, "creator", "person")
            abstract = clean_text(_find_text_recursive(node, "description", "abstract"))
            pub_date = _find_text_recursive(node, "dateofacceptance", "publicationdate", "date")
            year = parse_year(pub_date)
            all_texts = [t for t in (el.strip() for el in node.itertext()) if t]
            doi = extract_doi_from_text(" ".join(all_texts))
            urls = [t for t in all_texts if t.startswith(("http://", "https://"))]
            pdf_url = next((u for u in urls if "pdf" in u.lower()), "")
            landing = urls[0] if urls else (f"https://doi.org/{doi}" if doi else "")
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    authors=authors[:20],
                    abstract=abstract,
                    year=year,
                    published_date=pub_date,
                    url=landing,
                    oa_url=pdf_url,
                    language=infer_language(title),
                    discovery_source=self.name,
                )
            )
        return out

    def _parse_json(self, payload: dict[str, Any]) -> list[CandidatePaper]:
        results = ((payload.get("response") or {}).get("results") or {}).get("result") or []
        if isinstance(results, dict):
            results = [results]
        out: list[CandidatePaper] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            meta = ((item.get("metadata") or {}).get("oaf:entity") or {}).get("oaf:result") or item
            title_obj = meta.get("title") or {}
            title = clean_text(title_obj.get("$") if isinstance(title_obj, dict) else str(title_obj or ""))
            if not title:
                continue
            doi = extract_doi_from_text(str(meta))
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    year=parse_year(str(meta.get("dateofacceptance") or "")),
                    url=f"https://doi.org/{doi}" if doi else "",
                    language=infer_language(title),
                    discovery_source=self.name,
                )
            )
        return out


def _find_text_recursive(node: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for el in node.iter():
        if _local_tag(el.tag).lower() in wanted:
            txt = "".join(el.itertext()).strip()
            if txt:
                return txt
    return ""


def _find_all_texts_recursive(node: ET.Element, *names: str) -> list[str]:
    wanted = {n.lower() for n in names}
    out: list[str] = []
    seen: set[str] = set()
    for el in node.iter():
        if _local_tag(el.tag).lower() in wanted:
            txt = clean_text("".join(el.itertext()))
            if txt and txt not in seen:
                seen.add(txt)
                out.append(txt)
    return out


class DBLPSource(BaseInternationalSource):
    name = "dblp"
    display_name = "DBLP"
    base_url = "https://dblp.org/search/publ/api"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params = {
            "q": query.strip(),
            "format": "json",
            "h": max(1, min(int(max_results), 100)),
            "c": 0,
        }
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        hits = (((resp.json() or {}).get("result") or {}).get("hits") or {}).get("hit") or []
        if isinstance(hits, dict):
            hits = [hits]
        out: list[CandidatePaper] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            info = hit.get("info") or {}
            title = clean_text(info.get("title")).rstrip(".")
            if not title:
                continue
            year = parse_year(info.get("year"))
            if year_from and year and year < int(year_from):
                continue
            doi = canonicalize_doi(info.get("doi"))
            authors_raw = (info.get("authors") or {}).get("author")
            if isinstance(authors_raw, (dict, str)):
                authors_raw = [authors_raw]
            authors = [
                clean_text(a.get("text") if isinstance(a, dict) else str(a))
                for a in (authors_raw or [])
                if (a.get("text") if isinstance(a, dict) else str(a))
            ]
            ee = info.get("ee")
            ee_url = ee[0] if isinstance(ee, list) and ee else (str(ee) if isinstance(ee, str) else "")
            url = str(info.get("url") or (f"https://doi.org/{doi}" if doi else ee_url)).strip()
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    authors=authors,
                    journal=clean_text(info.get("venue")),
                    year=year,
                    url=url,
                    language=infer_language(title),
                    discovery_source=self.name,
                    extra={"dblp_key": str(info.get("key") or ""), "ee": ee_url},
                )
            )
        return out[:max_results]


class USENIXSource(BaseInternationalSource):
    name = "usenix"
    display_name = "USENIX (via DBLP)"
    base_url = "https://dblp.org/search/publ/api"
    source_kind = "metadata_proxy"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        dblp = DBLPSource(self.config, timeout=self.timeout, mailto=self.mailto)
        raw = dblp.search(
            f"{query.strip()} USENIX",
            max_results=max(max_results * 4, 40),
            year_from=year_from,
            client=client,
        )
        out: list[CandidatePaper] = []
        for paper in raw:
            haystack = " ".join(
                [paper.title, paper.journal, paper.url, paper.doi, str(paper.extra)]
            ).lower()
            if any(term in haystack for term in _USENIX_TERMS):
                paper.discovery_source = self.name
                paper.document_type = "conference"
                out.append(paper)
                if len(out) >= max_results:
                    break
        return out


class IEEESource(BaseInternationalSource):
    name = "ieee"
    display_name = "IEEE Xplore"
    base_url = "https://ieeexploreapi.ieee.org/api/v1/search/articles"
    requires_api_key = True
    api_key_env = "IEEE_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise SourceConfigError("IEEE API key is required (set IEEE_API_KEY)")
        params: dict[str, Any] = {
            "apikey": api_key,
            "format": "json",
            "querytext": query.strip(),
            "max_records": max(1, min(int(max_results), 200)),
            "start_record": 1,
        }
        if year_from:
            params["start_year"] = int(year_from)
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        articles = (resp.json() or {}).get("articles") or []
        out: list[CandidatePaper] = []
        for art in articles:
            if not isinstance(art, dict):
                continue
            title = clean_text(art.get("title"))
            doi = canonicalize_doi(art.get("doi"))
            if not (title or doi):
                continue
            authors_obj = (art.get("authors") or {}).get("authors") or []
            authors = parse_authors_list(
                sorted(authors_obj, key=lambda a: a.get("author_order", 0) if isinstance(a, dict) else 0)
            )
            year = parse_year(art.get("publication_year") or art.get("publication_date"))
            cited = art.get("citing_paper_count")
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or doi,
                    authors=authors,
                    abstract=clean_text(art.get("abstract")),
                    journal=clean_text(art.get("publication_title")),
                    issn=str(art.get("issn") or "").strip(),
                    year=year,
                    published_date=str(art.get("publication_date") or "").strip(),
                    url=str(art.get("html_url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
                    oa_url=str(art.get("pdf_url") or "").strip(),
                    language=infer_language(title),
                    discovery_source=self.name,
                    citation_count=int(cited) if str(cited or "").isdigit() else None,
                    extra={"article_number": str(art.get("article_number") or "")},
                )
            )
        return out[:max_results]


class ScienceDirectSource(BaseInternationalSource):
    name = "sciencedirect"
    display_name = "ScienceDirect (Elsevier)"
    base_url = "https://api.elsevier.com/content/search/sciencedirect"
    requires_api_key = True
    api_key_env = "SCIENCEDIRECT_API_KEY"
    fallback_key_envs = ("ELSEVIER_API_KEY",)

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise SourceConfigError("ScienceDirect API key is required (set SCIENCEDIRECT_API_KEY or ELSEVIER_API_KEY)")
        body: dict[str, Any] = {
            "qs": query.strip(),
            "display": {"offset": 0, "show": max(1, min(int(max_results), 100)), "sortBy": "relevance"},
        }
        if year_from:
            body["date"] = f"{int(year_from)}-{datetime.now(UTC).year + 1}"
        headers = {"X-ELS-APIKey": api_key, "Content-Type": "application/json", "Accept": "application/json"}
        resp = self._request("PUT", self.base_url, client=client, headers=headers, json=body)
        _response_or_raise(resp, self.name)
        data = resp.json() or {}
        results = data.get("results")
        if isinstance(results, list):
            return [p for r in results if (p := self._parse_put_item(r)) is not None][:max_results]
        entries = (data.get("search-results") or {}).get("entry") or []
        return [p for e in entries if (p := self._parse_opensearch_entry(e)) is not None][:max_results]

    def _parse_put_item(self, item: dict[str, Any]) -> CandidatePaper | None:
        title = clean_text(item.get("title"))
        doi = canonicalize_doi(item.get("doi"))
        if not (title or doi):
            return None
        pub_date = str(item.get("publicationDate") or "").strip()
        authors = parse_authors_list(
            sorted(item.get("authors") or [], key=lambda a: a.get("order", 999) if isinstance(a, dict) else 999)
        )
        return CandidatePaper(
            doi=doi,
            title=title or doi,
            authors=authors,
            journal=clean_text(item.get("sourceTitle")),
            year=parse_year(pub_date),
            published_date=pub_date,
            url=str(item.get("uri") or (f"https://doi.org/{doi}" if doi else "")).strip(),
            language=infer_language(title),
            discovery_source=self.name,
            extra={"pii": str(item.get("pii") or ""), "open_access": bool(item.get("openAccess"))},
        )

    def _parse_opensearch_entry(self, entry: dict[str, Any]) -> CandidatePaper | None:
        title = clean_text(entry.get("dc:title"))
        doi = canonicalize_doi(entry.get("prism:doi"))
        if not (title or doi):
            return None
        cover_date = str(entry.get("prism:coverDate") or "").strip()
        return CandidatePaper(
            doi=doi,
            title=title or doi,
            authors=parse_authors_list(entry.get("dc:creator") or ""),
            abstract=clean_text(entry.get("dc:description")),
            journal=clean_text(entry.get("prism:publicationName")),
            year=parse_year(cover_date),
            published_date=cover_date,
            url=str(entry.get("prism:url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
            language=infer_language(title),
            discovery_source=self.name,
            extra={"pii": str(entry.get("pii") or "")},
        )


class ScopusSource(BaseInternationalSource):
    name = "scopus"
    display_name = "Scopus (Elsevier)"
    base_url = "https://api.elsevier.com/content/search/scopus"
    requires_api_key = True
    api_key_env = "SCOPUS_API_KEY"
    fallback_key_envs = ("SCOPUS_SEARCH_API_KEY", "ELSEVIER_API_KEY")

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise SourceConfigError("Scopus API key is required (set SCOPUS_API_KEY or ELSEVIER_API_KEY)")
        scopus_query = f"TITLE-ABS-KEY({query.strip()})"
        if year_from:
            scopus_query += f" AND PUBYEAR > {int(year_from) - 1}"
        params = {
            "query": scopus_query,
            "count": max(1, min(int(max_results), 25)),
            "start": 0,
        }
        headers = {"X-ELS-APIKey": api_key, "Accept": "application/json"}
        resp = self._request("GET", self.base_url, client=client, params=params, headers=headers)
        _response_or_raise(resp, self.name)
        entries = ((resp.json() or {}).get("search-results") or {}).get("entry") or []
        out: list[CandidatePaper] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            title = clean_text(entry.get("dc:title"))
            doi = canonicalize_doi(entry.get("prism:doi"))
            if not (title or doi):
                continue
            authors: list[str] = []
            if isinstance(entry.get("author"), list):
                authors = [clean_text(a.get("authname")) for a in entry["author"] if isinstance(a, dict) and a.get("authname")]
            elif entry.get("dc:creator"):
                authors = parse_authors_list(entry.get("dc:creator"))
            cover_date = str(entry.get("prism:coverDate") or "").strip()
            cited = entry.get("citedby-count")
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or doi,
                    authors=authors,
                    journal=clean_text(entry.get("prism:publicationName")),
                    issn=str(entry.get("prism:issn") or entry.get("prism:eIssn") or "").strip(),
                    year=parse_year(cover_date),
                    published_date=cover_date,
                    url=str(entry.get("prism:url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
                    language=infer_language(title),
                    discovery_source=self.name,
                    citation_count=int(cited) if str(cited or "").isdigit() else None,
                    extra={
                        "eid": str(entry.get("eid") or ""),
                        "scopus_id": str(entry.get("dc:identifier") or ""),
                        "open_access": entry.get("openaccess") == "1" or entry.get("openaccessFlag") is True,
                    },
                )
            )
        return out[:max_results]


class SpringerSource(BaseInternationalSource):
    name = "springer"
    display_name = "Springer Nature"
    base_url = "https://api.springernature.com/meta/v2/json"
    requires_api_key = True
    api_key_env = "SPRINGER_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise SourceConfigError("Springer API key is required (set SPRINGER_API_KEY)")
        q = query.strip()
        if year_from:
            q = f"{q} year:{int(year_from)} TO *"
        params = {
            "q": q,
            "api_key": api_key,
            "s": 1,
            "p": max(1, min(int(max_results), 100)),
        }
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        data = resp.json() or {}
        records = data.get("records") or []
        out: list[CandidatePaper] = []
        for rec in records:
            if not isinstance(rec, dict):
                continue
            title = clean_text(rec.get("title"))
            doi = canonicalize_doi(rec.get("doi"))
            if not (title or doi):
                continue
            urls = rec.get("url") or []
            html_url = ""
            pdf_url = ""
            if isinstance(urls, list):
                for u in urls:
                    if not isinstance(u, dict):
                        continue
                    fmt = str(u.get("format") or "").lower()
                    val = str(u.get("value") or "").strip()
                    if fmt == "pdf" and not pdf_url:
                        pdf_url = val
                    elif not html_url:
                        html_url = val
            is_oa = str(rec.get("openaccess") or "").lower() == "true"
            pub_date = str(rec.get("publicationDate") or "").strip()
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or doi,
                    authors=parse_authors_list(rec.get("creators") or []),
                    abstract=strip_html_tags(rec.get("abstract")),
                    journal=clean_text(rec.get("publicationName")),
                    issn=str(rec.get("issn") or "").strip(),
                    year=parse_year(pub_date),
                    published_date=pub_date,
                    url=html_url or (f"https://doi.org/{doi}" if doi else ""),
                    oa_url=pdf_url if is_oa else "",
                    language=infer_language(title, str(rec.get("language") or "en")),
                    discovery_source=self.name,
                    extra={"open_access": is_oa},
                )
            )
        return out[:max_results]


class WoSSource(BaseInternationalSource):
    name = "wos"
    display_name = "Web of Science"
    base_url = "https://api.clarivate.com/apis/wos-starter/v2/documents"
    requires_api_key = True
    api_key_env = "WOS_API_KEY"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        api_key = self.resolve_api_key()
        if not api_key:
            raise SourceConfigError("Web of Science API key is required (set WOS_API_KEY)")
        q = query.strip()
        if not re.search(r"\b(?:TS|TI|AU|SO|PY|DO|UT)=", q, re.IGNORECASE):
            q = f"TS=({q})"
        if year_from:
            q = f"{q} AND PY=({int(year_from)}-2100)"
        params = {
            "q": q,
            "db": str(kwargs.get("db") or "WOS"),
            "limit": max(1, min(int(max_results), 100)),
            "page": 1,
        }
        headers = {"X-ApiKey": api_key, "Accept": "application/json"}
        resp = self._request("GET", self.base_url, client=client, params=params, headers=headers)
        _response_or_raise(resp, self.name)
        hits = (resp.json() or {}).get("hits") or []
        out: list[CandidatePaper] = []
        for rec in hits:
            if not isinstance(rec, dict):
                continue
            title = clean_text(rec.get("title"))
            uid = str(rec.get("uid") or "").strip()
            doi = canonicalize_doi((rec.get("identifiers") or {}).get("doi"))
            if not (title or doi or uid):
                continue
            source_obj = rec.get("source") or {}
            authors = parse_authors_list(((rec.get("names") or {}).get("authors")) or [])
            citations = rec.get("citations") or []
            cited = None
            if citations and isinstance(citations[0], dict):
                cited = citations[0].get("citingArticlesCount")
                if cited is None:
                    cited = citations[0].get("count")
            year = parse_year(source_obj.get("publishYear"))
            wos_url = f"https://www.webofscience.com/wos/woscc/full-record/{uid}" if uid else ""
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title or doi or uid,
                    authors=authors,
                    abstract=clean_text(rec.get("abstract")),
                    journal=clean_text(source_obj.get("sourceTitle")),
                    year=year,
                    url=wos_url or (f"https://doi.org/{doi}" if doi else ""),
                    language=infer_language(title),
                    discovery_source=self.name,
                    citation_count=int(cited) if isinstance(cited, (int, float)) else None,
                    extra={"wos_uid": uid},
                )
            )
        return out[:max_results]


class UnpaywallSource(BaseInternationalSource):
    name = "unpaywall"
    display_name = "Unpaywall"
    base_url = "https://api.unpaywall.org/v2"
    requires_api_key = True
    api_key_env = "UNPAYWALL_EMAIL"
    fallback_key_envs = ("PAPERPIPE_EMAIL", "PAPER_SEARCH_UNPAYWALL_EMAIL")

    def resolve_api_key(self) -> str:
        if self._api_key:
            return self._api_key
        if self.config and self.config.unpaywall_email:
            return self.config.unpaywall_email.strip()
        return super().resolve_api_key()

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        email = self.resolve_api_key()
        if not email:
            raise SourceConfigError("Unpaywall requires an email address (set PAPERPIPE_EMAIL or UNPAYWALL_EMAIL)")
        clean_doi = canonicalize_doi(query) if query.strip().lower().startswith(("10.", "http", "doi:")) else ""
        if clean_doi:
            paper = self.get_by_doi(clean_doi, client=client)
            return [paper] if paper is not None else []
        resp = self._request(
            "GET",
            f"{self.base_url}/search",
            client=client,
            params={"query": query.strip(), "email": email},
        )
        _response_or_raise(resp, self.name)
        results = (resp.json() or {}).get("results") or []
        out: list[CandidatePaper] = []
        for entry in results:
            rec = entry.get("response") if isinstance(entry, dict) and "response" in entry else entry
            if not isinstance(rec, dict):
                continue
            parsed = self._parse_record(rec)
            if parsed is not None:
                if year_from and parsed.year and parsed.year < int(year_from):
                    continue
                out.append(parsed)
        return out[:max_results]

    def get_by_doi(
        self,
        doi: str,
        *,
        client: httpx.Client | None = None,
    ) -> CandidatePaper | None:
        email = self.resolve_api_key()
        if not email:
            raise SourceConfigError("Unpaywall requires an email address")
        clean_doi = canonicalize_doi(doi)
        if not clean_doi:
            return None
        resp = self._request(
            "GET",
            f"{self.base_url}/{quote(clean_doi, safe='')}",
            client=client,
            params={"email": email},
        )
        if resp.status_code in (404, 422):
            return None
        _response_or_raise(resp, self.name)
        return self._parse_record(resp.json() or {})

    def _parse_record(self, rec: dict[str, Any]) -> CandidatePaper | None:
        doi = canonicalize_doi(rec.get("doi"))
        title = clean_text(rec.get("title"))
        if not (doi or title):
            return None
        best = rec.get("best_oa_location") or {}
        oa_locations = rec.get("oa_locations") or []
        pdf_url = str(best.get("url_for_pdf") or "").strip()
        if not pdf_url:
            for loc in oa_locations:
                if isinstance(loc, dict) and loc.get("url_for_pdf"):
                    pdf_url = str(loc["url_for_pdf"]).strip()
                    break
        pub_date = str(rec.get("published_date") or "").strip()
        return CandidatePaper(
            doi=doi,
            title=title or doi,
            authors=parse_authors_list(rec.get("z_authors") or []),
            journal=clean_text(rec.get("journal_name")),
            year=parse_year(rec.get("year") or pub_date),
            published_date=pub_date,
            url=str(best.get("url") or rec.get("doi_url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
            oa_url=pdf_url,
            language=infer_language(title),
            discovery_source=self.name,
            extra={
                "is_oa": bool(rec.get("is_oa")),
                "oa_status": str(rec.get("oa_status") or ""),
                "version": str(best.get("version") or ""),
                "host_type": str(best.get("host_type") or ""),
                "oa_locations": oa_locations,
            },
        )


class OpenReviewSource(BaseInternationalSource):
    name = "openreview"
    display_name = "OpenReview"
    base_url = "https://api.openreview.net/notes/search"

    @staticmethod
    def _unwrap_value(content: dict[str, Any], key: str) -> Any:
        val = content.get(key)
        if isinstance(val, dict) and "value" in val:
            return val["value"]
        return val

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params = {"term": query.strip(), "limit": max(1, min(int(max_results), 100))}
        resp = self._request("GET", self.base_url, client=client, params=params)
        _response_or_raise(resp, self.name)
        notes = (resp.json() or {}).get("notes") or []
        out: list[CandidatePaper] = []
        for note in notes:
            if not isinstance(note, dict):
                continue
            content = note.get("content") or {}
            title = clean_text(str(self._unwrap_value(content, "title") or ""))
            if not title:
                continue
            authors_val = self._unwrap_value(content, "authors") or []
            authors = parse_authors_list(authors_val)
            abstract = clean_text(str(self._unwrap_value(content, "abstract") or ""))
            venue = clean_text(
                str(self._unwrap_value(content, "venue") or self._unwrap_value(content, "venueid") or "")
            )
            pdf_raw = str(self._unwrap_value(content, "pdf") or "").strip()
            pdf_url = (
                pdf_raw
                if pdf_raw.startswith(("http://", "https://"))
                else (f"https://openreview.net{pdf_raw if pdf_raw.startswith('/') else '/' + pdf_raw}" if pdf_raw else "")
            )
            html_val = str(self._unwrap_value(content, "html") or "")
            doi = extract_doi_from_text(str(self._unwrap_value(content, "doi") or "") + " " + html_val)
            ts = note.get("pdate") or note.get("cdate") or note.get("tcdate") or note.get("tmdate")
            year: int | None = None
            pub_date = ""
            if isinstance(ts, (int, float)) and ts > 0:
                dt = datetime.fromtimestamp(ts / 1000.0 if ts > 1e11 else ts, tz=UTC)
                year = dt.year
                pub_date = dt.date().isoformat()
            if year_from and year and year < int(year_from):
                continue
            forum_id = str(note.get("forum") or note.get("id") or "").strip()
            out.append(
                CandidatePaper(
                    doi=doi,
                    title=title,
                    authors=authors,
                    abstract=abstract,
                    journal=venue,
                    year=year,
                    published_date=pub_date,
                    url=f"https://openreview.net/forum?id={forum_id}" if forum_id else html_val,
                    oa_url=pdf_url,
                    language=infer_language(title),
                    discovery_source=self.name,
                    document_type="conference",
                    extra={"forum": forum_id},
                )
            )
        return out[:max_results]


class IACRSource(BaseInternationalSource):
    name = "iacr"
    display_name = "IACR ePrint Archive"
    base_url = "https://eprint.iacr.org/search"
    source_kind = "html"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        resp = self._request(
            "GET",
            self.base_url,
            client=client,
            params={"q": query.strip()},
            headers={"Accept": "text/html,application/xhtml+xml"},
        )
        _response_or_raise(resp, self.name)
        soup = BeautifulSoup(resp.text, "html.parser")
        out: list[CandidatePaper] = []
        for box in soup.select(".mb-4"):
            paper_link = box.select_one(".paperlink")
            if paper_link is None:
                continue
            paper_id = clean_text(paper_link.get_text())
            href = str(paper_link.get("href") or "").strip()
            paper_url = urljoin("https://eprint.iacr.org/", href) if href else ""
            pdf_link = box.select_one('a[href$=".pdf"]')
            pdf_url = urljoin("https://eprint.iacr.org/", str(pdf_link.get("href") or "")) if pdf_link else ""

            content = box.select_one(".ms-md-4") or box
            title_el = content.select_one("strong")
            title = clean_text(title_el.get_text() if title_el else "")
            if not title:
                continue
            authors_el = content.select_one("span.fst-italic")
            authors = parse_authors_list(authors_el.get_text() if authors_el else "")
            abs_el = content.select_one("p.search-abstract")
            abstract = clean_text(abs_el.get_text() if abs_el else "")
            date_el = box.select_one("small.ms-auto")
            date_text = clean_text(date_el.get_text().replace("Last updated:", "")) if date_el else ""
            year = parse_year(date_text) or parse_year(paper_id)
            if year_from and year and year < int(year_from):
                continue
            out.append(
                CandidatePaper(
                    title=title,
                    authors=authors,
                    abstract=abstract,
                    journal="IACR Cryptology ePrint Archive",
                    year=year,
                    published_date=date_text,
                    url=paper_url,
                    oa_url=pdf_url or (f"https://eprint.iacr.org/{paper_id}.pdf" if paper_id else ""),
                    language=infer_language(title),
                    discovery_source=self.name,
                    extra={"iacr_id": paper_id},
                )
            )
            if len(out) >= max_results:
                break
        return out


class GoogleScholarSource(BaseInternationalSource):
    name = "google_scholar"
    display_name = "Google Scholar"
    base_url = "https://scholar.google.com/scholar"
    source_kind = "html"

    def search(
        self,
        query: str,
        *,
        max_results: int = 10,
        year_from: int | None = None,
        client: httpx.Client | None = None,
        **kwargs: Any,
    ) -> list[CandidatePaper]:
        params: dict[str, Any] = {
            "q": query.strip(),
            "start": int(kwargs.get("start") or 0),
            "num": max(1, min(int(max_results), 20)),
            "hl": str(kwargs.get("language") or "en"),
            "as_sdt": "0,5",
            "as_vis": "1",
        }
        if year_from:
            params["as_ylo"] = int(year_from)
        resp = self._request(
            "GET",
            self.base_url,
            client=client,
            params=params,
            headers={"Accept": "text/html,application/xhtml+xml"},
        )
        body = resp.text or ""
        if self._is_challenge_page(body, str(resp.url)):
            raise SourceBlockedError(
                "Google Scholar returned an anti-bot challenge; stopping without bypass."
            )
        _response_or_raise(resp, self.name)
        soup = BeautifulSoup(body, "html.parser")
        containers = soup.select(".gs_r.gs_or.gs_scl") or soup.select(".gs_ri")
        out: list[CandidatePaper] = []
        for item in containers:
            content = item.select_one("div.gs_ri") or item
            title_el = content.select_one("h3.gs_rt")
            if title_el is None:
                continue
            raw_title_text = clean_text(title_el.get_text())
            if "[BOOK]" in raw_title_text or "[B]" in raw_title_text:
                continue
            title = re.sub(r"^\s*\[(?:PDF|HTML|BOOK|B)\]\s*", "", raw_title_text, flags=re.I).strip()
            link_el = title_el.select_one("a")
            url = urljoin("https://scholar.google.com", str(link_el.get("href") or "")) if link_el else ""
            if not title or "books.google.com" in url:
                continue

            info_el = content.select_one("div.gs_a")
            info_text = clean_text(info_el.get_text() if info_el else "")
            parts = info_text.split(" - ")
            authors = parse_authors_list(parts[0]) if parts else []
            journal = parts[1].split(",")[0].strip() if len(parts) > 1 else ""
            year = parse_year(info_text)

            abs_el = content.select_one("div.gs_rs, div.gs_rs_w")
            abstract = clean_text(abs_el.get_text() if abs_el else "")

            cited_count: int | None = None
            for a in item.select("div.gs_fl a"):
                txt = a.get_text()
                m = re.search(r"Cited by ([\d,]+)", txt, re.I)
                if m:
                    cited_count = int(m.group(1).replace(",", ""))
                    break

            pdf_el = item.select_one("div.gs_or_ggsm a")
            oa_url = urljoin("https://scholar.google.com", str(pdf_el.get("href") or "")) if pdf_el else ""

            out.append(
                CandidatePaper(
                    doi=extract_doi_from_text(url + " " + abstract),
                    title=title,
                    authors=authors,
                    abstract=abstract,
                    journal=journal,
                    year=year,
                    url=url,
                    oa_url=oa_url,
                    language=infer_language(title),
                    discovery_source=self.name,
                    citation_count=cited_count,
                )
            )
            if len(out) >= max_results:
                break
        return out

    @staticmethod
    def _is_challenge_page(body: str, response_url: str) -> bool:
        if "/sorry/" in response_url.lower():
            return True
        return any(pat.search(body) for pat in _SCHOLAR_CHALLENGE_PATTERNS)


ALL_INTERNATIONAL_SOURCE_CLASSES: tuple[type[BaseInternationalSource], ...] = (
    OpenAlexSource,
    ArxivSource,
    CrossrefSource,
    SemanticScholarSource,
    PubMedSource,
    EuropePMCSource,
    PMCSource,
    BioRxivSource,
    MedRxivSource,
    CORESource,
    OpenAIRESource,
    DBLPSource,
    ACMSource,
    IEEESource,
    ScienceDirectSource,
    ScopusSource,
    SpringerSource,
    WoSSource,
    UnpaywallSource,
    OpenReviewSource,
    USENIXSource,
    IACRSource,
    GoogleScholarSource,
)

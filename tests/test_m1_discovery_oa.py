"""Offline falsifiable tests for M1: 23 international sources, RSS boolean tracking, and 22-source legal OA racing."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import feedparser
import httpx
import pymupdf
import pytest

from paperpipe.core.config import load_config
from paperpipe.core.models import CandidatePaper
from paperpipe.discovery.international import (
    ALL_INTERNATIONAL_SOURCE_CLASSES,
    BaseInternationalSource,
    InternationalDiscoveryRegistry,
    SourceBlockedError,
    SourceConfigError,
    merge_candidates,
    reconstruct_openalex_abstract,
)
from paperpipe.discovery.rss import (
    JOURNAL_ABBR_MAP,
    BooleanExpression,
    RSSMonitor,
    clean_rss_title,
    evaluate_boolean_filter,
    get_journal_abbr,
    remove_illegal_xml_chars,
    render_daily_digest_html,
    render_daily_digest_markdown,
    render_filtered_rss_xml,
)
from paperpipe.download.oa import (
    LEGAL_OA_SOURCES,
    MIN_VALID_PDF_BYTES,
    OARacingEngine,
    PDFCandidate,
    check_pdf_bytes,
    deduplicate_pdf_files,
    is_valid_pdf_file,
    pick_best_pdf,
    validate_pdf_bytes,
)


def _make_real_pdf_bytes(text: str = "Sugarcane Yield Mapping", pages: int = 1, pad_lines: int = 120) -> bytes:
    """Create a genuine readable PDF >= MIN_VALID_PDF_BYTES using PyMuPDF."""
    doc = pymupdf.open()
    for p in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"{text} — Page {p + 1}")
        for idx in range(pad_lines):
            y = 100 + (idx % 35) * 18
            page.insert_text((72, y), f"Experimental measurement row {idx}: biomass={idx * 1.25:.2f}")
    data = doc.tobytes()
    doc.close()
    assert len(data) >= MIN_VALID_PDF_BYTES
    return data


# ---------------------------------------------------------------------------
# 1. International Discovery (23 sources + merge_candidates + OpenAlex abstract)
# ---------------------------------------------------------------------------


def test_registry_has_all_23_international_sources() -> None:
    expected = {
        "openalex",
        "arxiv",
        "crossref",
        "semantic_scholar",
        "pubmed",
        "europepmc",
        "pmc",
        "biorxiv",
        "medrxiv",
        "core",
        "openaire",
        "dblp",
        "acm",
        "ieee",
        "sciencedirect",
        "scopus",
        "springer",
        "wos",
        "unpaywall",
        "openreview",
        "usenix",
        "iacr",
        "google_scholar",
    }
    reg = InternationalDiscoveryRegistry()
    registered = set(reg.list_sources())
    assert len(reg.list_sources()) == 23
    assert len(ALL_INTERNATIONAL_SOURCE_CLASSES) == 23
    assert registered == expected
    for name in expected:
        src = reg.get(name)
        assert isinstance(src, BaseInternationalSource)
        assert src.name == name

    # Alias resolution
    assert reg.get("semantic").name == "semantic_scholar"
    assert reg.get("webofscience").name == "wos"
    assert reg.get("scholar").name == "google_scholar"


def test_reconstruct_openalex_abstract() -> None:
    idx = {"yield": [2], "Sugarcane": [0], "mapping": [1], "via": [3], "UAV": [4]}
    assert reconstruct_openalex_abstract(idx) == "Sugarcane mapping yield via UAV"
    assert reconstruct_openalex_abstract(None) == ""
    assert reconstruct_openalex_abstract({}) == ""


def test_merge_candidates_v1_semantics_and_cross_source_enrichment() -> None:
    c1 = CandidatePaper(
        doi="https://doi.org/10.1016/J.COMPAG.2025.100001",
        title="Sugarcane Yield Prediction via UAV",
        abstract="Short abstract.",
        discovery_source="crossref",
    )
    c2 = CandidatePaper(
        doi="10.1016/j.compag.2025.100001",
        title="Sugarcane Yield Prediction via UAV",
        abstract="Much longer and more informative abstract reconstructed from OpenAlex inverted index.",
        journal="Computers and Electronics in Agriculture",
        year=2025,
        authors=["Alice Zhang", "Bob Li"],
        oa_url="https://repo.example.org/sugarcane.pdf",
        discovery_source="openalex",
    )
    c3 = CandidatePaper(
        doi="",
        title="Sugarcane Yield Prediction via UAV",
        abstract="Brief snippet",
        citation_count=42,
        discovery_source="google_scholar",
    )
    # Different DOI with same short generic title must NOT merge
    c4 = CandidatePaper(doi="10.1000/erratum-1", title="Erratum", discovery_source="crossref")
    c5 = CandidatePaper(doi="10.1000/erratum-2", title="Erratum", discovery_source="openalex")

    merged = merge_candidates([c1, c2, c3, c4, c5])
    assert len(merged) == 3

    lead = merged[0]
    assert "Much longer" in lead.abstract
    assert lead.oa_url == "https://repo.example.org/sugarcane.pdf"
    assert lead.journal == "Computers and Electronics in Agriculture"
    assert lead.year == 2025
    assert lead.authors == ["Alice Zhang", "Bob Li"]
    assert lead.citation_count == 42
    assert lead.discovery_source == "crossref,openalex,google_scholar"


def test_all_23_international_sources_offline_mock_parsing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host or ""
        path = request.url.path
        qs = parse_qs(request.url.query.decode("utf-8"))

        if host == "api.openalex.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "https://openalex.org/W1",
                            "title": "OpenAlex Sugarcane Paper",
                            "doi": "https://doi.org/10.1000/oa1",
                            "publication_year": 2025,
                            "publication_date": "2025-03-01",
                            "cited_by_count": 12,
                            "abstract_inverted_index": {"Remote": [0], "sensing": [1], "of": [2], "crops": [3]},
                            "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                            "primary_location": {
                                "landing_page_url": "https://example.org/oa1",
                                "pdf_url": "https://example.org/oa1.pdf",
                                "source": {"display_name": "Remote Sensing", "issn_l": "2072-4292"},
                            },
                            "open_access": {"is_oa": True, "oa_url": "https://example.org/oa1.pdf"},
                        }
                    ]
                },
            )
        if host == "export.arxiv.org":
            xml = """<?xml version="1.0" encoding="UTF-8"?>
            <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
              <entry>
                <id>http://arxiv.org/abs/2501.01234v2</id>
                <published>2025-01-15T00:00:00Z</published>
                <title>arXiv Canopy Height Transformer</title>
                <summary>Transformer abstract for crop monitoring.</summary>
                <author><name>Grace Hopper</name></author>
                <arxiv:doi>10.1000/arxiv-pub</arxiv:doi>
                <arxiv:journal_ref>ISPRS 2025</arxiv:journal_ref>
                <link title="pdf" href="https://arxiv.org/pdf/2501.01234v2" type="application/pdf"/>
              </entry>
            </feed>"""
            return httpx.Response(200, text=xml, headers={"Content-Type": "application/atom+xml"})
        if host == "api.crossref.org":
            is_acm = "prefix:10.1145" in (qs.get("filter") or [""])[0]
            doi = "10.1145/3600001" if is_acm else "10.1000/cr1"
            return httpx.Response(
                200,
                json={
                    "message": {
                        "items": [
                            {
                                "DOI": doi,
                                "title": ["ACM Crossref Paper" if is_acm else "Crossref Paper"],
                                "author": [{"given": "Alan", "family": "Turing"}],
                                "abstract": "<jats:p>Clean <b>abstract</b></jats:p>",
                                "container-title": ["ACM Trans." if is_acm else "Crossref J."],
                                "published-print": {"date-parts": [[2025, 4, 1]]},
                                "is-referenced-by-count": 7,
                                "license": [{"URL": "https://creativecommons.org/licenses/by/4.0/"}],
                                "link": [{"URL": "https://example.org/cr1.pdf", "content-type": "application/pdf"}],
                            }
                        ]
                    }
                },
            )
        if host == "api.semanticscholar.org":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "paperId": "s2-1",
                            "title": "Semantic Scholar Crop AI",
                            "abstract": "S2 abstract",
                            "year": 2025,
                            "citationCount": 19,
                            "isOpenAccess": True,
                            "openAccessPdf": {"url": "https://arxiv.org/abs/2502.00001"},
                            "journal": {"name": "Nature Plants"},
                            "authors": [{"name": "Linus Torvalds"}],
                            "externalIds": {"DOI": "10.1000/s2", "ArXiv": "2502.00001"},
                        }
                    ]
                },
            )
        if host == "eutils.ncbi.nlm.nih.gov":
            db = (qs.get("db") or [""])[0]
            if path.endswith("esearch.fcgi"):
                if db == "pubmed":
                    return httpx.Response(
                        200,
                        text="<eSearchResult><IdList><Id>12345678</Id></IdList></eSearchResult>",
                    )
                return httpx.Response(200, json={"esearchresult": {"idlist": ["998877"]}})
            if path.endswith("efetch.fcgi"):
                xml = """<PubmedArticleSet><PubmedArticle>
                  <MedlineCitation>
                    <PMID>12345678</PMID>
                    <Article>
                      <Journal><ISSN>0001-0002</ISSN><JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue><Title>Plant Biology</Title></Journal>
                      <ArticleTitle>PubMed Plant Stress Study</ArticleTitle>
                      <Abstract><AbstractText>PubMed abstract text.</AbstractText></Abstract>
                      <AuthorList><Author><LastName>Mendel</LastName><ForeName>Gregor</ForeName></Author></AuthorList>
                    </Article>
                  </MedlineCitation>
                  <PubmedData><ArticleIdList>
                    <ArticleId IdType="doi">10.1000/pm1</ArticleId>
                    <ArticleId IdType="pmc">PMC7654321</ArticleId>
                  </ArticleIdList></PubmedData>
                </PubmedArticle></PubmedArticleSet>"""
                return httpx.Response(200, text=xml)
            if path.endswith("esummary.fcgi"):
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "998877": {
                                "uid": "998877",
                                "title": "PMC Full Text Study",
                                "fulljournalname": "BMC Plant Biology",
                                "pubdate": "2025 Feb",
                                "authors": [{"name": "Zhang W"}],
                                "articleids": [
                                    {"idtype": "doi", "value": "10.1186/pmc-1"},
                                    {"idtype": "pmcid", "value": "PMC998877"},
                                ],
                            }
                        }
                    },
                )
        if host == "www.ebi.ac.uk":
            return httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [
                            {
                                "id": "PMC112233",
                                "title": "EuropePMC OA Paper",
                                "abstractText": "EuropePMC abstract.",
                                "doi": "10.1000/epmc1",
                                "pubYear": "2025",
                                "journalTitle": "Plant Methods",
                                "citedByCount": 5,
                                "isOpenAccess": "Y",
                                "pmcid": "PMC112233",
                                "authorList": {"author": [{"fullName": "Jane Doe"}]},
                                "fullTextUrlList": {
                                    "fullTextUrl": [
                                        {"documentStyle": "pdf", "url": "https://europepmc.org/articles/PMC112233/pdf"}
                                    ]
                                },
                            }
                        ]
                    }
                },
            )
        if host == "api.biorxiv.org":
            server = "medrxiv" if "/medrxiv/" in path else "biorxiv"
            return httpx.Response(
                200,
                json={
                    "messages": [{"status": "ok", "total": "1"}],
                    "collection": [
                        {
                            "doi": f"10.1101/2025.01.{server}",
                            "title": f"{server} Sugarcane Genomics",
                            "authors": "Author A; Author B",
                            "date": "2025-02-01",
                            "version": "2",
                            "category": "plant biology",
                            "abstract": "Preprint sugarcane genomics study.",
                        }
                    ],
                },
            )
        if host == "api.core.ac.uk":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 42,
                            "title": "CORE Repository Study",
                            "doi": "10.1000/core1",
                            "authors": [{"name": "Core Author"}],
                            "abstract": "CORE repo abstract",
                            "yearPublished": 2025,
                            "downloadUrl": "https://core.ac.uk/download/pdf/42.pdf",
                        }
                    ]
                },
            )
        if host == "api.openaire.eu":
            xml = """<response><results><result>
              <metadata><oaf:entity xmlns:oaf="http://namespace.openaire.eu/oaf"><oaf:result>
                <title>OpenAIRE Crop Study</title>
                <creator>OpenAIRE Author</creator>
                <description>OpenAIRE abstract</description>
                <dateofacceptance>2025-01-10</dateofacceptance>
                <pid>10.1000/openaire1</pid>
                <url>https://repo.eu/openaire1.pdf</url>
              </oaf:result></oaf:entity></metadata>
            </result></results></response>"""
            return httpx.Response(200, text=xml)
        if host == "dblp.org":
            q_val = (qs.get("q") or [""])[0]
            is_usenix = "USENIX" in q_val
            return httpx.Response(
                200,
                json={
                    "result": {
                        "hits": {
                            "hit": [
                                {
                                    "info": {
                                        "title": "USENIX ATC Systems Paper" if is_usenix else "DBLP Vision Paper",
                                        "authors": {"author": [{"text": "Systems Researcher"}]},
                                        "venue": "USENIX Annual Technical Conference" if is_usenix else "CVPR",
                                        "year": "2025",
                                        "doi": "10.1000/usenix1" if is_usenix else "10.1000/dblp1",
                                        "url": "https://www.usenix.org/conference/atc25" if is_usenix else "https://dblp.org/rec/1",
                                    }
                                }
                            ]
                        }
                    }
                },
            )
        if host == "ieeexploreapi.ieee.org":
            return httpx.Response(
                200,
                json={
                    "articles": [
                        {
                            "article_number": "1001",
                            "title": "IEEE Hyperspectral Sugarcane",
                            "doi": "10.1109/TGRS.2025.1",
                            "publication_title": "IEEE TGRS",
                            "publication_year": 2025,
                            "abstract": "IEEE abstract.",
                            "html_url": "https://ieeexplore.ieee.org/document/1001",
                            "pdf_url": "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?arnumber=1001",
                            "citing_paper_count": 8,
                            "authors": {"authors": [{"full_name": "IEEE Author", "author_order": 1}]},
                        }
                    ]
                },
            )
        if host == "api.elsevier.com":
            if "sciencedirect" in path:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "pii": "S016816992500001",
                                "title": "ScienceDirect Precision Ag",
                                "doi": "10.1016/j.compag.2025.1",
                                "sourceTitle": "Computers and Electronics in Agriculture",
                                "publicationDate": "2025-05-01",
                                "uri": "https://www.sciencedirect.com/science/article/pii/S016816992500001",
                                "authors": [{"name": "SD Author", "order": 1}],
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "search-results": {
                        "entry": [
                            {
                                "dc:identifier": "SCOPUS_ID:1",
                                "eid": "2-s2.0-1",
                                "dc:title": "Scopus Precision Ag",
                                "dc:creator": "Scopus Author",
                                "prism:doi": "10.1016/j.scopus.2025.1",
                                "prism:publicationName": "Field Crops Research",
                                "prism:coverDate": "2025-02-15",
                                "citedby-count": "15",
                            }
                        ]
                    }
                },
            )
        if host == "api.springernature.com":
            return httpx.Response(
                200,
                json={
                    "records": [
                        {
                            "title": "Springer Agronomy Paper",
                            "doi": "10.1007/s11119-025-0001",
                            "publicationName": "Precision Agriculture",
                            "publicationDate": "2025-01-20",
                            "abstract": "Springer abstract.",
                            "openaccess": "true",
                            "creators": [{"creator": "Springer Author"}],
                            "url": [{"format": "pdf", "value": "https://link.springer.com/content/pdf/10.1007/s11119-025-0001.pdf"}],
                        }
                    ]
                },
            )
        if host == "api.clarivate.com":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "uid": "WOS:000123456",
                            "title": "WoS Sugarcane Canopy Study",
                            "abstract": "WoS abstract.",
                            "source": {"sourceTitle": "Agronomy Journal", "publishYear": 2025},
                            "names": {"authors": [{"displayName": "WoS Author"}]},
                            "identifiers": {"doi": "10.2134/wos2025"},
                            "citations": [{"citingArticlesCount": 11}],
                        }
                    ]
                },
            )
        if host == "api.unpaywall.org":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "response": {
                                "doi": "10.1000/unpaywall1",
                                "title": "Unpaywall Open Crop Paper",
                                "journal_name": "PLOS ONE",
                                "published_date": "2025-01-05",
                                "is_oa": True,
                                "z_authors": [{"given": "Unpay", "family": "Wall"}],
                                "best_oa_location": {
                                    "url": "https://journals.plos.org/plosone/article?id=10.1000/unpaywall1",
                                    "url_for_pdf": "https://journals.plos.org/plosone/article/file?id=10.1000/unpaywall1&type=printable",
                                    "host_type": "publisher",
                                    "version": "publishedVersion",
                                },
                            }
                        }
                    ]
                },
            )
        if host == "api.openreview.net":
            return httpx.Response(
                200,
                json={
                    "notes": [
                        {
                            "id": "or123",
                            "forum": "or123",
                            "pdate": 1735689600000,
                            "content": {
                                "title": {"value": "OpenReview Diffusion Paper"},
                                "authors": {"value": ["OR Author"]},
                                "abstract": {"value": "OpenReview abstract."},
                                "venue": {"value": "ICLR 2025"},
                                "pdf": {"value": "/pdf?id=or123"},
                            },
                        }
                    ]
                },
            )
        if host == "eprint.iacr.org":
            html_body = """<div class="mb-4">
              <div class="d-flex"><a class="paperlink" href="/2025/001">2025/001</a>
                <small class="ms-auto">Last updated: 2025-02-01</small>
                <a href="/2025/001.pdf">PDF</a>
              </div>
              <div class="ms-md-4">
                <strong>Lattice Cryptography Study</strong>
                <span class="fst-italic">Alice, Bob</span>
                <p class="search-abstract">IACR abstract.</p>
              </div>
            </div>"""
            return httpx.Response(200, text=html_body)
        if host == "scholar.google.com":
            html_body = """<div id="gs_res_ccl_mid">
              <div class="gs_r gs_or gs_scl">
                <div class="gs_or_ggsm"><a href="https://example.org/gs.pdf">[PDF]</a></div>
                <div class="gs_ri">
                  <h3 class="gs_rt"><a href="https://example.org/gs">Scholar Sugarcane Survey</a></h3>
                  <div class="gs_a">W Chen, Y Li - Remote Sensing of Environment, 2025 - Elsevier</div>
                  <div class="gs_rs">Scholar snippet abstract on sugarcane.</div>
                  <div class="gs_fl"><a href="#">Cited by 33</a></div>
                </div>
              </div>
            </div>"""
            return httpx.Response(200, text=html_body)
        raise AssertionError(f"Unexpected mock URL: {url}")

    api_keys = {
        "ieee": "test-ieee-key",
        "sciencedirect": "test-sd-key",
        "scopus": "test-scopus-key",
        "springer": "test-springer-key",
        "wos": "test-wos-key",
        "unpaywall": "researcher@university.edu",
    }
    reg = InternationalDiscoveryRegistry(api_keys=api_keys)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for sname in reg.list_sources():
            papers = reg.search_source(sname, "sugarcane", max_results=5, client=client)
            assert len(papers) == 1, f"{sname} returned {len(papers)} results"
            assert papers[0].discovery_source == sname
            assert papers[0].title

        # Fan-out across all 23 sources with merge
        merged, warnings = reg.search("sugarcane", sources=reg.list_sources(), client=client, max_workers=4)
        assert not warnings
        assert len(merged) >= 20


def test_missing_api_key_and_google_scholar_challenge_handling() -> None:
    reg = InternationalDiscoveryRegistry()
    with pytest.raises(SourceConfigError):
        reg.get("ieee").search("sugarcane")

    def challenge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body>Our systems have detected unusual traffic from your computer network.</body></html>",
        )

    with httpx.Client(transport=httpx.MockTransport(challenge_handler)) as client:
        with pytest.raises(SourceBlockedError):
            reg.get("google_scholar").search("sugarcane", client=client)
        # Registry fan-out turns source errors into warnings instead of crashing
        papers, warnings = reg.search(
            "sugarcane",
            sources=["ieee", "google_scholar"],
            client=client,
            max_workers=1,
        )
        assert papers == []
        assert len(warnings) == 2


# ---------------------------------------------------------------------------
# 2. RSS Boolean Filter, XML Sanitization, Abbreviations & Digests
# ---------------------------------------------------------------------------


def test_xml_sanitization_and_boolean_expression_evaluator() -> None:
    dirty = "Title\x00with\x07illegal\x0bchars\tand\nvalid\r\nbreaks"
    assert remove_illegal_xml_chars(dirty) == "Titlewithillegalchars\tand\nvalid\r\nbreaks"

    expr = BooleanExpression.parse('(sugarcane OR maize) AND "remote sensing" AND NOT (review OR erratum)')
    assert expr.matches("UAV-based remote sensing for sugarcane yield prediction") is True
    assert expr.matches("Maize monitoring via REMOTE  SENSING imagery") is True
    # Must fail when exact phrase is not contiguous
    assert expr.matches("Sensing in remote sugarcane fields") is False
    # Must fail on NOT clause
    assert expr.matches("A systematic review of remote sensing in sugarcane") is False

    # Short acronym AI must not match inside 'domain' or 'training'
    assert evaluate_boolean_filter("AI AND sugarcane", "Training domain adaptation for sugarcane") is False
    assert evaluate_boolean_filter("AI AND sugarcane", "Using AI models for sugarcane mapping") is True
    # Quoted phrase preserves internal boolean words
    assert evaluate_boolean_filter('"oil and gas" AND remote', "Remote inspection in oil and gas") is True
    # CJK boolean filtering
    assert evaluate_boolean_filter("(甘蔗 OR 玉米) AND 遥感 AND NOT 综述", "基于无人机遥感的甘蔗长势监测") is True
    assert evaluate_boolean_filter("(甘蔗 OR 玉米) AND 遥感 AND NOT 综述", "甘蔗遥感监测研究综述") is False

    with pytest.raises(ValueError):
        BooleanExpression.parse("sugarcane AND (")
    with pytest.raises(ValueError):
        BooleanExpression.parse("AND sugarcane")


def test_rss_monitor_dirty_xml_boolean_filter_and_digests() -> None:
    assert JOURNAL_ABBR_MAP["Nature Communications"] == "Nat. Commun."
    assert get_journal_abbr("Nature Communications") == "Nat. Commun."
    assert clean_rss_title("[Nature Communications] [ASAP] Deep Sugarcane", "Nature Communications") == "Deep Sugarcane"

    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<rss version=\"2.0\" xmlns:prism=\"http://prismstandard.org/namespaces/basic/2.0/\">\n"
        "<channel><title>Nature Communications</title>\n"
        "<item>"
        "<title>[Nature Communications] [ASAP] Deep learning for sugarcane mapping\x00</title>"
        "<link>https://www.nature.com/articles/s41467-025-00001</link>"
        "<prism:doi>10.1038/s41467-025-00001</prism:doi>"
        "<description>We apply &lt;b&gt;remote sensing&lt;/b&gt; and deep learning to sugarcane.\x07</description>"
        "<author>Alice Smith</author>"
        "<pubDate>Wed, 15 Jan 2025 00:00:00 GMT</pubDate>"
        "</item>\n"
        "<item>"
        "<title>A review of remote sensing for sugarcane</title>"
        "<link>https://www.nature.com/articles/s41467-025-00002</link>"
        "<description>Literature review of remote sensing.</description>"
        "</item>\n"
        "</channel></rss>"
    )

    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=rss_xml))
    ) as client:
        papers = RSSMonitor.fetch_feeds(
            ["https://feeds.example.org/natcomms.xml"],
            boolean_filter='sugarcane AND "remote sensing" AND NOT review',
            client=client,
        )

    assert len(papers) == 1
    p = papers[0]
    assert p.title == "Deep learning for sugarcane mapping"
    assert p.journal == "Nat. Commun."
    assert p.doi == "10.1038/s41467-025-00001"
    assert "\x00" not in p.title and "\x07" not in p.abstract

    md = render_daily_digest_markdown(papers, generated_at="2025-01-16T00:00:00Z")
    assert "Deep learning for sugarcane mapping" in md
    assert "Nat. Commun." in md

    html_out = render_daily_digest_html(papers, generated_at="2025-01-16T00:00:00Z")
    assert "Daily Literature Digest" in html_out
    assert "Nat. Commun." in html_out

    xml_out = render_filtered_rss_xml(papers)
    parsed_back = feedparser.parse(xml_out)
    assert parsed_back.bozo == 0
    assert len(parsed_back.entries) == 1
    assert parsed_back.entries[0].get("dc_source") == "Nat. Commun."


# ---------------------------------------------------------------------------
# 3. PDF Guard, Final-Version Deduplication & 22-Source Legal OA Racing
# ---------------------------------------------------------------------------


def test_pdf_guard_rejects_html_login_undersized_and_corrupt_files(tmp_path: Path) -> None:
    real_pdf = _make_real_pdf_bytes("Valid Full Paper")
    assert validate_pdf_bytes(real_pdf) is True
    assert check_pdf_bytes(real_pdf).pages == 1

    valid_path = tmp_path / "valid.pdf"
    valid_path.write_bytes(real_pdf)
    assert is_valid_pdf_file(valid_path) is True

    # Undersized (< 4096 bytes) even with %PDF- header
    tiny_doc = pymupdf.open()
    tiny_doc.new_page()
    tiny_bytes = tiny_doc.tobytes()
    tiny_doc.close()
    assert len(tiny_bytes) < MIN_VALID_PDF_BYTES
    assert validate_pdf_bytes(tiny_bytes) is False

    # HTML login page disguised as .pdf and > 4096 bytes
    login_html = (
        "<!DOCTYPE html><html><head><title>Institutional Login - Shibboleth</title></head>"
        "<body>Please sign in via your institution." + (" padding " * 600) + "</body></html>"
    ).encode("utf-8")
    assert len(login_html) > MIN_VALID_PDF_BYTES
    assert validate_pdf_bytes(login_html) is False
    login_path = tmp_path / "fake_login.pdf"
    login_path.write_bytes(login_html)
    assert is_valid_pdf_file(login_path) is False
    assert check_pdf_bytes(login_html).reason == "html_or_login_page"

    # Corrupt payload starting with %PDF-
    corrupt_bytes = b"%PDF-1.7\n" + (b"corrupted-garbage-bytes" * 300)
    assert validate_pdf_bytes(corrupt_bytes) is False


def test_dedup_prefers_published_publisher_and_removes_duplicates(tmp_path: Path) -> None:
    real_pdf_small = _make_real_pdf_bytes("Preprint", pages=1)
    real_pdf_big = _make_real_pdf_bytes("Published", pages=2)

    p_corrupt = tmp_path / "corrupt__published.pdf"
    p_corrupt.write_bytes(b"<!DOCTYPE html><html>Login required</html>" + b" " * 5000)

    p_preprint = tmp_path / "paper__arxiv_pdf.pdf"
    p_preprint.write_bytes(real_pdf_small)

    p_repo = tmp_path / "paper__pmc_oa.pdf"
    p_repo.write_bytes(real_pdf_small)

    p_pub = tmp_path / "paper__unpaywall.pdf"
    p_pub.write_bytes(real_pdf_big)

    candidates = [
        PDFCandidate(path=p_corrupt, source="broken", version="publishedVersion", host_type="publisher"),
        PDFCandidate(path=p_preprint, source="arxiv_pdf", version="submittedVersion", host_type="preprint"),
        PDFCandidate(path=p_repo, source="pmc_oa", version="publishedVersion", host_type="repository"),
        PDFCandidate(path=p_pub, source="unpaywall", version="publishedVersion", host_type="publisher"),
    ]
    winner = pick_best_pdf(candidates)
    assert winner is not None
    assert winner.source == "unpaywall"
    assert winner.version == "publishedVersion"
    assert winner.host_type == "publisher"

    final_dest = tmp_path / "final_canonical.pdf"
    kept = deduplicate_pdf_files(candidates, output_path=final_dest)
    assert kept == final_dest
    assert final_dest.is_file()
    assert not p_corrupt.exists()
    assert not p_preprint.exists()
    assert not p_repo.exists()
    assert not p_pub.exists()


def test_oa_racing_engine_has_22_legal_sources_and_blocks_tor_or_grey(tmp_path: Path) -> None:
    expected_22 = {
        "direct_oa_url",
        "arxiv_pdf",
        "unpaywall",
        "openalex_oa",
        "europepmc_oa",
        "pmc_oa",
        "semantic_scholar_oa",
        "crossref_links",
        "openaire_oa",
        "core_oa",
        "biorxiv_oa",
        "medrxiv_oa",
        "zenodo_oa",
        "hal_oa",
        "doaj_oa",
        "plos_oa",
        "mdpi_oa",
        "frontiers_oa",
        "copernicus_oa",
        "ncpssd_oa",
        "chndoi_oa",
        "publisher_html_meta",
    }
    assert len(LEGAL_OA_SOURCES) == 22
    assert set(LEGAL_OA_SOURCES) == expected_22

    cfg = load_config(tmp_path / "cfg_root")
    cfg.legal_only = False  # Simulate caller attempting to disable legal_only
    engine = OARacingEngine(cfg, allow_tor=True, strategy="fastest")
    assert engine.legal_only is True
    assert engine.allow_tor is False
    assert engine.strategy == "legal_only"
    assert set(engine.list_sources()) == expected_22

    # Racing with allow_tor=True, strategy="fastest", and a grey source name must refuse/fallback
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(404))
    ) as client:
        res = engine.download(
            CandidatePaper(doi="10.1000/nonexistent", title="No OA"),
            tmp_path / "out",
            sources=["direct_oa_url", "scihub", "tor"],
            allow_tor=True,
            strategy="fastest",
            client=client,
        )

    assert res.success is False
    assert res.legal_only is True
    assert res.strategy == "legal_only"
    assert any("legal_only" in w for w in res.warnings)
    assert any("Blocked non-legal" in w for w in res.warnings)
    assert any(a["source"] == "policy_guard" for a in res.attempts)


def test_oa_racing_concurrent_dedup_and_login_page_interception(tmp_path: Path) -> None:
    preprint_pdf = _make_real_pdf_bytes("arXiv Preprint Copy", pages=1)
    published_pdf = _make_real_pdf_bytes("Published Version of Record", pages=2)
    repo_pdf = _make_real_pdf_bytes("PMC Repository Copy", pages=2)
    fake_login_html = (
        "<html><head><title>Sign in</title></head><body>Institutional login required"
        + (" x " * 2000)
        + "</body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://arxiv.org/pdf/2501.99999.pdf":
            return httpx.Response(200, content=preprint_pdf, headers={"Content-Type": "application/pdf"})
        if "api.unpaywall.org" in url:
            return httpx.Response(
                200,
                json={
                    "best_oa_location": {
                        "url_for_pdf": "https://publisher.example.org/final.pdf",
                        "host_type": "publisher",
                        "version": "publishedVersion",
                    }
                },
            )
        if url == "https://publisher.example.org/final.pdf":
            return httpx.Response(200, content=published_pdf, headers={"Content-Type": "application/pdf"})
        if "idconv" in url:
            return httpx.Response(200, json={"records": [{"pmcid": "PMC555555"}]})
        if "PMC555555/pdf" in url:
            return httpx.Response(200, content=repo_pdf, headers={"Content-Type": "application/pdf"})
        if url == "https://paywall.example.org/article":
            return httpx.Response(
                200,
                text='<html><meta name="citation_pdf_url" content="https://paywall.example.org/login-pdf"></html>',
            )
        if url == "https://paywall.example.org/login-pdf":
            return httpx.Response(200, text=fake_login_html, headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    cfg = load_config(tmp_path / "cfg")
    cfg.unpaywall_email = "test@university.edu"
    engine = OARacingEngine(cfg, max_workers=4)

    paper = CandidatePaper(
        doi="10.1000/final-test",
        arxiv_id="2501.99999",
        title="Concurrent Racing Test Paper",
        url="https://paywall.example.org/article",
    )
    out_dir = tmp_path / "downloads"
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = engine.download(
            paper,
            out_dir,
            sources=["arxiv_pdf", "pmc_oa", "unpaywall", "publisher_html_meta"],
            client=client,
        )

    assert res.success is True
    assert res.channel == "unpaywall"
    assert res.version == "publishedVersion"
    assert res.host_type == "publisher"
    assert res.legal_only is True

    # Only ONE canonical PDF file exists in out_dir, and it matches published_pdf
    pdf_files = list(out_dir.glob("*.pdf"))
    assert len(pdf_files) == 1
    assert Path(res.pdf_path) == pdf_files[0]
    assert is_valid_pdf_file(pdf_files[0])
    assert pdf_files[0].read_bytes() == published_pdf

    # Attempt log captures HTML login interception on publisher_html_meta
    attempt_map = {a["source"]: a for a in res.attempts}
    assert attempt_map["publisher_html_meta"]["ok"] is False
    assert attempt_map["publisher_html_meta"]["status"] == "html_or_login_page"
    assert attempt_map["unpaywall"]["ok"] is True

    outcome = res.to_download_outcome()
    assert outcome.success is True
    assert outcome.channel == "oa:unpaywall"


def test_oa_racing_remaining_specialized_legal_channels(tmp_path: Path) -> None:
    """Verify all remaining specialized OA channels (Zenodo, HAL, DOAJ, PLOS, MDPI, Frontiers, Copernicus, NCPSSD, ChnDOI, OpenAlex, EuropePMC, S2, Crossref, OpenAIRE, CORE, bioRxiv, medRxiv)."""
    pdf_bytes = _make_real_pdf_bytes("Specialized OA Channel")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host or ""
        if url == "https://direct.example.org/paper.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.openalex.org" in url:
            return httpx.Response(200, json={"open_access": {"is_oa": True, "oa_url": "https://repo.example.org/oa.pdf"}})
        if url == "https://repo.example.org/oa.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "ebi.ac.uk" in host:
            return httpx.Response(200, json={"resultList": {"result": [{"fullTextUrlList": {"fullTextUrl": [{"documentStyle": "pdf", "url": "https://europepmc.org/doc.pdf"}]}}]}})
        if url == "https://europepmc.org/doc.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.semanticscholar.org" in host:
            return httpx.Response(200, json={"openAccessPdf": {"url": "https://s2.example.org/p.pdf"}})
        if url == "https://s2.example.org/p.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.crossref.org" in host:
            return httpx.Response(200, json={"message": {"link": [{"content-type": "application/pdf", "URL": "https://cr.example.org/p.pdf"}]}})
        if url == "https://cr.example.org/p.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.openaire.eu" in host:
            return httpx.Response(
                200,
                json={
                    "response": {
                        "results": {
                            "result": [
                                {
                                    "metadata": {
                                        "oaf:entity": {
                                            "oaf:result": {
                                                "bestaccessright": {"classid": "OPEN"},
                                                "children": {"result": [{"instance": {"url": {"$": "https://oaire.example.org/p.pdf"}}}]},
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    }
                },
            )
        if url == "https://oaire.example.org/p.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.core.ac.uk" in host:
            return httpx.Response(200, json={"results": [{"downloadUrl": "https://core.example.org/p.pdf"}]})
        if url == "https://core.example.org/p.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.biorxiv.org" in host:
            return httpx.Response(200, json={"collection": [{"version": "3"}]})
        if host in ("www.biorxiv.org", "www.medrxiv.org") and url.endswith("v3.full.pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if "zenodo.org/api" in url:
            return httpx.Response(200, json={"files": [{"key": "article.pdf", "links": {"self": "https://zenodo.org/files/article.pdf"}}]})
        if url == "https://zenodo.org/files/article.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "api.archives-ouvertes.fr" in host:
            return httpx.Response(200, json={"response": {"docs": [{"fileMain_s": "https://hal.science/hal-1/document"}]}})
        if url == "https://hal.science/hal-1/document":
            return httpx.Response(200, content=pdf_bytes)
        if "doaj.org" in host:
            return httpx.Response(200, json={"results": [{"bibjson": {"link": [{"type": "fulltext", "url": "https://doaj.example.org/ft.pdf"}]}}]})
        if url == "https://doaj.example.org/ft.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "journals.plos.org" in host:
            return httpx.Response(200, content=pdf_bytes)
        if "www.mdpi.com" in host and url.endswith("/pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if "www.frontiersin.org" in host and url.endswith("/pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if host.endswith("copernicus.org") and url.endswith(".pdf"):
            return httpx.Response(200, content=pdf_bytes)
        if "www.ncpssd.cn" in host and "searchHandler" in url:
            return httpx.Response(200, json={"data": {"rows": [{"doi": "10.3969/j.issn.1000-0001.2025.01.001", "pdfurl": "https://www.ncpssd.cn/pdf/1.pdf"}]}})
        if url == "https://www.ncpssd.cn/pdf/1.pdf":
            return httpx.Response(200, content=pdf_bytes)
        if "doi.org/api/handles" in url:
            return httpx.Response(200, json={"values": [{"data": {"value": "https://journal.cn.example.org/article/1"}}]})
        if url == "https://journal.cn.example.org/article/1":
            return httpx.Response(200, text='<a href="/downloadArticleFile.do?attachType=PDF&id=1">PDF下载</a>')
        if url == "https://journal.cn.example.org/downloadArticleFile.do?attachType=PDF&id=1":
            return httpx.Response(200, content=pdf_bytes)
        return httpx.Response(404)

    engine = OARacingEngine(max_workers=1)
    cases = [
        ("direct_oa_url", CandidatePaper(doi="10.1000/d1", oa_url="https://direct.example.org/paper.pdf")),
        ("openalex_oa", CandidatePaper(doi="10.1000/oa1")),
        ("europepmc_oa", CandidatePaper(doi="10.1000/epmc1")),
        ("semantic_scholar_oa", CandidatePaper(doi="10.1000/s2")),
        ("crossref_links", CandidatePaper(doi="10.1000/cr1")),
        ("openaire_oa", CandidatePaper(doi="10.1000/oaire1")),
        ("core_oa", CandidatePaper(doi="10.1000/core1")),
        ("biorxiv_oa", CandidatePaper(doi="10.1101/2025.01.01.100001")),
        ("medrxiv_oa", CandidatePaper(doi="10.1101/2025.01.01.100002")),
        ("zenodo_oa", CandidatePaper(doi="10.5281/zenodo.99999")),
        ("hal_oa", CandidatePaper(doi="10.1000/hal1")),
        ("doaj_oa", CandidatePaper(doi="10.1000/doaj1")),
        ("plos_oa", CandidatePaper(doi="10.1371/journal.pone.0123456")),
        ("mdpi_oa", CandidatePaper(doi="10.3390/rs17010001", url="https://www.mdpi.com/2072-4292/17/1/1")),
        ("frontiers_oa", CandidatePaper(doi="10.3389/fpls.2025.00001")),
        ("copernicus_oa", CandidatePaper(doi="10.5194/bg-22-100-2025")),
        ("ncpssd_oa", CandidatePaper(doi="10.3969/j.issn.1000-0001.2025.01.001", title="甘蔗遥感监测方法研究")),
        ("chndoi_oa", CandidatePaper(doi="10.3969/j.issn.1000-0001.2025.01.002", title="甘蔗氮素反演")),
    ]

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        for idx, (channel, paper) in enumerate(cases):
            res = engine.download(
                paper,
                tmp_path / f"case_{idx}",
                sources=[channel],
                client=client,
            )
            assert res.success is True, f"{channel} failed: {json.dumps(res.attempts)}"
            assert res.channel == channel
            assert is_valid_pdf_file(res.pdf_path)

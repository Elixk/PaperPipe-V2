"""Offline unit & integration tests for M4: snowballing, metrics, screening, parsing, archive, sinks, ops."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest

from paperpipe.archive import (
    MAX_FULL_MD_BYTES,
    MAX_LARGE_PDF_MD_PAGES,
    PaperArchiver,
    build_bibtex,
    compute_sha256,
    export_bibtex,
    export_csl_json,
    export_ris,
    export_zotero_json,
    import_v1_library,
)
from paperpipe.core.config import CarsiWindowConfig, LLMConfig, RemoteParserConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import (
    AuthChallengeTask,
    CandidatePaper,
    JournalMetrics,
    PaperRecord,
    Topic,
    TopicCreate,
    make_canonical_id,
)
from paperpipe.discovery.metrics import (
    DISCIPLINE_PROFILES,
    JournalMetricsEngine,
    recommend_sources_for_discipline,
)
from paperpipe.discovery.snowball import CitationSnowballer
from paperpipe.ops import AlertDispatcher, OpsHealthMonitor, PaperPipeDaemon
from paperpipe.parsing import (
    SupplementDownloader,
    TieredParsingRouter,
    inspect_pdf,
    is_valid_pdf_file,
    safe_supplement_path,
)
from paperpipe.screening import LLMScreener, RulePreFilter
from paperpipe.sinks import CropCanonSink, LocalExportSink, RAGFlowSink, WebhookSink


def _make_pdf(
    path: Path,
    *,
    pages: int = 1,
    text_per_page: str = "Sugarcane yield estimation using UAV multispectral imagery. " * 8,
    min_bytes: int = 4600,
) -> Path:
    """Create a real valid PDF via PyMuPDF meeting size thresholds."""
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        if text_per_page:
            page.insert_textbox(
                pymupdf.Rect(72, 120, 520, 720),
                f"Section {i + 1}\n\n{text_per_page}",
                fontsize=11,
            )
    raw = doc.tobytes()
    doc.close()
    if len(raw) < min_bytes:
        # Append a harmless PDF comment after %%EOF so size >= min_bytes while staying valid PDF
        pad_len = min_bytes - len(raw)
        raw = raw + (b"\n% " + b"x" * pad_len + b"\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _make_zip_bytes(inner_name: str = "data.csv", content: bytes = b"a,b\n1,2\n") -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(inner_name, content)
    return buf.getvalue()


# ==============================================================================
# 1. Citation Snowballing Tests
# ==============================================================================


def test_citation_snowballer_multihop_dedup_and_sqlite_persistence(tmp_path: Path) -> None:
    db = PaperPipeDB(tmp_path / "snowball.db")
    seed_doi = "10.1016/j.fcr.2023.100001"
    hop1_cite_doi = "10.1016/j.compag.2024.200001"
    hop1_ref_doi = "10.1016/j.rse.2020.300001"
    hop2_cite_doi = "10.1016/j.jag.2025.400001"

    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests_seen.append(url)

        # OpenAlex work lookup
        if "api.openalex.org/works/https://doi.org/" in url:
            if seed_doi in url:
                return httpx.Response(
                    200,
                    json={
                        "id": "https://openalex.org/W_SEED",
                        "referenced_works": ["https://openalex.org/W_REF1"],
                    },
                )
            if hop1_cite_doi in url:
                return httpx.Response(
                    200,
                    json={"id": "https://openalex.org/W_CITE1", "referenced_works": []},
                )
            return httpx.Response(404, json={})

        # OpenAlex filter queries (cites:... and openalex:...)
        if "api.openalex.org/works?" in url:
            flt = request.url.params.get("filter", "")
            if flt == "cites:W_SEED":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "https://openalex.org/W_CITE1",
                                "doi": f"https://doi.org/{hop1_cite_doi}",
                                "title": "UAV Sugarcane Yield Fusion",
                                "publication_year": 2024,
                                "cited_by_count": 12,
                                "abstract_inverted_index": {"Short": [0], "abstract": [1]},
                                "primary_location": {
                                    "source": {"display_name": "Computers and Electronics in Agriculture"},
                                    "pdf_url": "https://example.org/cite1.pdf",
                                },
                                "authorships": [{"author": {"display_name": "Li Wei"}}],
                            }
                        ]
                    },
                )
            if flt == "openalex:W_REF1":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "https://openalex.org/W_REF1",
                                "doi": f"https://doi.org/{hop1_ref_doi}",
                                "title": "Remote Sensing Crop Biomass Review",
                                "publication_year": 2020,
                                "cited_by_count": 150,
                                "primary_location": {"source": {"display_name": "Remote Sensing of Environment"}},
                            }
                        ]
                    },
                )
            if flt == "cites:W_CITE1":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "id": "https://openalex.org/W_CITE2",
                                "doi": f"https://doi.org/{hop2_cite_doi}",
                                "title": "Second-Hop Sugarcane Foundation Model",
                                "publication_year": 2025,
                                "cited_by_count": 3,
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"results": []})

        # Semantic Scholar citations / references
        if "api.semanticscholar.org/graph/v1/paper/" in url:
            if seed_doi in url and "/citations" in url:
                # Deliberately overlap with OpenAlex hop1_cite_doi to test cross-engine dedup & enrichment
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "citingPaper": {
                                    "paperId": "s2_cite1",
                                    "title": "UAV Sugarcane Yield Fusion",
                                    "year": 2024,
                                    "abstract": "Much richer Semantic Scholar abstract detailing multispectral UAV sugarcane modeling.",
                                    "citationCount": 18,
                                    "externalIds": {"DOI": hop1_cite_doi.upper()},
                                    "authors": [{"name": "Li Wei"}, {"name": "Chen Ming"}],
                                }
                            }
                        ]
                    },
                )
            if seed_doi in url and "/references" in url:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "citedPaper": {
                                    "paperId": "s2_seed_loop",
                                    "title": "Self loop back to seed",
                                    "externalIds": {"DOI": seed_doi},
                                }
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"data": []})

        # Crossref works (adds hop1_ref_doi again to verify dedup across all 3 engines)
        if "api.crossref.org/works/" in url:
            if seed_doi in url:
                return httpx.Response(
                    200,
                    json={
                        "message": {
                            "reference": [
                                {
                                    "DOI": hop1_ref_doi,
                                    "article-title": "Remote Sensing Crop Biomass Review",
                                    "journal-title": "Remote Sensing of Environment",
                                    "year": "2020",
                                }
                            ]
                        }
                    },
                )
            return httpx.Response(404, json={})

        return httpx.Response(404, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        snowballer = CitationSnowballer(db=db, client=client)
        res = snowballer.snowball(seed_doi, depth=2, direction="both")

    assert res.seeds == [seed_doi]
    assert res.depth == 2
    discovered_dois = {c.doi for c in res.discovered}
    assert discovered_dois == {hop1_cite_doi, hop1_ref_doi, hop2_cite_doi}
    # Self-loop to seed is excluded from edges; cross-engine overlaps (S2 + Crossref) collapse cleanly
    assert res.raw_found_count == 5
    assert res.duplicates_removed == 2
    assert res.new_edges_count == 3

    # Verify cross-engine metadata enrichment for hop1_cite_doi
    cite1 = next(c for c in res.discovered if c.doi == hop1_cite_doi)
    assert "Much richer Semantic Scholar abstract" in cite1.abstract
    assert cite1.oa_url == "https://example.org/cite1.pdf"
    assert cite1.citation_count == 18
    assert "openalex:snowball" in cite1.discovery_source
    assert "semantic_scholar:snowball" in cite1.discovery_source

    # Verify SQLite citation_edges persistence
    seed_cid = make_canonical_id(doi=seed_doi)
    cite1_cid = make_canonical_id(doi=hop1_cite_doi)
    ref1_cid = make_canonical_id(doi=hop1_ref_doi)
    cite2_cid = make_canonical_id(doi=hop2_cite_doi)
    edges = db.list_citation_edges()
    edge_tuples = {(e.source_id, e.target_id, e.direction, e.depth) for e in edges}
    assert (seed_cid, cite1_cid, "citation", 1) in edge_tuples
    assert (seed_cid, ref1_cid, "reference", 1) in edge_tuples
    assert (cite1_cid, cite2_cid, "citation", 2) in edge_tuples

    # Re-running against same DB reports zero new edges
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res2 = snowballer.snowball(seed_doi, depth=2, direction="both", client=client)
    assert res2.new_edges_count == 0


# ==============================================================================
# 2. Journal Metrics & Discipline Profiles Tests
# ==============================================================================


def test_journal_metrics_builtin_easyscholar_cache_and_disciplines(tmp_path: Path) -> None:
    db = PaperPipeDB(tmp_path / "metrics.db")
    api_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal api_calls
        api_calls += 1
        assert "secretKey=test-es-key" in str(request.url)
        return httpx.Response(
            200,
            json={
                "code": 200,
                "data": {
                    "officialRank": {
                        "all": {
                            "sciif": "13.5",
                            "sci": "Q1",
                            "sciUp": "1区",
                            "sciUpTop": "是",
                            "ccf": "A",
                            "eii": "EI",
                        }
                    }
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        engine = JournalMetricsEngine(db=db, easyscholar_key="test-es-key", client=client)

        # First call hits EasyScholar and persists to SQLite journal_metrics_cache
        m1 = engine.lookup("Custom Remote Sensing Journal")
        assert m1 is not None
        assert m1.impact_factor == 13.5
        assert m1.jcr_quartile == "Q1"
        assert m1.cas_tier == 1
        assert m1.cas_top is True
        assert m1.ccf_rank == "A"
        assert m1.ei_indexed is True
        assert m1.source == "easyscholar"
        assert api_calls == 1

        # Second call hits SQLite cache without network call
        m2 = engine.lookup("Custom Remote Sensing Journal")
        assert m2 is not None
        assert m2.impact_factor == 13.5
        assert api_calls == 1

    # Built-in offline journal metrics (no API key)
    offline_engine = JournalMetricsEngine()
    fcr = offline_engine.lookup("Field Crops Research")
    assert fcr is not None and fcr.cas_tier == 1 and fcr.jcr_quartile == "Q1"
    sugar = offline_engine.lookup("Sugar Tech")
    assert sugar is not None and sugar.cas_tier == 4
    rse = offline_engine.lookup("RSE")
    assert rse is not None and rse.journal == "Remote Sensing of Environment"
    pnas = offline_engine.lookup("PNAS")
    assert pnas is not None and pnas.cas_tier == 1
    by_issn = offline_engine.lookup("", issn="2522-5839")
    assert by_issn is not None and by_issn.journal == "Nature Machine Intelligence"

    # All 6 discipline routing profiles
    expected_profiles = {
        "biomedicine",
        "chemistry_materials",
        "computer_science",
        "agriculture_earth",
        "economics_social",
        "physics_math",
    }
    assert set(DISCIPLINE_PROFILES.keys()) == expected_profiles
    for key in expected_profiles:
        prof = recommend_sources_for_discipline(key)
        assert prof.key == key
        assert len(prof.preferred_sources) >= 4
        assert len(prof.all_sources) >= 5

    agri = recommend_sources_for_discipline("sugarcane")
    assert agri.key == "agriculture_earth"
    assert "cnki" in agri.domestic_cn_sources

    with pytest.raises(ValueError):
        recommend_sources_for_discipline("nonexistent_discipline")


# ==============================================================================
# 3. Rule Pre-Filter & LLM Screener Tests
# ==============================================================================


def test_rule_prefilter_criteria_and_structured_reasons() -> None:
    metrics_engine = JournalMetricsEngine()
    prefilter = RulePreFilter(metrics_engine=metrics_engine)

    topic = TopicCreate(
        slug="sugarcane-ai",
        name="Sugarcane Remote Sensing",
        year_from=2021,
        cas_tiers=[1, 2],
        jcr_quartiles=["Q1", "Q2"],
        min_if=4.0,
        allowed_languages=["en", "zh"],
        exclude_journals=["Predatory Science Letters"],
        exclude_keywords=["erratum", "retracted"],
    )

    good = CandidatePaper(
        doi="10.1016/j.fcr.2024.01",
        title="Hyperspectral estimation of sugarcane brix",
        abstract="Field trials in Guangxi show high accuracy.",
        journal="Field Crops Research",  # Auto-enriched: CAS 1, Q1, IF 5.6
        year=2024,
        language="en",
    )
    bad_old_and_lang = CandidatePaper(
        doi="10.1000/old.fr",
        title="Old French agronomy study",
        abstract="Historical paper",
        journal="Field Crops Research",
        year=2018,
        language="fr",
    )
    bad_tier_and_if = CandidatePaper(
        doi="10.1000/sugar.tech",
        title="Sugarcane milling note",
        abstract="Process study",
        journal="Sugar Tech",  # Auto-enriched: CAS 4, Q2, IF 2.1
        year=2023,
        language="en",
    )
    bad_blacklists = CandidatePaper(
        doi="10.1000/pred",
        title="Erratum: Corrected yields",
        abstract="This erratum fixes table 1.",
        journal="Predatory Science Letters",
        year=2024,
        language="en",
        metrics=JournalMetrics(journal="Predatory Science Letters", impact_factor=4.5, jcr_quartile="Q3", cas_tier=3),
    )

    batch = prefilter.filter_papers(
        [good, bad_old_and_lang, bad_tier_and_if, bad_blacklists],
        topic,
    )
    assert [p.doi for p in batch.passed] == [good.doi]
    assert len(batch.rejected) == 3

    dec_by_id = {d.canonical_id: d for d in batch.decisions}
    d_old = dec_by_id[bad_old_and_lang.canonical_id()]
    assert not d_old.passed
    assert {r.rule for r in d_old.reasons} == {"year_from", "allowed_languages"}

    d_tier = dec_by_id[bad_tier_and_if.canonical_id()]
    assert {r.rule for r in d_tier.reasons} == {"cas_tiers", "min_if"}

    d_blk = dec_by_id[bad_blacklists.canonical_id()]
    assert {r.rule for r in d_blk.reasons} >= {
        "exclude_journals",
        "exclude_keywords",
        "cas_tiers",
        "jcr_quartiles",
    }


def test_llm_screener_batch_extraction_and_missing_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    topic = Topic(
        slug="cane-uav",
        name="Sugarcane UAV Yield",
        description="Remote sensing and deep learning for sugarcane yield",
        queries=["sugarcane", "UAV", "yield"],
        min_score=6.0,
    )
    p1 = PaperRecord(
        canonical_id="doi_p1",
        title="Transformer fusion for sugarcane yield prediction via UAV",
        abstract="We evaluate Swin-Transformer on Guangxi-UAV-2024 achieving R2=0.91.",
        journal="Remote Sensing of Environment",
        year=2024,
    )
    p2 = PaperRecord(
        canonical_id="doi_p2",
        title="Quantum lattice gauge theory in 3D",
        abstract="Pure theoretical physics analysis.",
        journal="Physical Review D",
        year=2024,
    )

    # 1. With API key + MockTransport
    monkeypatch.setenv("AI_API_KEY", "test-mock-key-only")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-mock-key-only"
        assert str(request.url).endswith("/v1/chat/completions")
        body = json.loads(request.content.decode("utf-8"))
        assert len(body["messages"]) == 2
        content_json = json.dumps(
            [
                {
                    "canonical_id": "doi_p1",
                    "score": 9.2,
                    "reason": "直接利用无人机与Transformer预测甘蔗产量",
                    "tags": ["甘蔗", "无人机遥感", "深度学习"],
                    "methods": ["Swin-Transformer", "Multimodal Fusion"],
                    "datasets": ["Guangxi-UAV-2024"],
                    "key_findings": ["R2 reached 0.91 across multi-season plots"],
                },
                {
                    "canonical_id": "doi_p2",
                    "score": 1.0,
                    "reason": "理论物理论文，与甘蔗遥感无关",
                    "tags": ["理论物理"],
                    "methods": ["Lattice Gauge Simulation"],
                    "datasets": [],
                    "key_findings": ["Unrelated domain"],
                },
            ],
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f"```json\n{content_json}\n```"}}]},
        )

    cfg = LLMConfig(base_url="https://mock-llm.local/v1", model="mock-gpt", api_key_env="AI_API_KEY")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        screener = LLMScreener(cfg, client=client)
        results, warn = screener.screen_batch(topic, [p1, p2])

    assert warn == ""
    assert len(results) == 2
    r1 = next(r for r in results if r.canonical_id == "doi_p1")
    r2 = next(r for r in results if r.canonical_id == "doi_p2")
    assert r1.keep is True and r1.score == 9.2
    assert r1.structured_meta["methods"] == ["Swin-Transformer", "Multimodal Fusion"]
    assert r1.structured_meta["datasets"] == ["Guangxi-UAV-2024"]
    assert r1.structured_meta["key_findings"] == ["R2 reached 0.91 across multi-season plots"]
    assert "无人机遥感" in r1.tags
    assert r2.keep is False and r2.score == 1.0

    # 2. Without API key -> graceful explainable fallback without crashing
    for env_name in ("AI_API_KEY", "PAPERPIPE_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(env_name, raising=False)
    cfg_nokey = LLMConfig(keychain_service="", api_key_env="MISSING_TEST_KEY")
    screener_nokey = LLMScreener(cfg_nokey)
    fb_results, fb_warn = screener_nokey.screen_batch(topic, [p1, p2])
    assert fb_warn.startswith("api_key_missing")
    assert len(fb_results) == 2
    fb_p1 = next(r for r in fb_results if r.canonical_id == "doi_p1")
    fb_p2 = next(r for r in fb_results if r.canonical_id == "doi_p2")
    assert fb_p1.score > fb_p2.score
    assert fb_p1.structured_meta["fallback_mode"] == "rule_heuristic"
    assert "降级" in fb_p1.reason


# ==============================================================================
# 4. Tiered PDF Parsing Router & Supplement Downloader Tests
# ==============================================================================


def test_tiered_parsing_router_local_remote_and_fallback(tmp_path: Path) -> None:
    text_pdf = _make_pdf(tmp_path / "text.pdf", pages=2, text_per_page="Sugarcane Nitrogen Content Analysis. " * 10)
    scanned_pdf = _make_pdf(tmp_path / "scanned.pdf", pages=2, text_per_page="")
    multi_pdf = _make_pdf(tmp_path / "large.pdf", pages=6, text_per_page="Multi-page agronomy experiment. " * 6)
    fake_html = tmp_path / "login.pdf"
    fake_html.write_text("<html><body>Sign in via CARSI</body></html>", encoding="utf-8")

    assert is_valid_pdf_file(text_pdf) is True
    assert is_valid_pdf_file(fake_html) is False
    assert MAX_FULL_MD_BYTES == 35 * 1024 * 1024
    assert MAX_LARGE_PDF_MD_PAGES == 40

    insp_text = inspect_pdf(text_pdf)
    insp_scan = inspect_pdf(scanned_pdf)
    assert insp_text.is_scanned is False and insp_text.pages == 2
    assert insp_scan.is_scanned is True and insp_scan.avg_chars_per_page == 0.0

    # Local-only policy
    local_router = TieredParsingRouter(RemoteParserConfig(route_policy="local_only"))
    local_res = local_router.parse(text_pdf)
    assert local_res.parser_used == "pymupdf4llm"
    assert local_res.routed_to_remote is False
    assert "Sugarcane Nitrogen Content Analysis" in local_res.markdown

    # Complexity policy -> text_pdf stays local, scanned_pdf routes to remote Docling
    def docling_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://docling.local/v1/convert/file"
        return httpx.Response(
            200,
            json={"document": {"md_content": "# Docling OCR Output\n\nRecovered scanned table."}},
        )

    docling_cfg = RemoteParserConfig(
        enabled=True,
        provider="docling",
        endpoint_url="http://docling.local",
        route_policy="complexity",
        complexity_min_pages=15,
        route_scanned_pdfs=True,
    )
    with httpx.Client(transport=httpx.MockTransport(docling_handler)) as client:
        router = TieredParsingRouter(docling_cfg, client=client)
        r_simple = router.parse(text_pdf)
        assert r_simple.parser_used == "pymupdf4llm" and r_simple.routed_to_remote is False
        r_scan = router.parse(scanned_pdf)
        assert r_scan.parser_used == "docling"
        assert r_scan.routed_to_remote is True
        assert "Docling OCR Output" in r_scan.markdown

    # remote_first with DeepDoc
    def deepdoc_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://deepdoc.local/api/v1/parse"
        return httpx.Response(200, json={"data": {"chunks": [{"text": "## DeepDoc Chunk 1"}, {"text": "Chunk 2"}]}})

    deepdoc_cfg = RemoteParserConfig(
        enabled=True,
        provider="deepdoc",
        endpoint_url="http://deepdoc.local",
        route_policy="remote_first",
    )
    with httpx.Client(transport=httpx.MockTransport(deepdoc_handler)) as client:
        dd_res = TieredParsingRouter(deepdoc_cfg, client=client).parse(text_pdf)
    assert dd_res.parser_used == "deepdoc"
    assert "DeepDoc Chunk 1" in dd_res.markdown

    # Remote failure/timeout -> graceful fallback to local pymupdf4llm
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("GPU parser timeout")

    with httpx.Client(transport=httpx.MockTransport(failing_handler)) as client:
        fb_res = TieredParsingRouter(deepdoc_cfg, client=client).parse(text_pdf)
    assert fb_res.parser_used == "pymupdf4llm"
    assert fb_res.fallback_used is True
    assert "remote_deepdoc_failed" in fb_res.fallback_reason
    assert "Sugarcane Nitrogen Content Analysis" in fb_res.markdown

    # Large PDF page truncation guard
    trunc_router = TieredParsingRouter(
        RemoteParserConfig(route_policy="local_only"),
        max_full_md_bytes=100,
        max_large_pdf_md_pages=2,
    )
    trunc_res = trunc_router.parse(multi_pdf)
    assert trunc_res.md_truncated is True
    assert "Section 1" in trunc_res.markdown
    assert "Section 6" not in trunc_res.markdown


def test_supplement_downloader_and_path_traversal_guard(tmp_path: Path) -> None:
    paper_dir = tmp_path / "paper_item"
    paper_dir.mkdir(parents=True)

    with pytest.raises(ValueError):
        safe_supplement_path(paper_dir, "../../etc/passwd.csv")
    with pytest.raises(ValueError):
        safe_supplement_path(paper_dir, "%2e%2e%2fescape.zip")
    with pytest.raises(ValueError):
        safe_supplement_path(paper_dir, "malware.exe")

    pdf_bytes = _make_pdf(tmp_path / "si_src.pdf", text_per_page="SI Table").read_bytes()
    zip_bytes = _make_zip_bytes("table_s1.csv", b"plot,brix\nA1,21.4\n")

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/si_table.csv"):
            return httpx.Response(200, content=b"variety,ton_per_ha\nGT42,108.5\n")
        if u.endswith("/si_bundle.zip"):
            return httpx.Response(200, content=zip_bytes, headers={"content-type": "application/zip"})
        if u.endswith("/si_doc.pdf"):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if u.endswith("/login_trap.pdf"):
            return httpx.Response(200, content=b"<html><body>Login Required</body></html>", headers={"content-type": "text/html"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dl = SupplementDownloader(client=client)
        outcomes = dl.download_many(
            paper_dir,
            [
                "https://publisher.example/supp/si_table.csv",
                "https://publisher.example/supp/si_bundle.zip",
                "https://publisher.example/supp/si_doc.pdf",
                ("https://publisher.example/supp/si_table.csv", "../../outside.csv"),
                "https://publisher.example/supp/%2e%2e/escape.xlsx",
                "https://publisher.example/supp/login_trap.pdf",
            ],
        )

    assert outcomes[0].ok and Path(outcomes[0].saved_path).parent == (paper_dir / "supplements")
    assert outcomes[1].ok and Path(outcomes[1].saved_path).name == "si_bundle.zip"
    assert outcomes[2].ok and Path(outcomes[2].saved_path).name == "si_doc.pdf"
    assert outcomes[3].ok is False and outcomes[3].error_code == "path_traversal_or_extension_blocked"
    assert outcomes[4].ok is False and outcomes[4].error_code == "path_traversal_or_extension_blocked"
    assert outcomes[5].ok is False and outcomes[5].error_code == "html_not_binary"
    assert not (tmp_path / "outside.csv").exists()


# ==============================================================================
# 5. V1-Compatible Archiver, V1 Importer & Citation Exporters Tests
# ==============================================================================


def test_v1_archiver_importer_and_exporters(tmp_path: Path) -> None:
    src_pdf = _make_pdf(tmp_path / "src.pdf", text_per_page="Nitrogen uptake in Saccharum officinarum.")
    lib_dir = tmp_path / "library"
    archiver = PaperArchiver(lib_dir)

    paper = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1016/j.fcr.2024.109001"),
        doi="10.1016/j.fcr.2024.109001",
        title="Nitrogen uptake in Saccharum officinarum",
        authors=["Zhang Wei", "Smith, John"],
        abstract="Field assessment across subtropical plots.",
        journal="Field Crops Research",
        year=2024,
        url="https://doi.org/10.1016/j.fcr.2024.109001",
        topic_slug="sugarcane-agronomy",
        tags=["sugarcane", "nitrogen"],
        llm_score=8.7,
        llm_reason="核心甘蔗农艺研究",
    )
    asset = archiver.archive(paper, src_pdf, channel="oa:unpaywall")
    assert asset.pdf_path.is_file()
    assert asset.md_path.is_file()
    assert asset.meta_path.is_file()
    assert asset.bib_path.is_file()
    assert asset.pdf_path.parent == lib_dir / "sugarcane-agronomy" / "2024" / paper.canonical_id

    meta_json = json.loads(asset.meta_path.read_text(encoding="utf-8"))
    assert meta_json["schema_version"] == 1
    assert meta_json["files"] == {
        "pdf": "paper.pdf",
        "markdown": "paper.md",
        "bibtex": "citation.bib",
        "metadata": "metadata.json",
    }
    assert meta_json["sha256"] == compute_sha256(asset.pdf_path)

    # Create a legacy PaperPipe-V1 directory manually (without V2 fields) and test import_v1_library
    v1_lib = tmp_path / "legacy_v1_library"
    v1_cid = make_canonical_id(doi="10.1016/j.rse.2021.112233")
    v1_item_dir = v1_lib / "remote-sensing" / "2021" / v1_cid
    v1_item_dir.mkdir(parents=True)
    _make_pdf(v1_item_dir / "paper.pdf", text_per_page="Legacy V1 Sentinel-2 crop mapping.")
    (v1_item_dir / "paper.md").write_text("# Legacy V1 Markdown\n\nSentinel-2 crop mapping.", encoding="utf-8")
    v1_rec = PaperRecord(
        canonical_id=v1_cid,
        doi="10.1016/j.rse.2021.112233",
        title="Legacy V1 Sentinel-2 Crop Mapping",
        authors=["Alice Chen"],
        journal="Remote Sensing of Environment",
        year=2021,
        topic_slug="remote-sensing",
    )
    (v1_item_dir / "citation.bib").write_text(build_bibtex(v1_rec), encoding="utf-8")
    v1_meta_raw = json.dumps(
        {
            "schema_version": 1,
            "canonical_id": v1_cid,
            "doi": "10.1016/j.rse.2021.112233",
            "title": "Legacy V1 Sentinel-2 Crop Mapping",
            "authors": ["Alice Chen"],
            "journal": "Remote Sensing of Environment",
            "year": 2021,
            "topic_slug": "remote-sensing",
            "download_channel": "carsi",
            "sha256": compute_sha256(v1_item_dir / "paper.pdf"),
            "pages": 1,
            "size_bytes": (v1_item_dir / "paper.pdf").stat().st_size,
            "md_chars": 46,
            "files": {
                "pdf": "paper.pdf",
                "markdown": "paper.md",
                "bibtex": "citation.bib",
                "metadata": "metadata.json",
            },
            "archived_at": "2025-05-01T00:00:00Z",
        },
        ensure_ascii=False,
        indent=2,
    )
    v1_meta_path = v1_item_dir / "metadata.json"
    v1_meta_path.write_text(v1_meta_raw, encoding="utf-8")
    orig_mtime = v1_meta_path.stat().st_mtime_ns

    db = PaperPipeDB(tmp_path / "v2.db")
    imp_res = import_v1_library(v1_lib, db)
    assert imp_res["scanned"] == 1
    assert imp_res["imported"] == 1
    assert imp_res["errors"] == []
    # Verify legacy files were NOT modified
    assert v1_meta_path.stat().st_mtime_ns == orig_mtime
    assert v1_meta_path.read_text(encoding="utf-8") == v1_meta_raw

    db_paper = db.get_paper(v1_cid)
    assert db_paper is not None
    assert db_paper.status == "archived"
    assert db_paper.pdf_path == str(v1_item_dir / "paper.pdf")

    # Second scan is idempotent (skipped_existing)
    imp_res2 = import_v1_library(v1_lib, db)
    assert imp_res2["imported"] == 0
    assert imp_res2["skipped_existing"] == 1

    # Citation Exporters (BibTeX, RIS, CSL-JSON, Zotero JSON)
    papers_for_export = [paper, v1_rec]
    bib = export_bibtex(papers_for_export)
    assert "@article{" in bib and "10.1016/j.fcr.2024.109001" in bib

    ris = export_ris(papers_for_export)
    assert "TY  - JOUR" in ris
    assert "AU  - Zhang Wei" in ris
    assert "DO  - 10.1016/j.rse.2021.112233" in ris
    assert ris.count("ER  - ") == 2

    csl = json.loads(export_csl_json(papers_for_export))
    assert len(csl) == 2
    assert csl[0]["type"] == "article-journal"
    assert csl[0]["issued"] == {"date-parts": [[2024]]}
    assert csl[0]["author"][1] == {"family": "Smith", "given": "John"}

    zot = json.loads(export_zotero_json(papers_for_export))
    assert len(zot) == 2
    assert zot[0]["itemType"] == "journalArticle"
    assert zot[0]["publicationTitle"] == "Field Crops Research"
    assert zot[0]["tags"] == [{"tag": "sugarcane"}, {"tag": "nitrogen"}]


# ==============================================================================
# 6. Bidirectional Sinks (RAGFlow, CropCanon, LocalExport, Webhook) Tests
# ==============================================================================


def test_ragflow_and_cropcanon_bidirectional_sinks_idempotent(tmp_path: Path) -> None:
    db = PaperPipeDB(tmp_path / "sinks.db")
    pdf_path = _make_pdf(tmp_path / "paper.pdf", text_per_page="RAGFlow CropCanon Sync")
    md_path = tmp_path / "paper.md"
    md_path.write_text("# Sync Test\n\nContent for RAG indexing.", encoding="utf-8")
    bib_path = tmp_path / "citation.bib"
    bib_path.write_text("@article{test2024, title={Sync Test}}\n", encoding="utf-8")
    sha = compute_sha256(pdf_path)

    paper = PaperRecord(
        canonical_id="doi_sync_001",
        doi="10.1016/j.compag.2024.0001",
        title="Sync Test Paper",
        authors=["Tester One"],
        journal="Computers and Electronics in Agriculture",
        year=2024,
        topic_slug="sugarcane",
        pdf_path=str(pdf_path),
        md_path=str(md_path),
        bib_path=str(bib_path),
        sha256=sha,
        tags=["rag", "sugarcane"],
    )
    db.upsert_archived_record(paper)

    # --- RAGFlowSink ---
    rf_calls: list[tuple[str, str]] = []
    rf_poll_state = {"run": "DONE", "progress": 1.0, "chunk_count": 42}

    def rf_handler(request: httpx.Request) -> httpx.Response:
        rf_calls.append((request.method, str(request.url)))
        u = str(request.url)
        if request.method == "POST" and u.endswith("/api/v1/datasets/ds_1/documents"):
            return httpx.Response(200, json={"code": 0, "data": [{"id": "rf_doc_99"}]})
        if request.method == "POST" and u.endswith("/api/v1/datasets/ds_1/chunks"):
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"document_ids": ["rf_doc_99"]}
            return httpx.Response(200, json={"code": 0, "data": True})
        if request.method == "GET" and "/api/v1/datasets/ds_1/documents" in u:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"docs": [{"id": "rf_doc_99", **rf_poll_state}]}},
            )
        return httpx.Response(404, json={"code": 404})

    with httpx.Client(transport=httpx.MockTransport(rf_handler)) as client:
        rf_sink = RAGFlowSink(
            base_url="http://ragflow.local",
            api_key="rf-test-key",
            dataset_id="ds_1",
            db=db,
            client=client,
        )
        out1 = rf_sink.push(paper)
        assert out1.ok is True
        assert out1.skipped_already_synced is False
        assert out1.remote_document_id == "rf_doc_99"
        assert out1.status == "parsing"
        assert len(rf_calls) == 2

        sync_rec = db.get_sync_record(paper.canonical_id, "ragflow")
        assert sync_rec is not None
        assert sync_rec.remote_document_id == "rf_doc_99"
        assert sync_rec.remote_dataset_id == "ds_1"
        assert sync_rec.content_sha256 == sha

        # Second push with same sha256 must skip idempotently without HTTP upload
        out2 = rf_sink.push(paper)
        assert out2.ok is True
        assert out2.skipped_already_synced is True
        assert out2.remote_document_id == "rf_doc_99"
        assert len(rf_calls) == 2

        # Poll status transitions parsing -> ready in DB
        polled = rf_sink.poll_status(paper)
        assert polled.ok is True
        assert polled.status == "ready"
        sync_rec_after = db.get_sync_record(paper.canonical_id, "ragflow")
        assert sync_rec_after is not None and sync_rec_after.status == "ready"

    # --- CropCanonSink ---
    cc_calls: list[tuple[str, str]] = []

    def cc_handler(request: httpx.Request) -> httpx.Response:
        cc_calls.append((request.method, str(request.url)))
        if request.method == "POST" and str(request.url).endswith("/api/v1/documents/sync"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["canonical_id"] == paper.canonical_id
            assert "Content for RAG indexing" in body["markdown"]
            assert "@article{test2024" in body["citation_bibtex"]
            return httpx.Response(
                200,
                json={"document_id": "cc_doc_777", "collection_id": "cane_kb", "status": "synced"},
            )
        if request.method == "GET" and str(request.url).endswith("/api/v1/documents/cc_doc_777"):
            return httpx.Response(200, json={"document_id": "cc_doc_777", "status": "indexed"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(cc_handler)) as client:
        cc_sink = CropCanonSink(
            base_url="http://cropcanon.local",
            api_key="cc-test-key",
            collection_id="cane_kb",
            db=db,
            client=client,
        )
        c1 = cc_sink.push(paper)
        assert c1.ok and c1.remote_document_id == "cc_doc_777" and not c1.skipped_already_synced
        c2 = cc_sink.push(paper)
        assert c2.ok and c2.skipped_already_synced is True
        assert len(cc_calls) == 1

        c_poll = cc_sink.poll_status(paper)
        assert c_poll.status == "ready"
        cc_rec = db.get_sync_record(paper.canonical_id, "cropcanon")
        assert cc_rec is not None and cc_rec.remote_document_id == "cc_doc_777" and cc_rec.status == "ready"

    # --- LocalExportSink & WebhookSink ---
    export_dir = tmp_path / "local_exports"
    loc = LocalExportSink(export_dir, prefer_markdown=True, db=db)
    loc_out1 = loc.push(paper)
    assert loc_out1.ok and Path(loc_out1.remote_document_id).is_file()
    loc_out2 = loc.push(paper)
    assert loc_out2.skipped_already_synced is True
    assert (export_dir / "manifest.jsonl").is_file()

    webhook_payloads: list[dict[str, Any]] = []

    def wh_handler(request: httpx.Request) -> httpx.Response:
        webhook_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(202, json={"accepted": True})

    with httpx.Client(transport=httpx.MockTransport(wh_handler)) as client:
        wh = WebhookSink(url="http://hooks.local/paperpipe", bearer_token="wh-tok", db=db, client=client)
        wh_out = wh.push(paper)
    assert wh_out.ok is True
    assert webhook_payloads[0]["event"] == "paper.archived"
    assert webhook_payloads[0]["canonical_id"] == paper.canonical_id


# ==============================================================================
# 7. Daemon Window Splitting & Ops Health / Alerting Tests
# ==============================================================================


def test_daemon_window_splitting_and_ops_health_alerts(tmp_path: Path) -> None:
    db = PaperPipeDB(tmp_path / "ops.db")
    db.upsert_topic(TopicCreate(slug="sugarcane", name="Sugarcane", queries=["sugarcane"], schedule_hours=24))

    oa_cand = CandidatePaper(
        doi="10.1016/j.oa.2024.1",
        title="Open Access Sugarcane Paper",
        oa_url="https://example.org/oa.pdf",
    )
    paywall_cand = CandidatePaper(
        doi="10.1016/j.paywall.2024.2",
        title="Paywalled Sugarcane Paper",
    )

    carsi_called_for: list[str] = []

    def discover_fn(_topic: Topic) -> list[CandidatePaper]:
        return [oa_cand, paywall_cand]

    def screen_fn(_topic: Topic, papers: list[PaperRecord]) -> dict[str, tuple[float, bool, str, list[str]]]:
        return {p.canonical_id: (9.0, True, "relevant", ["sugarcane"]) for p in papers}

    def oa_download_fn(paper: PaperRecord) -> bool | str:
        if paper.oa_url:
            return "oa:direct"
        return False

    def carsi_download_fn(paper: PaperRecord) -> bool | str:
        carsi_called_for.append(paper.canonical_id)
        return "carsi:elsevier"

    daemon = PaperPipeDaemon(
        db=db,
        window_cfg=CarsiWindowConfig(enabled=True, start_hour=7, end_hour=23, timezone_name="Asia/Shanghai"),
        discover_fn=discover_fn,
        screen_fn=screen_fn,
        oa_download_fn=oa_download_fn,
        carsi_download_fn=carsi_download_fn,
    )

    # 1. Outside CARSI window: 02:15 Asia/Shanghai == 18:15 UTC previous day
    outside_now = datetime(2026, 5, 10, 18, 15, tzinfo=UTC)
    tick_out = daemon.tick(now=outside_now)
    assert tick_out.carsi_allowed is False
    assert tick_out.oa_rss_screening_allowed is True
    assert tick_out.topics_executed == ["sugarcane"]
    assert tick_out.oa_tasks_executed == 2
    assert tick_out.carsi_tasks_executed == 0
    assert carsi_called_for == []
    assert tick_out.carsi_deferred == [paywall_cand.canonical_id()]

    oa_rec = db.get_paper(oa_cand.canonical_id())
    pw_rec = db.get_paper(paywall_cand.canonical_id())
    assert oa_rec is not None and oa_rec.status == "archived"
    assert pw_rec is not None and pw_rec.status == "deferred_window"

    # 2. Still within 24h cadence: inside window 10:30 Asia/Shanghai (02:30 UTC same day)
    # Topic is NOT due yet, yet deferred_window paper resumes automatically!
    inside_now = datetime(2026, 5, 11, 2, 30, tzinfo=UTC)
    tick_in = daemon.tick(now=inside_now)
    assert tick_in.carsi_allowed is True
    assert tick_in.topics_due == []
    assert tick_in.deferred_resumed == [paywall_cand.canonical_id()]
    assert carsi_called_for == [paywall_cand.canonical_id()]

    pw_resumed = db.get_paper(paywall_cand.canonical_id())
    assert pw_resumed is not None and pw_resumed.status == "archived" and pw_resumed.download_channel == "carsi:elsevier"

    # 3. OpsHealthMonitor & AlertDispatcher (Webhook / Feishu / WeCom / Email)
    for _ in range(3):
        db.record_publisher_outcome("elsevier", "Elsevier", "international_builtin", "carsi", "failed", "timeout")
    db.record_publisher_outcome("springer", "Springer", "international_builtin", "carsi", "archived", "ok")
    db.upsert_auth_task(
        AuthChallengeTask(
            task_id="auth_1",
            channel="webvpn",
            institution="gxu",
            publisher="cnki",
            identifier="10.1000/cn",
            reason="SMS 2FA required",
            status="pending",
            created_at="2026-05-10T00:00:00Z",
        )
    )

    monitor = OpsHealthMonitor(db, min_success_rate=0.7, stale_auth_minutes=30)
    report = monitor.evaluate(now=inside_now)
    assert report.should_alert is True
    assert report.overall_status == "critical"
    assert report.pending_auth_count == 1
    assert report.pending_auth_by_channel == {"webvpn": 1}
    assert "elsevier" in report.unhealthy_publishers
    alert_codes = {a.code for a in report.alerts}
    assert {"auth_backlog", "low_publisher_success_rate"} <= alert_codes

    captured_requests: list[tuple[str, dict[str, Any]]] = []

    def alert_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((str(request.url), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"ok": True})

    captured_emails: list[Any] = []
    with httpx.Client(transport=httpx.MockTransport(alert_handler)) as client:
        dispatcher = AlertDispatcher(client=client)
        w_out = dispatcher.send_webhook("http://ops.local/hook", report)
        f_out = dispatcher.send_feishu("http://feishu.local/bot", report, secret="feishu-test-sec")
        c_out = dispatcher.send_wecom("http://wecom.local/bot", report)
        e_out = dispatcher.send_email(
            report,
            sender="paperpipe@example.org",
            recipients=["ops@example.org"],
            smtp_sender=captured_emails.append,
        )

    assert w_out.ok and f_out.ok and c_out.ok and e_out.ok
    assert len(captured_requests) == 3

    wh_body = captured_requests[0][1]
    assert wh_body["event"] == "paperpipe.ops.alert"
    assert wh_body["severity"] == "critical"

    feishu_body = captured_requests[1][1]
    assert feishu_body["msg_type"] == "interactive"
    assert "sign" in feishu_body and "timestamp" in feishu_body
    assert feishu_body["card"]["header"]["template"] == "red"

    wecom_body = captured_requests[2][1]
    assert wecom_body["msgtype"] == "markdown"
    assert "PaperPipe Ops Health" in wecom_body["markdown"]["content"]

    assert len(captured_emails) == 1
    assert "PaperPipe Ops Health" in str(captured_emails[0]["Subject"])

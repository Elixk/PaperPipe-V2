"""A3/A11 PaperPipe-V1 backward compatibility & PaperPipe-V2 end-to-end integration tests."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pymupdf
from fastapi.testclient import TestClient

# Verify V1 top-level backward-compatible import paths still work cleanly
from paperpipe.api import create_app
from paperpipe.archiver import PaperArchiver, compute_sha256
from paperpipe.config import load_config
from paperpipe.core.models import AuthChallengeTask, CandidatePaper, PaperRecord
from paperpipe.db import PaperPipeDB
from paperpipe.discovery import merge_candidates, reconstruct_openalex_abstract
from paperpipe.mcp_server import create_mcp_server
from paperpipe.models import make_canonical_id
from paperpipe.pipeline import PaperPipeService
from paperpipe.router import DownloadRouter, is_valid_pdf_file, pick_best_pdf


def _make_pdf_bytes(text: str = "Sugarcane precision agriculture deep learning", pages: int = 2) -> bytes:
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"Page {i + 1}\n{text}\n" + ("smart farming " * 30))
    raw = doc.tobytes()
    doc.close()
    if len(raw) < 6000:
        raw = raw + b"\n%" + b"0" * (6000 - len(raw)) + b"\n"
    return raw


def _create_v1_historical_library(lib_dir: Path) -> tuple[str, Path]:
    doi = "10.1016/j.cropro.2023.106360"
    cid = make_canonical_id(doi=doi)
    item_dir = lib_dir / "sugarcane-smart-ag" / "2023" / cid
    item_dir.mkdir(parents=True, exist_ok=True)

    pdf_bytes = _make_pdf_bytes("Historical V1 Sugarcane Crop Protection Paper")
    pdf_path = item_dir / "paper.pdf"
    pdf_path.write_bytes(pdf_bytes)
    sha = compute_sha256(pdf_path)

    (item_dir / "paper.md").write_text(
        "# Weed Detection in Sugarcane\n\nHistorical markdown produced by PaperPipe-V1.\n",
        encoding="utf-8",
    )
    (item_dir / "citation.bib").write_text(
        f"@article{{smith2023_{cid[:12]},\n  title = {{Weed Detection in Sugarcane}},\n  year = {{2023}},\n  doi = {{{doi}}},\n}}\n",
        encoding="utf-8",
    )
    meta = {
        "schema_version": 1,
        "canonical_id": cid,
        "doi": doi,
        "arxiv_id": "",
        "title": "Weed Detection in Sugarcane",
        "authors": ["Alice Smith", "Bob Chen"],
        "abstract": "Deep learning framework for weed detection in sugarcane fields.",
        "journal": "Crop Protection",
        "year": 2023,
        "published_date": "2023-06-01",
        "language": "en",
        "url": f"https://doi.org/{doi}",
        "oa_url": "",
        "topic_slug": "sugarcane-smart-ag",
        "discovery_source": "openalex",
        "download_channel": "institutional:carsi:Elsevier",
        "llm_score": 8.8,
        "llm_reason": "Highly relevant to sugarcane precision farming",
        "tags": ["sugarcane", "weed-detection"],
        "sha256": sha,
        "pages": 2,
        "size_bytes": len(pdf_bytes),
        "md_chars": 72,
        "md_truncated": False,
        "files": {
            "pdf": "paper.pdf",
            "markdown": "paper.md",
            "bibtex": "citation.bib",
            "metadata": "metadata.json",
        },
        "archived_at": "2026-11-30T10:00:00Z",
    }
    (item_dir / "metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return cid, item_dir


def test_v1_historical_library_import_and_zero_redownload(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "v2_home")
    v1_lib = tmp_path / "v1_library"
    cid, item_dir = _create_v1_historical_library(v1_lib)

    called_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        return httpx.Response(500, text="network must not be called for already archived paper")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    svc = PaperPipeService(cfg, client=client)

    summary = svc.import_v1_library(v1_lib)
    assert summary["imported"] == 1
    assert summary["errors"] == []

    rec = svc.db.get_paper(cid)
    assert rec is not None
    assert rec.status == "archived"
    assert rec.title == "Weed Detection in Sugarcane"
    assert Path(rec.pdf_path).resolve() == (item_dir / "paper.pdf").resolve()

    # FTS5 / catalog search works on imported V1 paper
    found = svc.db.list_papers(query="sugarcane")
    assert any(p.canonical_id == cid for p in found)

    # Fetching the same DOI again MUST reuse the archived V1 four-file record without hitting network
    fetched = svc.fetch_single(
        "10.1016/j.cropro.2023.106360",
        topic_slug="sugarcane-smart-ag",
        title="Weed Detection in Sugarcane",
    )
    assert fetched.status == "archived"
    assert fetched.canonical_id == cid
    assert called_urls == []


def test_rest_api_v1_compatibility_and_v2_matrix_routes(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "api_home")
    pdf_bytes = _make_pdf_bytes("REST API Sync Fetch Integration Paper")

    def handler(req: httpx.Request) -> httpx.Response:
        if "paper.pdf" in str(req.url):
            return httpx.Response(200, content=pdf_bytes, headers={"Content-Type": "application/pdf"})
        return httpx.Response(404, text="not found")

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    svc = PaperPipeService(cfg, client=mock_client)
    app = create_app(cfg, service=svc)
    tc = TestClient(app)

    # Web console root
    r_root = tc.get("/")
    assert r_root.status_code == 200
    assert "PaperPipe" in r_root.text
    assert "view-matrix" in r_root.text
    assert "view-ops" in r_root.text

    # /api/health & /api/doctor
    r_health = tc.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["ok"] is True
    assert r_health.json()["service"] == "paperpipe"

    r_doc = tc.get("/api/doctor")
    assert r_doc.status_code == 200
    doc_data = r_doc.json()
    assert doc_data["node_required"] is False
    assert doc_data["legal_only"] is True
    assert doc_data["counts"]["international_builtin_34"] == 34
    assert doc_data["counts"]["international_gxu_new_12"] == 12
    assert doc_data["counts"]["international_publishers"] == 46
    assert doc_data["counts"]["total_publishers_and_cn"] >= 55
    assert doc_data["counts"]["federations"] == 7
    assert doc_data["counts"]["webvpn_universities"] >= 147
    assert doc_data["auth_isolation"]["carsi_profile_distinct_from_webvpn"] is True

    # Topics CRUD
    r_tcreate = tc.post(
        "/api/topics",
        json={
            "slug": "smart-ag",
            "name": "智慧农业",
            "queries": ["sugarcane deep learning"],
            "sources": ["openalex", "arxiv"],
            "min_if": 3.0,
            "cas_tiers": [1, 2],
        },
    )
    assert r_tcreate.status_code == 200
    assert r_tcreate.json()["topic"]["slug"] == "smart-ag"
    assert tc.get("/api/topics").json()["count"] == 1

    # Sync fetch paper & verify 4-file assets + multi-format citation export
    r_fetch = tc.post(
        "/api/papers/fetch?sync=true",
        json={
            "identifier": "10.1234/test.2026.001",
            "topic_slug": "smart-ag",
            "title": "Smart Sugarcane Canopy Mapping",
            "oa_url": "https://oa.example.org/paper.pdf",
        },
    )
    assert r_fetch.status_code == 200
    fetch_data = r_fetch.json()
    assert fetch_data["ok"] is True
    cid = fetch_data["paper"]["canonical_id"]
    assert fetch_data["paper"]["status"] == "archived"

    # V1 asset download routes
    assert tc.get(f"/api/papers/{cid}/file/pdf").status_code == 200
    assert tc.get(f"/api/papers/{cid}/file/md").status_code == 200
    assert tc.get(f"/api/papers/{cid}/file/meta").status_code == 200
    assert tc.get(f"/api/papers/{cid}/file/bib").status_code == 200

    # V2 citation exports
    assert "@article" in tc.get(f"/api/papers/{cid}/export?format=bibtex").text
    assert "TY  -" in tc.get(f"/api/papers/{cid}/export?format=ris").text
    assert "Smart Sugarcane Canopy Mapping" in tc.get(f"/api/papers/{cid}/export?format=csl-json").text

    # V2 publisher matrix >= 55 entries
    r_mat = tc.get("/api/publishers/matrix")
    assert r_mat.status_code == 200
    mat = r_mat.json()
    assert mat["count"] >= 55
    ids = {item["id"] for item in mat["publishers"]}
    assert {"elsevier", "springer", "proquest-pqdt", "emerald", "ebscohost", "sciengine", "cnki", "chaoxing", "airiti"}.issubset(ids)

    # V2 Auth takeover queue
    svc.db.upsert_auth_task(
        AuthChallengeTask(
            task_id="auth_2fa_001",
            channel="webvpn",
            institution="广西大学",
            reason="sms_2fa_required",
            action_url="https://vpn.gxu.edu.cn",
        )
    )
    assert tc.get("/api/auth/queue?status=pending").json()["count"] == 1
    assert tc.post("/api/auth/queue/auth_2fa_001/resolve").status_code == 200
    assert tc.get("/api/auth/queue?status=pending").json()["count"] == 0

    # Runs & entitlements routes
    assert tc.get("/api/runs").status_code == 200
    assert tc.get("/api/entitlements").status_code == 200
    assert tc.get("/api/sinks/records").status_code == 200
    assert tc.delete("/api/topics/smart-ag").status_code == 200


def test_mcp_server_registers_all_7_v1_tools_and_v2_tools(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "mcp_home")
    server, tools = create_mcp_server(cfg)
    assert server is not None
    v1_required = {
        "paperpipe_doctor",
        "paperpipe_list_topics",
        "paperpipe_upsert_topic",
        "paperpipe_run_topic",
        "paperpipe_fetch_paper",
        "paperpipe_search_library",
        "paperpipe_read_markdown",
    }
    assert v1_required.issubset(set(tools))
    assert "paperpipe_publisher_matrix" in tools
    assert "paperpipe_snowball" in tools
    assert "paperpipe_export_citations" in tools
    assert "paperpipe_import_v1_library" in tools


def test_download_router_carsi_window_and_entitlement_guards(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "router_home")
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if "emerald.com" in str(req.url) or "doi.org/10.1108" in str(req.url):
            return httpx.Response(
                200,
                text="<html><body><h1>Purchase PDF</h1><p>Buy this article for $35.00. Get Access.</p></body></html>",
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404, text="not found")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    router = DownloadRouter(cfg, db, client=client)

    paper = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1108/imds-01-2025-0001"),
        doi="10.1108/imds-01-2025-0001",
        title="Supply Chain Resilience Study",
        journal="Industrial Management & Data Systems",
        url="https://www.emerald.com/insight/content/doi/10.1108/imds-01-2025-0001/full/html",
    )

    # Outside CARSI window (02:30 Asia/Shanghai) -> cleanly deferred without hitting publisher
    tz_cst = timezone(timedelta(hours=8))
    outside_now = datetime(2026, 12, 2, 2, 30, tzinfo=tz_cst)
    out_deferred = router.download(paper, now=outside_now)
    assert out_deferred.success is False
    assert out_deferred.status == "deferred_window"
    assert out_deferred.next_window_at != ""

    # Inside CARSI window (14:00 Asia/Shanghai) -> paywall detected as no_entitlement and cached
    inside_now = datetime(2026, 12, 2, 14, 0, tzinfo=tz_cst)
    out_ent = router.download(paper, now=inside_now)
    assert out_ent.success is False
    assert out_ent.status == "no_entitlement"
    assert len(db.list_entitlements()) == 1

    # Verify V1 re-exports remain intact
    assert callable(is_valid_pdf_file)
    assert callable(pick_best_pdf)
    assert callable(PaperArchiver)
    assert reconstruct_openalex_abstract({"Hello": [0], "world": [1]}) == "Hello world"
    assert len(merge_candidates([CandidatePaper(doi="10.1000/a", title="A")])) == 1


def test_db_closes_sqlite_connections_without_fd_leak(tmp_path: Path) -> None:
    """Verify PaperPipeDB._connect closes every sqlite3.Connection on exit (prevents macOS EMFILE)."""
    import sqlite3

    import pytest

    db = PaperPipeDB(tmp_path / "fd_check.sqlite3")
    with db._connect() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    for i in range(300):
        db.upsert_candidate(
            CandidatePaper(doi=f"10.5555/fd-guard-{i}", title=f"FD Guard Paper {i}"),
            "fd-guard",
        )
    assert len(db.list_papers(limit=350)) == 300

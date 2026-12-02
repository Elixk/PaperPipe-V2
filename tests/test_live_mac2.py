"""Live target-host (mac2) end-to-end verification tests for PaperPipe-V2 (M1-M4).

Guarded by PAPERPIPE_RUN_LIVE=1 and @pytest.mark.live so default offline `pytest` stays 100% offline.
Always uses isolated data directory, isolated dual browser profiles, and an isolated port (never 8765).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from paperpipe.auth.proxy import detect_system_proxy
from paperpipe.core.config import load_config
from paperpipe.discovery.international.registry import InternationalDiscoveryRegistry
from paperpipe.download.oa.pdf_guard import is_valid_pdf_file
from paperpipe.pipeline import PaperPipeService

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("PAPERPIPE_RUN_LIVE") != "1",
        reason="Set PAPERPIPE_RUN_LIVE=1 to execute live network & target-host tests",
    ),
]


def test_live_m1_discovery_oa_archival_and_idempotency(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "live_m1_home")
    svc = PaperPipeService(cfg)

    # 1. Real pure-Python multi-source discovery (OpenAlex + arXiv + Crossref)
    reg = InternationalDiscoveryRegistry(cfg)
    cands, _warns = reg.search(
        "sugarcane precision agriculture deep learning",
        sources=["openalex", "arxiv", "crossref"],
        max_results=3,
    )
    assert len(cands) >= 2

    # 2. Real legal-only OA fetch + 4-file archival (known public arXiv paper)
    rec = svc.fetch_single(
        "1706.03762",
        topic_slug="live-oa-smoke",
        title="Attention Is All You Need",
    )
    assert rec.status == "archived", f"Expected archived, got {rec.status}: {rec.error_detail}"
    assert Path(rec.pdf_path).is_file() and is_valid_pdf_file(Path(rec.pdf_path))
    assert Path(rec.md_path).is_file() and Path(rec.md_path).stat().st_size > 500
    assert Path(rec.meta_path).is_file()
    assert Path(rec.bib_path).is_file()
    meta = json.loads(Path(rec.meta_path).read_text(encoding="utf-8"))
    assert meta["sha256"] == rec.sha256
    assert meta["pages"] > 0

    # 3. Idempotent re-fetch must keep same archived record
    rec2 = svc.fetch_single("1706.03762", topic_slug="live-oa-smoke")
    assert rec2.status == "archived"
    assert rec2.sha256 == rec.sha256


def test_live_proxy_readonly_detection() -> None:
    info = detect_system_proxy()
    assert info.source in ("scutil", "env", "env+scutil", "none")


def test_live_m4_snowball_real_doi(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "live_m4_home")
    svc = PaperPipeService(cfg)
    res = svc.run_snowball(
        "10.1038/nature14539",
        depth=1,
        direction="both",
        max_per_node=5,
        topic_slug="live-snowball",
    )
    assert res.unique_count >= 1
    assert len(svc.db.list_citation_edges()) >= 1


def test_live_cn_direct_chndoi_probe() -> None:
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        resp = client.get("https://www.chndoi.org/")
        assert resp.status_code < 500

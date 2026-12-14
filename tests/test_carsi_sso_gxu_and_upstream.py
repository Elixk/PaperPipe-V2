"""Falsifiable tests for P1 CARSI SSO/WAYF, P2 GXU Library & CN Browser Fallback, and P3 MIT Upstream Absorption."""

from __future__ import annotations

import http.server
import json
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from paperpipe.auth.browser_pool import (
    IsolatedBrowserPool,
    discover_warm_browser_cdp_url,
    read_devtools_active_port,
)
from paperpipe.auth.gxu_library import (
    find_gxu_discontinued_by_url,
    gxu_library_summary,
    list_gxu_discontinued,
    list_gxu_resources,
    resolve_gxu_resource_by_url,
)
from paperpipe.core.config import load_config
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, make_canonical_id
from paperpipe.download.domestic_cn.router_cn import DomesticCNRouter
from paperpipe.download.oa.racing import OARacingEngine
from paperpipe.download.publishers.browser_capture import (
    BrowserCaptureResult,
    BrowserPdfCapturer,
    extract_ieee_pdf_urls,
    is_bot_challenge_page,
)
from paperpipe.download.publishers.elsevier_api import (
    extract_main_pdf_eids,
    fetch_elsevier_api_pdf,
)
from paperpipe.download.publishers.registry import default_registry
from paperpipe.download.publishers.sso_navigator import (
    MAX_CHOOSER_REPEATS,
    SsoNavigator,
    has_institution_session_banner,
    is_idp_login_url,
    is_wayf_or_chooser_url,
    pick_institution_query,
    resolve_institution_identity,
    rewrite_platform_pdf_candidates,
)
from paperpipe.download.retry_policy import (
    classify_failure,
    is_retryable_status,
    parse_retry_after_seconds,
)
from paperpipe.download.router import DownloadRouter
from paperpipe.interfaces.api import create_app
from paperpipe.interfaces.cli import app as cli_app
from paperpipe.ops.upstream import check_upstream_repos, evaluate_license_gate
from paperpipe.pipeline import PaperPipeService
from paperpipe.workbench import TaskError, Workbench

TZ_SHANGHAI = timezone(timedelta(hours=8))


def _make_pdf_bytes(title: str, pages: int = 3) -> bytes:
    doc = pymupdf.open()
    try:
        for i in range(pages):
            pg = doc.new_page()
            lines = [f"{title} — Page {i + 1}"] + [
                f"Section {i + 1}.{j}: Cross-crop sugarcane to rice phenotyping metric {j * 17 + i * 31}."
                for j in range(1, 35)
            ]
            pg.insert_text((48, 48), "\n".join(lines), fontsize=9)
        return doc.tobytes(expand=True, deflate=False)
    finally:
        doc.close()


# ---------------------------------------------------------------------------
# P1: DevToolsActivePort discovery, lazy batch_session, SSO/WAYF, Workbench
# ---------------------------------------------------------------------------


def test_devtools_active_port_discovery_verifies_reachable_socket(tmp_path: Path) -> None:
    prof_live = tmp_path / "live_chrome"
    prof_live.mkdir()
    prof_dead = tmp_path / "dead_chrome"
    prof_dead.mkdir()
    prof_bad = tmp_path / "bad_chrome"
    prof_bad.mkdir()

    # Bind a real ephemeral loopback TCP port to simulate an active Chromium DevTools listener
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    live_port = srv.getsockname()[1]

    # Reserve and immediately close a port so it is guaranteed unreachable
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_sock.bind(("127.0.0.1", 0))
    dead_port = dead_sock.getsockname()[1]
    dead_sock.close()

    try:
        (prof_dead / "DevToolsActivePort").write_text(f"{dead_port}\n/devtools/browser/dead\n", encoding="utf-8")
        (prof_bad / "DevToolsActivePort").write_text("not-a-port\n/invalid\n", encoding="utf-8")
        (prof_live / "DevToolsActivePort").write_text(f"{live_port}\n/devtools/browser/live-id\n", encoding="utf-8")

        assert read_devtools_active_port(prof_dead, check_reachable=True, timeout_sec=0.1) is None
        assert read_devtools_active_port(prof_bad, check_reachable=False) is None
        ws_url = read_devtools_active_port(prof_live, check_reachable=True, timeout_sec=0.3)
        assert ws_url == f"ws://127.0.0.1:{live_port}/devtools/browser/live-id"

        discovered = discover_warm_browser_cdp_url(
            candidates=[("dead", prof_dead), ("bad", prof_bad), ("chrome", prof_live)],
            check_reachable=True,
        )
        assert discovered == ("chrome", ws_url)
    finally:
        srv.close()


def test_isolated_browser_pool_batch_session_is_lazy_and_reuses_live_context(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "batch_pool")
    cfg.ensure_dirs()
    pool = IsolatedBrowserPool(cfg, auto_discover_cdp=False)

    launches = 0
    closes = 0
    created_tabs: list[Any] = []

    class _Tab:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        def close(self) -> None:
            self._closed = True

    class _Ctx:
        def new_page(self) -> _Tab:
            t = _Tab(len(created_tabs) + 1)
            created_tabs.append(t)
            return t

    fake_ctx = _Ctx()
    first_tab = _Tab(0)

    def _fake_launch(channel: str, **_kw: Any):
        nonlocal launches
        launches += 1
        pool._active_contexts[channel] = (None, fake_ctx, False, pool.get_profile_dir(channel), True)
        return fake_ctx, first_tab

    def _fake_close(channel: str) -> None:
        nonlocal closes
        if channel in pool._active_contexts:
            pool._active_contexts.pop(channel)
            closes += 1

    pool.launch_persistent = _fake_launch  # type: ignore[method-assign]
    pool.close_channel = _fake_close  # type: ignore[method-assign]

    # 1. Pure OA batch: zero browsers launched!
    with pool.batch_session("carsi"):
        pass
    assert launches == 0
    assert closes == 0

    # 2. Multi-paper CARSI batch: launches ONCE, reuses context for 2nd & 3rd papers, closes ONLY on batch exit
    with pool.batch_session("carsi"):
        with pool.open_channel_context("carsi") as (ctx1, page1):
            assert ctx1 is fake_ctx and page1 is first_tab
        assert launches == 1 and closes == 0
        with pool.open_channel_context("carsi") as (ctx2, page2):
            assert ctx2 is fake_ctx and page2 is not first_tab
        assert page2.is_closed() is True
        assert launches == 1 and closes == 0
        with pool.open_channel_context("carsi") as (ctx3, page3):
            assert ctx3 is fake_ctx and page3 is not first_tab
        assert page3.is_closed() is True
        assert launches == 1 and closes == 0
    assert closes == 1


def test_sso_navigator_identity_guardrails_and_platform_pdf_rewrites(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "sso_unit")
    identity = resolve_institution_identity(cfg)
    assert "广西大学" in identity.aliases
    assert "Guangxi University" in identity.aliases
    assert "idp.gxu.edu.cn" in identity.idp_hosts

    # Hard IdP guardrails: never mistake IdP or OpenAthens login hosts for WAYF search pages
    assert is_idp_login_url("https://idp.gxu.edu.cn/idp/profile/SAML2/Redirect/SSO", identity) is True
    assert is_idp_login_url("https://login.openathens.net/auth", identity) is True
    assert is_idp_login_url("https://www.sciencedirect.com/science/article/pii/S0168169926011841", identity) is False

    # WAYF detection
    assert is_wayf_or_chooser_url("https://ds.carsi.edu.cn/ds/index.html") is True
    assert is_wayf_or_chooser_url("https://wayf.springernature.com/") is True
    assert is_wayf_or_chooser_url("https://fsso.cnki.net/") is True
    assert is_wayf_or_chooser_url("https://pubs.acs.org/action/ssostart") is True
    assert is_wayf_or_chooser_url("https://login.ebsco.com/?profId=ehost") is True
    assert is_bot_challenge_page("请稍候…", "<input name='cf-turnstile-response'/>", "https://www.sciencedirect.com/") is True

    # Locale-aware institution query
    assert pick_institution_query("https://fsso.cnki.net/", "<html>选择学校</html>", identity) == "广西大学"
    assert pick_institution_query("https://wayf.springernature.com/", "<html>Find your institution</html>", identity) == "Guangxi University"

    # Session banner detection (incl. ACS 2026 Silverchair at-institution dropdown)
    assert has_institution_session_banner("<div>Brought to you by Guangxi University</div>", identity) is True
    assert has_institution_session_banner("<div>Access through Guangxi University</div>", identity) is False
    assert has_institution_session_banner("<div>欢迎来自 广西大学 的机构用户</div>", identity) is True
    assert has_institution_session_banner('<button class="at-institution">Guangxi University</button>', identity) is True

    # Platform PDF rewrites (journals + book chapters + e-books)
    reg = default_registry()
    acs_pdfs = rewrite_platform_pdf_candidates("https://pubs.acs.org/doi/epdf/10.1021/acs.jafc.6c07582", "10.1021/acs.jafc.6c07582", reg.get_profile("acs"))
    assert "https://pubs.acs.org/doi/pdf/10.1021/acs.jafc.6c07582?download=true" in acs_pdfs

    # IEEE direct PDF stream & stamp viewer URL extraction
    assert extract_ieee_pdf_urls("https://ieeexplore.ieee.org/document/10487003") == [
        "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=10487003&ref=",
        "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=10487003",
    ]
    assert extract_ieee_pdf_urls("https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=10487003")[0].endswith(
        "arnumber=10487003&ref="
    )
    assert extract_ieee_pdf_urls("https://link.springer.com/article/10.1007/s11104-026-09204-0") == []

    siam_pdfs = rewrite_platform_pdf_candidates("https://epubs.siam.org/doi/book/10.1137/1.9781611976458", "10.1137/1.9781611976458")
    assert "https://epubs.siam.org/doi/pdf/10.1137/1.9781611976458?download=true" in siam_pdfs

    spr_chapter = rewrite_platform_pdf_candidates("https://link.springer.com/chapter/10.1007/978-3-032-31236-5_3", "10.1007/978-3-032-31236-5_3", reg.get_profile("springer"))
    assert "https://link.springer.com/content/pdf/10.1007/978-3-032-31236-5_3.pdf" in spr_chapter

    ieee_book = rewrite_platform_pdf_candidates("https://ieeexplore.ieee.org/book/9876543")
    assert "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=9876543" in ieee_book

    rsc_ch = rewrite_platform_pdf_candidates("https://pubs.rsc.org/en/content/chapterlanding/2025/bk/c12345")
    assert "https://pubs.rsc.org/en/content/chapterpdf/2025/bk/c12345" in rsc_ch

    jstor_pdf = rewrite_platform_pdf_candidates("https://www.jstor.org/stable/2171946")
    assert "https://www.jstor.org/stable/pdf/2171946.pdf" in jstor_pdf


def test_sso_navigator_headed_waits_for_human_turnstile_and_idp_while_headless_fails_fast(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "sso_wait")
    nav = SsoNavigator(cfg, bot_challenge_fn=is_bot_challenge_page)

    class _FakeTransitionPage:
        def __init__(self, states: list[tuple[str, str, str]]) -> None:
            self.states = states
            self.idx = 0
            self.evals = 0

        @property
        def url(self) -> str:
            return self.states[min(self.idx, len(self.states) - 1)][0]

        def title(self) -> str:
            return self.states[min(self.idx, len(self.states) - 1)][1]

        def content(self) -> str:
            return self.states[min(self.idx, len(self.states) - 1)][2]

        def evaluate(self, _script: str, _arg: Any = None) -> Any:
            self.evals += 1
            return None

        def wait_for_timeout(self, _ms: int) -> None:
            self.idx += 1

    # 1. Headless mode MUST fail fast without blocking
    p_headless = _FakeTransitionPage(
        [
            ("https://idp.gxu.edu.cn/idp/profile/SAML2/Redirect/SSO", "统一身份认证", '<input type="password">'),
        ]
    )
    out_hl = nav.drive_institutional_login(
        p_headless,
        article_url="https://pubs.acs.org/doi/10.1021/acs.jafc.6c07582",
        is_headed=False,
        interactive_wait_sec=0.0,
    )
    assert out_hl.state == "needs_human_auth"
    assert out_hl.detail == "idp_login_or_2fa_required"

    # 2. Headed mode waits in-place for user to clear Turnstile + IdP, then detects authenticated banner
    p_headed = _FakeTransitionPage(
        [
            ("https://www.sciencedirect.com/science/article/pii/S1", "Are you a robot?", "<div class='cf-turnstile'></div>"),
            ("https://idp.gxu.edu.cn/idp/profile/SAML2/Redirect/SSO", "统一身份认证", '<input type="password">'),
            ("https://www.sciencedirect.com/science/article/pii/S1", "Article", "<div>Brought to you by Guangxi University</div>"),
        ]
    )
    out_hd = nav.drive_institutional_login(
        p_headed,
        article_url="https://www.sciencedirect.com/science/article/pii/S1",
        is_headed=True,
        interactive_wait_sec=10.0,
    )
    assert out_hd.state == "ready"
    assert "waiting_human_challenge" in out_hd.events
    assert "institution_session_detected" in out_hd.events

    # 3. Repeated WAYF chooser circuit breaker reloads article URL once
    reloaded: list[str] = []

    class _LoopWayfPage:
        url = "https://wayf.springernature.com/?entity=foo"

        def title(self) -> str:
            return "Choose Institution"

        def content(self) -> str:
            return "<html><body>Find institution</body></html>"

        def evaluate(self, script: str, _arg: Any = None) -> Any:
            if "targets" in script:
                return {"text": "Guangxi University", "score": 200}
            return None

        def goto(self, u: str, **_kw: Any) -> None:
            reloaded.append(u)
            self.url = u

        def wait_for_timeout(self, _ms: int) -> None:
            pass

    loop_page = _LoopWayfPage()
    out_loop = nav.drive_institutional_login(
        loop_page,
        article_url="https://link.springer.com/article/10.1007/s11104-026-09204-0",
        is_headed=False,
        max_steps=MAX_CHOOSER_REPEATS + 4,
    )
    assert reloaded == ["https://link.springer.com/article/10.1007/s11104-026-09204-0"]
    assert "chooser_circuit_breaker_reload_article" in out_loop.events


def test_workbench_verify_auth_passes_real_target_url_to_carsi_login(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "wb_auth")
    cfg.ensure_dirs()
    svc = PaperPipeService(cfg, client=httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))))
    wb = Workbench(svc)

    captured_calls: list[dict[str, Any]] = []

    def _fake_login(**kwargs: Any):
        captured_calls.append(kwargs)
        return SimpleNamespace(status="valid")

    svc.router.carsi_broker.interactive_login = _fake_login  # type: ignore[method-assign]

    target_article = "https://www.sciencedirect.com/science/article/pii/S0168169926011841"
    result = {
        "canonical_id": "doi:10.1016/j.compag.2026.112586",
        "channel": "carsi:elsevier",
        "candidate": {"doi": "10.1016/j.compag.2026.112586", "url": target_article},
    }
    ok = wb._verify_auth(result, "login")
    assert ok is True
    assert len(captured_calls) == 1
    assert captured_calls[0]["target_url"] == target_article


# ---------------------------------------------------------------------------
# P2: GXU Library Resources (Journals, E-Books, Newspapers, 2026 Discontinued) & CN Browser Fallback
# ---------------------------------------------------------------------------


def test_gxu_library_catalog_covers_ebooks_newspapers_and_discontinued_guard(tmp_path: Path) -> None:
    summary = gxu_library_summary()
    assert summary["counts"]["ebooks"] >= 15
    assert summary["counts"]["newspapers"] >= 5
    assert summary["counts"]["carsi_capable"] >= 20
    assert summary["counts"]["discontinued_2026"] >= 8

    # Verify key newspaper & e-book entries from GXU official pages
    ebsco_news = resolve_gxu_resource_by_url("https://search.ebscohost.com/login.aspx?profile=ehost&defaultdb=nfh")
    assert ebsco_news is not None and ebsco_news.id == "gxu_ebsco_newspaper_source"

    siam_book = resolve_gxu_resource_by_url("https://epubs.siam.org/doi/book/10.1137/1.9781611976458")
    assert siam_book is not None and siam_book.resource_type == "ebook"

    huiya = resolve_gxu_resource_by_url("https://www.sslibrary.com/book/12345")
    assert huiya is not None and huiya.resource_type == "ebook"

    assert len(list_gxu_resources(resource_type="newspaper", access_mode="carsi")) >= 3
    assert any(d["id"] == "disc_keledge" for d in list_gxu_discontinued())

    # Discontinued detection
    disc_keledge = find_gxu_discontinued_by_url("https://www.keledge.com/book/999")
    assert disc_keledge is not None and disc_keledge["oa_allowed"] is False
    disc_pnas = find_gxu_discontinued_by_url("https://www.pnas.org/doi/10.1073/pnas.2400001121")
    assert disc_pnas is not None and disc_pnas["oa_allowed"] is True

    # DownloadRouter refuses non-OA discontinued GXU resource cleanly
    cfg = load_config(tmp_path / "gxu_disc")
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)
    http_client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    router = DownloadRouter(cfg, db, client=http_client)
    paper = PaperRecord(
        canonical_id=make_canonical_id(title="Keledge Ebook"),
        title="Keledge Ebook",
        url="https://www.keledge.com/book/999",
    )
    out = router.download(paper, now=datetime(2026, 12, 14, 14, 0, tzinfo=TZ_SHANGHAI))
    assert out.success is False
    assert out.status == "no_entitlement"
    assert out.error_code == "gxu_discontinued_2026"

    # Workbench _resolve accepts GXU e-book URL and rejects non-OA discontinued URL
    svc = PaperPipeService(cfg, client=http_client)
    wb = Workbench(svc)
    body_ok: dict[str, Any] = {"input": "https://epubs.siam.org/doi/book/10.1137/1.9781611976458"}
    wb._resolve(body_ok)
    assert len(body_ok["results"]) == 1
    with pytest.raises(TaskError, match="停订"):
        wb._resolve({"input": "https://www.keledge.com/book/999"})


def test_domestic_cn_router_browser_fallback_respects_carsi_window_and_archives_pdf(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "cn_browser")
    cfg.ensure_dirs()
    real_pdf = _make_pdf_bytes("中国知网全文文献测试", pages=3)

    class _FakeCapturer:
        _context_factory = object()

        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def capture(self, paper: PaperRecord, dest_pdf: Path, **kwargs: Any) -> BrowserCaptureResult:
            self.calls.append({"url": kwargs.get("article_url"), "pub_id": kwargs.get("pub_id")})
            dest_pdf.write_bytes(real_pdf)
            return BrowserCaptureResult(
                status="archived",
                detail="browser_cdp:cnki",
                pdf_url="https://kns.cnki.net/kcms/download?dflag=pdf",
                final_url=kwargs.get("article_url", ""),
                pdf_bytes=len(real_pdf),
            )

    http_403 = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403, text="blocked")))
    capturer = _FakeCapturer()
    cn_router = DomesticCNRouter(
        cfg,
        client=http_403,
        browser_capturer=capturer,
        enable_browser_fallback=True,
    )

    # 1. Outside CARSI window (02:30 Asia/Shanghai) -> deferred_window, browser NOT invoked
    res_off = cn_router.route(
        "https://kns.cnki.net/kcms2/article/abstract?v=abc123",
        tmp_path / "cn_off.pdf",
        now=datetime(2026, 12, 14, 2, 30, tzinfo=TZ_SHANGHAI),
    )
    assert res_off.success is False
    assert res_off.status == "deferred_window"
    assert capturer.calls == []

    # 2. Inside CARSI window (14:00 Asia/Shanghai) -> browser fallback captures PDF cleanly
    out_pdf = tmp_path / "cn_ok.pdf"
    res_ok = cn_router.route(
        "https://kns.cnki.net/kcms2/article/abstract?v=abc123",
        out_pdf,
        now=datetime(2026, 12, 14, 14, 0, tzinfo=TZ_SHANGHAI),
    )
    assert res_ok.success is True
    assert res_ok.status == "archived"
    assert res_ok.channel == "carsi_browser:cnki"
    assert out_pdf.read_bytes() == real_pdf
    assert len(capturer.calls) == 1


def test_api_and_cli_expose_gxu_library_and_auth_status(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "api_cli_gxu")
    cfg.ensure_dirs()
    client = TestClient(create_app(cfg))

    r_auth = client.get("/api/auth/status")
    assert r_auth.status_code == 200
    assert r_auth.json()["carsi"]["institution"] == "广西大学"

    r_gxu = client.get("/api/gxu/resources", params={"resource_type": "newspaper", "include_discontinued": "true"})
    assert r_gxu.status_code == 200
    payload = r_gxu.json()
    assert payload["count"] >= 5
    assert any(item["id"] == "gxu_ebsco_newspaper_source" for item in payload["resources"])
    assert len(payload["discontinued_2026"]) >= 8

    runner = CliRunner()
    res_cli = runner.invoke(cli_app, ["library", "gxu", "--type", "ebook", "--access", "carsi"])
    assert res_cli.exit_code == 0
    cli_data = json.loads(res_cli.stdout)
    assert cli_data["count"] >= 10

    res_auth = runner.invoke(cli_app, ["auth", "status", "--home", str(cfg.root_dir)])
    assert res_auth.exit_code == 0
    assert json.loads(res_auth.stdout)["carsi"]["institution"] == "广西大学"


# ---------------------------------------------------------------------------
# P3: Retry Policy, Elsevier FULL XML -> MAIN PDF, OpenAIRE v3, Upstream MIT Gate
# ---------------------------------------------------------------------------


def test_retry_policy_classifies_failures_and_parses_retry_after() -> None:
    assert is_retryable_status(429) is True
    assert is_retryable_status(503) is True
    assert is_retryable_status(403) is False
    assert classify_failure("http_503") == "transient"
    assert classify_failure("timeout") == "transient"
    assert classify_failure("cloudflare_or_bot_challenge") == "human_action"
    assert classify_failure("idp_login_or_2fa_required") == "human_action"
    assert classify_failure("no_entitlement") == "access_denied"
    assert classify_failure("gxu_discontinued_2026:keledge") == "access_denied"
    assert classify_failure("unknown_weird_err") == "attention_required"

    assert parse_retry_after_seconds("15") == 15.0
    assert parse_retry_after_seconds("999", max_delay=45.0) == 45.0
    assert parse_retry_after_seconds(None) is None


def test_elsevier_api_extracts_main_eid_rejects_preview_and_integrates_with_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_xml = """
    <full-text-retrieval-response>
      <objects>
        <object ref="mmc1" type="SUPPLEMENTARY">1-s2.0-S0168169926011841-mmc1.pdf</object>
        <object ref="gr1" type="IMAGE-THUMBNAIL">1-s2.0-S0168169926011841-gr1.jpg</object>
        <object ref="preview" type="PDF">1-s2.0-S0168169926011841-preview.pdf</object>
        <object ref="main" type="APPLICATION-PDF">1-s2.0-S0168169926011841-main.pdf</object>
      </objects>
    </full-text-retrieval-response>
    """
    eids = extract_main_pdf_eids(sample_xml)
    assert eids[0] == "1-s2.0-S0168169926011841-main.pdf"
    assert all("mmc1" not in e and "gr1" not in e for e in eids)

    one_page_preview = _make_pdf_bytes("Preview Only", pages=1)
    full_pdf = _make_pdf_bytes("Full Sugarcane Cellulose Lignin Article", pages=4)
    assert len(full_pdf) >= 10_000

    def _handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "/content/article/doi/" in u:
            assert request.headers.get("X-ELS-APIKey") == "test-key"
            return httpx.Response(200, text=sample_xml, headers={"Content-Type": "application/xml"})
        if "preview.pdf" in u:
            return httpx.Response(200, content=one_page_preview, headers={"Content-Type": "application/pdf"})
        if "main.pdf" in u:
            return httpx.Response(200, content=full_pdf, headers={"Content-Type": "application/pdf"})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    got, detail = fetch_elsevier_api_pdf("10.1016/j.indcrop.2026.124927", api_key="test-key", client=http)
    assert got == full_pdf
    assert detail == "elsevier_api:1-s2.0-S0168169926011841-main.pdf"

    # End-to-end DownloadRouter Tier 4 integration when ELSEVIER_API_KEY is configured
    monkeypatch.setenv("ELSEVIER_API_KEY", "test-key")
    cfg = load_config(tmp_path / "router_els_api")
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)
    router = DownloadRouter(cfg, db, client=http)
    paper = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1016/j.indcrop.2026.124927"),
        doi="10.1016/j.indcrop.2026.124927",
        title="Sugarcane SsSND1",
        url="https://www.sciencedirect.com/science/article/pii/S0168169926011841",
    )
    out = router.download(paper, now=datetime(2026, 12, 14, 15, 0, tzinfo=TZ_SHANGHAI))
    assert out.success is True
    assert out.channel == "carsi:elsevier"
    assert out.pdf_path and Path(out.pdf_path).read_bytes() == full_pdf


def test_openaire_graph_v3_extraction_and_racing_integration(tmp_path: Path) -> None:
    v3_payload = {
        "results": [
            {
                "mainTitle": "Mismatched DOI should be ignored",
                "pids": [{"scheme": "doi", "value": "10.9999/wrong"}],
                "instances": [
                    {"accessRight": {"code": "c_abf2", "label": "OPEN"}, "urls": ["https://repo.example/wrong.pdf"]}
                ],
            },
            {
                "mainTitle": "Target OA Paper",
                "pids": [{"scheme": "doi", "value": "https://doi.org/10.1016/j.test.2026.001"}],
                "instances": [
                    {"accessRight": {"code": "c_14cb", "label": "CLOSED"}, "urls": ["https://repo.example/closed.pdf"]},
                    {
                        "accessRight": {"code": "c_abf2", "label": "OPEN"},
                        "urls": [
                            "https://user:pass@bad.example/secret.pdf",
                            "https://doi.org/10.1016/j.test.2026.001",
                            "https://hal.science/hal-01234567",
                            "https://hal.science/hal-01234567/document.pdf",
                        ],
                    },
                ],
            },
        ]
    }
    urls = OARacingEngine._extract_openaire_v3_urls(v3_payload, "10.1016/j.test.2026.001")
    assert urls == [
        "https://hal.science/hal-01234567/document.pdf",
        "https://hal.science/hal-01234567",
    ]

    full_pdf = _make_pdf_bytes("OpenAIRE v3 Repository Full Text", pages=3)

    def _handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "api.openaire.eu/graph/v3/research-products" in u:
            return httpx.Response(200, json=v3_payload)
        if u == "https://hal.science/hal-01234567/document.pdf":
            return httpx.Response(200, content=full_pdf, headers={"Content-Type": "application/pdf"})
        return httpx.Response(404)

    cfg = load_config(tmp_path / "openaire_v3")
    cfg.ensure_dirs()
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    engine = OARacingEngine(cfg, client=client, allow_tor=False, strategy="legal_only")
    outcome = engine._try_openaire_oa(
        client,
        {"doi": "10.1016/j.test.2026.001", "title": "Target OA Paper", "arxiv_id": ""},
        tmp_path / "oa_v3.pdf",
    )
    assert outcome.attempt["ok"] is True
    assert outcome.candidate is not None
    assert Path(outcome.candidate.path).read_bytes() == full_pdf


def test_upstream_tracker_enforces_strict_mit_license_gate() -> None:
    assert evaluate_license_gate("MIT")[0] == "ALLOWED_MIT"
    assert evaluate_license_gate("AGPL-3.0")[0] == "BLOCKED_LICENSE"
    assert evaluate_license_gate("GPL-3.0-only")[0] == "BLOCKED_LICENSE"
    assert evaluate_license_gate(None)[0] == "REVIEW_LICENSE_REQUIRED"
    assert evaluate_license_gate("NOASSERTION")[0] == "REVIEW_LICENSE_REQUIRED"
    assert evaluate_license_gate("MIT", hard_blocked=True)[0] == "BLOCKED_LICENSE"

    def _gh_mock(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/Rimagination/scansci-pdf"):
            return httpx.Response(200, json={"license": {"spdx_id": "MIT"}, "pushed_at": "2026-12-13T21:00:00Z"})
        if path.endswith("/Rimagination/instsci"):
            return httpx.Response(200, json={"license": {"spdx_id": "MIT"}, "pushed_at": "2026-11-15T10:00:00Z"})
        if path.endswith("/dr-dumpling/PaperSearch"):
            return httpx.Response(200, json={"license": {"spdx_id": "AGPL-3.0"}, "pushed_at": "2026-12-12T10:00:00Z"})
        if path.endswith("/ustc-ai4science/academic-search"):
            return httpx.Response(200, json={"license": {"spdx_id": "MIT"}, "pushed_at": "2026-11-01T10:00:00Z"})
        if path.endswith("/Jarvis-Towne/paper-feed"):
            return httpx.Response(200, json={"license": None, "pushed_at": "2026-12-14T08:00:00Z"})
        if "/releases/latest" in path:
            if "PaperSearch" in path:
                return httpx.Response(200, json={"tag_name": "v0.9.4"})
            if "instsci" in path:
                return httpx.Response(200, json={"tag_name": "v0.2.0"})
            if "scansci-pdf" in path:
                return httpx.Response(200, json={"tag_name": "v1.21.0"})
            return httpx.Response(404)
        if "/commits" in path:
            return httpx.Response(200, json=[{"sha": "b9b692e123456", "commit": {"message": "latest"}}])
        return httpx.Response(404)

    report = check_upstream_repos(client=httpx.Client(transport=httpx.MockTransport(_gh_mock)))
    assert report["policy"] == "MIT_ONLY_STRICT"
    assert report["allowed_count"] == 3
    assert report["blocked_count"] == 1
    assert report["review_required_count"] == 1
    by_repo = {r["repo"]: r for r in report["repositories"]}
    assert by_repo["dr-dumpling/PaperSearch"]["license_gate"] == "BLOCKED_LICENSE"
    assert by_repo["Rimagination/instsci"]["up_to_date"] is True
    assert by_repo["Jarvis-Towne/paper-feed"]["license_gate"] == "REVIEW_LICENSE_REQUIRED"


def test_browser_capturer_embedded_iframe_and_context_request_pdf(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "iframe_capture")
    cfg.ensure_dirs()
    capturer = BrowserPdfCapturer(cfg, IsolatedBrowserPool(cfg, auto_discover_cdp=False))
    valid_pdf = _make_pdf_bytes("IEEE Visualization Full Paper", pages=4)
    seen_calls: list[tuple[str, dict[str, str]]] = []

    class _Resp:
        def __init__(self, ok: bool, payload: bytes) -> None:
            self.ok = ok
            self._payload = payload

        def body(self) -> bytes:
            return self._payload

    class _ReqApi:
        def get(self, url: str, *, headers: dict[str, str] | None = None, timeout: int = 30000) -> _Resp:
            seen_calls.append((url, dict(headers or {})))
            if "getPDF.jsp" in url:
                return _Resp(True, valid_pdf)
            return _Resp(True, b"<!doctype html><html><body>Not a PDF</body></html>")

    class _FakeCtx:
        request = _ReqApi()

        def cookies(self) -> list[dict[str, Any]]:
            return []

    class _FakePage:
        def evaluate(self, _js: str) -> list[str]:
            return [
                "/assets/mmc1_supplementary.pdf",
                "/viewer/html_placeholder.pdf",
                "/stampPDF/getPDF.jsp?tp=&arnumber=10487003&ref=",
            ]

    dest_pdf = tmp_path / "ieee_captured.pdf"
    stamp_url = "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=10487003"
    res = capturer._try_embedded_iframe_pdf(_FakePage(), _FakeCtx(), dest_pdf, "carsi", stamp_url)
    assert res is not None
    assert res.status == "archived"
    assert res.pdf_url == "https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=10487003&ref="
    assert dest_pdf.read_bytes() == valid_pdf
    # Supplementary iframe URL must be skipped before hitting context.request.get
    assert all("mmc1" not in u for u, _ in seen_calls)
    assert seen_calls[-1][1].get("Referer") == stamp_url


def test_sso_navigator_brings_headed_tab_to_front_on_challenge_not_headless(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "sso_front")
    nav = SsoNavigator(cfg, bot_challenge_fn=lambda t, _h, _u: "just a moment" in t.lower())

    class _ChallengePage:
        def __init__(self) -> None:
            self.url = "https://www.sciencedirect.com/science/article/pii/S0926669026023174"
            self.front_calls = 0

        def title(self) -> str:
            return "Just a moment..."

        def content(self) -> str:
            return "<html><body>Checking your browser</body></html>"

        def evaluate(self, _js: str, *_args: Any) -> None:
            return None

        def bring_to_front(self) -> None:
            self.front_calls += 1

        def wait_for_timeout(self, _ms: int) -> None:
            return None

    p_headless = _ChallengePage()
    out_hl = nav.drive_institutional_login(
        p_headless, article_url=p_headless.url, is_headed=False, interactive_wait_sec=1.0
    )
    assert out_hl.state == "needs_human_auth"
    assert p_headless.front_calls == 0

    p_headed = _ChallengePage()
    out_hd = nav.drive_institutional_login(
        p_headed, article_url=p_headed.url, is_headed=True, interactive_wait_sec=0.05
    )
    assert out_hd.state == "needs_human_auth"
    assert p_headed.front_calls == 1


# ---------------------------------------------------------------------------
# Real Chromium E2E Test: Publisher -> Auto SSO -> WAYF GXU -> IdP Consent -> View PDF -> CDP 204
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_real_chromium_auto_sso_wayf_idp_consent_and_cdp_pdf_capture(tmp_path: Path) -> None:
    if os.environ.get("PAPERPIPE_RUN_BROWSER", "").strip() != "1":
        pytest.skip("Set PAPERPIPE_RUN_BROWSER=1 to run real Chromium SSO/CDP test")

    real_pdf = _make_pdf_bytes("End-to-End Automated CARSI GXU Paper", pages=4)
    state = {"wayf_selected": False, "idp_consented": False, "pdf_hits": 0}

    class _SsoHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            cookie = self.headers.get("Cookie") or ""
            is_authed = "gxu_sso_ok=1" in cookie

            if parsed.path == "/science/article/pii/S0168169926099999":
                if not is_authed:
                    html = """<!doctype html><html><head><title>Login Needed - ScienceDirect</title></head>
                    <body><div id="body"><h1>Sign in to view full text</h1>
                    <a href="/user/institution/login" target="_blank">Access through your institution</a>
                    </div></body></html>"""
                else:
                    html = """<!doctype html><html><head><title>Entitled Article - ScienceDirect</title></head>
                    <body><div id="body">
                      <p>Brought to you by Guangxi University</p>
                      <a href="/science/article/pii/S0168169926099999/pdfft" target="_blank">View PDF</a>
                    </div></body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if parsed.path == "/user/institution/login":
                html = """<!doctype html><html><head><title>WAYF Institution Finder</title></head>
                <body>
                  <h1>Select your institution</h1>
                  <input id="searchInstitution" type="text" placeholder="Search institution" oninput="onSearch(this.value)"/>
                  <div id="results"></div>
                  <script>
                    function onSearch(v) {
                      if (v.toLowerCase().includes('guangxi')) {
                        document.getElementById('results').innerHTML =
                          '<a role="option" href="/idp/profile/SAML2/consent">Guangxi University (CARSI)</a>';
                      }
                    }
                  </script>
                </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if parsed.path == "/idp/profile/SAML2/consent":
                state["wayf_selected"] = True
                qs = parse_qs(parsed.query)
                if qs.get("proceed") == ["1"]:
                    state["idp_consented"] = True
                    self.send_response(302)
                    self.send_header("Set-Cookie", "gxu_sso_ok=1; Path=/")
                    self.send_header("Location", "/science/article/pii/S0168169926099999")
                    self.end_headers()
                    return
                html = """<!doctype html><html><head><title>Shibboleth Attribute Release</title></head>
                <body>
                  <p>Information to be provided to this service</p>
                  <form method="GET" action="/idp/profile/SAML2/consent">
                    <input type="hidden" name="proceed" value="1"/>
                    <button type="submit" name="_eventId_proceed">Accept</button>
                  </form>
                </body></html>"""
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))
                return

            if parsed.path == "/science/article/pii/S0168169926099999/pdfft":
                self.send_response(302)
                self.send_header("Location", "/assets/main.pdf")
                self.end_headers()
                return

            if parsed.path == "/assets/main.pdf":
                state["pdf_hits"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(real_pdf)))
                self.end_headers()
                self.wfile.write(real_pdf)
                return

            self.send_response(404)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SsoHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        cfg = load_config(tmp_path / "real_sso_e2e")
        cfg.ensure_dirs()
        pool = IsolatedBrowserPool(cfg, headless=True, auto_discover_cdp=False)
        capturer = BrowserPdfCapturer(cfg, pool)
        dest_pdf = tmp_path / "captured_sso.pdf"
        paper = PaperRecord(
            canonical_id=make_canonical_id(doi="10.1016/j.compag.2026.999999"),
            doi="10.1016/j.compag.2026.999999",
            title="Automated CARSI E2E",
            url=f"http://127.0.0.1:{port}/science/article/pii/S0168169926099999",
        )
        res = capturer.capture(
            paper,
            dest_pdf,
            channel="carsi",
            article_url=paper.url,
            headless=True,
            wait_sec=12.0,
        )
        assert res.status == "archived", f"Unexpected capture result: {res}"
        assert state["wayf_selected"] is True
        assert state["idp_consented"] is True
        assert state["pdf_hits"] >= 1
        assert dest_pdf.read_bytes() == real_pdf
    finally:
        server.shutdown()
        server.server_close()

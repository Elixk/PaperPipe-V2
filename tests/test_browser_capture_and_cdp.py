"""Falsifiable unit & real-Chromium tests for persistent browser pool, CDP PDF capture, and router fallback."""

from __future__ import annotations

import base64
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pytest

from paperpipe.auth.browser_pool import (
    AttachedContextProxy,
    IsolatedBrowserPool,
    find_chrome_executable,
    is_patchright_available,
    restore_profile_session_cookies,
    save_profile_session_cookies,
    wait_for_profile_release,
)
from paperpipe.core.config import load_config
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, make_canonical_id
from paperpipe.download.publishers.browser_capture import (
    BrowserPdfCapturer,
    CdpPdfInterceptor,
    SCIENCEDIRECT_VIEW_PDF_JS,
    decode_cdp_body,
    extract_ieee_stamp_url,
    extract_pmc_pdf_href,
    is_bot_challenge_page,
    is_supplementary_pdf_bytes,
    is_supplementary_pdf_url,
    should_intercept_cdp_response,
)
from paperpipe.download.router import DownloadRouter

TZ_SHANGHAI = timezone(timedelta(hours=8))


def _make_real_pdf(text: str, *, pages: int = 3) -> bytes:
    """Create a real multi-page PDF with PyMuPDF exceeding MIN_VALID_PDF_BYTES (4096)."""
    doc = pymupdf.open()
    for idx in range(pages):
        page = doc.new_page()
        unique_lines = "\n".join(
            f"Section {idx + 1}.{row:02d}: cross-crop point cloud completion metric cd_l2={0.0123 * (idx + 1) + row * 0.0007:.5f} f1={0.81 + row * 0.002:.4f} sample_{idx}_{row:03d}"
            for row in range(36)
        )
        body = f"{text}\n\nPage {idx + 1}\n{unique_lines}"
        page.insert_text((42, 48), body, fontsize=8)
    data = doc.tobytes(expand=True)
    doc.close()
    assert len(data) >= 4096
    return data


class _FakeCdpSession:
    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.bodies: dict[str, dict[str, Any]] = {}
        self.detached = False

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = dict(params or {})
        self.sent.append((method, payload))
        if method == "Fetch.getResponseBody":
            return self.bodies[payload["requestId"]]
        return {}

    def emit_paused(self, event: dict[str, Any]) -> None:
        self.handlers["Fetch.requestPaused"](event)

    def detach(self) -> None:
        self.detached = True


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "about:blank",
        title: str = "",
        html: str = "",
        opener: Any = None,
        on_goto: Any = None,
        on_evaluate: Any = None,
    ) -> None:
        self.url = url
        self._title = title
        self._html = html
        self._opener = opener
        self._on_goto = on_goto
        self._on_evaluate = on_evaluate
        self.closed = False
        self.goto_calls: list[str] = []

    def title(self) -> str:
        return self._title

    def content(self) -> str:
        return self._html

    def opener(self) -> Any:
        return self._opener

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def wait_for_selector(self, _sel: str, **_kw: Any) -> None:
        return None

    def goto(self, url: str, **_kw: Any) -> None:
        self.goto_calls.append(url)
        self.url = url
        if callable(self._on_goto):
            self._on_goto(self, url)

    def evaluate(self, script: str) -> Any:
        if callable(self._on_evaluate):
            return self._on_evaluate(self, script)
        return None


class _FakeContext:
    def __init__(self, *, initial_pages: list[Any] | None = None, cookies: list[dict[str, Any]] | None = None) -> None:
        self._pages: list[Any] = list(initial_pages or [])
        self._cookies: list[dict[str, Any]] = list(cookies or [])
        self.added_cookies: list[dict[str, Any]] = []
        self.listeners: dict[str, list[Any]] = {}
        self.cdp_sessions: dict[int, _FakeCdpSession] = {}
        self.closed = False

    @property
    def pages(self) -> list[Any]:
        return list(self._pages)

    def new_page(self) -> _FakePage:
        p = _FakePage()
        self._pages.append(p)
        return p

    def cookies(self) -> list[dict[str, Any]]:
        return list(self._cookies)

    def add_cookies(self, items: list[dict[str, Any]]) -> None:
        self.added_cookies.extend(items)
        self._cookies.extend(items)

    def on(self, event: str, handler: Any) -> None:
        self.listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Any) -> None:
        if event in self.listeners and handler in self.listeners[event]:
            self.listeners[event].remove(handler)

    def emit_page(self, page: Any) -> None:
        self._pages.append(page)
        for h in list(self.listeners.get("page", [])):
            h(page)

    def new_cdp_session(self, page: Any) -> _FakeCdpSession:
        sess = _FakeCdpSession()
        self.cdp_sessions[id(page)] = sess
        return sess

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self) -> None:
        self.browser_cdp = _FakeCdpSession()
        self.closed = False

    def new_browser_cdp_session(self) -> _FakeCdpSession:
        return self.browser_cdp

    def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. Persistent Profile Session Cookies, Lock Release, and Non-Destructive CDP Proxy
# ---------------------------------------------------------------------------


def test_session_cookies_persist_and_expire_cleanly(tmp_path: Path) -> None:
    profile = tmp_path / "carsi_prof"
    now = 1_800_000_000.0
    src_ctx = _FakeContext(
        cookies=[
            {"name": "_shibsession_1", "value": "tok1", "domain": ".sciencedirect.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True, "sameSite": "Lax"},
            {"name": "JSESSIONID", "value": "idp2", "domain": "idp.gxu.edu.cn", "path": "/", "expires": 0},
            {"name": "persistent_pref", "value": "keep_in_chrome", "domain": ".sciencedirect.com", "path": "/", "expires": now + 86400},
        ]
    )

    saved = save_profile_session_cookies(src_ctx, profile, now=now)
    assert saved == 2  # Only session cookies (expires <= 0), not persistent Chrome cookies

    # Fresh browser context restores both session cookies without expires field
    dst_ctx = _FakeContext()
    restored = restore_profile_session_cookies(dst_ctx, profile, now=now + 3600)
    assert restored == 2
    assert {c["name"] for c in dst_ctx.added_cookies} == {"_shibsession_1", "JSESSIONID"}
    assert all("expires" not in c for c in dst_ctx.added_cookies)

    # Expired session cookie snapshot (> max_age_sec) is NOT restored
    stale_ctx = _FakeContext()
    assert restore_profile_session_cookies(stale_ctx, profile, now=now + 20 * 3600, max_age_sec=18 * 3600) == 0
    assert stale_ctx.added_cookies == []


def test_attached_context_proxy_isolates_user_tabs_and_cookies() -> None:
    user_tab = _FakePage(url="https://mail.example.com/inbox")
    raw_ctx = _FakeContext(
        initial_pages=[user_tab],
        cookies=[{"name": "_shibsession_live", "value": "ok", "domain": "idp.gxu.edu.cn", "path": "/"}],
    )
    browser = _FakeBrowser()
    proxy = AttachedContextProxy(raw_ctx, browser)

    # User's pre-existing tab is invisible to proxy.pages
    assert proxy.pages == []

    # Owned tab and its popup are tracked; unrelated user popup is ignored
    owned_tab = proxy.new_page()
    assert proxy.pages == [owned_tab]

    seen_popups: list[Any] = []
    proxy.on("page", seen_popups.append)

    owned_popup = _FakePage(url="https://pdf.sciencedirectassets.com/a.pdf", opener=owned_tab)
    user_popup = _FakePage(url="https://news.example.com", opener=user_tab)
    raw_ctx.emit_page(owned_popup)
    raw_ctx.emit_page(user_popup)

    assert seen_popups == [owned_popup]
    assert proxy.pages == [owned_tab, owned_popup]

    # add_cookies MUST be a strict no-op (never mutate the user's running browser)
    proxy.add_cookies([{"name": "injected", "value": "bad", "domain": ".example.com", "path": "/"}])
    assert raw_ctx.added_cookies == []
    assert [c["name"] for c in proxy.cookies()] == ["_shibsession_live"]

    # Teardown closes ONLY owned tabs and resets download behavior; user tab & browser survive
    proxy.close_owned_tabs()
    assert owned_tab.closed is True
    assert owned_popup.closed is True
    assert user_tab.closed is False
    assert user_popup.closed is False
    assert raw_ctx.closed is False
    assert browser.closed is False
    assert ("Browser.setDownloadBehavior", {"behavior": "default"}) in browser.browser_cdp.sent


def test_wait_for_profile_release_succeeds_on_free_profile(tmp_path: Path) -> None:
    prof = tmp_path / "clean_profile"
    prof.mkdir()
    assert wait_for_profile_release(prof, timeout_sec=0.2) is True


# ---------------------------------------------------------------------------
# 2. CDP Fetch Interceptor: 302 Continue, Supplement Guard, 204 Fulfillment, Popups
# ---------------------------------------------------------------------------


def test_cdp_pdf_interceptor_handles_redirects_supplements_and_main_pdf() -> None:
    main_pdf = _make_real_pdf("Research Article\nAgriPoinTr: Point cloud completion with geometry-aware transformers", pages=4)
    supp_pdf = _make_real_pdf("Supplementary Material\nTable S1 Hyperparameters", pages=3)
    assert is_supplementary_pdf_bytes(supp_pdf) is True
    assert is_supplementary_pdf_bytes(main_pdf) is False

    ctx = _FakeContext()
    page = ctx.new_page()

    with CdpPdfInterceptor(ctx, page) as interceptor:
        cdp = ctx.cdp_sessions[id(page)]
        assert cdp.sent[0][0] == "Fetch.enable"

        # 1) 302 redirect on /pdfft -> must continueRequest, not capture
        cdp.emit_paused(
            {
                "requestId": "req-302",
                "request": {"url": "https://www.sciencedirect.com/science/article/pii/S0168169926011841/pdfft?md5=1"},
                "responseStatusCode": 302,
                "responseHeaders": [{"name": "Location", "value": "https://pdf.sciencedirectassets.com/main.pdf"}],
            }
        )
        assert interceptor.best_capture is None
        assert ("Fetch.continueRequest", {"requestId": "req-302"}) in cdp.sent

        # 2) Supplementary URL (mmc1.pdf) -> skipped and continued
        cdp.emit_paused(
            {
                "requestId": "req-supp-url",
                "request": {"url": "https://ars.els-cdn.com/content/image/1-s2.0-S2643651526000774-mmc1.pdf"},
                "responseStatusCode": 200,
                "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
            }
        )
        assert interceptor.best_capture is None
        assert ("Fetch.continueRequest", {"requestId": "req-supp-url"}) in cdp.sent

        # 3) Disguised supplement bytes (page 1 says Supplementary Material) -> rejected & continued
        cdp.bodies["req-supp-body"] = {
            "body": base64.b64encode(supp_pdf).decode("ascii"),
            "base64Encoded": True,
        }
        cdp.emit_paused(
            {
                "requestId": "req-supp-body",
                "request": {"url": "https://example.org/download/file.pdf"},
                "responseStatusCode": 200,
                "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
            }
        )
        assert interceptor.best_capture is None
        assert ("Fetch.continueRequest", {"requestId": "req-supp-body"}) in cdp.sent

        # 4) Real main-article PDF -> captured & fulfilled with HTTP 204 (keeps ~/Downloads clean)
        cdp.bodies["req-main"] = {
            "body": base64.b64encode(main_pdf).decode("ascii"),
            "base64Encoded": True,
        }
        cdp.emit_paused(
            {
                "requestId": "req-main",
                "request": {"url": "https://pdf.sciencedirectassets.com/271304/1-s2.0-S0168169926011841/main.pdf"},
                "responseStatusCode": 200,
                "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
            }
        )
        assert interceptor.best_capture is not None
        got_bytes, got_url = interceptor.best_capture
        assert got_bytes == main_pdf
        assert "sciencedirectassets.com" in got_url
        assert any(m == "Fetch.fulfillRequest" and p.get("responseCode") == 204 for m, p in cdp.sent)

    assert cdp.detached is True


def test_helper_predicates_and_url_extractors() -> None:
    assert should_intercept_cdp_response("https://pdf.sciencedirectassets.com/a.pdf", 200, {"Content-Type": "application/pdf"}) is True
    assert should_intercept_cdp_response("https://pdf.sciencedirectassets.com/a.pdf", 302, {"Content-Type": "application/pdf"}) is False
    assert should_intercept_cdp_response("https://ars.els-cdn.com/1-s2.0-X-mmc2.pdf", 200, {"Content-Type": "application/pdf"}) is False
    assert is_supplementary_pdf_url("https://example.org/MOESM1_ESM.pdf") is True
    assert decode_cdp_body({"body": base64.b64encode(b"%PDF-1.7").decode("ascii"), "base64Encoded": True}) == b"%PDF-1.7"
    assert decode_cdp_body({"body": "%PDF-1.4", "base64Encoded": False}) == b"%PDF-1.4"
    assert is_bot_challenge_page("Are you a robot?", "<div>cf-turnstile</div>", "https://www.sciencedirect.com/") is True
    assert is_bot_challenge_page("AgriPoinTr - ScienceDirect", "<div id='body'>Article</div>") is False
    assert extract_pmc_pdf_href(
        '<a href="pdf/plantphenomics.0117.pdf">PDF</a>',
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC10795496/",
    ) == "https://pmc.ncbi.nlm.nih.gov/articles/PMC10795496/pdf/plantphenomics.0117.pdf"
    assert extract_ieee_stamp_url("https://ieeexplore.ieee.org/document/10487003") == (
        "https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber=10487003"
    )


# ---------------------------------------------------------------------------
# 3. DownloadRouter CARSI Browser Fallback Integration (HTTP 403 -> CDP Capture / Turnstile / Paywall)
# ---------------------------------------------------------------------------


def test_download_router_falls_back_to_browser_on_403_and_archives_pdf(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "router_browser_ok")
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)
    real_pdf = _make_real_pdf("Research Article\nAgriPoinTr: Geometry-aware point cloud completion", pages=5)

    # Plain httpx hits Cloudflare 403 on ScienceDirect
    http_client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(403, text="<html>Just a moment...</html>"))
    )

    sd_url = "https://www.sciencedirect.com/science/article/pii/S0168169926011841"
    sd_html = "<html><head><title>AgriPoinTr - ScienceDirect</title></head><body><div id='body'>Full text access</div></body></html>"

    ctx = _FakeContext(
        cookies=[
            {"name": "_shibsession_gxu", "value": "live", "domain": "idp.gxu.edu.cn", "path": "/", "expires": -1},
        ]
    )

    def _on_eval(page: _FakePage, script: str) -> Any:
        if script == SCIENCEDIRECT_VIEW_PDF_JS:
            cdp = ctx.cdp_sessions[id(page)]
            cdp.bodies["sd-pdf-1"] = {
                "body": base64.b64encode(real_pdf).decode("ascii"),
                "base64Encoded": True,
            }
            cdp.emit_paused(
                {
                    "requestId": "sd-pdf-1",
                    "request": {"url": "https://pdf.sciencedirectassets.com/1-s2.0-S0168169926011841/main.pdf"},
                    "responseStatusCode": 200,
                    "responseHeaders": [{"name": "Content-Type", "value": "application/pdf"}],
                }
            )
            return {"text": "View PDF", "href": f"{sd_url}/pdfft?md5=abc&pid=1-s2.0-S0168169926011841-main.pdf"}
        return None

    page = _FakePage(url=sd_url, title="AgriPoinTr - ScienceDirect", html=sd_html, on_evaluate=_on_eval)

    @contextmanager
    def _fake_ctx_factory(_channel: str, **_kw: Any):
        yield ctx, page

    pool = IsolatedBrowserPool(cfg, lock=None)
    capturer = BrowserPdfCapturer(cfg, pool, context_factory=_fake_ctx_factory)
    router = DownloadRouter(
        cfg,
        db,
        client=http_client,
        enable_browser_fallback=True,
        browser_capturer=capturer,
    )
    capturer.carsi_broker = router.carsi_broker

    paper = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1016/j.compag.2026.112586"),
        doi="10.1016/j.compag.2026.112586",
        title="AgriPoinTr",
        journal="Computers and Electronics in Agriculture",
        url=sd_url,
    )
    inside_now = datetime(2026, 12, 3, 15, 0, tzinfo=TZ_SHANGHAI)
    outcome = router.download(paper, now=inside_now)

    assert outcome.success is True
    assert outcome.status == "archived"
    assert outcome.channel == "carsi:elsevier"
    assert outcome.pdf_path and Path(outcome.pdf_path).read_bytes() == real_pdf
    assert any(a["tier"] == "carsi_browser" and a["ok"] for a in outcome.attempts)
    # Verify read-only cookie sync persisted CARSI cookies into JsonCookieStore
    assert router.carsi_broker.load_session_cookies("carsi") != []


def test_download_router_browser_detects_turnstile_and_springer_no_entitlement(tmp_path: Path) -> None:
    cfg = load_config(tmp_path / "router_browser_states")
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)

    http_client = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(403, text="<html>Blocked</html>"))
    )

    # Case A: Cloudflare Turnstile -> needs_human_auth + registers AuthChallengeTask
    turnstile_page = _FakePage(
        url="https://www.sciencedirect.com/user/institution/login",
        title="Are you a robot?",
        html="<html><body><h1>Are you a robot?</h1><div class='cf-turnstile'></div></body></html>",
    )
    ctx_a = _FakeContext()

    @contextmanager
    def _ctx_turnstile(_channel: str, **_kw: Any):
        yield ctx_a, turnstile_page

    pool = IsolatedBrowserPool(cfg)
    router_a = DownloadRouter(
        cfg,
        db,
        client=http_client,
        enable_browser_fallback=True,
        browser_capturer=BrowserPdfCapturer(cfg, pool, context_factory=_ctx_turnstile),
    )
    paper_a = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1016/j.compag.2025.110547"),
        doi="10.1016/j.compag.2025.110547",
        title="UnPlantPC",
        url="https://www.sciencedirect.com/science/article/pii/S0168169925006532",
    )
    inside_now = datetime(2026, 12, 3, 15, 0, tzinfo=TZ_SHANGHAI)
    out_a = router_a.download(paper_a, now=inside_now)
    assert out_a.success is False
    assert out_a.status == "needs_human_auth"
    assert len(db.list_auth_tasks(status="pending")) >= 1

    # Case B: Springer LNCS chapter with Buy chapter -> no_entitlement & cached
    springer_page = _FakePage(
        url="https://link.springer.com/chapter/10.1007/978-981-96-9794-6_34",
        title="PPCC-CD | SpringerLink",
        html="<html><body><p>Access provided by Guangxi University</p><button>Buy chapter</button><p>Get Access</p></body></html>",
    )
    ctx_b = _FakeContext()

    @contextmanager
    def _ctx_springer(_channel: str, **_kw: Any):
        yield ctx_b, springer_page

    router_b = DownloadRouter(
        cfg,
        db,
        client=http_client,
        enable_browser_fallback=True,
        browser_capturer=BrowserPdfCapturer(cfg, pool, context_factory=_ctx_springer),
    )
    paper_b = PaperRecord(
        canonical_id=make_canonical_id(doi="10.1007/978-981-96-9794-6_34"),
        doi="10.1007/978-981-96-9794-6_34",
        title="PPCC-CD",
        journal="ICIC 2025",
        url="https://link.springer.com/chapter/10.1007/978-981-96-9794-6_34",
    )
    out_b = router_b.download(paper_b, now=inside_now)
    assert out_b.success is False
    assert out_b.status == "no_entitlement"
    assert len(db.list_entitlements()) == 1


# ---------------------------------------------------------------------------
# 4. Real Chromium End-to-End Test: target="_blank" -> _self + 302 + CDP Fetch
# ---------------------------------------------------------------------------


@pytest.mark.browser
def test_real_chromium_cdp_captures_redirected_pdf_without_popup_or_download(tmp_path: Path) -> None:
    """Real Chrome + local HTTP server proving target=_self click + 302 + CDP Fetch 204 capture."""
    if os.environ.get("PAPERPIPE_RUN_BROWSER", "").strip() not in ("1", "true", "yes"):
        pytest.skip("Set PAPERPIPE_RUN_BROWSER=1 to run real Chromium CDP capture test.")
    if not is_patchright_available() or find_chrome_executable() is None:
        pytest.skip("Patchright or Chrome executable not available.")

    expected_pdf = _make_real_pdf("Research Article\nReal Chromium CDP Capture Verification", pages=4)
    supp_pdf = _make_real_pdf("Supplementary Material\nDecoy Supplement", pages=2)
    pii = "S0168169926011841"

    article_html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>AgriPoinTr - Test Article</title></head>
<body>
  <div id="body">
    <a href="/science/article/pii/S9999999999999999/pdfft" style="position:fixed;left:1100px;top:15px;">View PDF</a>
    <a href="/assets/1-s2.0-{pii}-mmc1.pdf">Download Acrobat PDF file</a>
    <a id="real-view-pdf" href="/science/article/pii/{pii}/pdfft?md5=abc&pid=1-s2.0-{pii}-main.pdf" target="_blank" style="display:inline-block;padding:8px 16px;">View PDF</a>
  </div>
</body>
</html>"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith(f"/science/article/pii/{pii}/pdfft"):
                self.send_response(302)
                self.send_header("Location", f"/assets/1-s2.0-{pii}-main.pdf")
                self.end_headers()
            elif self.path.startswith(f"/science/article/pii/{pii}"):
                raw = article_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path.endswith("-mmc1.pdf"):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(supp_pdf)))
                self.end_headers()
                self.wfile.write(supp_pdf)
            elif self.path.endswith("-main.pdf"):
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(expected_pdf)))
                self.end_headers()
                self.wfile.write(expected_pdf)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = load_config(tmp_path / "real_chrome_home")
        cfg.ensure_dirs()
        cfg.browser_headless = True
        pool = IsolatedBrowserPool(cfg, headless=True)
        dest_pdf = tmp_path / "captured_real.pdf"
        with pool.open_channel_context("carsi", headless=True, proxy=None) as (ctx, page):
            with CdpPdfInterceptor(ctx, page, extra_patterns=("*127.0.0.1*",)) as interceptor:
                page.goto(f"http://127.0.0.1:{port}/science/article/pii/{pii}", wait_until="domcontentloaded")
                clicked = page.evaluate(SCIENCEDIRECT_VIEW_PDF_JS)
                assert isinstance(clicked, dict)
                assert pii in clicked["href"]
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and not interceptor.captured:
                    page.wait_for_timeout(200)
                assert interceptor.best_capture is not None
                raw_bytes, cap_url = interceptor.best_capture
                assert raw_bytes == expected_pdf
                assert cap_url.endswith(f"-{pii}-main.pdf")
                dest_pdf.write_bytes(raw_bytes)
        assert dest_pdf.read_bytes() == expected_pdf
    finally:
        server.shutdown()
        server.server_close()

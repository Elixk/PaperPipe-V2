"""Real Chromium session against a temporary Uvicorn instance and provider fixtures."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from threading import Thread

import pytest
import uvicorn
from patchright.sync_api import expect, sync_playwright
from test_workbench import workbench_case  # noqa: F401

from paperpipe.auth.browser_pool import find_chrome_executable
from paperpipe.core.models import CandidatePaper, DownloadOutcome
from paperpipe.interfaces.api import create_app


@pytest.mark.browser
def test_workbench_real_browser(workbench_case, tmp_path, monkeypatch):  # noqa: F811
    if not (os.environ.get("PAPERPIPE_TEST_BROWSER") or os.environ.get("PAPERPIPE_RUN_BROWSER") == "1"):
        pytest.skip("Set PAPERPIPE_RUN_BROWSER=1 to run isolated Chromium verification")
    chrome = os.environ.get("PAPERPIPE_TEST_BROWSER") or find_chrome_executable()
    if not chrome:
        pytest.skip("No local Chromium executable")
    service, candidates, query, _ = workbench_case
    unlocked = {"ready": False}
    old_download = service.router.download
    needs_login = candidates[2].doi

    def download(paper, **kw):
        if paper.doi == needs_login and not unlocked["ready"]:
            return DownloadOutcome(success=False, status="needs_human_auth", channel="webvpn")
        return old_download(paper, **kw)

    def login(**_):
        unlocked["ready"] = True
        return True

    monkeypatch.setattr(service.router, "download", download)
    monkeypatch.setattr(service.router.webvpn_client, "interactive_login", login)
    for number in range(1000):
        service.db.upsert_candidate(
            CandidatePaper(
                doi=f"10.4000/workbench-list-{number}", title=f"Reference paper {number:04d}",
                abstract="Long library list browser fixture.", year=2024,
            ),
            "browser-fixtures",
        )
    app = create_app(service=service)
    delayed = {"canonical_id": ""}

    @app.middleware("http")
    async def delay_old_detail(request, call_next):
        if delayed["canonical_id"] and request.url.path == f"/api/papers/{delayed['canonical_id']}":
            await asyncio.sleep(0.45)
        return await call_next(request)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    host, port = sock.getsockname()
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", host=host, port=port))
    thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 12
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.025)
        assert server.started
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, executable_path=chrome)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, color_scheme="light")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            root = f"http://{host}:{port}/"
            page.goto(root)
            expect(page.locator("#papers .row-button").first).to_be_visible()
            page.get_by_role("button", name="下一页").click()
            expect(page.locator("#page-label")).to_have_text("第 2 页")
            page.get_by_role("button", name="上一页").click()
            expect(page.locator("#page-label")).to_have_text("第 1 页")
            first = page.locator("#papers .row-button").nth(0)
            second = page.locator("#papers .row-button").nth(1)
            delayed["canonical_id"] = first.get_attribute("data-paper")
            expected = second.locator(".title").inner_text()
            first.click()
            second.click()
            expect(page.locator("#detail-heading")).to_have_text(expected)
            page.wait_for_timeout(500)
            expect(page.locator("#detail-heading")).to_have_text(expected)
            page.keyboard.press("Escape")
            expect(second).to_be_focused()
            delayed["canonical_id"] = ""

            page.get_by_role("button", name="发现", exact=True).click()
            page.get_by_label("研究方向或问题").fill(query)
            page.get_by_role("button", name="查找论文", exact=True).click()
            expect(page.get_by_role("heading", name="已核验的顶刊顶会 · 2")).to_be_visible(timeout=20000)
            expect(page.get_by_role("heading", name="其他相关论文")).to_be_visible()
            expect(page.get_by_text("已归档", exact=True)).to_have_count(2, timeout=20000)
            page.get_by_text("查看等级依据").first.click()
            expect(page.get_by_text("Fixture catalog · 2025 test release", exact=False).first).to_be_visible()
            page.evaluate("window.scrollTo(0,0)")
            page.screenshot(path=str(tmp_path / "01-discovery.png"), animations="disabled")
            page.get_by_role("button", name="保存为订阅").click()
            expect(page.get_by_role("heading", name=query)).to_be_visible()
            page.get_by_role("button", name="暂停订阅").click()
            expect(page.get_by_role("button", name="恢复订阅")).to_be_visible()
            page.get_by_role("button", name="恢复订阅").click()
            expect(page.get_by_role("button", name="暂停订阅")).to_be_visible()
            page.get_by_role("button", name="设置", exact=True).click()
            page.get_by_text("诊断 · 出版商和机构通道", exact=True).click()
            expect(page.get_by_role("heading", name="出版商 · 57")).to_be_visible()
            page.get_by_role("button", name="文献库", exact=True).click()
            expect(page.locator("#papers .row-button").first).to_be_visible()
            page.locator("#paper-input").fill(needs_login)
            page.get_by_role("button", name="获取全文").click()
            expect(page.locator("#attention-count")).to_have_text("1", timeout=20000)
            page.locator(".rail [data-view='attention']").click()
            page.get_by_role("button", name="打开 WebVPN 登录").click()
            expect(page.locator("#attention-count")).to_be_hidden(timeout=20000)
            page.get_by_role("button", name="文献库", exact=True).click()
            expect(page.locator("#fetch-jobs").get_by_text("已归档", exact=True)).to_be_visible(timeout=20000)
            metrics = []
            for width in (390, 768, 1440):
                page.set_viewport_size({"width": width, "height": 840})
                for color in ("light", "dark"):
                    page.emulate_media(color_scheme=color)
                    expect(page.locator("#papers .row-button").first).to_be_visible()
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, color)
                    page.locator("#papers .row-button").first.click()
                    expect(page.locator("#detail-heading")).not_to_have_text("正在读取文献")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, color)
                    page.keyboard.press("Escape")
                    expect(page.locator("#papers .row-button").first).to_be_focused()
                    expect(page.locator("#detail")).to_be_hidden()
                if width == 390:
                    page.evaluate("window.scrollTo(0,0)")
                    page.screenshot(path=str(tmp_path / "02-mobile.png"), animations="disabled")
            for motion in ("no-preference", "reduce"):
                page.emulate_media(reduced_motion=motion)
                page.locator("#papers .row-button").first.click()
                expect(page.locator("#detail-heading")).not_to_have_text("正在读取文献")
                animation = page.locator("#detail").evaluate("(node)=>getComputedStyle(node).animationName")
                if motion == "reduce":
                    assert animation == "none"
                page.keyboard.press("Escape")
                times = page.evaluate("""() => new Promise(resolve => {
                    const values = [];
                    let last;
                    function sample(now) {
                        if (last !== undefined) values.push(now - last);
                        last = now;
                        scrollBy(0, values.length < 25 ? 14 : -14);
                        if (values.length === 9 || values.length === 27)
                            document.querySelector("#papers .row-button").click();
                        if (values.length === 18 || values.length === 35)
                            document.querySelector("#close-detail").click();
                        if (values.length < 50) requestAnimationFrame(sample);
                        else resolve(values);
                    }
                    requestAnimationFrame(sample);
                })""")
                sorted_times = sorted(times)
                metrics.append({
                    "motion": motion, "frames": len(times), "median_ms": sorted_times[len(times)//2],
                    "p95_ms": sorted_times[47], "intervals_over_25ms": sum(x > 25 for x in times),
                })
            print("BROWSER_WORKBENCH", json.dumps({"version": browser.version, "timing": metrics,
                                                   "screenshots": str(tmp_path)}))
            assert not errors, errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=12)
        sock.close()

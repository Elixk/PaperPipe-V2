"""M2 offline verification suite: auth isolation, window guard, WebVPN 147, proxy, and 12 GXU intl publishers."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from paperpipe.auth import (
    AuthChannelConflictError,
    CarsiBroker,
    EZProxyClient,
    ExclusiveAuthChannelLock,
    FederationRegistry,
    IsolatedBrowserPool,
    ProfileIsolationError,
    WebVPNClient,
    decrypt_webvpn_url,
    detect_system_proxy,
    encrypt_webvpn_url,
    parse_idpselect_js,
    parse_scutil_proxy_output,
    select_proxy_for_url,
    should_bypass_proxy,
)
from paperpipe.core.config import DEFAULT_CN_NO_PROXY, load_config
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.scheduler import CarsiWindowGuard
from paperpipe.discovery.wos_carsi import WoSCarsiClient
from paperpipe.download.publishers import (
    BUILTIN_34_KEYS,
    GXU_M2_NEW_KEYS,
    EmeraldAdapter,
    PublisherPageAnalyzer,
    PublisherRegistry,
    SciEngineAdapter,
    SiteProfile,
    analyze_with_adapter,
    is_valid_pdf_payload,
    site_profile,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "gxu_intl"
try:
    TZ_SHANGHAI: ZoneInfo | timezone = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ_SHANGHAI = timezone(timedelta(hours=8))


def _read_fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Publisher Profiles (46 total: 34 builtin + 12 GXU M2), Schema & Routing
# ---------------------------------------------------------------------------


def test_all_46_builtin_profiles_pass_schema_and_classify_tiers() -> None:
    registry = PublisherRegistry()
    all_profiles = registry.list_all_profiles()
    summary = registry.tier_summary()

    assert len(all_profiles) == 46
    assert len(summary["builtin_34"]) == 34
    assert len(summary["gxu_m2_new"]) == 12
    assert set(summary["builtin_34"]) == set(BUILTIN_34_KEYS)
    assert set(summary["gxu_m2_new"]) == set(GXU_M2_NEW_KEYS)

    metadata = {m["key"]: m for m in registry.list_profile_metadata()}
    assert metadata["elsevier"]["tier"] == "builtin_34"
    assert metadata["asm"]["tier"] == "gxu_m2_new"
    assert metadata["proquest-pqdt"]["category"] == "dissertation"
    assert metadata["webofscience"]["category"] == "index"
    assert metadata["ebscohost"]["category"] == "aggregator"


@pytest.mark.parametrize(
    ("doi", "url", "expected_key"),
    [
        ("10.1108/IMDS-01-2024-0001", "", "emerald"),
        ("10.1017/S0022112024001001", "", "cambridge-core"),
        ("10.1128/spectrum.01234-24", "", "asm"),
        ("10.1115/1.4063400", "", "asme"),
        ("10.1680/jgeot.23.00100", "", "ice-virtual-library"),
        ("10.2307/4134567", "", "jstor"),
        ("10.1287/mnsc.2023.0001", "", "informs"),
        ("10.4208/cicp.OA-2023-0001", "", "global-science-press"),
        ("10.1360/SSI-2024-0001", "", "sciengine"),
        ("", "https://www.proquest.com/docview/987654321", "proquest-pqdt"),
        ("", "https://search.ebscohost.com/login.aspx?direct=true&AN=99887766", "ebscohost"),
        ("", "https://www.webofscience.com/wos/woscc/full-record/WOS:000912345600001", "webofscience"),
    ],
)
def test_gxu_12_publisher_routing(doi: str, url: str, expected_key: str) -> None:
    registry = PublisherRegistry()
    decision = registry.route(doi=doi, url=url)
    assert decision.profile is not None
    assert decision.profile.key == expected_key
    assert decision.is_site_fallback is False


def test_site_profile_fallback_and_cn_exclusions() -> None:
    registry = PublisherRegistry()
    decision = registry.route(
        doi="10.9999/unknown.2026.01",
        url="https://journals.unknown-society.org/articles/2026/01",
    )
    assert decision.is_site_fallback is True
    assert isinstance(decision.profile, SiteProfile)
    assert decision.profile.name == "site:journals.unknown-society.org" or decision.profile.name == "site:unknown-society.org"

    # Must skip resolvers, IPs, PDFs, and domestic CN databases
    assert site_profile("10.1234/abc", "https://doi.org/10.1234/abc") is None
    assert site_profile("10.1234/abc", "https://crossref.org/chooser") is None
    assert site_profile("10.1234/abc", "https://handle.net/10.1234/abc") is None
    assert site_profile("10.1234/abc", "https://127.0.0.1/paper") is None
    assert site_profile("10.1234/abc", "https://kns.cnki.net/kcms2/article") is None
    assert site_profile("10.1234/abc", "https://d.wanfangdata.com.cn/periodical/123") is None
    assert site_profile("10.1234/abc", "https://qikan.cqvip.com/Qikan/Article/Detail") is None


# ---------------------------------------------------------------------------
# 2. Federations (7 global) & GXU CARSI School Directory
# ---------------------------------------------------------------------------


def test_7_federations_and_gxu_idp_lookup() -> None:
    fed_reg = FederationRegistry()
    codes = set(fed_reg.federation_codes())
    assert codes == {"carsi", "openathens", "gakunin", "hkaf", "kafe", "sgaf", "sifulan"}
    assert fed_reg.list_federations()[0].code == "carsi"

    carsi = fed_reg.by_code("carsi")
    assert carsi is not None
    assert carsi.matches("China CERNET Federation (CARSI)")
    assert carsi.on_discovery_page("https://ds.carsi.edu.cn/ds/index.html")

    gxu_cn = fed_reg.resolve_carsi_school("广西大学")
    gxu_en = fed_reg.resolve_carsi_school("Guangxi University")
    gxu_host = fed_reg.resolve_carsi_school("idp.gxu.edu.cn")
    assert gxu_cn is not None
    assert gxu_cn == gxu_en == gxu_host
    assert gxu_cn.entity_id == "https://idp.gxu.edu.cn/idp/shibboleth"
    assert gxu_cn.domain == "gxu.edu.cn"

    # Also test CARSI idpselect.js parser
    sample_js = (
        'IdPList[0]=[{"entityID":"https://idp.gxu.edu.cn/idp/shibboleth",'
        '"IdP_CN":"广西大学","IdP_EN":"Guangxi University","dns":"gxu.edu.cn"}];'
    )
    parsed = parse_idpselect_js(sample_js)
    assert len(parsed) == 1
    assert parsed[0].entity_id == "https://idp.gxu.edu.cn/idp/shibboleth"


# ---------------------------------------------------------------------------
# 3. CARSI Window Guard & CarsiBroker Health / 2FA Queue
# ---------------------------------------------------------------------------


def test_carsi_window_guard_and_broker_probe(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    db = PaperPipeDB(cfg.db_path)
    broker = CarsiBroker(cfg, db=db)

    guard = CarsiWindowGuard(cfg.institution.carsi_window)
    in_win = guard.evaluate(datetime(2026, 5, 10, 10, 30, tzinfo=TZ_SHANGHAI))
    assert in_win.allowed is True

    early_out = guard.evaluate(datetime(2026, 5, 10, 2, 15, tzinfo=TZ_SHANGHAI))
    assert early_out.allowed is False
    assert "2026-05-10T07:00:00+08:00" == early_out.next_open_at

    late_out = guard.evaluate(datetime(2026, 5, 10, 23, 30, tzinfo=TZ_SHANGHAI))
    assert late_out.allowed is False
    assert "2026-05-11T07:00:00+08:00" == late_out.next_open_at

    # Outside window -> CarsiBroker immediately returns deferred_window
    deferred = broker.probe_health(now=datetime(2026, 5, 10, 2, 15, tzinfo=TZ_SHANGHAI))
    assert deferred.status == "deferred_window"
    assert deferred.allowed is False
    assert deferred.next_open_at == "2026-05-10T07:00:00+08:00"

    # Inside window with saved cookies + healthy MockTransport -> valid
    broker.save_session_cookies(
        [
            {"name": "_shibsession_abc", "value": "ok", "domain": "ds.carsi.edu.cn", "path": "/"},
        ],
        publisher="carsi",
    )
    ok_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text="<html><body>CARSI OK</body></html>", request=req)
    )
    with httpx.Client(transport=ok_transport) as client:
        ok_status = broker.probe_health(
            "https://ds.carsi.edu.cn/ds/index.html",
            publisher="carsi",
            client=client,
            now=datetime(2026, 5, 10, 10, 30, tzinfo=TZ_SHANGHAI),
        )
    assert ok_status.status == "valid"
    assert ok_status.allowed is True

    # Inside window when redirected to IdP / 2FA -> queues AuthChallengeTask in DB
    login_html = _read_fixture("carsi_shibboleth_login.html")
    auth_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            text=login_html,
            request=httpx.Request("GET", "https://idp.gxu.edu.cn/idp/Authn/UserPassword"),
        )
    )
    with httpx.Client(transport=auth_transport) as client:
        need_auth = broker.probe_health(
            "https://www.emerald.com/insight/content/doi/10.1108/IMDS-01-2024-0001/full/html",
            publisher="emerald",
            identifier="10.1108/IMDS-01-2024-0001",
            client=client,
            now=datetime(2026, 5, 10, 10, 30, tzinfo=TZ_SHANGHAI),
        )
    # Seed emerald cookie so it probes rather than failing on missing cookies
    broker.save_session_cookies(
        [{"name": "_shibsession_em", "value": "stale", "domain": ".emerald.com", "path": "/"}],
        publisher="emerald",
    )
    with httpx.Client(transport=auth_transport) as client:
        need_auth = broker.probe_health(
            "https://www.emerald.com/insight/content/doi/10.1108/IMDS-01-2024-0001/full/html",
            publisher="emerald",
            identifier="10.1108/IMDS-01-2024-0001",
            client=client,
            now=datetime(2026, 5, 10, 10, 30, tzinfo=TZ_SHANGHAI),
        )
    assert need_auth.status == "needs_human_auth"
    assert need_auth.challenge_task is not None
    pending_tasks = db.list_auth_tasks(status="pending")
    assert any(t.task_id == need_auth.challenge_task.task_id for t in pending_tasks)


# ---------------------------------------------------------------------------
# 4. Physical Profile Isolation & ExclusiveAuthChannelLock (Reentrant + Cross-Process)
# ---------------------------------------------------------------------------


def test_isolated_browser_pool_rejects_overlapping_profiles(tmp_path: Path) -> None:
    shared = tmp_path / "same_profile"
    with pytest.raises(ProfileIsolationError):
        IsolatedBrowserPool(
            carsi_profile_dir=shared,
            webvpn_profile_dir=shared,
            lock_path=tmp_path / ".auth.lock",
        )

    parent = tmp_path / "profiles"
    child = parent / "webvpn"
    with pytest.raises(ProfileIsolationError):
        IsolatedBrowserPool(
            carsi_profile_dir=parent,
            webvpn_profile_dir=child,
            lock_path=tmp_path / ".auth.lock",
        )

    pool = IsolatedBrowserPool(
        carsi_profile_dir=tmp_path / "profiles" / "carsi",
        webvpn_profile_dir=tmp_path / "profiles" / "webvpn",
        lock_path=tmp_path / ".auth.lock",
    )
    assert pool.get_profile_dir("carsi") != pool.get_profile_dir("webvpn")


def test_exclusive_auth_channel_lock_reentrancy_and_cross_channel_conflict(tmp_path: Path) -> None:
    lock_path = tmp_path / ".auth_channel.lock"
    lock = ExclusiveAuthChannelLock(lock_path)

    with lock.acquire("carsi") as status1:
        assert status1["active"] is True
        assert status1["channel"] == "carsi"
        assert status1["depth"] == 1

        # Same-channel reentrancy succeeds
        with lock.acquire("carsi") as status2:
            assert status2["depth"] == 2
            # Cross-channel conflict in same process raises AuthChannelConflictError
            with pytest.raises(AuthChannelConflictError):
                with lock.acquire("webvpn"):
                    pass

        assert lock.active_status()["depth"] == 1

    assert lock.active_status()["active"] is False

    # Sequential switch to webvpn succeeds once carsi released
    with lock.acquire("webvpn") as wstatus:
        assert wstatus["channel"] == "webvpn"


def test_exclusive_auth_channel_lock_cross_process_conflict(tmp_path: Path) -> None:
    lock_path = tmp_path / ".auth_cross.lock"
    repo_root = Path(__file__).resolve().parent.parent
    child_code = "\n".join(
        [
            "import sys, time",
            "from paperpipe.auth.browser_pool import ExclusiveAuthChannelLock",
            "lk = ExclusiveAuthChannelLock(sys.argv[1])",
            "with lk.acquire('carsi'):",
            "    print('LOCKED', flush=True)",
            "    time.sleep(5)",
        ]
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code, str(lock_path)],
        cwd=str(repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline().strip() if proc.stdout else ""
        err = proc.stderr.read() if (line != "LOCKED" and proc.stderr) else ""
        assert line == "LOCKED", f"child failed: {err}"

        parent_lock = ExclusiveAuthChannelLock(lock_path)
        status = parent_lock.active_status()
        assert status["active"] is True
        assert status["channel"] == "carsi"

        with pytest.raises(AuthChannelConflictError):
            with parent_lock.acquire("webvpn"):
                pass
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# 5. WebVPN 147 Schools, GXU vpn.gxu.edu.cn, AES-128-CFB Roundtrip, Cookie Reuse & EZProxy
# ---------------------------------------------------------------------------


def test_webvpn_147_schools_gxu_aes_roundtrip_and_2fa_cookie_reuse(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    client = WebVPNClient(cfg)

    schools = client.list_schools(include_empty_host=True)
    assert len(schools) == 147

    gxu = client.get_school("广西大学")
    assert gxu.host == "vpn.gxu.edu.cn"
    assert gxu.requires_sms_2fa is True
    assert gxu.crypto_key == b"wrdvpnisthebest!"

    # AES-128-CFB roundtrip (wrdvpn mode + port + query + fragment + plain mode)
    target = "https://www.sciencedirect.com/science/article/pii/S0168169924001001?via=ihub#sec1"
    encrypted = client.encrypt_url(target)
    assert encrypted.startswith("https://vpn.gxu.edu.cn/https/77726476706e69737468656265737421")
    assert decrypt_webvpn_url(encrypted, key=gxu.crypto_key) == target

    target_port = "https://example.edu.cn:8443/path/to/file.pdf?a=1"
    enc_port = encrypt_webvpn_url(target_port, "https://vpn.gxu.edu.cn")
    assert "/https-8443/" in enc_port
    assert decrypt_webvpn_url(enc_port) == target_port

    plain_url = encrypt_webvpn_url("https://link.springer.com/article/10.1007/123", "https://vpn.gxu.edu.cn", mode="plain")
    assert plain_url == "https://vpn.gxu.edu.cn/https/link.springer.com/article/10.1007/123"
    assert decrypt_webvpn_url(plain_url) == "https://link.springer.com/article/10.1007/123"

    # SMS 2FA once -> Cookie persistence & reuse across fresh client instances
    assert client.is_session_valid() is False
    client.save_session_cookies(
        [
            {
                "name": "wengine_vpn_ticketwebvpn_gxu",
                "value": "ticket_2fa_verified",
                "domain": "vpn.gxu.edu.cn",
                "path": "/",
                "expires": 0,  # session cookie preserved
            }
        ]
    )
    reloaded = WebVPNClient(cfg)
    assert reloaded.is_session_valid() is True

    # Remote validation & fetch guarded by ExclusiveAuthChannelLock("webvpn")
    def _vpn_handler(req: httpx.Request) -> httpx.Response:
        assert "wengine_vpn_ticketwebvpn_gxu=ticket_2fa_verified" in req.headers.get("cookie", "")
        return httpx.Response(200, content=b"%PDF-1.7\n%mock", request=req)

    with httpx.Client(transport=httpx.MockTransport(_vpn_handler)) as mock_http:
        assert reloaded.is_session_valid(client=mock_http) is True
        resp = reloaded.fetch("https://www.nature.com/articles/s41586-020-2649-2.pdf", client=mock_http)
        assert resp.status_code == 200
        assert is_valid_pdf_payload(resp.content) is True


def test_ezproxy_prefix_and_host_dashed_rewriting(tmp_path: Path) -> None:
    prefix_client = EZProxyClient(
        proxy_template="https://ezproxy.lib.example.edu/login?url={url}",
        cookie_path=tmp_path / "ez_prefix.json",
    )
    rewritten = prefix_client.rewrite_url("https://onlinelibrary.wiley.com/doi/10.1002/adfm.76235")
    assert rewritten == "https://ezproxy.lib.example.edu/login?url=https://onlinelibrary.wiley.com/doi/10.1002/adfm.76235"
    assert prefix_client.restore_url(rewritten) == "https://onlinelibrary.wiley.com/doi/10.1002/adfm.76235"

    dashed_client = EZProxyClient(
        proxy_template="https://{host_dashed}.lib.ezproxy.example.edu",
        cookie_path=tmp_path / "ez_dashed.json",
    )
    rewritten_d = dashed_client.rewrite_url("https://onlinelibrary.wiley.com/doi/pdf/10.1002/adfm.76235?download=1")
    assert rewritten_d == "https://onlinelibrary-wiley-com.lib.ezproxy.example.edu/doi/pdf/10.1002/adfm.76235?download=1"
    dashed_client.save_session_cookies(
        [{"name": "ezproxy", "value": "sess", "domain": ".lib.ezproxy.example.edu", "path": "/"}]
    )
    assert dashed_client.is_session_valid() is True


# ---------------------------------------------------------------------------
# 6. Proxy Read-Only Detection & NO_PROXY Bypass
# ---------------------------------------------------------------------------


def test_scutil_proxy_parsing_and_no_proxy_bypass() -> None:
    scutil_sample = """
    <dictionary> {
      ExceptionsList : <array> {
        0 : *.local
        1 : 169.254/16
        2 : localhost
      }
      HTTPEnable : 1
      HTTPPort : 7890
      HTTPProxy : 127.0.0.1
      HTTPSEnable : 1
      HTTPSPort : 7890
      HTTPSProxy : 127.0.0.1
      SOCKSEnable : 0
      SOCKSPort : 7891
      SOCKSProxy : 127.0.0.1
    }
    """
    info = parse_scutil_proxy_output(scutil_sample)
    assert info.http_proxy == "http://127.0.0.1:7890"
    assert info.https_proxy == "http://127.0.0.1:7890"
    assert info.socks_proxy == ""  # SOCKSEnable is 0!
    assert should_bypass_proxy("169.254.10.20", info.no_proxy) is True

    win_env = {
        "HTTP_PROXY": "http://127.0.0.1:7897",
        "HTTPS_PROXY": "http://127.0.0.1:7897",
        "NO_PROXY": "localhost,127.0.0.1",
    }
    win_info = detect_system_proxy(env=win_env, system_name="Windows")
    assert win_info.https_proxy == "http://127.0.0.1:7897"

    # Domestic academic domains must bypass proxy; international publishers use proxy
    assert (
        select_proxy_for_url(
            "https://kns.cnki.net/kcms2/article/abstract",
            proxy_info=win_info,
            extra_no_proxy=DEFAULT_CN_NO_PROXY,
        )
        is None
    )
    assert (
        select_proxy_for_url(
            "https://d.wanfangdata.com.cn/periodical/123",
            proxy_info=win_info,
            extra_no_proxy=DEFAULT_CN_NO_PROXY,
        )
        is None
    )
    assert (
        select_proxy_for_url(
            "https://www.sciengine.com/doi/10.1360/SSI-2024-0001",
            proxy_info=win_info,
            extra_no_proxy=DEFAULT_CN_NO_PROXY,
        )
        is None
    )
    assert (
        select_proxy_for_url(
            "https://www.sciencedirect.com/science/article/pii/S0168169924001001",
            proxy_info=win_info,
            extra_no_proxy=DEFAULT_CN_NO_PROXY,
        )
        == "http://127.0.0.1:7897"
    )


# ---------------------------------------------------------------------------
# 7. All 12 GXU International Fixtures + Sugar Industry Abstracts + Traps + Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture_name", "page_url", "key", "doi", "journal", "issn", "expected_pdf_substr"),
    [
        (
            "proquest_pqdt.html",
            "https://www.proquest.com/docview/987654321",
            "proquest-pqdt",
            "",
            "",
            "",
            "pqdt_987654321.pdf",
        ),
        (
            "emerald.html",
            "https://www.emerald.com/insight/content/doi/10.1108/IMDS-01-2024-0001/full/html",
            "emerald",
            "10.1108/IMDS-01-2024-0001",
            "",
            "",
            "/insight/content/doi/10.1108/IMDS-01-2024-0001/full/pdf",
        ),
        (
            "ebscohost.html",
            "https://search.ebscohost.com/login.aspx?direct=true&db=aph&AN=99887766",
            "ebscohost",
            "",
            "",
            "",
            "pdfviewer",
        ),
        (
            "cambridge_core.html",
            "https://www.cambridge.org/core/journals/journal-of-fluid-mechanics/article/abc/123",
            "cambridge-core",
            "10.1017/S0022112024001001",
            "",
            "",
            "/core/services/aop-cambridge-core/content/view/ABC123DEF456/S0022112024001001a.pdf",
        ),
        (
            "asme_silverchair.html",
            "https://asmedigitalcollection.asme.org/heattransfer/article/146/5/051901/123",
            "asme",
            "10.1115/1.4063400",
            "",
            "",
            "/heattransfer/article-pdf/146/5/051901/7234567/ht-24-1001.pdf",
        ),
        (
            "ice_virtual_library.html",
            "https://www.icevirtuallibrary.com/doi/10.1680/jgeot.23.00100",
            "ice-virtual-library",
            "10.1680/jgeot.23.00100",
            "",
            "",
            "/doi/pdf/10.1680/jgeot.23.00100",
        ),
        (
            "jstor.html",
            "https://www.jstor.org/stable/4134567",
            "jstor",
            "10.2307/4134567",
            "",
            "",
            "/stable/pdf/4134567.pdf",
        ),
        (
            "informs.html",
            "https://pubsonline.informs.org/doi/10.1287/mnsc.2023.0001",
            "informs",
            "10.1287/mnsc.2023.0001",
            "",
            "",
            "/doi/pdf/10.1287/mnsc.2023.0001",
        ),
        (
            "global_science_press.html",
            "https://global-sci.com/intro/article_detail/doi/10.4208/cicp.OA-2023-0001",
            "global-science-press",
            "10.4208/cicp.OA-2023-0001",
            "",
            "",
            "getPdf",
        ),
        (
            "sciengine.html",
            "https://www.sciengine.com/doi/10.1360/SSI-2024-0001",
            "sciengine",
            "10.1360/SSI-2024-0001",
            "",
            "",
            "downloadPdf",
        ),
        (
            "sugar_industry_abstracts.html",
            "https://www.cabidigitallibrary.org/doi/10.1079/sia.2024.0042",
            "",
            "10.1079/sia.2024.0042",
            "Sugar Industry Abstracts",
            "0957-5022",
            "/doi/pdf/10.1079/sia.2024.0042",
        ),
    ],
)
def test_gxu_intl_fixtures_extract_pdf_urls(
    fixture_name: str,
    page_url: str,
    key: str,
    doi: str,
    journal: str,
    issn: str,
    expected_pdf_substr: str,
) -> None:
    html_text = _read_fixture(fixture_name)
    res = analyze_with_adapter(
        html_text,
        page_url,
        key=key,
        doi=doi,
        journal=journal,
        issn=issn,
    )
    assert res.status == "pdf_available"
    assert any(expected_pdf_substr in u for u in res.pdf_urls), f"got {res.pdf_urls}"


def test_asm_epub_reader_trap_rewrites_to_pdf_and_separates_supplements() -> None:
    asm_html = _read_fixture("asm_epub_trap.html")
    res = analyze_with_adapter(
        asm_html,
        "https://journals.asm.org/doi/epub/10.1128/spectrum.01234-24",
        doi="10.1128/spectrum.01234-24",
    )
    assert res.status == "pdf_available"
    assert "https://journals.asm.org/doi/pdf/10.1128/spectrum.01234-24" in res.pdf_urls
    assert "https://journals.asm.org/doi/pdf/10.1128/spectrum.01234-24" in res.rewritten_trap_urls
    assert all("/doi/epub/" not in u and "/doi/reader/" not in u for u in res.pdf_urls)

    # Also verify ASME supplementary link separation
    asme_html = _read_fixture("asme_silverchair.html")
    asme_res = analyze_with_adapter(
        asme_html,
        "https://asmedigitalcollection.asme.org/heattransfer/article/146/5/051901/123",
        doi="10.1115/1.4063400",
    )
    assert any("appendix.xlsx" in s for s in asme_res.supplementary_urls)
    assert all("appendix.xlsx" not in u for u in asme_res.pdf_urls)


def test_emerald_wayf_entry_sciengine_api_and_sugar_industry_rule() -> None:
    emerald_url = EmeraldAdapter().carsi_login_url(
        target_url="https://www.emerald.com/insight/content/doi/10.1108/IMDS-01-2024-0001/full/html"
    )
    assert "Shibboleth.sso/Login" in emerald_url
    assert "idp.gxu.edu.cn" in emerald_url

    api_pdf = SciEngineAdapter.parse_pdf_api_response(
        {"code": 200, "data": {"downloadUrl": "https://www.sciengine.com/doi/pdf/10.1360/SSI-2024-0001"}}
    )
    assert api_pdf == "https://www.sciengine.com/doi/pdf/10.1360/SSI-2024-0001"

    reg = PublisherRegistry()
    rule = reg.resolve_single_journal_rule(issn="0957-5022")
    assert rule is not None
    assert rule.rule_id == "sugar-industry-abstracts"
    sugar_tech = reg.resolve_single_journal_rule(journal="Sugar Tech")
    assert sugar_tech is not None
    assert sugar_tech.publisher_key == "springer"


def test_no_entitlement_and_html_login_never_misjudged_as_pdf() -> None:
    analyzer = PublisherPageAnalyzer()

    paywall_html = _read_fixture("paywall_no_entitlement.html")
    paywall_res = analyzer.analyze(
        paywall_html,
        "https://asmedigitalcollection.asme.org/turbomachinery/article/146/1/011001/123",
    )
    assert paywall_res.status == "no_entitlement"
    assert paywall_res.pdf_urls == []

    login_html = _read_fixture("carsi_shibboleth_login.html")
    login_res = analyzer.analyze(
        login_html,
        "https://idp.gxu.edu.cn/idp/profile/SAML2/Redirect/SSO",
    )
    assert login_res.status == "needs_human_auth"
    assert login_res.pdf_urls == []

    # Payload guard rejects HTML login pages even if content-type claims PDF
    assert is_valid_pdf_payload(login_html.encode("utf-8"), content_type="application/pdf") is False
    assert is_valid_pdf_payload(b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n", content_type="application/pdf") is True


# ---------------------------------------------------------------------------
# 8. WoSCarsiClient: Search, Record/Citations, JCR Export (CSV/JSON/BibTeX)
# ---------------------------------------------------------------------------


def test_wos_carsi_client_fixtures_citations_jcr_and_exports(tmp_path: Path) -> None:
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    broker = CarsiBroker(cfg)
    wos = WoSCarsiClient(cfg, broker=broker)

    q = wos.build_wos_query("sugarcane disease", year_from=2023, year_to=2025, author="Zhang, Wei")
    assert q == "TS=(sugarcane disease) AND PY=(2023-2025) AND AU=(Zhang, Wei)"

    # Parse search HTML fixture
    search_res = wos.search("sugarcane disease", fixture_html=_read_fixture("wos_search_results.html"))
    assert search_res.status == "ok"
    assert search_res.total == 2
    assert len(search_res.records) == 2
    assert search_res.records[0].uid == "WOS:000912345600001"
    assert search_res.records[0].impact_factor == pytest.approx(7.7)
    assert search_res.records[0].jcr_quartile == "Q1"
    assert search_res.candidates[0].metrics is not None
    assert search_res.candidates[0].metrics.jcr_quartile == "Q1"

    # Parse full record HTML + extract citation edges & JCR metrics
    rec = wos.parse_record_html(_read_fixture("wos_full_record.html"))
    assert rec.uid == "WOS:000912345600001"
    assert len(rec.references) == 2
    assert len(rec.citing_articles) == 1
    edges = wos.extract_citation_edges(rec)
    assert len(edges) == 3
    assert sum(1 for e in edges if e.direction == "reference") == 2
    assert sum(1 for e in edges if e.direction == "citation") == 1

    jcr_list = wos.extract_jcr_metrics(search_res.records)
    assert len(jcr_list) == 2
    assert jcr_list[0].impact_factor == pytest.approx(7.7)

    # Export CSV / JSON / BibTeX
    csv_out = wos.export_records(search_res.records, "csv")
    assert "WOS:000912345600001" in csv_out and "7.7" in csv_out and "Q1" in csv_out

    json_out = json.loads(wos.export_records(search_res.records, "json"))
    assert len(json_out) == 2
    assert json_out[0]["jcr_quartile"] == "Q1"

    bib_out = wos.export_records(search_res.records, "bibtex")
    assert "@article{" in bib_out and "JCR IF: 7.7; JCR Quartile: Q1" in bib_out

    # Window guard & MockTransport live search path
    deferred = wos.search("sugarcane", now=datetime(2026, 5, 10, 23, 45, tzinfo=TZ_SHANGHAI))
    assert deferred.status == "deferred_window"
    assert deferred.next_open_at == "2026-05-11T07:00:00+08:00"

    wos_json_payload = {
        "metadata": {"total": 1},
        "hits": [
            {
                "uid": "WOS:000888888800001",
                "title": "Sugarcane Yield Forecasting via Transformer",
                "names": {"authors": [{"displayName": "Liu, Fang"}]},
                "source": {"sourceTitle": "Field Crops Research", "publishYear": 2025, "issn": "0378-4290"},
                "identifiers": {"doi": "10.1016/j.fcr.2025.109500"},
                "citations": [{"citingArticlesCount": 14}],
                "jcr": {"impact_factor": 5.6, "quartile": "Q1"},
            }
        ],
    }
    mock_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, json=wos_json_payload, request=req)
    )
    with httpx.Client(transport=mock_transport) as client:
        live_res = wos.search(
            "sugarcane",
            client=client,
            now=datetime(2026, 5, 10, 10, 30, tzinfo=TZ_SHANGHAI),
        )
    assert live_res.status == "ok"
    assert len(live_res.records) == 1
    assert live_res.records[0].uid == "WOS:000888888800001"


def test_http_404_and_unresolved_doi_org_never_upgrade_to_pdf_available() -> None:
    """Regression test: HTTP 404 or unresolved doi.org pages must stay unknown with empty pdf_urls."""
    doi_not_found_html = (
        "<html><head><title>DOI Not Found</title></head>"
        "<body><h1>DOI Not Found</h1><p>The requested DOI cannot be found.</p></body></html>"
    )
    for key, doi, url in (
        ("asm", "10.1128/nonexistent.99999", "https://doi.org/10.1128/nonexistent.99999"),
        ("ice-virtual-library", "10.1680/nonexistent.99999", "https://doi.org/10.1680/nonexistent.99999"),
        ("jstor", "10.2307/nonexistent", "https://www.jstor.org/stable/nonexistent"),
        ("emerald", "10.1108/nonexistent", "https://www.emerald.com/insight/content/doi/10.1108/nonexistent"),
        ("sciengine", "10.1360/nonexistent", "https://www.sciengine.com/doi/10.1360/nonexistent"),
    ):
        res_404 = analyze_with_adapter(
            doi_not_found_html,
            url,
            key=key,
            doi=doi,
            http_status=404,
        )
        assert res_404.status == "unknown", f"{key} misclassified 404 as {res_404.status}"
        assert res_404.pdf_urls == [], f"{key} leaked guessed PDF URLs on 404: {res_404.pdf_urls}"

        # Even if caller omits http_status=404, DOI-not-found HTML or doi.org resolver URL must stay unknown
        res_title = analyze_with_adapter(doi_not_found_html, url, key=key, doi=doi, http_status=200)
        assert res_title.status == "unknown"
        assert res_title.pdf_urls == []


def test_webvpn_os_trust_ssl_context_keeps_verification_enabled() -> None:
    import ssl
    from paperpipe.auth.webvpn import create_os_trust_ssl_context

    ctx = create_os_trust_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode != ssl.CERT_NONE


def test_waf_challenge_and_unentitled_pages_never_upgrade_to_pdf_available() -> None:
    """Regression test: HTTP 200 WAF challenges, bare SPA shells, and header OA links never misclassify."""
    jstor_waf_html = "<html><head><title>Client Challenge</title></head><body><script>verify();</script></body></html>"
    res_waf = analyze_with_adapter(
        jstor_waf_html,
        "https://www.jstor.org/stable/2171946?origin=crossref",
        key="jstor",
        doi="10.2307/2171946",
        http_status=200,
    )
    assert res_waf.status == "unknown"
    assert "waf_or_bot_challenge" in res_waf.matched_markers
    assert res_waf.pdf_urls == []

    # Unauthenticated article page with citation_title/citation_doi but no entitlement or PDF link
    unauth_jstor_html = (
        "<html><head><title>Article | JSTOR</title>"
        '<meta name="citation_title" content="Sample">'
        '<meta name="citation_doi" content="10.2307/2171946">'
        "</head><body><main><h1>Sample</h1><p>Abstract only.</p></main></body></html>"
    )
    res_unauth = analyze_with_adapter(
        unauth_jstor_html,
        "https://www.jstor.org/stable/2171946",
        key="jstor",
        doi="10.2307/2171946",
        http_status=200,
    )
    assert res_unauth.status == "unknown"
    assert res_unauth.pdf_urls == []

    # Bare SciEngine SPA shell without pdfUrl or entitlement signal
    sci_spa_html = '<!doctype html><html><head><title>SciEngine</title></head><body><div id="app"></div></body></html>'
    res_spa = analyze_with_adapter(
        sci_spa_html,
        "https://www.sciengine.com/doi/10.1360/TB-2019-0191",
        key="sciengine",
        doi="10.1360/TB-2019-0191",
        http_status=200,
    )
    assert res_spa.status == "unknown"
    assert res_spa.pdf_urls == []

    # Header navigation "Open Access" link must not override paywall CTA in main body
    header_oa_paywall_html = (
        "<html><head><title>Paper | Global Science Press</title></head><body>"
        '<header><a href="/index/open-access">Open Access</a></header>'
        "<main><h1>Restricted PDE Paper</h1><button>Purchase PDF</button></main>"
        "</body></html>"
    )
    res_pw = analyze_with_adapter(
        header_oa_paywall_html,
        "https://www.global-sci.com/cicp/article/view/6904",
        key="global-science-press",
        doi="10.4208/cicp.OA-2020-0193",
        http_status=200,
    )
    assert res_pw.status == "no_entitlement"
    assert res_pw.pdf_urls == []


def test_live_carsi_protocol_regressions_proquest_gsp_sciengine_and_truststore() -> None:
    """Regressions from live mac2 GXU CARSI testing: ProQuest modal, GSP banner, SciEngine v2, truststore."""
    # 1. Authenticated ProQuest docview with hidden personal-account password input must NOT fail as needs_human_auth
    proquest_auth_html = (
        "<html><head><title>Sugarcane Setts Sorting - ProQuest</title></head><body>"
        '<div class="hidden-modal"><form><input type="password" name="myResearchPwd"></form></div>'
        '<a id="downloadPDFLink" href="/docview/3417881185/fulltextPDF/ABC/1?accountid=27403">Download PDF</a>'
        "</body></html>"
    )
    pq_res = analyze_with_adapter(
        proquest_auth_html,
        "https://www.proquest.com/docview/3417881185/fulltextPDF/ABC/1?accountid=27403",
        key="proquest-pqdt",
        http_status=200,
    )
    assert pq_res.status == "pdf_available"
    assert any("fulltextpdf" in u.lower() for u in pq_res.pdf_urls)

    # 2. Global Science Press live CARSI "No institutional access" marker -> no_entitlement
    gsp_no_ent_html = (
        "<html><head><title>CICP | Global Science Press</title></head><body>"
        "<main><div>No institutional access</div><h1>Restricted Article</h1></main></body></html>"
    )
    gsp_res = analyze_with_adapter(
        gsp_no_ent_html,
        "https://www.global-sci.com/cicp/article/view/6904",
        key="global-science-press",
        doi="10.4208/cicp.OA-2020-0193",
        http_status=200,
    )
    assert gsp_res.status == "no_entitlement"

    # 3. SciEngine v2 /sci-open/api/v1/open/article/route articleBaseId parsing
    route_payload = {
        "success": True,
        "code": 0,
        "data": {"path": "/CSB/10.1360/TB-2019-0191", "fla": "CSB", "articleBaseId": "996FE853A9684D42B5461302C56AE5D5"},
    }
    parsed_route = SciEngineAdapter.parse_article_route_response(route_payload)
    assert parsed_route["article_base_id"] == "996FE853A9684D42B5461302C56AE5D5"
    assert (
        SciEngineAdapter.parse_pdf_api_response(route_payload)
        == "https://www.sciengine.com/doi/pdf/996FE853A9684D42B5461302C56AE5D5"
    )

    # 4. pyproject.toml explicitly declares truststore and WebVPNClient.fetch wires OS truststore
    pyproject_text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert "truststore" in pyproject_text
    webvpn_src = (
        Path(__file__).resolve().parent.parent / "paperpipe" / "auth" / "webvpn.py"
    ).read_text(encoding="utf-8")
    assert webvpn_src.count("verify=create_os_trust_ssl_context()") >= 2



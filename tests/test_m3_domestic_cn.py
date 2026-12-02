"""Comprehensive offline tests for M3 domestic Chinese discovery, 3-channel CNKI failover, CARSI adapters, and editorial templates."""

from __future__ import annotations

import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import pymupdf4llm

from paperpipe.core.config import PaperPipeConfig, load_config
from paperpipe.core.models import (
    CandidatePaper,
    DownloadOutcome,
    is_chinese_doi,
    is_chinese_text,
)
from paperpipe.discovery.domestic_cn import (
    AiritiSearcher,
    CEISearcher,
    ChaoxingSearcher,
    CNKIDataSearcher,
    CNKISearcher,
    DomesticCNDiscoveryRegistry,
    PatyeeSearcher,
    PishuSearcher,
    RDFYBKSearcher,
    VIPSearcher,
    WanfangSearcher,
    merge_cn_candidates,
)
from paperpipe.download.domestic_cn import (
    AiritiAdapter,
    CEIAdapter,
    ChaoxingAdapter,
    ChineseEditorialExtractor,
    CNKIAdapter,
    CNKIDataAdapter,
    DomesticCNRouter,
    PatyeeAdapter,
    PishuAdapter,
    RDFYBKAdapter,
    VIPAdapter,
    WanfangAdapter,
    build_wanfang_detail_frame,
    create_legacy_tls_context,
    decode_cn_bytes,
    decode_cn_response,
    is_valid_pdf_file,
    load_gxu_carsi_cn_catalog,
    normalize_cn_title,
    parse_pishu_toc,
    parse_wanfang_detail_proto,
    rewrite_webvpn_url,
    traditional_to_simplified,
    unrewrite_webvpn_url,
    validate_pdf_bytes,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "gxu_cn"
CN_TZ = timezone(timedelta(hours=8))


def _fixture_text(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def _make_chinese_pdf_bytes(
    title: str = "甘蔗基因组学与智能育种研究进展",
    body: str = "本研究基于多源遥感影像与全基因组关联分析，系统揭示了广西甘蔗抗旱高糖协同调控网络。",
) -> bytes:
    """Create a real, valid CJK PDF using PyMuPDF builtin ``china-s`` font."""
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    page.insert_text((50, y), title, fontname="china-s", fontsize=15)
    y += 32
    for idx in range(18):
        line = f"第{idx + 1}段：{body}"
        page.insert_text((50, y), line, fontname="china-s", fontsize=11)
        y += 22
        if y > 760:
            page = doc.new_page()
            y = 72
    raw = doc.tobytes()
    doc.close()
    assert len(raw) >= 1024
    return raw


def _make_config(tmp_path: Path, **inst_overrides: Any) -> PaperPipeConfig:
    cfg = load_config(tmp_path)
    cfg.ensure_dirs()
    for key, val in inst_overrides.items():
        setattr(cfg.institution, key, val)
    return cfg


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        chunk = val & 0x7F
        val >>= 7
        if val:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _proto_field(num: int, data: bytes) -> bytes:
    return _encode_varint((num << 3) | 2) + _encode_varint(len(data)) + data


# ---------------------------------------------------------------------------
# 1. Core reuse, encoding, PDF/CAJ guards, WebVPN AES-128-CFB, Traditional/Simplified
# ---------------------------------------------------------------------------


def test_core_helpers_and_encoding_safety() -> None:
    assert is_chinese_doi("10.3969/j.issn.1002-6819.2025.03.012")
    assert is_chinese_doi("10.16235/j.cnki.45-1234/s.2025.02.001")
    assert is_chinese_text("广西大学甘蔗农业研究")

    # GB18030 payload without declared charset or mislabeled iso-8859-1 must decode cleanly
    gb_text = "中国知网甘蔗耐旱基因研究（2025）"
    gb_bytes = gb_text.encode("gb18030")
    assert decode_cn_bytes(gb_bytes, "iso-8859-1") == gb_text

    fake_resp = httpx.Response(
        200,
        content=gb_bytes,
        headers={"content-type": "text/html; charset=gbk"},
    )
    assert decode_cn_response(fake_resp) == gb_text

    assert normalize_cn_title("【测试】臺灣甘蔗基因組學研究進展 - 万方数据知识服务平台", convert_traditional=True) == "[测试]台湾甘蔗基因组学研究进展"
    assert traditional_to_simplified("華藝線上圖書館學術論文") == "华艺线上图书馆学术论文"


def test_pdf_guard_rejects_html_login_and_caj_bytes(tmp_path: Path) -> None:
    login_html = _fixture_text("carsi_login_trap.html").encode("utf-8")
    assert not validate_pdf_bytes(login_html)

    # Even if an HTML page tries to prepend %PDF- or masquerade as PDF, reject it
    spoofed = b"%PDF-1.4\n<html><body>CARSI login</body></html>"
    assert not validate_pdf_bytes(spoofed)

    caj_bytes = b"CAJ\x00\x01\x02fake_caj_stream" + b"0" * 1024
    assert not validate_pdf_bytes(caj_bytes)

    valid_pdf = _make_chinese_pdf_bytes()
    assert validate_pdf_bytes(valid_pdf)
    pdf_file = tmp_path / "valid.pdf"
    pdf_file.write_bytes(valid_pdf)
    assert is_valid_pdf_file(pdf_file)


def test_webvpn_wrdvpn_url_roundtrip() -> None:
    original = "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001"
    rewritten = rewrite_webvpn_url(original, "vpn.gxu.edu.cn")
    assert rewritten.startswith("https://vpn.gxu.edu.cn/https/")
    assert "kns.cnki.net" not in rewritten
    assert unrewrite_webvpn_url(rewritten) == original
    # Idempotence: already rewritten URL is not double-wrapped
    assert rewrite_webvpn_url(rewritten, "vpn.gxu.edu.cn") == rewritten


def test_legacy_tls_context_creation() -> None:
    ctx = create_legacy_tls_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    legacy_flag = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    if legacy_flag:
        assert (ctx.options & legacy_flag) == legacy_flag


# ---------------------------------------------------------------------------
# 2. Eight Domestic Chinese Searchers + Registry + Deduplication
# ---------------------------------------------------------------------------


def test_registry_contains_all_eight_searchers() -> None:
    registry = DomesticCNDiscoveryRegistry()
    sources = registry.list_sources()
    assert set(sources) == {
        "cnki",
        "cnki_data",
        "wanfang",
        "vip",
        "chaoxing",
        "airiti",
        "rdfybk",
        "pishu",
        "cei",
        "patyee",
    }
    assert len(sources) == 10


def test_all_eight_searchers_with_mock_transport(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host == "data.cnki.net":
            return httpx.Response(200, text=_fixture_text("cnki_data_search.json"))
        if "cnki.net" in host:
            return httpx.Response(200, text=_fixture_text("cnki_search.html"))
        if "wanfangdata.com.cn" in host:
            return httpx.Response(200, text=_fixture_text("wanfang_search.json"))
        if "cqvip.com" in host:
            return httpx.Response(200, text=_fixture_text("vip_search_2026.html"))
        if "zhizhen.com" in host:
            return httpx.Response(200, text=_fixture_text("chaoxing_search.html"))
        if "airitilibrary.cn" in host:
            return httpx.Response(200, text=_fixture_text("airiti_search.html"))
        if "rdfybk.com" in host:
            return httpx.Response(200, text=_fixture_text("rdfybk_search.html"))
        if "pishu.com.cn" in host:
            return httpx.Response(200, text=_fixture_text("pishu_search.html"))
        if "cei.cn" in host:
            return httpx.Response(200, text=_fixture_text("cei_search.json"))
        if "patyee.com" in host:
            return httpx.Response(200, text=_fixture_text("patyee_search.json"))
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(_mock_handler))
    try:
        cnki_hits = CNKISearcher(cfg, client=client).search("甘蔗")
        assert len(cnki_hits) == 2
        assert cnki_hits[0].document_type == "article"
        assert cnki_hits[1].document_type == "dissertation"
        assert cnki_hits[0].extra["filename"] == "GZZW202502001"

        cnki_data_hits = CNKIDataSearcher(cfg, client=client).search("甘蔗")
        assert len(cnki_data_hits) == 1 and cnki_data_hits[0].document_type == "report"

        wf_all = WanfangSearcher(cfg, client=client).search("甘蔗")
        assert len(wf_all) == 5
        assert {h.document_type for h in wf_all} == {"article", "dissertation", "conference", "patent", "report"}
        wf_patent = WanfangSearcher(cfg, client=client).search("甘蔗", doc_type="patent")
        assert len(wf_patent) == 1 and wf_patent[0].document_type == "patent"

        vip_searcher = VIPSearcher(cfg, client=client)
        assert isinstance(vip_searcher.ssl_context, ssl.SSLContext)
        vip_hits = vip_searcher.search("喀斯特")
        assert len(vip_hits) == 1
        assert vip_hits[0].year == 2026
        assert vip_hits[0].extra["layout"] == "modern_2026"

        cx_hits = ChaoxingSearcher(cfg, client=client).search("蔗糖")
        assert len(cx_hits) == 2
        assert cx_hits[0].extra["access_mode"] == "fulltext"
        assert cx_hits[1].extra["access_mode"] == "literature_delivery"

        airiti_hits = AiritiSearcher(cfg, client=client).search("甘蔗")
        assert len(airiti_hits) == 1
        assert "台湾甘蔗基因组学与育种研究进展" in airiti_hits[0].title
        assert "臺灣" in airiti_hits[0].extra["traditional_title"]

        rd_hits = RDFYBKSearcher(cfg, client=client).search("东盟")
        assert len(rd_hits) == 1 and rd_hits[0].journal == "农业经济问题"

        ps_hits = PishuSearcher(cfg, client=client).search("蓝皮书")
        assert len(ps_hits) == 1 and ps_hits[0].document_type == "report"

        cei_hits = CEISearcher(cfg, client=client).search("蔗糖产业链")
        assert len(cei_hits) == 1 and cei_hits[0].document_type == "report"

        pat_hits = PatyeeSearcher(cfg, client=client).search("甘蔗单芽段")
        assert len(pat_hits) == 1 and pat_hits[0].document_type == "patent"
        assert pat_hits[0].extra["publication_no"] == "CN118902345A"

        registry = DomesticCNDiscoveryRegistry(cfg)
        all_hits = registry.search("甘蔗", client=client)
        assert len(all_hits) == 16
        sources_seen = {src for hit in all_hits for src in hit.discovery_source.split("+")}
        assert sources_seen == {
            "cnki",
            "cnki_data",
            "wanfang",
            "vip",
            "chaoxing",
            "airiti",
            "rdfybk",
            "pishu",
            "cei",
            "patyee",
        }
    finally:
        client.close()


def test_merge_cn_candidates_deduplicates_trad_and_simp() -> None:
    c1 = CandidatePaper(
        title="臺灣甘蔗基因組學與育種研究進展",
        abstract="短摘要",
        discovery_source="airiti",
        url="https://www.airitilibrary.cn/Publication/alDetailedMesh?docid=1",
    )
    c2 = CandidatePaper(
        doi="10.6242/tjs.202506_15(2).0003",
        title="台湾甘蔗基因组学与育种研究进展",
        abstract="这是一个更加详尽的学术摘要内容，用于验证合并逻辑保留更长摘要。",
        journal="台湾农业研究",
        year=2025,
        discovery_source="cnki",
    )
    merged = merge_cn_candidates([c1, c2])
    assert len(merged) == 1
    assert merged[0].discovery_source == "airiti+cnki"
    assert merged[0].doi == "10.6242/tjs.202506_15(2).0003"
    assert "更加详尽" in merged[0].abstract


# ---------------------------------------------------------------------------
# 3. CNKI 3-channel automatic failover + CAJ-only + CARSI window guard
# ---------------------------------------------------------------------------


def test_cnki_carsi_timeout_auto_failover_to_webvpn(tmp_path: Path) -> None:
    """When fsso.cnki.net:443 throws ConnectTimeout, CNKIAdapter seamlessly falls back to WebVPN."""
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("CNKI WebVPN 降级实测文献")
    detail_html = _fixture_text("cnki_detail.html")
    visited_hosts: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        visited_hosts.append(host)
        if host == "fsso.cnki.net":
            raise httpx.ConnectTimeout("Simulated fsso.cnki.net:443 connect timeout", request=request)
        if host == "vpn.gxu.edu.cn":
            decoded = unrewrite_webvpn_url(str(request.url))
            if "dflag=pdfdown" in decoded:
                return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
            return httpx.Response(200, text=detail_html)
        raise AssertionError(f"Unexpected host hit: {host}")

    in_window = datetime(2026, 12, 2, 10, 30, tzinfo=CN_TZ)
    out_pdf = tmp_path / "cnki_webvpn.pdf"
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        adapter = CNKIAdapter(cfg, client=client)
        res = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001",
            out_pdf,
            now=in_window,
            webvpn_cookies={"wengine_vpn_ticket": "mock_ticket"},
        )

    assert res.success is True
    assert res.status == "archived"
    assert res.channel == "webvpn"
    assert is_valid_pdf_file(out_pdf)
    assert "fsso.cnki.net" in visited_hosts
    assert "vpn.gxu.edu.cn" in visited_hosts
    assert any(a["channel"] == "carsi" and a["error_code"] == "connect_timeout" for a in res.attempts)


def test_cnki_carsi_and_webvpn_unreachable_failover_to_roaming(tmp_path: Path) -> None:
    """When both CARSI and WebVPN are unreachable, CNKIAdapter seamlessly falls back to cnki_roaming."""
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("CNKI 个人漫游通道降级文献")
    detail_html = _fixture_text("cnki_detail.html")

    def _handler(request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host == "fsso.cnki.net":
            raise httpx.ConnectError("Simulated fsso.cnki.net:443 connection refused", request=request)
        if host == "vpn.gxu.edu.cn":
            return httpx.Response(502, text="Bad Gateway")
        if host == "kns.cnki.net":
            assert request.headers.get("X-PaperPipe-Channel") == "cnki_roaming"
            if "dflag=pdfdown" in str(request.url):
                return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
            return httpx.Response(200, text=detail_html)
        raise AssertionError(f"Unexpected URL: {request.url}")

    in_window = datetime(2026, 12, 2, 14, 0, tzinfo=CN_TZ)
    out_pdf = tmp_path / "cnki_roaming.pdf"
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        adapter = CNKIAdapter(cfg, client=client)
        res = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001",
            out_pdf,
            now=in_window,
            roaming_token="mock-roaming-token",
        )

    assert res.success is True
    assert res.channel == "cnki_roaming"
    assert is_valid_pdf_file(out_pdf)
    assert any(a["channel"] == "carsi" and a["error_code"] == "connect_error" for a in res.attempts)
    assert any(a["channel"] == "webvpn" and a["error_code"] == "http_502" for a in res.attempts)


def test_cnki_prefers_pdf_and_identifies_caj_only(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes()
    detail_both = _fixture_text("cnki_detail.html")
    detail_caj_only = _fixture_text("cnki_detail_caj_only.html")
    caj_payload = b"CAJ\x00\x01\x02mock_caj_content" + b"X" * 2048

    def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if request.url.host == "fsso.cnki.net":
            return httpx.Response(200, text="<html><body>CARSI OK</body></html>")
        if "dflag=pdfdown" in url_str:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "dflag=nhdown" in url_str:
            return httpx.Response(200, content=caj_payload, headers={"content-type": "application/octet-stream"})
        if "1025009988" in url_str:
            return httpx.Response(200, text=detail_caj_only)
        return httpx.Response(200, text=detail_both)

    in_window = datetime(2026, 12, 2, 11, 0, tzinfo=CN_TZ)
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        adapter = CNKIAdapter(cfg, client=client)

        # 1) Prefers PDF when both #pdfDown and #cajDown are present
        out1 = tmp_path / "both.pdf"
        res1 = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001",
            out1,
            channels=["carsi"],
            carsi_cookies={"SID": "ok"},
            now=in_window,
        )
        assert res1.success is True and res1.caj_only is False and is_valid_pdf_file(out1)

        # 2) Identifies CAJ-only and NEVER writes CAJ bytes to .pdf
        out2 = tmp_path / "thesis.pdf"
        res2 = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CDFD&filename=1025009988.nh",
            out2,
            channels=["carsi"],
            carsi_cookies={"SID": "ok"},
            now=in_window,
        )
        assert res2.success is False
        assert res2.caj_only is True
        assert res2.format == "caj"
        assert res2.error_code == "caj_only"
        assert not out2.exists()
        assert Path(res2.file_path).suffix == ".caj"
        assert Path(res2.file_path).is_file()
        assert "CAJViewer" in str(res2.caj_hint)


def test_cnki_window_guard_defers_carsi_and_uses_webvpn(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes()
    detail_html = _fixture_text("cnki_detail.html")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "fsso.cnki.net":
            raise AssertionError("CARSI must not be contacted outside 07:00-23:00 window")
        decoded = unrewrite_webvpn_url(str(request.url))
        if "dflag=pdfdown" in decoded:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(200, text=detail_html)

    outside_window = datetime(2026, 12, 2, 2, 15, tzinfo=CN_TZ)
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        adapter = CNKIAdapter(cfg, client=client)
        res = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001",
            tmp_path / "night.pdf",
            now=outside_window,
        )
        assert res.success is True and res.channel == "webvpn"
        assert any(a["status"] == "deferred_window" for a in res.attempts)

        # If only CARSI channel is requested at 02:15, return deferred_window
        res_deferred = adapter.download(
            "https://kns.cnki.net/kcms2/article/abstract?dbcode=CJFD&filename=GZZW202502001",
            tmp_path / "night_carsi_only.pdf",
            channels=["carsi"],
            now=outside_window,
        )
        assert res_deferred.success is False
        assert res_deferred.status == "deferred_window"
        assert res_deferred.next_window_at != ""


# ---------------------------------------------------------------------------
# 4. Wanfang, VIP (Legacy TLS + 2026 & Classic), Chaoxing, Airiti, RDFYBK, Pishu, CEI
# ---------------------------------------------------------------------------


def test_wanfang_adapter_two_hop_and_grpc_proto(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("万方测试文献")
    detail_html = _fixture_text("wanfang_detail.html")
    iframe_html = _fixture_text("wanfang_download_iframe.html")

    # Verify gRPC-web frame encoding & protobuf decoding
    frame = build_wanfang_detail_frame("wf_perio_2025_001")
    assert frame.startswith(b"\x00")
    article_msg = b"".join(
        [
            _proto_field(1, b"wf_perio_2025_001"),
            _proto_field(2, "基于多源遥感的甘蔗倒伏智能识别方法".encode("utf-8")),
            _proto_field(3, "赵四".encode("utf-8")),
            _proto_field(24, "农业工程学报".encode("utf-8")),
            _proto_field(41, b"10.3969/j.issn.1002-6819.2025.03.012"),
        ]
    )
    grpc_resp = b"\x00" + len(_proto_field(103, article_msg)).to_bytes(4, "big") + _proto_field(103, article_msg)
    parsed_proto = parse_wanfang_detail_proto(grpc_resp)
    assert parsed_proto["file_id"] == "wf_perio_2025_001"
    assert parsed_proto["doi"] == "10.3969/j.issn.1002-6819.2025.03.012"

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "d.wanfangdata.com.cn/periodical/" in url:
            return httpx.Response(200, text=detail_html)
        if "oss.wanfangdata.com.cn/file/download/" in url:
            return httpx.Response(200, text=iframe_html)
        if "oss.wanfangdata.com.cn/NewFulltext" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    out_pdf = tmp_path / "wanfang.pdf"
    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        res = WanfangAdapter(cfg, client=client).download(
            "https://d.wanfangdata.com.cn/periodical/wf_perio_2025_001",
            out_pdf,
        )
    assert res.success is True and res.source == "wanfang"
    assert is_valid_pdf_file(out_pdf)


def test_vip_adapter_legacy_tls_plus_modern_and_classic_pages(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("维普测试文献")
    modern_html = _fixture_text("vip_detail_2026.html")
    classic_html = _fixture_text("vip_detail_classic.html")

    adapter_default = VIPAdapter(cfg)
    assert isinstance(adapter_default.ssl_context, ssl.SSLContext)
    built_client = adapter_default._build_client()
    built_client.close()

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/doc/journal/710023456" in url:
            return httpx.Response(200, text=modern_html)
        if "/api/article/download/710023456.pdf" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "/Qikan/Article/Detail" in url:
            return httpx.Response(200, text=classic_html)
        if "/Qikan/Article/ArticleDown" in url:
            return httpx.Response(200, json={"url": "https://qikan.cqvip.com/files/900112233.pdf"})
        if "/files/900112233.pdf" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        adapter = VIPAdapter(cfg, client=client)
        res_2026 = adapter.download("https://www.cqvip.com/doc/journal/710023456", tmp_path / "vip_2026.pdf")
        assert res_2026.success is True and res_2026.extra["layout"] == "modern_2026"
        assert is_valid_pdf_file(tmp_path / "vip_2026.pdf")

        res_classic = adapter.download("https://qikan.cqvip.com/Qikan/Article/Detail?id=900112233", tmp_path / "vip_classic.pdf")
        assert res_classic.success is True and res_classic.extra["layout"] == "classic"
        assert is_valid_pdf_file(tmp_path / "vip_classic.pdf")


def test_chaoxing_airiti_rdfybk_pishu_cei_adapters(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("广西大学中文 CARSI 扩展库文献")

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "zhizhen.com/detail" in url:
            return httpx.Response(200, text=_fixture_text("chaoxing_detail_fulltext.html"))
        if "zhizhen.com/downloadPdf" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "duxiu.com/detail" in url:
            return httpx.Response(200, text=_fixture_text("chaoxing_detail_delivery.html"))
        if "airitilibrary.cn/Publication/" in url:
            return httpx.Response(200, text=_fixture_text("airiti_detail.html"))
        if "airitilibrary.cn/File/DownloadPDF" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "rdfybk.com/qw/detail" in url:
            return httpx.Response(200, text=_fixture_text("rdfybk_detail.html"))
        if "rdfybk.com/qw/pdf" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "pishu.com.cn/skwx_ps/initDatabaseDetail" in url:
            return httpx.Response(200, text=_fixture_text("pishu_detail.html"))
        if "pishu.com.cn/skwx_ps/multimedia/download" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "cei.cn/doc/" in url:
            return httpx.Response(200, text=_fixture_text("cei_report.html"))
        if "cei.cn/files/" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "carsi-login-trap" in url:
            return httpx.Response(200, text=_fixture_text("carsi_login_trap.html"))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        # 1) Chaoxing direct PDF + literature delivery / trial preview + CARSI login trap
        cx = ChaoxingAdapter(cfg, client=client)
        r_cx_ok = cx.download("https://www.zhizhen.com/detail?dxid=dx_2025001", tmp_path / "cx.pdf")
        assert r_cx_ok.success is True and is_valid_pdf_file(tmp_path / "cx.pdf")

        r_cx_deliv = cx.download("https://www.duxiu.com/detail?dxid=dx_2025002", tmp_path / "cx_deliv.pdf")
        assert r_cx_deliv.success is False
        assert r_cx_deliv.literature_delivery is True
        assert r_cx_deliv.trial_preview_only is True
        assert "blyun.com/deliver" in r_cx_deliv.extra["delivery_url"]

        r_cx_trap = cx.download("https://fsso.zhizhen.com/carsi-login-trap", tmp_path / "cx_trap.pdf")
        assert r_cx_trap.success is False and r_cx_trap.status == "needs_human_auth"
        assert not (tmp_path / "cx_trap.pdf").exists()

        # 2) Airiti Traditional/Simplified + PDF
        r_airiti = AiritiAdapter(cfg, client=client).download(
            "https://www.airitilibrary.cn/Publication/alDetailedMesh?docid=P20250601001",
            tmp_path / "airiti.pdf",
        )
        assert r_airiti.success is True and is_valid_pdf_file(tmp_path / "airiti.pdf")
        assert "台湾甘蔗基因组学" in r_airiti.extra["simplified_title"]
        assert "臺灣" in r_airiti.extra["traditional_title"]

        # 3) RDFYBK PDF + HTML fulltext
        r_rd = RDFYBKAdapter(cfg, client=client).download(
            "https://www.rdfybk.com/qw/detail?id=R202503008",
            tmp_path / "rdfybk.pdf",
        )
        assert r_rd.success is True and is_valid_pdf_file(tmp_path / "rdfybk.pdf")
        assert "自由贸易区" in r_rd.extra["fulltext_text"]

        # 4) Pishu TOC + PDF
        toc = parse_pishu_toc(_fixture_text("pishu_detail.html"))
        assert len(toc) == 2 and "总报告" in toc[0]["title"]
        r_ps = PishuAdapter(cfg, client=client).download(
            "https://www.pishu.com.cn/skwx_ps/initDatabaseDetail?contentId=PS20250012",
            tmp_path / "pishu.pdf",
        )
        assert r_ps.success is True and len(r_ps.extra["chapters"]) == 2
        assert is_valid_pdf_file(tmp_path / "pishu.pdf")

        # 5) CEI Report PDF
        r_cei = CEIAdapter(cfg, client=client).download(
            "https://www.cei.cn/doc/cei_2025_088.html",
            tmp_path / "cei.pdf",
        )
        assert r_cei.success is True and is_valid_pdf_file(tmp_path / "cei.pdf")
        assert "糖料蔗种植面积" in r_cei.extra["report_text"]


def test_cei_html_only_report_saves_markdown_without_fake_pdf(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    html_only = (
        "<html><head><meta charset='utf-8'></head><body>"
        "<h1 class='doc-title'>2025年广西糖业季度监测简报</h1>"
        "<div class='article_con'>本季度糖料蔗单产同比提升百分之八，自动化榨季运行平稳有序，下游消费需求保持韧性增长态势。</div>"
        "</body></html>"
    )
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html_only)))
    with client:
        out_pdf = tmp_path / "cei_html_only.pdf"
        res = CEIAdapter(cfg, client=client).download("https://www.cei.cn/doc/html_only.html", out_pdf)
    assert res.success is True
    assert res.format == "html"
    assert not out_pdf.exists()
    assert Path(res.file_path).suffix == ".md"
    assert "自动化榨季" in Path(res.file_path).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Editorial Templates (Magtech, Qinyun, Renhe, chndoi.org, SciEngine) + Router
# ---------------------------------------------------------------------------


def test_editorial_templates_parsing_and_direct_download(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("采编系统直采中文论文")
    extractor = ChineseEditorialExtractor(cfg)

    # 1) Magtech detection & PDF URL construction
    res_mag = extractor.extract(
        _fixture_text("editorial_magtech.html"),
        "https://www.rdzwxb.com/CN/abstract/abstract12345.shtml",
    )
    assert res_mag.platform == "magtech"
    assert "https://www.rdzwxb.com/CN/article/downloadArticleFile.do?attachType=PDF&id=12345" in res_mag.pdf_urls

    # 2) Qinyun / JournalX detection & create_pdf.aspx construction
    res_qy = extractor.extract(
        _fixture_text("editorial_qinyun.html"),
        "https://www.tcsae.org/nygcxb/ch/reader/view_abstract.aspx?file_no=202504008",
    )
    assert res_qy.platform == "qinyun"
    assert "https://www.tcsae.org/nygcxb/ch/reader/create_pdf.aspx?file_no=202504008&flag=1" in res_qy.pdf_urls

    # 3) Renhe / OJS-CN detection & exportPdf extraction
    res_rh = extractor.extract(
        _fixture_text("editorial_renhe.html"),
        "https://www.smartag.net.cn/article/doi/10.12133/j.smartag.2025.02.003",
    )
    assert res_rh.platform == "renhe"
    assert "https://www.smartag.net.cn/article/exportPdf?id=202502003" in res_rh.pdf_urls

    # 4) SciEngine detection & PDF extraction
    res_se = extractor.extract(
        _fixture_text("editorial_sciengine.html"),
        "https://www.sciengine.com/doi/10.1360/SSV-2025-0019",
    )
    assert res_se.platform == "sciengine"
    assert "https://www.sciengine.com/doi/pdf/10.1360/SSV-2025-0019" in res_se.pdf_urls

    # 5) End-to-end chndoi.org -> Magtech / Qinyun / Renhe / SciEngine direct download
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "chndoi.org/Resolution/Handler" in url and "10.3969" in url:
            return httpx.Response(200, text=_fixture_text("chndoi_handler.html"))
        if "rdzwxb.com/CN/abstract/abstract12345.shtml" in url:
            return httpx.Response(200, text=_fixture_text("editorial_magtech.html"))
        if "tcsae.org/nygcxb/ch/reader/view_abstract.aspx" in url:
            return httpx.Response(200, text=_fixture_text("editorial_qinyun.html"))
        if "smartag.net.cn/article/doi/" in url:
            return httpx.Response(200, text=_fixture_text("editorial_renhe.html"))
        if "sciengine.com/doi/10.1360/" in url:
            return httpx.Response(200, text=_fixture_text("editorial_sciengine.html"))
        if any(
            marker in url
            for marker in (
                "downloadArticleFile.do",
                "create_pdf.aspx",
                "exportPdf",
                "/doi/pdf/",
            )
        ):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        ed = ChineseEditorialExtractor(cfg, client=client)

        r1 = ed.download_direct("10.3969/j.issn.1000-2561.2025.04.001", tmp_path / "chndoi_magtech.pdf")
        assert r1.success is True and r1.source == "editorial_magtech"
        assert is_valid_pdf_file(tmp_path / "chndoi_magtech.pdf")

        r2 = ed.download_direct("https://www.tcsae.org/nygcxb/ch/reader/view_abstract.aspx?file_no=202504008", tmp_path / "qinyun.pdf")
        assert r2.success is True and r2.source == "editorial_qinyun"

        r3 = ed.download_direct("https://www.smartag.net.cn/article/doi/10.12133/j.smartag.2025.02.003", tmp_path / "renhe.pdf")
        assert r3.success is True and r3.source == "editorial_renhe"

        r4 = ed.download_direct("10.1360/SSV-2025-0019", tmp_path / "sciengine.pdf")
        assert r4.success is True and r4.source == "editorial_sciengine"


def test_domestic_cn_router_cascade_and_pymupdf4llm_markdown(tmp_path: Path) -> None:
    """Verify full DomesticCNRouter cascade and real Chinese PDF -> pymupdf4llm Markdown fidelity."""
    cfg = _make_config(tmp_path)
    expected_phrase = "甘蔗基因组学与智能育种研究进展"
    expected_body = "广西大学农业人工智能与热带作物分子育种协同验证。"
    real_cn_pdf = _make_chinese_pdf_bytes(title=expected_phrase, body=expected_body)

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = (request.url.host or "").lower()
        # Editorial / chndoi fails over to CNKI -> CARSI times out -> WebVPN succeeds
        if "chndoi.org" in host or "doi.org" in host:
            return httpx.Response(404)
        if host == "fsso.cnki.net":
            raise httpx.ConnectTimeout("fsso.cnki.net unreachable", request=request)
        if host == "vpn.gxu.edu.cn":
            decoded = unrewrite_webvpn_url(url)
            if "dflag=pdfdown" in decoded:
                return httpx.Response(200, content=real_cn_pdf, headers={"content-type": "application/pdf"})
            return httpx.Response(200, text=_fixture_text("cnki_detail.html"))
        return httpx.Response(404)

    out_pdf = tmp_path / "routed_cn.pdf"
    in_window = datetime(2026, 12, 2, 15, 0, tzinfo=CN_TZ)
    candidate = CandidatePaper(
        doi="10.16235/j.cnki.45-1234/s.2025.02.001",
        title=expected_phrase,
        url="https://link.cnki.net/doi/10.16235/j.cnki.45-1234/s.2025.02.001",
        language="zh",
        discovery_source="cnki",
    )

    with httpx.Client(transport=httpx.MockTransport(_handler)) as client:
        router = DomesticCNRouter(cfg, client=client)
        outcome = router.download(candidate, out_pdf, now=in_window)

    assert isinstance(outcome, DownloadOutcome)
    assert outcome.success is True
    assert outcome.status == "archived"
    assert outcome.channel == "webvpn"
    assert is_valid_pdf_file(out_pdf)

    # Real Chinese PDF -> pymupdf4llm Markdown verification (non-empty, garble-free CJK output)
    markdown_text = pymupdf4llm.to_markdown(str(out_pdf))
    assert markdown_text.strip() != ""
    assert expected_phrase in markdown_text
    assert "广西大学农业人工智能" in markdown_text
    assert "\ufffd" not in markdown_text


def test_cnki_data_and_patyee_adapters_and_gxu_carsi_cn_catalog(tmp_path: Path) -> None:
    """Verify CNKI Socioeconomic Big Data (data.cnki.net), Patyee (壹专利), and GXU 15-item CN CARSI catalog."""
    cfg = _make_config(tmp_path)
    pdf_bytes = _make_chinese_pdf_bytes("广西甘蔗与蔗糖产业年鉴数据", "崇左市蔗糖产量统计验证。")

    # 1. CNKI Data: PDF download + CARSI->WebVPN failover + HTML statistical table Markdown fallback
    def _cnki_data_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = (request.url.host or "").lower()
        if host == "data.cnki.net" and "timeout" in url:
            raise httpx.ConnectTimeout("data.cnki.net direct timeout", request=request)
        if host == "vpn.gxu.edu.cn":
            decoded = unrewrite_webvpn_url(url)
            if "DownloadPdf" in decoded:
                return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
            return httpx.Response(200, text=_fixture_text("cnki_data_detail.html"))
        if "DownloadPdf" in url:
            if "failpdf" in url:
                return httpx.Response(200, text="<html><body>登录提示</body></html>", headers={"content-type": "text/html"})
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "tableonly" in url:
            html_no_pdf = _fixture_text("cnki_data_detail.html").replace("/yearbook/DownloadPdf?id=CSYD2025GX001", "#")
            return httpx.Response(200, text=html_no_pdf)
        return httpx.Response(200, text=_fixture_text("cnki_data_detail.html"))

    with httpx.Client(transport=httpx.MockTransport(_cnki_data_handler)) as client:
        adapter = CNKIDataAdapter(cfg, client=client)
        r_pdf = adapter.download("https://data.cnki.net/yearbook/Single/N2025090001", tmp_path / "cnki_data.pdf")
        assert r_pdf.success is True and r_pdf.format == "pdf" and is_valid_pdf_file(tmp_path / "cnki_data.pdf")

        # WebVPN failover on direct timeout
        r_vpn = adapter.download("https://data.cnki.net/yearbook/Single/timeout", tmp_path / "cnki_data_vpn.pdf")
        assert r_vpn.success is True and r_vpn.channel == "webvpn" and is_valid_pdf_file(tmp_path / "cnki_data_vpn.pdf")

        # Table Markdown fallback when no PDF is available
        r_tbl = adapter.download("https://data.cnki.net/yearbook/Single/tableonly", tmp_path / "cnki_data_tbl.pdf")
        assert r_tbl.success is True and r_tbl.channel.endswith("table_markdown")
        assert "崇左市" in Path(r_tbl.file_path).read_text(encoding="utf-8")

        # Router routes data.cnki.net specifically to cnki_data lane
        router = DomesticCNRouter(cfg, client=client)
        assert router._infer_hint_lane("https://data.cnki.net/yearbook/Single/N2025090001", "") == "cnki_data"

    # 2. Patyee (壹专利): patent PDF + structured claims/abstract Markdown fallback + CARSI login detection
    def _patyee_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "carsilogin" in url:
            return httpx.Response(200, text=_fixture_text("carsi_login_trap.html"))
        if url.endswith(".pdf"):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        if "mdonly" in url:
            html_no_pdf = _fixture_text("patyee_detail.html").replace("/patent/pdf/CN118902345A.pdf", "#")
            return httpx.Response(200, text=html_no_pdf)
        return httpx.Response(200, text=_fixture_text("patyee_detail.html"))

    with httpx.Client(transport=httpx.MockTransport(_patyee_handler)) as client:
        pat = PatyeeAdapter(cfg, client=client)
        r_pat = pat.download("https://www.patyee.com/patent/detail/CN118902345A", tmp_path / "patyee.pdf")
        assert r_pat.success is True and r_pat.format == "pdf"
        assert r_pat.extra["publication_no"] == "CN118902345A"

        r_pat_md = pat.download("https://www.patyee.com/patent/detail/mdonly", tmp_path / "patyee_md.pdf")
        assert r_pat_md.success is True and r_pat_md.channel == "carsi_patent_markdown"
        md_content = Path(r_pat_md.file_path).read_text(encoding="utf-8")
        assert "CN118902345A" in md_content and "权利要求书" in md_content

        r_pat_auth = pat.download("https://www.patyee.com/patent/detail/carsilogin", tmp_path / "patyee_auth.pdf")
        assert r_pat_auth.success is False and r_pat_auth.status == "needs_human_auth"

        router = DomesticCNRouter(cfg, client=client)
        assert router._infer_hint_lane("https://www.patyee.com/patent/detail/CN118902345A", "") == "patyee"

    # 3. Official GXU 15-item Chinese CARSI catalog completeness
    catalog = load_gxu_carsi_cn_catalog()
    dbs = catalog["databases"]
    assert len(dbs) == 15
    assert catalog["idp_entity_id"] == "https://idp.gxu.edu.cn/idp/shibboleth"
    catalog_ids = {d["id"] for d in dbs}
    assert {
        "cnki",
        "chaoxing_faxian",
        "cnki_data",
        "pishu",
        "rdfybk",
        "wanfang",
        "patyee",
        "cei_industry",
        "cei_stats",
        "cei_special",
    }.issubset(catalog_ids)
    # Verify real CARSI entry URLs on updated adapters
    assert RDFYBKAdapter.carsi_login_url == "https://www.rdfybk.com/CarsiOAuth/CarsiLogin"
    assert "cyk.cei.cn" in CEIAdapter.domains and "db.cei.cn" in CEIAdapter.domains


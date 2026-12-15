"""Contract tests for CropCanon's native file API, distinct from legacy Markdown sync."""
from __future__ import annotations

import hashlib
import json
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import httpx
import pymupdf
import pytest

from paperpipe.core.config import load_config
from paperpipe.core.models import CandidatePaper, PaperRecord, TopicCreate
from paperpipe.pipeline import PaperPipeService


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("CROPCANON_BASE_URL", "https://ingest.example")
    monkeypatch.setenv("CROPCANON_KB_ID", "kb-test")
    monkeypatch.setenv("CROPCANON_TOPIC", "cane")
    monkeypatch.setenv("CROPCANON_API_KEY", "test-only")
    monkeypatch.delenv("CROPCANON_ALLOW_INSTITUTIONAL", raising=False)
    cfg = load_config(tmp_path)
    calls, replies = [], []

    def serve(req):
        calls.append(req)
        assert req.headers["X-API-Key"] == "test-only"
        assert "Authorization" not in req.headers
        return replies.pop(0)

    client = httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True)
    svc = PaperPipeService(cfg, client=client)
    svc.db.upsert_topic(TopicCreate(slug="cane", name="Cane"))
    paper, _ = svc.db.upsert_candidate(CandidatePaper(
        title="甘蔗与水", authors=["A", "B"], doi="10.5555/cane", year=2026,
        url="https://example.org/item?secret=not-public",
    ), "cane")
    path = cfg.library_dir / paper.canonical_id / "paper.pdf"
    path.parent.mkdir(parents=True)
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page()
            page.insert_text((50, 55), "10.5555/cane")
            page.insert_image(pymupdf.Rect(0, 100, 150, 250), pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 150, 150), 0))
        doc.save(path)
    data = path.read_bytes()
    svc.db.update_download_state(paper.canonical_id, status="archived", pdf_path=str(path),
                                 download_channel="oa:direct_url", sha256=hashlib.sha256(data).hexdigest(),
                                 size_bytes=len(data))
    yield svc, svc.db.get_paper(paper.canonical_id), calls, replies
    client.close()


def receipt(status="pending", **kw):
    return httpx.Response(200, json={"success": True, "data": {
        "id": "doc-test", "knowledge_base_id": "kb-test", "parse_status": status,
        "enable_status": "enabled", "metadata": {"parse_risk": False}, **kw,
    }})


def test_native_upload_poll_and_replay(delivery):
    svc, paper, calls, replies = delivery
    replies.extend([receipt(), receipt("finalizing"), receipt("completed")])
    result = svc.sync_paper(paper.canonical_id, "cropcanon")
    assert result["status"] == "parsing" and result["remote_document_id"] == "doc-test"
    req = calls[0]
    assert req.method == "POST" and req.url.path == "/api/v1/knowledge-bases/kb-test/knowledge/file"
    msg = BytesParser(policy=default).parsebytes(
        b"Content-Type: " + req.headers["content-type"].encode() + b"\r\n\r\n" + req.content)
    parts = {p.get_param("name", header="content-disposition"): p for p in msg.iter_parts()}
    assert parts["file"].get_payload(decode=True) == Path(paper.pdf_path).read_bytes()
    assert parts["fileName"].get_payload(decode=True).decode().startswith("甘蔗与水")
    metadata = json.loads(parts["metadata"].get_payload(decode=True))
    assert all(isinstance(v, str) for v in metadata.values())
    assert metadata["title"] == "甘蔗与水" and metadata["paperpipe_sha256"] == paper.sha256
    assert json.loads(metadata["authors"]) == ["A", "B"]
    assert b"not-public" not in req.content
    assert svc.db.get_paper(paper.canonical_id).synced_targets == []
    sink = svc.cropcanon_files()
    assert sink.drain(now=2_100_000_000)[0].status == "parsing"
    assert svc.cropcanon_files().drain(now=2_100_000_100)[0].status == "ready"
    assert svc.cropcanon_files().drain(now=2_100_000_200) == []
    assert svc.db.get_paper(paper.canonical_id).synced_targets == [sink.name]
    assert [(r.method, r.url.path) for r in calls[1:]] == [("GET", "/api/v1/knowledge/doc-test")] * 2


def test_daemon_retries_without_rediscovering_or_reposting_accepted_pdf(delivery):
    from datetime import datetime, UTC

    from paperpipe.ops.daemon import PaperPipeDaemon
    from paperpipe.core.models import RunRecord
    svc, paper, calls, replies = delivery
    svc.db.create_run(RunRecord(run_id="last", topic_slug="cane", status="completed",
                                started_at="2026-12-12T03:00:00Z"))
    replies.extend([httpx.Response(503, text="secret"), receipt(),
                    httpx.Response(429, headers={"Retry-After": "120"}), receipt("completed")])

    def tick(minutes):
        service = PaperPipeService(svc.cfg, client=svc._client)
        daemon = PaperPipeDaemon(service.db, service.cfg, service=service, cropcanon=service.cropcanon_files())
        return daemon.tick(now=datetime(2026, 12, 12, 3, minutes, tzinfo=UTC))

    first = tick(1)
    assert not first.ok and "secret" not in first.model_dump_json()
    assert svc.db.get_paper(paper.canonical_id).synced_targets == []
    assert tick(2).deliveries[0]["status"] == "parsing"
    assert not tick(3).ok
    assert tick(4).deliveries == []
    assert tick(5).deliveries[0]["status"] == "ready"
    assert tick(6).deliveries == []
    assert [c.method for c in calls] == ["POST", "POST", "GET", "GET"]


@pytest.mark.parametrize("good", [True, False])
def test_duplicate_must_match_receipt(delivery, good):
    svc, paper, calls, replies = delivery
    digest = hashlib.md5(Path(paper.pdf_path).read_bytes(), usedforsecurity=False).hexdigest()
    replies.extend([httpx.Response(409, json={"success": False, "code": "duplicate_file", "data": {
        "id": "old-doc", "knowledge_base_id": "kb-test", "file_size": paper.size_bytes,
        "file_hash": digest if good else "other",
    }}), receipt("completed", id="old-doc")])
    sink = svc.cropcanon_files()
    first = sink.drain(now=1)[0]
    if good:
        assert first.status == "parsing" and sink.drain(now=40)[0].status == "ready"
        assert calls[-1].url.path == "/api/v1/knowledge/old-doc"
    else:
        assert not first.ok and first.status == "failed" and not first.remote_document_id
        assert sink.drain(now=4000) == []


@pytest.mark.parametrize(("reply", "status"), [
    (receipt("completed", metadata={"parse_risk": "true"}), "quarantined"),
    (receipt("completed", metadata={"quarantine_tag_id": "parse_risk"}), "quarantined"),
    (receipt("completed", enable_status="disabled"), "failed"),
    (receipt("failed"), "failed"),
    (receipt("completed", id="another-doc"), "failed"),
    (receipt("completed", knowledge_base_id="other"), "failed"),
    (receipt("unknown"), "failed"),
    (httpx.Response(401), "failed"),
    (httpx.Response(403), "failed"),
    (httpx.Response(302, headers={"Location": "https://elsewhere.invalid"}), "failed"),
])
def test_non_ready_receipts_never_mark_synced(delivery, reply, status):
    svc, paper, calls, replies = delivery
    replies.extend([receipt(), reply])
    sink = svc.cropcanon_files()
    sink.drain(now=1)
    item = sink.drain(now=40)[0]
    assert not item.ok and item.status == status and sink.drain(now=900) == []
    assert svc.db.get_paper(paper.canonical_id).synced_targets == []
    assert len(calls) == 2


def test_oa_and_archive_boundaries(delivery):
    svc, paper, calls, replies = delivery
    svc.cfg.sinks.cropcanon_base_url = "http://insecure.example"
    with pytest.raises(ValueError):
        svc.cropcanon_files()
    svc.cfg.sinks.cropcanon_base_url = "https://ingest.example"
    svc.db.update_download_state(paper.canonical_id, status="archived", download_channel="carsi:test")
    assert svc.cropcanon_files().drain() == []
    svc.cfg.sinks.cropcanon_allow_institutional = True
    Path(paper.pdf_path).write_bytes(b"wrong")
    assert svc.cropcanon_files().drain()[0].status == "failed"
    assert not calls


def test_cli_dry_run_selects_only_target_and_leaves_receipts_empty(delivery):
    from typer.testing import CliRunner
    from paperpipe.interfaces.cli import app
    svc, paper, calls, _ = delivery
    result = CliRunner().invoke(app, ["cropcanon-sync", "--home", str(svc.cfg.root_dir), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["selected"] == 1
    assert not calls and not svc.db.list_sync_records()


def test_queued_paper_missing_from_new_page_resumes_between_daily_ticks(delivery, monkeypatch):
    from datetime import UTC, datetime
    from paperpipe.core.models import DownloadOutcome, RunRecord
    from paperpipe.ops.daemon import PaperPipeDaemon
    svc, paper, calls, replies = delivery
    svc.db.create_run(RunRecord(run_id="normal", topic_slug="cane", status="completed",
                                started_at="2026-12-12T03:00:00Z"))
    new, _ = svc.db.upsert_candidate(CandidatePaper(title="Sugarcane field measurements", doi="10.5555/next"), "cane")
    svc.db.update_download_state(new.canonical_id, status="queued")
    other, _ = svc.db.upsert_candidate(CandidatePaper(title="Different crop"), "other")
    svc.db.update_download_state(other.canonical_id, status="queued")
    def download(rec, *, now, allow_institutional):
        assert rec.canonical_id == new.canonical_id and not allow_institutional
        return DownloadOutcome(success=True, status="archived", channel="oa:direct_url", pdf_path=paper.pdf_path)
    monkeypatch.setattr(svc.router, "download", download)
    replies.extend([receipt(), receipt(id="doc-next")])
    daemon = PaperPipeDaemon(svc.db, svc.cfg, service=svc, cropcanon=svc.cropcanon_files())
    report = daemon.tick(now=datetime(2026, 12, 12, 4, tzinfo=UTC))
    assert report.ok and not report.topics_due
    assert svc.db.get_paper(new.canonical_id).status == "archived"
    assert svc.db.get_paper(other.canonical_id).status == "queued"
    assert len(calls) == 2


def test_legacy_push_failure_surfaces_in_run(delivery, monkeypatch):
    from paperpipe.core.models import DownloadOutcome
    from paperpipe.sinks.base import SyncOutcome
    svc, paper, _, _ = delivery
    candidate = CandidatePaper(title="Next", doi="10.5555/next")
    monkeypatch.setattr(svc.discovery, "discover_topic", lambda topic: ([candidate], []))
    result = DownloadOutcome(success=True, status="archived", channel="oa:direct_url", pdf_path=paper.pdf_path)
    monkeypatch.setattr(svc.router, "download", lambda *args, **kwargs: result)
    class Unavailable:
        name = "cropcanon"

        def push(self, rec):
            return SyncOutcome(sink_name=self.name, status="failed", ok=False, detail="sensitive response")
    run = svc.run_topic("cane", skip_screening=True, sinks=[Unavailable()])
    assert run.status == "failed" and run.downloaded_count == 1
    assert run.summary["sync_failed"] == 1 and "sensitive" not in str(run.summary)
    assert svc.db.get_paper(candidate.canonical_id()).status == "archived"


def test_daily_daemon_fetches_and_sends_only_selected_topic(delivery, monkeypatch):
    from datetime import UTC, datetime
    from paperpipe.ops.daemon import PaperPipeDaemon

    svc, paper, _, _ = delivery
    svc.db.upsert_topic(TopicCreate(slug="other", name="Not bound"))
    svc.db.upsert_topic(TopicCreate(slug="cane", name="Sugarcane", queries=["sugarcane"],
                                    sources=["openalex"], lookback_days=7))
    svc.db.update_download_state(paper.canonical_id, status="archived", download_channel="carsi:excluded")
    monkeypatch.setattr(svc.cfg.llm, "resolve_api_key", lambda: "")
    methods = []

    def provider(req):
        methods.append((req.method, req.url.host))
        if req.url.host != "ingest.example":
            assert "X-API-Key" not in req.headers
        if req.url.host == "api.openalex.org":
            return httpx.Response(200, json={"meta": {"count": 1}, "results": [{
                "title": "Sugarcane root", "type": "article", "doi": "10.5555/daily",
                "publication_date": "2026-12-11",
                "best_oa_location": {"pdf_url": "https://journal.example/main.pdf", "is_oa": True},
            }]})
        if req.url.host == "journal.example":
            return httpx.Response(200, headers={"content-type": "application/pdf"},
                                  content=Path(paper.pdf_path).read_bytes())
        assert req.url.host == "ingest.example"
        return receipt() if req.method == "POST" else receipt("completed")
    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        service = PaperPipeService(svc.cfg, client=client)
        daemon = PaperPipeDaemon(service.db, service.cfg, service=service, cropcanon=service.cropcanon_files())
        tick = daemon.tick(now=datetime(2026, 12, 12, 4, tzinfo=UTC))
        assert tick.ok and tick.topics_executed == ["cane"]
        assert tick.runs[0]["downloaded_count"] == 1 and tick.deliveries[0]["status"] == "parsing"
        assert daemon.tick(now=datetime(2026, 12, 12, 4, 5, tzinfo=UTC)).deliveries[0]["status"] == "ready"
        assert methods == [("GET", "api.openalex.org"), ("GET", "journal.example"),
                           ("POST", "ingest.example"), ("GET", "ingest.example")]


def test_cooldown_applies_to_destination_not_just_one_pdf(delivery):
    svc, paper, calls, replies = delivery
    other, _ = svc.db.upsert_candidate(CandidatePaper(title="Next", doi="10.5555/another"), "cane")
    svc.db.update_download_state(other.canonical_id, status="archived", download_channel="oa:direct_url",
                                 pdf_path=paper.pdf_path, sha256=paper.sha256)
    replies.append(httpx.Response(429, headers={"Retry-After": "600"}))
    assert svc.cropcanon_files().drain(now=1000)[0].status == "pending"
    assert not svc.cropcanon_files().drain(now=1300)
    assert len(calls) == 1


def test_same_kb_name_at_another_origin_does_not_share_receipts(delivery):
    svc, paper, calls, replies = delivery
    replies.extend([receipt(), receipt("completed"), receipt(id="other")])
    sink = svc.cropcanon_files()
    sink.drain(now=1000)
    assert sink.drain(now=1040)[0].status == "ready"
    svc.cfg.sinks.cropcanon_base_url = "https://other.example"
    assert svc.cropcanon_files().drain(now=1200)[0].remote_document_id == "other"
    assert calls[-1].method == "POST" and calls[-1].url.host == "other.example"


def test_unrelated_409_never_becomes_an_ack(delivery):
    svc, paper, calls, replies = delivery
    replies.append(httpx.Response(409, json={"code": "other_conflict", "data": {
        "id": "other", "knowledge_base_id": "kb-test", "file_size": paper.size_bytes,
    }}))
    assert svc.cropcanon_files().drain()[0].status == "failed"
    assert not svc.db.get_paper(paper.canonical_id).synced_targets


@pytest.mark.parametrize("initial_url", ["https://journal.example/expired.pdf", ""])
def test_new_window_recovers_oa_after_restart(delivery, monkeypatch, initial_url):
    from paperpipe.download.oa.racing import OARaceResult

    initial, archived, _, _ = delivery
    initial.db.upsert_topic(TopicCreate(slug="cane", name="Sugarcane", queries=["sugarcane"],
                                        sources=["openalex", "crossref"], lookback_days=7))
    item = CandidatePaper(doi="10.5555/fresh", title="Sugarcane physiology", oa_url=initial_url)
    calls = []
    pdf = Path(archived.pdf_path).read_bytes()

    def respond(req):
        calls.append(req.url.path)
        if req.url.path == "/recovered.pdf":
            return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=pdf)
        return httpx.Response(503)

    def replay():
        svc = PaperPipeService(initial.cfg, client=client)
        monkeypatch.setattr(svc.discovery, "discover_topic", lambda *a, **kw: ([item], []))
        monkeypatch.setattr(svc.router.oa_engine, "download", lambda *a, **kw: OARaceResult(False))
        return svc

    opts = {"skip_screening": True, "allow_institutional": False}
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert replay().run_topic("cane", **opts).failed_count == 1
        assert initial.db.get_paper(item.canonical_id()).error_code == "oa_not_available"
        assert not replay().resume_topic_downloads("cane", limit=1, now=None, allow_institutional=False)
        item.oa_url = "https://journal.example/recovered.pdf"
        assert replay().run_topic("cane", limit=0, **opts).screened_pass_count == 1
        recovered = replay().resume_topic_downloads("cane", limit=1, now=None, allow_institutional=False)
        assert len(recovered) == 1 and recovered[0].status == "archived" and not recovered[0].error_code
        assert replay().run_topic("cane", **opts).skipped_existing == 1
        assert calls == (["/expired.pdf"] if initial_url else []) + ["/recovered.pdf"]


def test_delivery_channel_whitelist_parity_between_db_and_sink(tmp_path):
    from paperpipe.core.config import load_config
    from paperpipe.core.models import classify_delivery_channel, is_approved_delivery_channel
    from paperpipe.sinks.cropcanon_files import CropCanonFileSink, CropCanonTargetConfig

    cfg = load_config(tmp_path / "chan_parity")
    cfg.ensure_dirs()
    svc = PaperPipeService(cfg)
    svc.db.upsert_topic(TopicCreate(slug="cane", name="Sugarcane"))

    channels = [
        ("oa:direct_url", "public_oa"),
        ("scansci:CrossrefPage", "public_oa"),
        ("chrome_oa", "public_oa"),
        ("direct", "public_oa"),
        ("enriched_oa", "public_oa"),
        ("carsi", "institutional"),
        ("carsi:browser:Springer", "institutional"),
        ("webvpn", "institutional"),
        ("webvpn:gxu", "institutional"),
        ("ezproxy", "institutional"),
        ("ezproxy:inst", "institutional"),
        ("institutional:browser:Elsevier", "institutional"),
        ("", "disallowed"),
        ("unknown_source", "disallowed"),
        ("scihub:mirror", "disallowed"),
    ]
    pdf_bytes = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    for idx, (ch, expected_kind) in enumerate(channels):
        assert classify_delivery_channel(ch) == expected_kind
        cand = CandidatePaper(doi=f"10.5555/ch-{idx}", title=f"Paper {idx}")
        rec, _ = svc.db.upsert_candidate(cand, "cane")
        p_path = cfg.library_dir / rec.canonical_id / "paper.pdf"
        p_path.parent.mkdir(parents=True, exist_ok=True)
        p_path.write_bytes(pdf_bytes)
        svc.db.update_download_state(
            rec.canonical_id,
            status="archived",
            download_channel=ch,
            pdf_path=str(p_path),
            sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            size_bytes=len(pdf_bytes),
        )

    for allow_inst in (False, True):
        cands = svc.db.delivery_candidates(
            "cropcanon-file:test", "cane", now=2_000_000_000, limit=50,
            allow_institutional=allow_inst, retry_failed=False,
        )
        got_channels = {p.download_channel for p in cands}
        expected_channels = {
            ch for ch, _ in channels if is_approved_delivery_channel(ch, allow_institutional=allow_inst)
        }
        assert got_channels == expected_channels

        # Sink.push must also reject disallowed/unapproved channels consistently
        sink = CropCanonFileSink(
            cfg,
            svc.db,
            target=CropCanonTargetConfig(
                topic="cane", kb_id="kb-test", base_url="http://127.0.0.1:29522",
                api_key="k-test", allow_institutional=allow_inst,
            ),
        )
        for p in svc.db.list_papers(topic_slug="cane", limit=50):
            if not is_approved_delivery_channel(p.download_channel, allow_institutional=allow_inst):
                with pytest.raises(ValueError, match="Not an approved delivery channel"):
                    sink.push(p)


def test_multi_topic_cropcanon_targets_json_and_daily_cap(tmp_path):
    from paperpipe.core.config import load_config

    cfg = load_config(tmp_path / "multi_target")
    cfg.ensure_dirs()
    (cfg.root_dir / "config").mkdir(parents=True, exist_ok=True)
    binding = tmp_path / "binding.json"
    binding.write_text(json.dumps({"kb": "kb-cane", "key": "secret-cane-key"}), encoding="utf-8")
    binding.chmod(0o600)
    targets_json = cfg.root_dir / "config" / "cropcanon_targets.json"
    targets_json.write_text(
        json.dumps(
            {
                "base_url": "http://127.0.0.1:29522",
                "targets": [
                    {
                        "topic": "cane-daily",
                        "kb_id": "kb-cane",
                        "api_key_file": str(binding),
                        "api_key_json_field": "key",
                        "allow_institutional": True,
                        "daily_cap": 1,
                    },
                    {
                        "topic": "pcc-topic",
                        "kb_id": "kb-pcc",
                        "api_key_env": "TEST_PCC_KEY",
                        "allow_institutional": False,
                        "daily_cap": 5,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    seen: list[tuple[str, str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("X-API-Key", "")))
        if req.method == "POST":
            kb = req.url.path.split("/")[4]
            return receipt(id=f"doc-{kb}", knowledge_base_id=kb)
        doc_id = req.url.path.rsplit("/", 1)[-1]
        kb = doc_id.removeprefix("doc-")
        return receipt("completed", id=doc_id, knowledge_base_id=kb)

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TEST_PCC_KEY", "secret-pcc-key")
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            svc = PaperPipeService(cfg, client=client)
            svc.db.upsert_topic(TopicCreate(slug="cane-daily", name="Sugarcane"))
            svc.db.upsert_topic(TopicCreate(slug="pcc-topic", name="Point Cloud"))

            def _archive_pdf(topic: str, doi: str, ch: str) -> PaperRecord:
                rec, _ = svc.db.upsert_candidate(CandidatePaper(doi=doi, title=f"Sugarcane {doi}"), topic)
                p = cfg.library_dir / rec.canonical_id / "paper.pdf"
                p.parent.mkdir(parents=True, exist_ok=True)
                with pymupdf.open() as doc:
                    for i in range(2):
                        pg = doc.new_page()
                        pg.insert_text((40, 50), f"Sugarcane research {doi} page {i + 1} " + "text " * 50)
                        pg.insert_image(
                            pymupdf.Rect(0, 100, 150, 250),
                            pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 150, 150), 0),
                        )
                    doc.save(p)
                raw = p.read_bytes()
                svc.db.update_download_state(
                    rec.canonical_id, status="archived", download_channel=ch,
                    pdf_path=str(p), sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw),
                )
                return svc.db.get_paper(rec.canonical_id)

            _archive_pdf("cane-daily", "10.5555/c1", "carsi")
            _archive_pdf("cane-daily", "10.5555/c2", "scansci:CrossrefPage")
            _archive_pdf("pcc-topic", "10.5555/p1", "direct")

            sinks = svc.cropcanon_sinks()
            assert [s.topic for s in sinks] == ["cane-daily", "pcc-topic"]

            # Day 1: cane-daily daily_cap=1 admits first paper (carsi) and defers second with daily_limit
            day1 = 1_765_785_600  # 2025-12-15 16:00 CST
            out_cane = sinks[0].drain(limit=10, now=day1)
            assert len(out_cane) == 2
            assert out_cane[0].status == "parsing"
            assert out_cane[1].status == "pending" and out_cane[1].detail == "daily_limit"

            # Readback GET for already-uploaded doc MUST still finish ready despite daily_cap reached!
            restarted_sink = PaperPipeService(cfg, client=client).cropcanon_files("cane-daily")
            out_readback = restarted_sink.drain(limit=10, now=day1 + 60)
            assert len(out_readback) == 1 and out_readback[0].status == "ready"
            assert restarted_sink.budget_usage(day1 + 60)["used"] == 1

            # Second topic routes to its own KB with its own API key
            out_pcc = sinks[1].drain(limit=10, now=day1)
            assert len(out_pcc) == 1 and out_pcc[0].status == "parsing"
            assert ("POST", "/api/v1/knowledge-bases/kb-cane/knowledge/file", "secret-cane-key") in seen
            assert ("POST", "/api/v1/knowledge-bases/kb-pcc/knowledge/file", "secret-pcc-key") in seen


def test_verify_body_guard_and_daemon_file_lock(tmp_path):
    from paperpipe.core.config import load_config
    from paperpipe.ops.daemon import PaperPipeDaemon, _try_nonblocking_file_lock
    from paperpipe.sinks.cropcanon_files import verify_cropcanon_pdf_body

    def _pdf(pages: list[str]) -> bytes:
        with pymupdf.open() as doc:
            for txt in pages:
                pg = doc.new_page()
                pg.insert_text((40, 50), txt)
            return doc.tobytes()

    paper = PaperRecord(
        canonical_id="doi_10.5555_cane_body",
        doi="10.5555/cane.2026.01",
        title="Sugarcane Canopy Yield Estimation via Multispectral UAV",
    )
    filler = "Detailed sugarcane agronomic experimental results and yield calibration. " * 8
    assert verify_cropcanon_pdf_body(
        paper, _pdf([f"{paper.title}\nDOI: {paper.doi}\n{filler}", filler]), keywords=("sugarcane", "甘蔗")
    ) == "ok"
    assert verify_cropcanon_pdf_body(paper, _pdf(["Only one cover page " + filler])) == "body_mismatch"
    assert verify_cropcanon_pdf_body(
        paper, _pdf([f"This is a preprint\n{paper.title}\n{paper.doi}\n{filler}", filler])
    ) == "nonfinal_version"
    assert verify_cropcanon_pdf_body(
        paper, _pdf([f"Supplementary Material\nTable S1\n{filler}", filler])
    ) == "supplementary_pdf"
    assert verify_cropcanon_pdf_body(
        paper, _pdf([f"Unrelated wheat paper\nDOI: 10.5555/other\n{filler.replace('sugarcane', 'wheat')}", filler.replace("sugarcane", "wheat")]),
        keywords=("sugarcane", "甘蔗"),
    ) == "body_mismatch"

    # Cross-process non-blocking daemon lock skips overlapping ticks cleanly
    cfg = load_config(tmp_path / "daemon_lock")
    cfg.ensure_dirs()
    svc = PaperPipeService(cfg)
    lock_file = cfg.db_path.parent / ".daemon.lock"
    daemon = PaperPipeDaemon(svc.db, cfg, service=svc, lock_path=lock_file)
    with _try_nonblocking_file_lock(lock_file) as held:
        assert held is True
        rep = daemon.tick()
        assert rep.ok is True and rep.skipped_locked is True
    rep2 = daemon.tick()
    assert rep2.ok is True and rep2.skipped_locked is False


def test_loopback_transport_forces_identity_encoding_and_finishes_without_eof():
    from paperpipe.sinks.cropcanon_files import _LoopbackJsonTransport

    seen_headers: dict[str, str] = {}

    class _NoEofStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"success":true,"data":{"id":"doc-1"}}'
            raise AssertionError("Should stop reading once complete JSON object arrives")

    class _FakeInner(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen_headers.update({k.lower(): v for k, v in request.headers.items()})
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json; charset=utf-8", "Connection": "close"},
                stream=_NoEofStream(),
            )

    with httpx.Client(transport=_LoopbackJsonTransport(_FakeInner())) as client:
        resp = client.get("http://127.0.0.1:29522/api/v1/knowledge/doc-1")
    assert seen_headers.get("accept-encoding") == "identity"
    assert seen_headers.get("connection") == "close"
    assert resp.status_code == 200 and resp.json()["data"]["id"] == "doc-1"


def test_title_keywords_blocks_drifted_papers_at_both_queue_and_delivery_gate(tmp_path):
    from paperpipe.sinks.cropcanon_files import (
        CropCanonFileSink,
        CropCanonTargetConfig,
        matches_title_keywords,
        verify_cropcanon_pdf_body,
    )

    cane_kws = ("sugarcane", "sugar cane", "saccharum", "甘蔗", "cana-de-açúcar", "cana de açúcar")
    # Real drifted titles observed in production must be rejected even if PDF mentions sugarcane bagasse
    drifted = [
        "Bio-Polymers for Enhanced Oil Recovery in Mature Fields of the Niger Delta",
        "Cuban Policosanol Raydel Improves Dyslipidemia in Zebrafish",
        "Orally dissolving pH-responsive films for drug release",
        "Rumen Fermentation and Nutrient Digestibility of Acacia saligna Diet",
        "Total synthesis of hydroxycinnamoyloxy cyclopentane-2,3-diol",
        "A digital twin platform for yeast biomass manufacturing",
    ]
    for title in drifted:
        assert matches_title_keywords(title, cane_kws) is False

    # Genuine sugarcane titles across English/Latin/Chinese/Portuguese must pass
    genuine = [
        "Sugarcane Leaf Disease Categorization with DenseNet201",
        "Glyphosate tolerance in Saccharum officinarum hybrids",
        "甘蔗黑穗病生防芽孢杆菌筛选与应用",
        "Produtividade de cana-de-açúcar sob manejo irrigado",
        "Sugar-cane yield prediction from UAV imagery",
    ]
    for title in genuine:
        assert matches_title_keywords(title, cane_kws) is True

    # Body mentions sugarcane bagasse, but title does not -> verify_cropcanon_pdf_body must reject as title_mismatch
    with pymupdf.open() as doc:
        for _ in range(2):
            pg = doc.new_page()
            pg.insert_text((40, 50), "Introduction: sugarcane bagasse was tested as an additive. " * 12)
        raw = doc.tobytes()
    drifted_paper = PaperRecord(
        canonical_id="doi_10.64388_ire1726450",
        doi="10.64388/ire1726450",
        title=drifted[0],
    )
    assert verify_cropcanon_pdf_body(
        drifted_paper, raw, title_keywords=cane_kws, keywords=cane_kws
    ) == "title_mismatch"

    # Pre-download queue filter must screen out drifted papers without downloading
    cfg = load_config(tmp_path / "title_filter_queue")
    cfg.ensure_dirs()
    svc = PaperPipeService(cfg)
    svc.db.upsert_topic(TopicCreate(slug="cane-daily", name="Sugarcane"))
    d_rec, _ = svc.db.upsert_candidate(
        CandidatePaper(doi="10.64388/ire1726450", title=drifted[0]), "cane-daily"
    )
    svc.db.update_download_state(d_rec.canonical_id, status="queued")

    download_called = []
    svc._download_record = lambda rec, **kw: (download_called.append(rec.canonical_id), (rec, None))[1]  # type: ignore[method-assign]
    resumed = svc.resume_topic_downloads(
        "cane-daily",
        limit=5,
        now=None,
        allow_institutional=True,
        title_filter=lambda p: matches_title_keywords(p.title, cane_kws),
    )
    assert resumed == []
    assert download_called == []
    assert svc.db.get_paper(d_rec.canonical_id).status == "screened_out"

    # Delivery gate must quarantine drifted archived papers before POST and consume 0 daily budget
    sink = CropCanonFileSink(
        cfg,
        svc.db,
        target=CropCanonTargetConfig(
            topic="cane-daily",
            kb_id="kb-cane",
            base_url="http://127.0.0.1:29522",
            api_key="k-test",
            allow_institutional=True,
            daily_cap=20,
            oa_daily_cap=10,
            verify_body=True,
            title_keywords=cane_kws,
        ),
    )
    p_path = cfg.library_dir / d_rec.canonical_id / "paper.pdf"
    p_path.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open() as doc:
        for _ in range(2):
            pg = doc.new_page()
            pg.insert_text((40, 50), "sugarcane bagasse additive " * 25)
            pg.insert_image(
                pymupdf.Rect(0, 100, 150, 250),
                pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 150, 150), 0),
            )
        doc.save(p_path)
    p_bytes = p_path.read_bytes()
    svc.db.update_download_state(
        d_rec.canonical_id,
        status="archived",
        download_channel="oa:direct_url",
        pdf_path=str(p_path),
        sha256=hashlib.sha256(p_bytes).hexdigest(),
        size_bytes=len(p_bytes),
    )
    out = sink.push(svc.db.get_paper(d_rec.canonical_id), now=1_765_785_600)
    assert out.status == "quarantined" and out.detail == "title_mismatch"
    assert sink.budget_usage(1_765_785_600)["used"] == 0


def test_oa_daily_cap_reserves_budget_for_institutional_carsi_papers(tmp_path):
    from paperpipe.sinks.cropcanon_files import CropCanonFileSink, CropCanonTargetConfig

    cfg = load_config(tmp_path / "oa_subcap")
    cfg.ensure_dirs()
    posted: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST":
            posted.append(req.url.path)
            return receipt(id=f"doc-{len(posted)}", knowledge_base_id="kb-cane")
        return receipt("completed", id=req.url.path.rsplit("/", 1)[-1], knowledge_base_id="kb-cane")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        svc = PaperPipeService(cfg, client=client)
        svc.db.upsert_topic(TopicCreate(slug="cane-daily", name="Sugarcane"))

        def _add(doi: str, title: str, ch: str) -> PaperRecord:
            rec, _ = svc.db.upsert_candidate(CandidatePaper(doi=doi, title=title), "cane-daily")
            p = cfg.library_dir / rec.canonical_id / "paper.pdf"
            p.parent.mkdir(parents=True, exist_ok=True)
            with pymupdf.open() as doc:
                for i in range(2):
                    pg = doc.new_page()
                    pg.insert_text((40, 50), f"{title}\nDOI: {doi}\nSugarcane page {i + 1} " + "data " * 40)
                    pg.insert_image(
                        pymupdf.Rect(0, 100, 150, 250),
                        pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 150, 150), 0),
                    )
                doc.save(p)
            raw = p.read_bytes()
            svc.db.update_download_state(
                rec.canonical_id,
                status="archived",
                download_channel=ch,
                pdf_path=str(p),
                sha256=hashlib.sha256(raw).hexdigest(),
                size_bytes=len(raw),
            )
            return svc.db.get_paper(rec.canonical_id)

        oa1 = _add("10.5555/oa1", "Sugarcane OA Paper 1", "oa:direct_url")
        oa2 = _add("10.5555/oa2", "Sugarcane OA Paper 2", "oa:zenodo_oa")
        carsi1 = _add("10.1007/s12355-026-01849-6", "Sugarcane Streak Mosaic Virus in Sugar Tech", "carsi:sugar-tech")
        carsi2 = _add("10.1186/s12870-026-10274-6", "Sugarcane Glyphosate Tolerance", "carsi:springer")

        sink = CropCanonFileSink(
            cfg,
            svc.db,
            client=client,
            target=CropCanonTargetConfig(
                topic="cane-daily",
                kb_id="kb-cane",
                base_url="http://127.0.0.1:29522",
                api_key="k-test",
                allow_institutional=True,
                daily_cap=3,
                oa_daily_cap=1,
                verify_body=True,
                title_keywords=("sugarcane", "saccharum", "甘蔗"),
            ),
        )
        day1 = 1_765_785_600
        # First exhaust the 1 OA slot directly; second OA hits oa_daily_limit while BOTH CARSI papers still upload!
        r_oa1 = sink.push(oa1, now=day1)
        assert r_oa1.status == "parsing"
        r_oa2 = sink.push(oa2, now=day1)
        assert r_oa2.status == "pending" and r_oa2.detail == "oa_daily_limit"

        # Now drain remaining candidates: institutional papers must NOT be blocked by oa_daily_limit!
        drained = sink.drain(limit=10, now=day1 + 5)
        by_id = {d.canonical_id: d for d in drained}
        assert by_id[carsi1.canonical_id].status == "parsing"
        assert by_id[carsi2.canonical_id].status == "parsing"

        usage = sink.budget_usage(day1 + 5)
        assert usage["cap"] == 3 and usage["used"] == 3 and usage["remaining"] == 0
        assert usage["oa_cap"] == 1 and usage["oa_used"] == 1 and usage["oa_remaining"] == 0
        assert usage["institutional_used"] == 2

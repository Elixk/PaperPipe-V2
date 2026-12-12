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
from paperpipe.core.models import CandidatePaper, TopicCreate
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

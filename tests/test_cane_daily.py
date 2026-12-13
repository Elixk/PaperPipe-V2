from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import sqlite3

import httpx
import pymupdf
import pytest

from paperpipe.core.config import load_config
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import CandidatePaper, PaperRecord
from paperpipe.ops import cane_daily as cane
from paperpipe.pipeline import PaperPipeService


def candidate(n):
    return CandidatePaper(title=f"Sugarcane physiology and irrigation {n}", doi=f"10.5555/field.{n}",
                          extra={"is_oa": True}, oa_url=f"https://journal.example/{n}.pdf")


@pytest.mark.parametrize("case,expected", [
    ("valid", "ok"), ("wrong_body", "body_mismatch"), ("closed", "not_open"),
    ("redirect", "http_302"), ("missing", "no_pdf"), ("wrong_doi", "wrong_work"),
    ("timeout", "ReadTimeout"), ("challenge", "html_or_login_page"),
])
def test_content_after_public_failure(state, monkeypatch, case, expected):
    from paperpipe.download.oa.racing import OARaceResult
    svc, _ = state
    item = candidate(4)
    rec, _ = svc.db.upsert_candidate(item, cane.TOPIC)
    svc.db.update_screening(rec.canonical_id, score=1, keep=True, reason="oa", tags=["cane_oa_verified"])
    rec = svc.db.get_paper(rec.canonical_id)
    monkeypatch.setattr(svc.router.oa_engine, "download", lambda *a, **kw: OARaceResult(False))
    monkeypatch.setattr(cane.OpenAlexSource, "resolve_api_key", lambda self: "test-only")
    requests = []

    def serve(req):
        requests.append(req.url.host)
        if req.url.host == "journal.example":
            assert "Authorization" not in req.headers
            return httpx.Response(403)
        assert req.headers["Authorization"] == "Bearer test-only" and not req.url.query
        if req.url.host == "api.openalex.org":
            return httpx.Response(200, json={
                "id": "https://openalex.org/W123", "doi": candidate(7).doi if case == "wrong_doi" else item.doi,
                "open_access": {"is_oa": case != "closed"}, "has_content": {"pdf": case != "missing"},
            })
        assert str(req.url) == "https://content.openalex.org/works/W123.pdf"
        if case == "timeout":
            raise httpx.ReadTimeout("test-only")
        if case == "redirect":
            return httpx.Response(302, headers={"Location": "https://other.example/"})
        if case == "challenge":
            return httpx.Response(200, content=b"<html>challenge</html>")
        return httpx.Response(200, content=document(candidate(7) if case == "wrong_body" else item))

    with httpx.Client(transport=httpx.MockTransport(serve), follow_redirects=True) as client:
        svc.router.openalex_content = lambda p, dest: cane.openalex_content(p, dest, client=client)
        out = svc.router.download(rec, client=client, allow_institutional=False)
    assert out.success == (case == "valid")
    if out.success:
        assert out.channel == "oa:openalex_content"
    else:
        assert out.error_code == "oa_not_available"
        assert out.error_detail == "direct=http_403; openalex_content=" + expected
    assert requests == ["journal.example", "api.openalex.org"] + (
        [] if case in ("closed", "missing", "wrong_doi") else ["content.openalex.org"])


def document(item):
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page()
            page.insert_text((24, 30), item.title + "\n" + item.doi)
            page.insert_textbox((24, 80, 500, 670), "Water availability in sugarcane trials. " * 15)
            page.insert_image(pymupdf.Rect(1, 680, 160, 810),
                              pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 150, 150), 0))
        return doc.tobytes()


def test_version_guard_rejects_even_when_publication_is_cited():
    item = candidate(4)
    assert cane.matches_body(item, document(item))
    for marker in ("Preprint", "This is a preprint", "Author accepted manuscript"):
        with pymupdf.open(stream=document(item), filetype="pdf") as pdf:
            pdf[0].insert_text((20, 60), marker)
            raw = pdf.tobytes()
        assert not cane.matches_body(item, raw)
    assert not cane.matches_body(item, document(candidate(40).model_copy(update={"title": item.title})))


def test_preprint_cannot_end_the_search_before_repository(state, monkeypatch):
    from paperpipe.download.oa.racing import OARaceResult
    svc, _ = state
    item = candidate(4)
    rec, _ = svc.db.upsert_candidate(item, cane.TOPIC)
    with pymupdf.open(stream=document(item), filetype="pdf") as pdf:
        pdf[0].insert_text((20, 60), "Preprint")
        raw = pdf.tobytes()

    def race(paper, root, **kwargs):
        path = root / kwargs["filename"]
        path.write_bytes(raw)
        return OARaceResult(True, pdf_path=str(path))

    def fallback(paper, dest):
        dest.write_bytes(document(item))
        return "repository_ok"

    monkeypatch.setattr(svc.router.oa_engine, "download", race)
    svc.router.public_body_status = cane.body_status
    svc.router.openalex_content = fallback
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=raw))) as client:
        result = svc.router.download(rec, client=client, allow_institutional=False)
    assert result.success and result.channel == "oa:repository"
    assert [a["detail"] for a in result.attempts] == ["nonfinal_version", "nonfinal_version", "repository_ok"]


@pytest.mark.parametrize("version,host,expected", [
    ("submittedVersion", "hal.science", "submitted_only"),
    ("acceptedVersion", "hal.science", "accepted_only"),
    ("publishedVersion", "hal.science", "repository_ok"),
    ("publishedVersion", "hal.science.example", "no_pdf"),
    ("publishedVersion", "hal.science:8443", "no_pdf"),
])
def test_repository_version_and_credentials(state, monkeypatch, tmp_path, version, host, expected):
    svc, _ = state
    item = candidate(4)
    rec, _ = svc.db.upsert_candidate(item, cane.TOPIC)
    rec = rec.model_copy(update={"tags": ["cane_oa_verified"]})
    monkeypatch.setattr(cane.OpenAlexSource, "resolve_api_key", lambda self: "test-only")
    calls = []

    def serve(req):
        calls.append(req.url.host)
        if req.url.host == "api.openalex.org":
            return httpx.Response(200, json={
                "id": "https://openalex.org/W123", "doi": item.doi, "open_access": {"is_oa": True},
                "has_content": {"pdf": version != "publishedVersion"},
                "locations": [{"is_oa": True, "version": version, "source": {"type": "repository"},
                               "pdf_url": f"https://{host}/hal-123/document"}],
            })
        assert req.url.host == "hal.science" and "authorization" not in req.headers
        return httpx.Response(200, content=document(item))

    dest = tmp_path / "archive.pdf"
    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        assert cane.openalex_content(rec, dest, client=client) == expected
    assert dest.exists() == (expected == "repository_ok")
    assert len(calls) == 1 + int(dest.exists())


@pytest.fixture()
def state(tmp_path, monkeypatch):
    # 15:59 UTC is 23:59 in Beijing regardless of the host's local time.
    start = datetime(2026, 12, 12, 15, 59, tzinfo=timezone.utc)
    clock = [start]
    monkeypatch.setattr(cane, "local_time", lambda: clock[0].astimezone(cane.BEIJING))
    cfg = load_config(tmp_path)
    cfg.sinks.cropcanon_topic = cane.TOPIC
    cfg.sinks.cropcanon_base_url = cane.ORIGIN
    cfg.sinks.cropcanon_kb_id = "kb"
    svc = PaperPipeService(cfg)
    svc.db.upsert_topic(cane.subscription())
    cane.DailyBudget.provision(svc.db, "kb", [("10.5555/field.0", "a" * 64)], "2026-12-12", 3)
    return svc, clock


def archive(svc, n, raw=None, tags=None):
    item = candidate(n)
    p, _ = svc.db.upsert_candidate(item, cane.TOPIC)
    svc.db.update_screening(p.canonical_id, keep=True, score=8, reason="oa",
                            tags=tags if tags is not None else ["cane_oa_verified"])
    data = raw if raw is not None else document(item)
    path = svc.cfg.library_dir / p.canonical_id / "paper.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    svc.db.update_download_state(p.canonical_id, status="archived", download_channel="oa:direct_url",
                                 pdf_path=str(path), sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data))
    return svc.db.get_paper(p.canonical_id)


def test_atomic_reserved_slots_survive_racing_writers_and_restart(state):
    svc, clock = state

    def reserve(i):
        db = PaperPipeDB(svc.cfg.db_path)
        return cane.DailyBudget(db, "kb").reserve(PaperRecord(canonical_id=str(i), title="Sugarcane"))

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(32))) == 17
    assert not reserve(33)
    assert cane.DailyBudget(svc.db, "kb").usage()["remaining"] == 0
    with pytest.raises(sqlite3.OperationalError):
        cane.DailyBudget.provision(svc.db, "kb", [("x", "s")], "2026-12-12", 0)
    with pytest.raises(ValueError):
        cane.DailyBudget(svc.db, "other")
    clock[0] += timedelta(minutes=1)
    assert reserve(34)
    assert cane.DailyBudget(svc.db, "kb").usage()["remaining"] == 19


def test_many_polls_no_extra_post_and_get_continues_at_cap(state):
    svc, clock = state
    seen = []
    for n in range(1, 23):
        archive(svc, n)

    def server(req):
        seen.append(req.method)
        assert req.headers["X-API-Key"] == "dedicated-key"
        assert req.headers["Accept-Encoding"] == "identity"
        doc = "doc-" + str(seen.count("POST")) if req.method == "POST" else req.url.path.split("/")[-1]
        return httpx.Response(200, json={"success": True, "data": {"id": doc, "knowledge_base_id": "kb",
                              "parse_status": "completed", "enable_status": "enabled"}})

    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        def restarted():
            return cane.CaneSink(PaperPipeService(svc.cfg), "dedicated-key", client)
        for _ in range(5):
            restarted().drain(limit=7, now=1000)
        assert seen == ["POST"] * 17
        assert len(restarted().drain(limit=40, now=1040)) == 17
        assert seen.count("GET") == 17
        assert restarted().drain(limit=40, now=9999999) == []
        clock[0] += timedelta(minutes=1)
        assert len(restarted().drain(limit=40, now=int(clock[0].timestamp()))) == 5
        assert seen.count("POST") == 22


def test_wrong_kb_invalid_pdf_and_not_public_do_not_spend_quota(state):
    svc, _ = state
    with httpx.Client(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"success": True, "data": {"id": "other"}}))) as client:
        sink = cane.CaneSink(svc, "private", client)
        with pytest.raises(ValueError):
            sink.verify_receiver()
        assert not sink.budget.accepts(candidate(0))
        assert not sink.budget.accepts(candidate(9).model_copy(update={"title": "Sugar maple: Acer saccharum"}))
        assert not sink.budget.accepts(candidate(9).model_copy(update={"extra": {}}))
        assert sink.push(archive(svc, 0)).detail == "already_present"
        assert sink.push(archive(svc, 1, raw=document(candidate(2)))).status == "quarantined"
        assert sink.push(archive(svc, 3, tags=[])).status == "quarantined"
        p = archive(svc, 4)
        with pytest.raises(ValueError):
            sink.push(p.model_copy(update={"download_channel": "carsi:publisher"}))
        assert sink.budget.usage()["attempts"] == 0
        svc.cfg.sinks.cropcanon_allow_institutional = True
        with pytest.raises(ValueError):
            cane.CaneSink(svc, "private", client)


def test_transport_timeout_still_consumes_reserved_slot(state):
    svc, _ = state
    p = archive(svc, 1)

    def timeout(req):
        raise httpx.ReadTimeout("response lost")

    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        sink = cane.CaneSink(svc, "private", client)
        assert sink.push(p, now=10).detail == "transport_error"
        assert sink.budget.usage()["remaining"] == 16
        assert not sink.drain(now=11)
        assert sink.drain(now=42)[0].detail == "transport_error"
        assert sink.budget.usage()["remaining"] == 15


def test_daily_oa_pipeline_uses_only_target_and_no_institutional_fallback(state, monkeypatch):
    svc, _ = state
    calls = []

    def serve(req):
        calls.append((req.method, req.url.host))
        if req.url.host == "journal.example":
            assert "X-API-Key" not in req.headers
            return httpx.Response(200, content=document(candidate(2)))
        assert req.url.host == "127.0.0.1"
        payload = ({"id": "doc", "knowledge_base_id": "kb"} if req.method == "POST"
                   else {"id": "kb", "name": cane.KB_NAME})
        return httpx.Response(200, json={"success": True, "data": payload})

    with httpx.Client(transport=httpx.MockTransport(serve)) as client:
        svc = PaperPipeService(svc.cfg, client=client)
        monkeypatch.setattr(svc.discovery, "discover_topic", lambda *a, **k: ([candidate(0), candidate(2)], []))
        sink = cane.CaneSink(svc, "private", client)
        first = cane.poll(svc, sink)
        assert first["usage"]["remaining"] == 16 and first["eligible"] == 1
        assert "found" not in cane.poll(svc, sink)
        assert [m for m, _ in calls].count("POST") == 1
        assert not svc.db.list_auth_tasks()
        assert len(svc.db.list_papers()) == 1


def test_collection_only_no_binding_or_receiver_keeps_ledger(state, monkeypatch):
    svc, _ = state
    paper = archive(svc, 1)
    budget = cane.DailyBudget(svc.db, "kb")
    assert budget.reserve(paper)
    from paperpipe.core.models import SyncRecord
    svc.db.upsert_sync_record(SyncRecord(canonical_id=paper.canonical_id, sink_name="existing",
                                         remote_document_id="accepted", status="parsing"))
    before = budget.usage(), svc.db.list_sync_records()
    monkeypatch.setattr(svc.discovery, "discover_topic", lambda *a, **k: ([candidate(2)], []))
    def public(req):
        assert req.url.host == "journal.example"
        return httpx.Response(200, content=document(candidate(2)))
    with httpx.Client(transport=httpx.MockTransport(public)) as client:
        svc.router._client = client
        first = cane.poll(svc, None)
        assert first["delivery_paused"] and first["downloaded"] == 1
        assert cane.poll(PaperPipeService(svc.cfg), None)["delivery_paused"]
    assert (budget.usage(), svc.db.list_sync_records()) == before


def test_receiver_ends_on_complete_json_not_on_first_brace_or_idle_timeout():
    closed = []

    class SlowClose(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"success":true,"data":{"id":"doc"}'
            yield b'}'
            raise httpx.ReadTimeout("peer did not close")

        def close(self):
            closed.append(True)

    def respond(req):
        return httpx.Response(200, stream=SlowClose(), headers={
            "Content-Type": "application/json; charset=utf-8", "Connection": "close",
        })

    transport = cane.ReceiverTransport(httpx.MockTransport(respond))
    with httpx.Client(transport=transport) as client:
        assert client.get(cane.ORIGIN + "/api/v1/knowledge/doc").json()["data"]["id"] == "doc"
        assert closed == [True]
        with pytest.raises(ValueError):
            client.get("https://unrelated.example/")


def test_partial_json_cannot_confirm_receipt():
    class Truncated(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"success":true,"data":{"id":"doc"}'

    def respond(req):
        return httpx.Response(200, stream=Truncated(), headers={
            "Content-Type": "application/json", "Connection": "close",
        })

    with httpx.Client(transport=cane.ReceiverTransport(httpx.MockTransport(respond))) as client:
        with pytest.raises(httpx.RemoteProtocolError):
            client.get(cane.ORIGIN + "/api/v1/knowledge/doc")

"""Workbench behavior at its HTTP and task boundaries; no provider network is used."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

from paperpipe.core.config import load_config
from paperpipe.core.models import CandidatePaper, DownloadOutcome
from paperpipe.interfaces.api import create_app
from paperpipe.pipeline import PaperPipeService
from paperpipe.workbench import ResearchPlan, Workbench


def _pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Workbench verified article.")
        raw = doc.tobytes()
    path.write_bytes(raw + b"\n%" + b"0" * 5000)


@pytest.fixture
def workbench_case(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERPIPE_API_KEY", "fixture-key")
    cfg = load_config(tmp_path)
    query = "甘蔗产量遥感预测"
    cands = [
        CandidatePaper(doi="10.4000/workbench-journal", title="Remote crop yields",
                       journal="Fixture Crop Journal", issn="2049-3630", year=2023),
        CandidatePaper(doi="10.4000/workbench-conf", title="UAV crop mapping",
                       journal="Fixture Field Conference", year=2024, document_type="conference"),
        CandidatePaper(doi="10.4000/workbench-unknown", title="Crop yields without a known rank", year=2024),
    ]
    rows = [
        {"kind": kind, "venue": name, "rank": rank, "source": "Fixture catalog",
         "version": "2025 test release", "url": "https://example.org/ranks",
         "disciplines": ["agriculture_earth"], "issn": issn, "eligible": True}
        for kind, name, rank, issn in [
            ("journal", cands[0].journal, "Q1", cands[0].issn),
            ("conference", cands[1].journal, "A", ""),
        ]
    ]
    (tmp_path / "venue-ranks.json").write_text(json.dumps(rows), encoding="utf-8")

    def transport(req):
        assert req.url.path.endswith("/chat/completions")
        payload = json.loads(req.content)
        user = json.loads(payload["messages"][1]["content"])
        if "request" in user:
            content = {"scope": query, "discipline": "agriculture_earth",
                       "queries": [query, "sugarcane remote sensing crop yield"],
                       "sources": ["openalex", "invalid_provider"], "clarification": ""}
        else:
            content = [{"canonical_id": p["canonical_id"], "score": 9, "keep": True,
                        "reason": "直接相关"} for p in user["papers"]]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})

    client = httpx.Client(transport=httpx.MockTransport(transport))
    svc = PaperPipeService(cfg, client=client)
    monkeypatch.setattr(svc.discovery, "discover_topic", lambda topic: ([*cands, cands[0]], []))
    monkeypatch.setattr(
        svc.discovery, "lookup_metadata_by_doi",
        lambda doi: next((c for c in cands if c.doi == doi), None),
    )
    pdf = tmp_path / "fixture.pdf"
    _pdf(pdf)

    def get_pdf(paper, **kwargs):
        return DownloadOutcome(success=True, status="archived", channel="oa", pdf_path=str(pdf))

    monkeypatch.setattr(svc.router, "download", get_pdf)
    yield svc, cands, query, pdf
    client.close()


def drain(tasks, limit=20):
    for _ in range(limit):
        if not tasks.run_one():
            return
    raise AssertionError("workbench did not settle")


def test_research_task_plan_evidence_pause_resume_and_subscription(workbench_case):
    svc, cands, query, _ = workbench_case
    app = create_app(service=svc)
    tasks = app.state.workbench
    client = TestClient(app)
    data = client.post("/api/workbench/jobs", json={"kind": "discover", "text": query})
    assert data.status_code == 202
    path = "/api/workbench/jobs/" + data.json()["id"]
    assert tasks.run_one() and tasks.run_one() and tasks.run_one()
    assert client.post(path + "/control", json={"action": "pause"}).json()["state"] == "paused"
    reloaded = Workbench(svc)
    assert not reloaded.run_one()
    job = client.get(path).json()
    assert job["archived_count"] == 1
    assert job["plan"]["scope"] == query
    assert "invalid_provider" not in job["plan"]["sources"]
    assert client.post(path + "/control", json={"action": "resume"}).status_code == 200
    drain(reloaded)
    job = client.get(path).json()
    assert job["state"] == "done"
    assert job["archived_count"] == job["qualified_count"] == 2
    assert job["metadata_count"] == 3
    assert [r["evidence"]["kind"] for r in job["results"][:2]] == ["journal", "conference"]
    assert all(r["evidence"]["version"] for r in job["results"][:2])
    assert job["results"][2]["status"] == "unverified"
    assert all("candidate" not in r for r in job["results"])
    paper = svc.db.get_paper(cands[0].canonical_id())
    assert Path(paper.pdf_path).read_bytes().startswith(b"%PDF-")
    res = client.get("/api/workbench/papers/" + paper.canonical_id + "/pdf")
    assert res.status_code == 200 and res.headers["content-disposition"].startswith("inline")
    assert client.get("/api/topics").json()["count"] == 0
    topic = client.post(path + "/subscribe").json()["topic"]
    assert topic["queries"] == job["plan"]["queries"]
    client.post("/api/topics", json={**topic, "enabled": False})
    assert not client.post(path + "/subscribe").json()["topic"]["enabled"]
    catalog = svc.cfg.root_dir / "venue-ranks.json"
    changed = json.loads(catalog.read_text(encoding="utf-8"))
    for candidate in changed:
        candidate["version"] = "catalog revision not accepted by the stored subscription"
    catalog.write_text(json.dumps(changed), encoding="utf-8")
    assert reloaded.retain_ranked_subscription(svc.db.get_topic(topic["slug"]), cands) == ([], True)


def test_title_disambiguation_then_verified_institution_resume(workbench_case, monkeypatch):
    svc, cands, _, pdf = workbench_case
    cands[0].title = "Crop yield using satellite scenes"
    cands[1].title = "Crop yield using drone scenes"
    tasks = Workbench(svc)
    state = {"session": False, "downloads": 0}

    def mocked_download(paper, **kwargs):
        state["downloads"] += 1
        if state["session"]:
            return DownloadOutcome(success=True, status="archived", pdf_path=str(pdf), channel="carsi")
        return DownloadOutcome(success=False, status="needs_human_auth", channel="carsi")

    monkeypatch.setattr(svc.router, "download", mocked_download)
    monkeypatch.setattr(svc.router.carsi_broker, "probe_health", lambda **_: SimpleNamespace(
        status="valid" if state["session"] else "expired",
    ))
    job = tasks.create("fetch", "Crop yield using scenes")
    ident = job["id"]
    drain(tasks)
    choice = tasks.get(ident)
    assert choice["needs_choice"] and len(choice["alternatives"]) == 2
    assert state["downloads"] == 0
    tasks.control(ident, "choose", cands[0].canonical_id())
    drain(tasks)
    assert tasks.get(ident)["attention_count"] == 1
    tasks.control(ident, "check_login")
    drain(tasks)
    assert state["downloads"] == 1 and tasks.get(ident)["state"] == "attention"
    state["session"] = True
    tasks.control(ident, "check_login")
    drain(tasks)
    assert tasks.get(ident)["state"] == "done"
    assert state["downloads"] == 2 and tasks.get(ident)["archived_count"] == 1


def test_scheduled_retry_and_non_actionable_results(workbench_case, monkeypatch):
    svc, cands, _, _ = workbench_case
    tasks = Workbench(svc)
    clock = {"now": 2000000000.0}
    monkeypatch.setattr("paperpipe.workbench.time.time", lambda: clock["now"])
    issued = []

    def route(*args, **kwargs):
        issued.append(clock["now"])
        if len(issued) == 1:
            when = datetime.fromtimestamp(clock["now"] + 90, tz=UTC).isoformat()
            return DownloadOutcome(success=False, status="deferred_window", next_window_at=when)
        return DownloadOutcome(success=False, status="failed", error_detail="HTTP 403 Client Challenge")

    monkeypatch.setattr(svc.router, "download", route)
    ident = tasks.create("fetch", cands[0].doi)["id"]
    drain(tasks)
    assert tasks.get(ident)["state"] == "waiting" and tasks.get(ident)["next_at"]
    assert tasks.get(ident)["attention_count"] == 0
    clock["now"] += 91
    drain(Workbench(svc))
    job = tasks.get(ident)
    assert len(issued) == 2
    assert job["state"] == "done" and job["archived_count"] == 0
    assert job["results"][0]["status"] == "external_blocked"
    assert job["attention_count"] == 0


def test_no_model_does_not_break_direct_fetch_and_origin_is_checked(workbench_case, monkeypatch):
    svc, cands, query, _ = workbench_case
    monkeypatch.setattr(svc.cfg.llm, "resolve_api_key", lambda: "")
    app = create_app(service=svc)
    client, tasks = TestClient(app), app.state.workbench
    end = "/api/workbench/jobs"
    rejected = client.post(end, headers={"Origin": "https://example.org"}, json={"kind":"discover","text":query})
    assert rejected.status_code == 403
    discover = client.post(end, json={"kind":"discover","text":query}).json()["id"]
    direct = client.post(end, json={"kind":"fetch","text":"https://doi.org/"+cands[0].doi}).json()["id"]
    drain(tasks)
    assert tasks.get(discover)["state"] == "failed"
    assert "未配置" in tasks.get(discover)["note"]
    assert tasks.get(direct)["archived_count"] == 1
    root = client.get("/")
    assert root.status_code == 200 and "workbench.js" in root.text


def test_clarification_can_be_answered_and_subscriptions_reuse_plan(workbench_case, monkeypatch):
    svc, _, query, _ = workbench_case
    original = Workbench._plan

    def plan(self, value):
        if value == "找一些前沿论文":
            return ResearchPlan(scope="范围待定", clarification="请补充研究方向")
        return original(self, value)

    monkeypatch.setattr(Workbench, "_plan", plan)
    tasks = Workbench(svc)
    ident = tasks.create("discover", "找一些前沿论文")["id"]
    drain(tasks)
    assert tasks.get(ident)["attention_count"] == 1
    tasks.control(ident, "clarify", text=query)
    drain(tasks)
    assert tasks.get(ident)["archived_count"] == 2
    sub = tasks.create("subscribe", query)["id"]
    drain(tasks)
    topic = svc.db.get_topic(tasks.get(sub)["topic_slug"])
    assert topic.name == query and len(topic.queries) == 2
    ranked = tasks.create("subscribe", query + "，只收顶刊顶会")["id"]
    drain(tasks)
    saved = tasks.get(ranked)
    assert saved["topic_slug"].startswith("research-") and saved["rank_policy"]


def test_preprints_and_workshops_never_inherit_conference_grade(workbench_case):
    svc, _, _, _ = workbench_case
    tasks = Workbench(svc)
    entries = tasks._catalog()
    conf = CandidatePaper(
        doi="10.4000/example-icml", title="A result", document_type="conference",
        journal="Proceedings of the 42nd International Conference on Machine Learning 2025",
    )
    assert tasks._rank(conf, "computer_science", entries)["rank"] == "A"
    assert tasks._rank(conf.model_copy(update={"journal":"ICML 2025 Workshop"}), "computer_science", entries) is None
    assert tasks._rank(conf.model_copy(update={"document_type":"preprint"}), "computer_science", entries) is None

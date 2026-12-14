"""FastAPI REST service and upgraded Web console host for PaperPipe-V2 (100% V1 route compatible)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from ..core.config import PaperPipeConfig, load_config
from ..core.models import PaperStatus, TopicCreate
from ..download.oa.pdf_guard import is_valid_pdf_file
from ..pipeline import PaperPipeService
from ..workbench import TaskError, Workbench

WEB_INDEX_PATH = Path(__file__).resolve().parent / "web" / "index.html"


class RunTopicRequest(BaseModel):
    limit: int = Field(default=5, ge=1, le=50)
    skip_screening: bool = False


class FetchPaperRequest(BaseModel):
    identifier: str = Field(..., min_length=2)
    topic_slug: str = "ad-hoc"
    title: str = ""
    oa_url: str = ""
    force: bool = False


class SnowballRequest(BaseModel):
    depth: int = Field(default=1, ge=1, le=3)
    direction: str = "both"
    max_per_node: int = Field(default=20, ge=1, le=100)
    topic_slug: str | None = None


class ImportV1Request(BaseModel):
    library_dir: str | None = None


class SyncPaperRequest(BaseModel):
    sink: str = "ragflow"
    force: bool = False


class WorkbenchRequest(BaseModel):
    kind: Literal["fetch", "discover"]
    text: str = Field(min_length=1, max_length=1000)


class WorkbenchControl(BaseModel):
    action: Literal["pause", "resume", "choose", "clarify", "cancel", "check_login", "login"]
    choice: str = Field(default="", max_length=160)
    text: str = Field(default="", max_length=1000)


class WorkbenchTopic(BaseModel):
    title: str = Field(min_length=1, max_length=120)


def create_app(
    cfg: PaperPipeConfig | None = None,
    *,
    service: PaperPipeService | None = None,
) -> FastAPI:
    svc = service or PaperPipeService(cfg or load_config())
    workbench = Workbench(svc)

    @asynccontextmanager
    async def lifespan(_app):
        workbench.start()
        try:
            yield
        finally:
            workbench.stop()

    app = FastAPI(
        title="PaperPipe-V2 API",
        version=__version__,
        description="Pure-Python universal academic paper discovery, multi-channel downloading, and RAG asset gateway.",
        lifespan=lifespan,
    )
    app.state.service = svc
    app.state.workbench = workbench
    if WEB_INDEX_PATH.parent.is_dir():
        app.mount("/workbench-assets", StaticFiles(directory=WEB_INDEX_PATH.parent), name="workbench-assets")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def protect_workbench_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        if (request.url.path.startswith("/api/workbench/")
                and origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}"):
            return JSONResponse({"detail": "请从 PaperPipe 工作台打开此操作。"}, status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def web_console() -> HTMLResponse:
        if not WEB_INDEX_PATH.is_file():
            return HTMLResponse("<h1>PaperPipe-V2 API Running</h1>", status_code=200)
        return HTMLResponse(WEB_INDEX_PATH.read_text(encoding="utf-8"))

    @app.post("/api/workbench/jobs", status_code=202)
    def start_workbench_task(request: WorkbenchRequest) -> dict[str, Any]:
        try:
            return workbench.create(request.kind, request.text)
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/workbench/jobs")
    def list_workbench_tasks(limit: int = Query(default=40, ge=1, le=100)) -> dict[str, Any]:
        challenges = [
            {"id": t.task_id, "channel": t.channel, "identifier": t.identifier, "publisher": t.publisher}
            for t in svc.db.list_auth_tasks(status="pending")
            if t.identifier and t.channel in {"carsi", "webvpn"}
        ]
        return {"jobs": workbench.list(limit), "challenges": challenges}

    @app.get("/api/workbench/jobs/{job_id}")
    def get_workbench_task(job_id: str) -> dict[str, Any]:
        job = workbench.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="找不到该任务。")
        return job

    @app.post("/api/workbench/jobs/{job_id}/control")
    def control_workbench_task(job_id: str, request: WorkbenchControl) -> dict[str, Any]:
        try:
            return workbench.control(job_id, request.action, request.choice, request.text)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="找不到该任务。") from exc
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/workbench/jobs/{job_id}/subscribe", status_code=201)
    def subscribe_workbench_task(job_id: str) -> dict[str, Any]:
        try:
            return {"topic": workbench.subscribe(job_id).model_dump()}
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/workbench/topics", status_code=202)
    def add_workbench_topic(request: WorkbenchTopic) -> dict[str, Any]:
        try:
            return workbench.create("subscribe", request.title)
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/workbench/auth/{task_id}/adopt", status_code=202)
    def adopt_workbench_auth(task_id: str) -> dict[str, Any]:
        try:
            return workbench.adopt_auth(task_id)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/workbench/papers/{canonical_id}/pdf")
    def open_workbench_pdf(canonical_id: str) -> FileResponse:
        paper = svc.db.get_paper(canonical_id)
        if not paper or paper.status != "archived" or not paper.pdf_path:
            raise HTTPException(status_code=404, detail="该文献没有已归档的 PDF。")
        path = Path(paper.pdf_path)
        if not is_valid_pdf_file(path, min_bytes=1):
            raise HTTPException(status_code=404, detail="归档文件不可读。")
        return FileResponse(path, media_type="application/pdf", filename=f"{canonical_id}.pdf",
                            content_disposition_type="inline")

    @app.get("/favicon.ico")
    def favicon() -> PlainTextResponse:
        svg = (
            "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
            "<rect width='32' height='32' rx='8' fill='#1E40AF'/>"
            "<text x='16' y='22' text-anchor='middle' font-size='18' fill='white'>P</text></svg>"
        )
        return PlainTextResponse(svg, media_type="image/svg+xml")

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "paperpipe",
            "version": __version__,
            "llm": {
                "base_url": svc.cfg.llm.base_url,
                "model": svc.cfg.llm.model,
                "api_key_available": bool(svc.cfg.llm.resolve_api_key()),
            },
            "stats": svc.db.stats(),
        }

    @app.get("/api/doctor")
    def doctor() -> dict[str, Any]:
        return svc.doctor()

    # ---------------- Topics (V1 100% compatible) ----------------

    @app.get("/api/topics")
    def list_topics() -> dict[str, Any]:
        topics = [t.model_dump() for t in svc.db.list_topics()]
        return {"count": len(topics), "topics": topics}

    @app.post("/api/topics")
    def upsert_topic(payload: TopicCreate) -> dict[str, Any]:
        topic = svc.db.upsert_topic(payload)
        return {"ok": True, "topic": topic.model_dump()}

    @app.delete("/api/topics/{slug}")
    def delete_topic(slug: str) -> dict[str, Any]:
        deleted = svc.db.delete_topic(slug)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Topic not found: {slug}")
        return {"ok": True, "deleted": slug}

    @app.post("/api/topics/{slug}/run")
    def trigger_topic_run(
        slug: str,
        payload: RunTopicRequest,
        background_tasks: BackgroundTasks,
        sync: bool = Query(default=False),
    ) -> dict[str, Any]:
        if not svc.db.get_topic(slug):
            raise HTTPException(status_code=404, detail=f"Topic not found: {slug}")
        if sync:
            run = svc.run_topic(
                slug,
                limit=payload.limit,
                skip_screening=payload.skip_screening,
                trigger="api",
            )
            return {"ok": run.status != "failed", "mode": "sync", "run": run.model_dump()}
        background_tasks.add_task(
            svc.run_topic,
            slug,
            limit=payload.limit,
            skip_screening=payload.skip_screening,
            trigger="api",
        )
        return {
            "ok": True,
            "mode": "background",
            "topic_slug": slug,
            "message": "采集任务已在后台启动，可在运行台账查看进度",
        }

    # ---------------- Runs (V1 100% compatible) ----------------

    @app.get("/api/runs")
    def list_runs(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        runs = [r.model_dump() for r in svc.db.list_runs(limit=limit)]
        return {"count": len(runs), "runs": runs}

    # ---------------- Papers (V1 100% compatible + V2 extensions) ----------------

    @app.get("/api/papers")
    def list_papers(
        topic_slug: str | None = None,
        status: PaperStatus | None = None,
        q: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        papers = svc.db.list_papers(
            topic_slug=topic_slug,
            status=status,
            query=q,
            limit=limit,
            offset=offset,
        )
        return {
            "count": len(papers),
            "papers": [p.model_dump() for p in papers],
        }

    @app.get("/api/papers/{canonical_id}")
    def get_paper_detail(canonical_id: str) -> dict[str, Any]:
        rec = svc.db.get_paper(canonical_id)
        if not rec:
            raise HTTPException(status_code=404, detail=f"Paper not found: {canonical_id}")
        md_preview = ""
        if rec.md_path and Path(rec.md_path).is_file():
            md_preview = Path(rec.md_path).read_text(encoding="utf-8", errors="replace")[:4000]
        bibtex = ""
        if rec.bib_path and Path(rec.bib_path).is_file():
            bibtex = Path(rec.bib_path).read_text(encoding="utf-8", errors="replace")
        return {
            "paper": rec.model_dump(),
            "markdown_preview": md_preview,
            "bibtex": bibtex,
            "sync_records": [r.model_dump() for r in svc.db.list_sync_records(canonical_id=canonical_id)],
        }

    @app.post("/api/papers/fetch")
    def fetch_paper(
        payload: FetchPaperRequest,
        background_tasks: BackgroundTasks,
        sync: bool = Query(default=False),
    ) -> dict[str, Any]:
        if sync:
            rec = svc.fetch_single(
                payload.identifier,
                topic_slug=payload.topic_slug,
                title=payload.title,
                oa_url=payload.oa_url,
                force=payload.force,
            )
            return {"ok": rec.status == "archived", "mode": "sync", "paper": rec.model_dump()}
        background_tasks.add_task(
            svc.fetch_single,
            payload.identifier,
            topic_slug=payload.topic_slug,
            title=payload.title,
            oa_url=payload.oa_url,
            force=payload.force,
        )
        return {
            "ok": True,
            "mode": "background",
            "identifier": payload.identifier,
            "message": "单篇抓取任务已加入队列",
        }

    @app.get("/api/papers/{canonical_id}/file/{kind}")
    def download_paper_asset(canonical_id: str, kind: str) -> FileResponse:
        rec = svc.db.get_paper(canonical_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Paper not found")
        mapping = {
            "pdf": (rec.pdf_path, "application/pdf", f"{canonical_id}.pdf"),
            "md": (rec.md_path, "text/markdown; charset=utf-8", f"{canonical_id}.md"),
            "meta": (rec.meta_path, "application/json", f"{canonical_id}.metadata.json"),
            "bib": (rec.bib_path, "application/x-bibtex", f"{canonical_id}.bib"),
        }
        if kind not in mapping:
            raise HTTPException(status_code=400, detail="Invalid asset kind (use pdf|md|meta|bib)")
        path_str, media_type, filename = mapping[kind]
        if not path_str or not Path(path_str).is_file():
            raise HTTPException(status_code=404, detail=f"Asset not available: {kind}")
        return FileResponse(path_str, media_type=media_type, filename=filename)

    @app.get("/api/papers/{canonical_id}/export")
    def export_paper_citation(
        canonical_id: str,
        format: str = Query(default="bibtex"),
    ) -> PlainTextResponse:
        rec = svc.db.get_paper(canonical_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Paper not found")
        try:
            content = svc.export_papers([rec], fmt=format)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        media = "application/json" if "json" in format.lower() else "text/plain; charset=utf-8"
        return PlainTextResponse(content, media_type=media)

    @app.post("/api/papers/{canonical_id}/snowball")
    def snowball_paper(canonical_id: str, payload: SnowballRequest) -> dict[str, Any]:
        rec = svc.db.get_paper(canonical_id)
        if not rec or not rec.doi:
            raise HTTPException(status_code=404, detail="Paper or DOI not found")
        res = svc.run_snowball(
            rec.doi,
            depth=payload.depth,
            direction=payload.direction,
            max_per_node=payload.max_per_node,
            topic_slug=payload.topic_slug or rec.topic_slug,
        )
        return {"ok": True, "result": res.model_dump()}

    @app.post("/api/papers/{canonical_id}/sync")
    def sync_paper_endpoint(canonical_id: str, payload: SyncPaperRequest) -> dict[str, Any]:
        try:
            out = svc.sync_paper(canonical_id, payload.sink, force=payload.force)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"ok": bool(out.get("ok")), "sync": out}

    # ---------------- Entitlement cache (V1 100% compatible) ----------------

    @app.get("/api/entitlements")
    def list_entitlements() -> dict[str, Any]:
        items = svc.db.list_entitlements()
        return {"count": len(items), "entitlements": items}

    @app.delete("/api/entitlements/{key:path}")
    def clear_entitlement(key: str) -> dict[str, Any]:
        cleared = svc.db.clear_entitlement(key)
        if not cleared:
            raise HTTPException(status_code=404, detail="Entitlement cache entry not found")
        return {"ok": True, "cleared": key}

    # ---------------- V2 Matrix, Auth Queue, Sinks & V1 Import ----------------

    @app.get("/api/publishers/matrix")
    def publisher_matrix() -> dict[str, Any]:
        items = svc.publisher_matrix()
        return {"count": len(items), "publishers": items}

    @app.get("/api/auth/status")
    def auth_status_endpoint() -> dict[str, Any]:
        return svc.auth_status()

    @app.get("/api/gxu/resources")
    def gxu_library_resources_endpoint(
        resource_type: str = Query(default="all"),
        access_mode: str = Query(default="all"),
        language: str = Query(default="all"),
        include_discontinued: bool = Query(default=False),
    ) -> dict[str, Any]:
        from ..auth.gxu_library import gxu_library_summary, list_gxu_discontinued, list_gxu_resources

        resources = [
            r.to_dict()
            for r in list_gxu_resources(
                resource_type=resource_type,
                access_mode=access_mode,
                language=language,
            )
        ]
        payload: dict[str, Any] = {
            "summary": gxu_library_summary(),
            "count": len(resources),
            "resources": resources,
        }
        if include_discontinued:
            payload["discontinued_2026"] = list_gxu_discontinued()
        return payload

    @app.get("/api/auth/queue")
    def list_auth_queue(status: str | None = None) -> dict[str, Any]:
        tasks = [t.model_dump() for t in svc.db.list_auth_tasks(status=status)]
        return {"count": len(tasks), "tasks": tasks}

    @app.post("/api/auth/queue/{task_id}/resolve")
    def resolve_auth_queue(task_id: str) -> dict[str, Any]:
        ok = svc.db.resolve_auth_task(task_id, status="resolved")
        if not ok:
            raise HTTPException(status_code=404, detail=f"Auth task not found: {task_id}")
        return {"ok": True, "task_id": task_id, "status": "resolved"}

    @app.get("/api/sinks/records")
    def list_sink_records(sink_name: str | None = None) -> dict[str, Any]:
        recs = [r.model_dump() for r in svc.db.list_sync_records(sink_name=sink_name)]
        return {"count": len(recs), "records": recs}

    @app.post("/api/library/import-v1")
    def import_v1_endpoint(payload: ImportV1Request) -> dict[str, Any]:
        summary = svc.import_v1_library(payload.library_dir)
        return {"ok": True, "import": summary}

    return app

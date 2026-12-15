"""Typer CLI entrypoint for PaperPipe-V2 (V1 compatible + V2 universal commands)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import typer
import uvicorn

from .. import __version__
from ..core.config import load_config
from ..core.models import TopicCreate
from ..ops.daemon import PaperPipeDaemon
from ..pipeline import PaperPipeService
from ..sinks.local_export import LocalExportSink
from .api import create_app
from .mcp_server import create_mcp_server, run_mcp_server

app = typer.Typer(
    name="paperpipe",
    help="PaperPipe-V2 — Pure-Python universal academic paper discovery, downloading, and RAG archival.",
    no_args_is_help=True,
)
topic_app = typer.Typer(help="Manage automated research topics.")
auth_app = typer.Typer(help="Manage institutional CARSI / WebVPN authentication and warm browser sessions.")
library_app = typer.Typer(help="Inspect Guangxi University Library journals, e-books, newspapers, and CARSI catalogs.")
upstream_app = typer.Typer(help="Track upstream reference repositories with a strict MIT-only license gate.")
app.add_typer(topic_app, name="topic")
app.add_typer(auth_app, name="auth")
app.add_typer(library_app, name="library")
app.add_typer(upstream_app, name="upstream")


def _svc(home: str | None = None) -> PaperPipeService:
    return PaperPipeService(load_config(home))


@app.command("version")
def cmd_version() -> None:
    """Print PaperPipe-V2 version."""
    typer.echo(__version__)


@app.command("doctor")
def cmd_doctor(
    home: str | None = typer.Option(None, "--home", help="Override PAPERPIPE_HOME"),
) -> None:
    """Inspect pure-Python engines, CARSI window, dual-profile isolation, proxy, and catalog stats."""
    report = _svc(home).doctor()
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))


@app.command("publishers")
def cmd_publishers(
    home: str | None = typer.Option(None, "--home"),
    category: str = typer.Option("all", "--category", help="all | international_builtin | international_gxu_new | domestic_cn"),
) -> None:
    """List built-in 50+ international & Chinese publisher/CARSI matrix."""
    items = _svc(home).publisher_matrix()
    if category != "all":
        items = [i for i in items if i.get("category") == category]
    typer.echo(json.dumps({"count": len(items), "publishers": items}, ensure_ascii=False, indent=2))


@topic_app.command("add")
def cmd_topic_add(
    slug: str = typer.Option(..., "--slug"),
    name: str = typer.Option(..., "--name"),
    queries: str = typer.Option("", "--queries", help="Semicolon-separated queries"),
    rss: str = typer.Option("", "--rss", help="Semicolon-separated RSS URLs"),
    rss_filter: str = typer.Option("", "--rss-filter", help="Boolean RSS filter expression"),
    sources: str | None = typer.Option(None, "--sources"),
    description: str = typer.Option("", "--description"),
    max_per_query: int = typer.Option(10, "--max-per-query"),
    lookback_days: int | None = typer.Option(None, "--lookback-days", min=1, max=366),
    max_pages: int = typer.Option(5, "--max-pages", min=1, max=20),
    min_score: float = typer.Option(6.0, "--min-score"),
    year_from: int | None = typer.Option(None, "--year-from"),
    min_if: float | None = typer.Option(None, "--min-if"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Create or update a research topic."""
    if sources is None:
        sources = "openalex,crossref" if lookback_days else "arxiv,openalex,crossref"
    svc = _svc(home)
    topic = svc.db.upsert_topic(
        TopicCreate(
            slug=slug,
            name=name,
            description=description,
            queries=[q.strip() for q in queries.split(";") if q.strip()],
            rss_urls=[u.strip() for u in rss.split(";") if u.strip()],
            rss_boolean_filter=rss_filter,
            sources=[s.strip() for s in sources.split(",") if s.strip()],
            max_per_query=max_per_query,
            lookback_days=lookback_days,
            max_pages=max_pages,
            min_score=min_score,
            year_from=year_from,
            min_if=min_if,
        )
    )
    typer.echo(json.dumps(topic.model_dump(), ensure_ascii=False, indent=2))


@topic_app.command("list")
def cmd_topic_list(home: str | None = typer.Option(None, "--home")) -> None:
    topics = [t.model_dump() for t in _svc(home).db.list_topics()]
    typer.echo(json.dumps({"count": len(topics), "topics": topics}, ensure_ascii=False, indent=2))


@topic_app.command("delete")
def cmd_topic_delete(slug: str, home: str | None = typer.Option(None, "--home")) -> None:
    ok = _svc(home).db.delete_topic(slug)
    typer.echo(json.dumps({"ok": ok, "deleted": slug}, ensure_ascii=False))


@app.command("run")
def cmd_run(
    topic_slug: str,
    limit: int = typer.Option(5, "--limit"),
    skip_screening: bool = typer.Option(False, "--skip-screening"),
    export_dir: str = typer.Option("", "--export-dir"),
    headed: bool = typer.Option(False, "--headed", help="Show browser window and wait in-place for CARSI 2FA/Cloudflare"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Run discovery -> screening -> download -> archival for a topic."""
    cfg = load_config(home)
    if headed:
        cfg.browser_headless = False
    svc = PaperPipeService(cfg)
    sinks = [LocalExportSink(Path(export_dir))] if export_dir else None
    run = svc.run_topic(topic_slug, limit=limit, skip_screening=skip_screening, sinks=sinks)
    typer.echo(json.dumps(run.model_dump(), ensure_ascii=False, indent=2))
    if run.status == "failed":
        raise typer.Exit(1)


@app.command("fetch")
def cmd_fetch(
    identifier: str,
    topic_slug: str = typer.Option("ad-hoc", "--topic"),
    title: str = typer.Option("", "--title"),
    oa_url: str = typer.Option("", "--oa-url"),
    force: bool = typer.Option(False, "--force"),
    headed: bool = typer.Option(False, "--headed", help="Show browser window and wait in-place for CARSI 2FA/Cloudflare"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Fetch a single paper by DOI, arXiv ID, or URL."""
    cfg = load_config(home)
    if headed:
        cfg.browser_headless = False
    rec = PaperPipeService(cfg).fetch_single(
        identifier, topic_slug=topic_slug, title=title, oa_url=oa_url, force=force
    )
    typer.echo(json.dumps(rec.model_dump(), ensure_ascii=False, indent=2))


@auth_app.command("status")
def cmd_auth_status(
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Inspect CARSI service window, warm Chrome/Ego CDP discovery, persistent profile, and saved cookies."""
    typer.echo(json.dumps(_svc(home).auth_status(), ensure_ascii=False, indent=2))


@auth_app.command("login")
def cmd_auth_login(
    channel: str = typer.Option("carsi", "--channel", help="carsi | webvpn"),
    url: str = typer.Option("", "--url", help="Optional target article or database CARSI entry URL"),
    publisher: str = typer.Option("carsi", "--publisher", help="Publisher key (e.g. elsevier, acs, springer, cnki)"),
    timeout: int = typer.Option(180, "--timeout", min=15, max=600),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Open visible CARSI or WebVPN Chrome session with automatic GXU WAYF pre-selection."""
    svc = _svc(home)
    if channel.strip().lower() == "webvpn":
        ok = svc.router.webvpn_client.interactive_login(timeout_sec=timeout)
        typer.echo(json.dumps({"ok": ok, "channel": "webvpn"}, ensure_ascii=False, indent=2))
        if not ok:
            raise typer.Exit(1)
        return

    target = url.strip()
    if not target and publisher and publisher != "carsi":
        try:
            prof = svc.router.publishers.get_profile(publisher)
            if prof.carsi_entry_url:
                target = prof.carsi_entry_url
        except ValueError:
            pass
    status = svc.router.carsi_broker.interactive_login(
        publisher=publisher or "carsi",
        target_url=target,
        timeout_sec=timeout,
    )
    payload = {
        "ok": status.status == "valid",
        "status": status.status,
        "institution": status.institution,
        "cookie_count": status.cookie_count,
        "detail": status.detail,
        "next_open_at": status.next_open_at,
    }
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    if status.status != "valid":
        raise typer.Exit(1)


@auth_app.command("test-carsi")
def cmd_auth_test_carsi(
    identifier: str = typer.Argument(..., help="DOI or article URL to test live CARSI browser capture"),
    headed: bool = typer.Option(True, "--headed/--headless"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Dry-run CARSI browser SSO + CDP PDF capture into staging without mutating the library."""
    from ..core.models import PaperRecord, canonicalize_doi, make_canonical_id, safe_path_token

    cfg = load_config(home)
    cfg.browser_headless = not headed
    svc = PaperPipeService(cfg)
    raw = identifier.strip()
    is_url = raw.startswith(("http://", "https://"))
    doi = "" if is_url else canonicalize_doi(raw)
    paper = PaperRecord(
        canonical_id=make_canonical_id(doi=doi, title=raw),
        doi=doi,
        url=raw if is_url else f"https://doi.org/{doi}",
        title=raw,
    )
    dest_pdf = cfg.staging_dir / f"test_carsi_{safe_path_token(paper.canonical_id, 48)}.pdf"
    res = svc.router.browser_capturer.capture(
        paper,
        dest_pdf,
        channel="carsi",
        article_url=paper.url,
        headless=not headed,
    )
    typer.echo(
        json.dumps(
            {
                "ok": res.status == "archived",
                "status": res.status,
                "detail": res.detail,
                "pdf_bytes": res.pdf_bytes,
                "pdf_url": res.pdf_url,
                "final_url": res.final_url,
                "staged_path": str(dest_pdf) if res.status == "archived" else "",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if res.status != "archived":
        raise typer.Exit(1)


@library_app.command("gxu")
def cmd_library_gxu(
    resource_type: str = typer.Option("all", "--type", help="all | journal | ebook | newspaper | discontinued"),
    access_mode: str = typer.Option("all", "--access", help="all | carsi | webvpn | oa | campus"),
    language: str = typer.Option("all", "--lang", help="all | zh | en"),
) -> None:
    """List verified Guangxi University Library journals, e-books, newspapers, CARSI entries, and 2026 discontinued notices."""
    from ..auth.gxu_library import gxu_library_summary, list_gxu_discontinued, list_gxu_resources

    rtype = resource_type.strip().lower()
    if rtype == "discontinued":
        items = list_gxu_discontinued()
        typer.echo(
            json.dumps(
                {"summary": gxu_library_summary(), "count": len(items), "discontinued_2026": items},
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    resources = [
        r.to_dict()
        for r in list_gxu_resources(
            resource_type=rtype,
            access_mode=access_mode,
            language=language,
        )
    ]
    typer.echo(
        json.dumps(
            {"summary": gxu_library_summary(), "count": len(resources), "resources": resources},
            ensure_ascii=False,
            indent=2,
        )
    )


@upstream_app.command("check")
def cmd_upstream_check(
    timeout: float = typer.Option(12.0, "--timeout", min=2.0, max=60.0),
) -> None:
    """Inspect upstream MIT reference repositories and enforce the MIT-only compliance gate."""
    from ..ops.upstream import check_upstream_repos

    report = check_upstream_repos(timeout_sec=timeout)
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))


@app.command("import-v1")
def cmd_import_v1(
    library_dir: str = typer.Argument(..., help="Path to a PaperPipe-V1 data/library directory"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Index a historical PaperPipe-V1 4-file library without re-downloading."""
    summary = _svc(home).import_v1_library(library_dir)
    typer.echo(json.dumps(summary, ensure_ascii=False, indent=2))


@app.command("snowball")
def cmd_snowball(
    seed_doi: str,
    depth: int = typer.Option(1, "--depth"),
    direction: str = typer.Option("both", "--direction"),
    max_per_node: int = typer.Option(20, "--max-per-node"),
    topic_slug: str = typer.Option("snowball", "--topic"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Run forward/backward citation snowballing from a seed DOI."""
    res = _svc(home).run_snowball(
        seed_doi, depth=depth, direction=direction, max_per_node=max_per_node, topic_slug=topic_slug
    )
    typer.echo(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))


@app.command("export")
def cmd_export(
    fmt: str = typer.Option("bibtex", "--format", help="bibtex | ris | csl-json | zotero"),
    topic_slug: str = typer.Option("", "--topic"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Export archived papers in standard citation formats."""
    svc = _svc(home)
    papers = svc.db.list_papers(topic_slug=topic_slug or None, status="archived", limit=500)
    typer.echo(svc.export_papers(papers, fmt=fmt))


@app.command("serve")
def cmd_serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Start the FastAPI REST service and upgraded Web console."""
    cfg = load_config(home)
    cfg.api_host = host
    cfg.api_port = port
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="info")


@app.command("mcp")
def cmd_mcp(
    check: bool = typer.Option(False, "--check", help="Print registered MCP tools and exit"),
    transport: str = typer.Option("stdio", "--transport"),
    home: str | None = typer.Option(None, "--home"),
) -> None:
    """Run or inspect the PaperPipe-V2 MCP server."""
    cfg = load_config(home)
    if check:
        _server, tools = create_mcp_server(cfg)
        typer.echo(json.dumps({"ok": True, "tool_count": len(tools), "tools": tools}, ensure_ascii=False, indent=2))
        return
    run_mcp_server(cfg, transport=transport)


@app.command("cropcanon-sync")
def cmd_cropcanon_sync(
    home: str | None = typer.Option(None, "--home"),
    topic: str | None = typer.Option(None, "--topic", help="Restrict sync to one configured topic slug"),
    limit: int = typer.Option(10, "--limit", min=1, max=100),
    dry_run: bool = typer.Option(False, "--dry-run"),
    retry_failed: bool = typer.Option(False, "--retry-failed"),
) -> None:
    """Transfer or recheck a bounded batch of archived PDFs, without fetching new papers."""
    try:
        svc = _svc(home)
        sinks = svc.cropcanon_sinks(topic_slug=topic)
        if not sinks:
            sinks = [svc.cropcanon_files(topic_slug=topic)]
        if dry_run:
            now_ts = int(time.time())
            plans = []
            for sink in sinks:
                candidates = sink.due(now=now_ts, limit=limit, retry_failed=retry_failed)
                plans.append(
                    {
                        "topic": sink.topic,
                        "kb_id": sink.kb,
                        "selected": len(candidates),
                        "bytes": sum(p.size_bytes for p in candidates),
                        "sink": sink.name,
                    }
                )
            if len(plans) == 1:
                typer.echo(json.dumps({"dry_run": True, **plans[0]}))
            else:
                typer.echo(json.dumps({"dry_run": True, "targets": plans}))
            return
        results = []
        for sink in sinks:
            results.extend(sink.drain(limit=limit, retry_failed=retry_failed))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    ok = all(item.ok or item.detail in {"daily_limit", "oa_daily_limit", "delivery_paused"} for item in results)
    typer.echo(json.dumps({"ok": ok, "deliveries": [item.model_dump() for item in results]}))
    if not ok:
        raise typer.Exit(1)


@app.command("daemon")
def cmd_daemon(
    once: bool = typer.Option(True, "--once/--loop"),
    home: str | None = typer.Option(None, "--home"),
    cropcanon: bool = typer.Option(False, "--cropcanon", help="Run only bound CropCanon topics and their PDF deliveries"),
    topic: str | None = typer.Option(None, "--topic", help="Restrict daemon CropCanon run to one topic slug"),
    limit: int = typer.Option(10, "--limit", min=1, max=100),
) -> None:
    """Run CARSI-window-aware scheduled paper collection daemon."""
    from time import sleep

    svc = _svc(home)
    try:
        deliveries = None
        if cropcanon:
            deliveries = svc.cropcanon_sinks(topic_slug=topic)
            if not deliveries:
                deliveries = [svc.cropcanon_files(topic_slug=topic)]
            for d in deliveries:
                if svc.db.get_topic(d.topic) is None:
                    raise ValueError(f"CROPCANON_TOPIC {d.topic!r} not found")
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    daemon = PaperPipeDaemon(
        svc.db,
        svc.cfg,
        service=svc,
        cropcanon=deliveries,
        download_limit=limit,
        lock_path=svc.cfg.db_path.parent / ".daemon.lock",
    )
    while True:
        report = daemon.tick()
        typer.echo(json.dumps(report.model_dump(), ensure_ascii=False, indent=2))
        if once:
            if cropcanon and not report.ok:
                raise typer.Exit(1)
            break
        sleep(daemon.poll_interval_sec)

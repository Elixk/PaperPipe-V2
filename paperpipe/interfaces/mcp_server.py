"""Unified MCP Server for PaperPipe-V2 (mcp 2.x/1.x compatible, 100% V1 7-tool compatible + V2 tools)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import __version__
from ..core.config import PaperPipeConfig, load_config
from ..core.models import TopicCreate
from ..pipeline import PaperPipeService

try:
    from mcp.server.mcpserver import MCPServer as _MCPServerCls  # mcp >= 2.0

    _MCP_API_MODE = "v2"
except ImportError:
    from mcp.server.fastmcp import FastMCP as _MCPServerCls  # type: ignore[no-redef]

    _MCP_API_MODE = "v1"


def create_mcp_server(
    cfg: PaperPipeConfig | None = None,
    *,
    service: PaperPipeService | None = None,
) -> tuple[Any, list[str]]:
    svc = service or PaperPipeService(cfg or load_config())
    if _MCP_API_MODE == "v2":
        server = _MCPServerCls(
            name="paperpipe",
            title="PaperPipe-V2 Universal Academic Engine",
            description="Pure-Python academic paper discovery, screening, OA/CARSI/WebVPN/CN downloading, and RAG archival.",
            version=__version__,
        )
    else:
        server = _MCPServerCls("paperpipe")

    registered: list[str] = []

    def _register(fn: Any) -> Any:
        registered.append(fn.__name__)
        return server.tool()(fn)

    # -------- 7 V1-compatible baseline tools --------

    @_register
    def paperpipe_doctor() -> str:
        """Check PaperPipe engines, CARSI readiness, window guard, dual-profile isolation, LLM config, and stats."""
        return json.dumps(svc.doctor(), ensure_ascii=False, indent=2)

    @_register
    def paperpipe_list_topics() -> str:
        """List all configured research topics."""
        topics = [t.model_dump() for t in svc.db.list_topics()]
        return json.dumps({"count": len(topics), "topics": topics}, ensure_ascii=False, indent=2)

    @_register
    def paperpipe_upsert_topic(
        slug: str,
        name: str,
        queries: list[str],
        description: str = "",
        rss_urls: list[str] | None = None,
        sources: list[str] | None = None,
        max_per_query: int = 10,
        min_score: float = 6.0,
        year_from: int | None = None,
    ) -> str:
        """Create or update a research topic for automated paper collection."""
        topic = svc.db.upsert_topic(
            TopicCreate(
                slug=slug,
                name=name,
                description=description,
                queries=queries,
                rss_urls=rss_urls or [],
                sources=sources or ["arxiv", "openalex", "crossref"],
                max_per_query=max_per_query,
                min_score=min_score,
                year_from=year_from,
            )
        )
        return json.dumps(topic.model_dump(), ensure_ascii=False, indent=2)

    @_register
    def paperpipe_run_topic(
        topic_slug: str,
        limit: int = 5,
        skip_screening: bool = False,
    ) -> str:
        """Run discovery -> screening -> 5-tier download -> RAG archival for a topic."""
        run = svc.run_topic(
            topic_slug,
            limit=limit,
            skip_screening=skip_screening,
            trigger="mcp",
        )
        return json.dumps(run.model_dump(), ensure_ascii=False, indent=2)

    @_register
    def paperpipe_fetch_paper(
        identifier: str,
        topic_slug: str = "ad-hoc",
        title: str = "",
        oa_url: str = "",
        force: bool = False,
    ) -> str:
        """Fetch a single paper by DOI or arXiv ID and archive PDF + Markdown + metadata + BibTeX."""
        rec = svc.fetch_single(
            identifier,
            topic_slug=topic_slug,
            title=title,
            oa_url=oa_url,
            force=force,
        )
        return json.dumps(rec.model_dump(), ensure_ascii=False, indent=2)

    @_register
    def paperpipe_search_library(
        query: str = "",
        topic_slug: str = "",
        status: str = "",
        limit: int = 20,
    ) -> str:
        """Search archived or tracked papers in the local PaperPipe SQLite+FTS5 catalog."""
        papers = svc.db.list_papers(
            query=query or None,
            topic_slug=topic_slug or None,
            status=status or None,  # type: ignore[arg-type]
            limit=max(1, min(limit, 100)),
        )
        return json.dumps(
            {"count": len(papers), "papers": [p.model_dump() for p in papers]},
            ensure_ascii=False,
            indent=2,
        )

    @_register
    def paperpipe_read_markdown(canonical_id: str, max_chars: int = 12000) -> str:
        """Read converted RAG Markdown text of an archived paper."""
        rec = svc.db.get_paper(canonical_id)
        if not rec:
            return json.dumps({"ok": False, "error": f"Paper not found: {canonical_id}"})
        if not rec.md_path or not Path(rec.md_path).is_file():
            return json.dumps(
                {"ok": False, "error": "Markdown file not available", "status": rec.status}
            )
        text = Path(rec.md_path).read_text(encoding="utf-8", errors="replace")
        truncated = len(text) > max_chars
        return json.dumps(
            {
                "ok": True,
                "canonical_id": rec.canonical_id,
                "title": rec.title,
                "doi": rec.doi,
                "truncated": truncated,
                "total_chars": len(text),
                "content": text[:max_chars],
            },
            ensure_ascii=False,
        )

    # -------- V2 Extended Research & Ops Tools --------

    @_register
    def paperpipe_publisher_matrix() -> str:
        """Return the 50+ international & Chinese publisher/CARSI health matrix."""
        items = svc.publisher_matrix()
        return json.dumps({"count": len(items), "publishers": items}, ensure_ascii=False, indent=2)

    @_register
    def paperpipe_snowball(
        seed_doi: str,
        depth: int = 1,
        direction: str = "both",
        max_per_node: int = 20,
        topic_slug: str = "snowball",
    ) -> str:
        """Run forward/backward citation snowballing from a seed DOI."""
        res = svc.run_snowball(
            seed_doi,
            depth=depth,
            direction=direction,
            max_per_node=max_per_node,
            topic_slug=topic_slug,
        )
        return json.dumps(res.model_dump(), ensure_ascii=False, indent=2)

    @_register
    def paperpipe_export_citations(
        canonical_ids: list[str],
        fmt: str = "bibtex",
    ) -> str:
        """Export citations for selected papers in BibTeX, RIS, CSL-JSON, or Zotero JSON."""
        papers = [p for cid in canonical_ids if (p := svc.db.get_paper(cid)) is not None]
        return svc.export_papers(papers, fmt=fmt)

    @_register
    def paperpipe_import_v1_library(library_dir: str = "") -> str:
        """Import a historical PaperPipe-V1 4-file library directory without re-downloading."""
        summary = svc.import_v1_library(library_dir or None)
        return json.dumps(summary, ensure_ascii=False, indent=2)

    return server, registered


def run_mcp_server(
    cfg: PaperPipeConfig | None = None,
    transport: str = "stdio",
) -> None:
    server, _ = create_mcp_server(cfg)
    server.run(transport=transport)

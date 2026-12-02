"""V1-compatible local flat export sink with append-only JSONL manifest."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, SyncRecord, safe_path_token, utc_now_iso

from .base import BaseSink, SyncOutcome


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class LocalExportSink(BaseSink):
    """Export flat PDF/Markdown copies plus an append-only JSONL manifest for local KB ingestion."""

    name = "local_export"

    def __init__(
        self,
        export_dir: Path | str,
        prefer_markdown: bool = False,
        *,
        db: PaperPipeDB | None = None,
    ) -> None:
        self.export_dir = Path(export_dir)
        self.prefer_markdown = prefer_markdown
        self.db = db

    def push(self, paper: PaperRecord, *, force: bool = False) -> SyncOutcome:
        src = Path(paper.md_path if (self.prefer_markdown and paper.md_path) else paper.pdf_path)
        if not src.is_file():
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail=f"Asset not found: {src}",
            )

        content_sha = paper.sha256.strip() or _sha256_file(src)
        topic_sub = self.export_dir / safe_path_token(paper.topic_slug or "general", 48)
        dest = topic_sub / f"{paper.canonical_id}{src.suffix}"

        if self.db is not None and not force:
            existing = self.db.get_sync_record(paper.canonical_id, self.name)
            if (
                existing is not None
                and existing.content_sha256 == content_sha
                and dest.is_file()
                and existing.status in ("synced", "ready")
            ):
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=paper.canonical_id,
                    ok=True,
                    status=existing.status,
                    skipped_already_synced=True,
                    remote_document_id=str(dest),
                    remote_dataset_id=str(self.export_dir),
                    content_sha256=content_sha,
                    detail=f"Already exported to {dest}",
                    target_path_or_id=str(dest),
                )

        topic_sub.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        manifest = self.export_dir / "manifest.jsonl"
        entry = {
            "canonical_id": paper.canonical_id,
            "doi": paper.doi,
            "title": paper.title,
            "year": paper.year,
            "topic_slug": paper.topic_slug,
            "tags": paper.tags,
            "llm_score": paper.llm_score,
            "sha256": content_sha,
            "exported_file": str(dest),
        }
        with open(manifest, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if self.db is not None:
            self.db.upsert_sync_record(
                SyncRecord(
                    canonical_id=paper.canonical_id,
                    sink_name=self.name,
                    remote_document_id=str(dest),
                    remote_dataset_id=str(self.export_dir),
                    status="ready",
                    content_sha256=content_sha,
                    detail=f"Exported to {dest}",
                    synced_at=utc_now_iso(),
                )
            )

        return SyncOutcome(
            sink_name=self.name,
            canonical_id=paper.canonical_id,
            ok=True,
            status="ready",
            remote_document_id=str(dest),
            remote_dataset_id=str(self.export_dir),
            content_sha256=content_sha,
            detail=f"Exported to {dest}",
            target_path_or_id=str(dest),
        )


__all__ = ["LocalExportSink"]

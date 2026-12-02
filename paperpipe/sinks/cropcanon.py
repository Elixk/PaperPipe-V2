"""CropCanon bidirectional knowledge-base sink with persistent remote document tracking."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

import httpx

from paperpipe.archive.archiver import build_bibtex
from paperpipe.core.config import SinkConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, SyncRecord, utc_now_iso

from .base import BaseSink, SyncOutcome


def _map_cropcanon_status(raw: Any) -> Literal["pending", "synced", "parsing", "ready", "failed"]:
    s = str(raw or "").strip().lower()
    if s in ("ready", "indexed", "done", "completed"):
        return "ready"
    if s in ("parsing", "processing", "indexing"):
        return "parsing"
    if s in ("pending", "queued"):
        return "pending"
    if s in ("failed", "error"):
        return "failed"
    return "synced"


class CropCanonSink(BaseSink):
    """Push paper metadata, Markdown, and citations to CropCanon with idempotent sync."""

    name = "cropcanon"

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        collection_id: str = "default",
        *,
        db: PaperPipeDB | None = None,
        cfg: SinkConfig | None = None,
        client: httpx.Client | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        raw_base = base_url or (cfg.cropcanon_base_url if cfg else "") or os.environ.get("CROPCANON_BASE_URL", "")
        key_env = cfg.cropcanon_api_key_env if cfg else "CROPCANON_API_KEY"
        raw_key = api_key or os.environ.get(key_env, "") or os.environ.get("CROPCANON_API_KEY", "")

        self.base_url = raw_base.rstrip("/")
        self.api_key = raw_key.strip()
        self.collection_id = collection_id.strip() or "default"
        self.db = db
        self._client = client
        self.timeout_sec = timeout_sec

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _load_markdown(paper: PaperRecord) -> str:
        if paper.md_path:
            p = Path(paper.md_path)
            if p.is_file():
                return p.read_text(encoding="utf-8", errors="replace")
        return ""

    @staticmethod
    def _load_bibtex(paper: PaperRecord) -> str:
        if paper.bib_path:
            p = Path(paper.bib_path)
            if p.is_file():
                return p.read_text(encoding="utf-8", errors="replace")
        return build_bibtex(paper)

    @staticmethod
    def _compute_content_sha256(paper: PaperRecord, markdown: str, bibtex: str) -> str:
        if paper.sha256.strip():
            return paper.sha256.strip()
        digest_blob = json.dumps(
            {
                "canonical_id": paper.canonical_id,
                "title": paper.title,
                "doi": paper.doi,
                "abstract": paper.abstract,
                "markdown": markdown,
                "bibtex": bibtex,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(digest_blob).hexdigest()

    def push(
        self,
        paper: PaperRecord,
        *,
        force: bool = False,
        client: httpx.Client | None = None,
    ) -> SyncOutcome:
        if not self.base_url:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail="CropCanon sink not configured (set CROPCANON_BASE_URL)",
            )

        markdown = self._load_markdown(paper)
        bibtex = self._load_bibtex(paper)
        content_sha256 = self._compute_content_sha256(paper, markdown, bibtex)

        if self.db is not None and not force:
            existing = self.db.get_sync_record(paper.canonical_id, self.name)
            if (
                existing is not None
                and existing.content_sha256 == content_sha256
                and existing.remote_document_id
                and existing.remote_dataset_id == self.collection_id
                and existing.status in ("synced", "parsing", "ready")
            ):
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=paper.canonical_id,
                    ok=True,
                    status=existing.status,
                    skipped_already_synced=True,
                    remote_document_id=existing.remote_document_id,
                    remote_dataset_id=existing.remote_dataset_id,
                    content_sha256=content_sha256,
                    detail="Skipped already synced to CropCanon with identical content_sha256",
                    target_path_or_id=existing.remote_document_id,
                )

        endpoint = f"{self.base_url}/api/v1/documents/sync"
        payload = {
            "canonical_id": paper.canonical_id,
            "collection_id": self.collection_id,
            "topic_slug": paper.topic_slug,
            "doi": paper.doi,
            "arxiv_id": paper.arxiv_id,
            "title": paper.title,
            "authors": paper.authors,
            "abstract": paper.abstract,
            "journal": paper.journal,
            "year": paper.year,
            "published_date": paper.published_date,
            "language": paper.language,
            "url": paper.url,
            "tags": paper.tags,
            "structured_meta": paper.structured_meta,
            "citation_count": paper.citation_count,
            "impact_factor": paper.impact_factor,
            "jcr_quartile": paper.jcr_quartile,
            "cas_tier": paper.cas_tier,
            "supplements": paper.supplements,
            "markdown": markdown,
            "citation_bibtex": bibtex,
            "content_sha256": content_sha256,
        }

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.post(endpoint, headers=self._headers(), json=payload)
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            doc_id = str(
                data.get("document_id") or data.get("id") or body.get("document_id") or ""
            ).strip()
            if not doc_id:
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=paper.canonical_id,
                    ok=False,
                    status="failed",
                    remote_dataset_id=self.collection_id,
                    content_sha256=content_sha256,
                    detail=f"CropCanon sync response missing document_id: {body}",
                )

            ds_id = str(data.get("collection_id") or self.collection_id).strip()
            sync_status = _map_cropcanon_status(data.get("status") or "synced")
            detail = str(data.get("detail") or f"Synced to CropCanon collection={ds_id}")

            if self.db is not None:
                self.db.upsert_sync_record(
                    SyncRecord(
                        canonical_id=paper.canonical_id,
                        sink_name=self.name,
                        remote_document_id=doc_id,
                        remote_dataset_id=ds_id,
                        status=sync_status,
                        content_sha256=content_sha256,
                        detail=detail,
                        synced_at=utc_now_iso(),
                    )
                )

            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=sync_status != "failed",
                status=sync_status,
                skipped_already_synced=False,
                remote_document_id=doc_id,
                remote_dataset_id=ds_id,
                content_sha256=content_sha256,
                detail=detail,
                target_path_or_id=doc_id,
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                remote_dataset_id=self.collection_id,
                content_sha256=content_sha256,
                detail=f"CropCanon sync failed: {exc}",
            )
        finally:
            if owns_client:
                active_client.close()

    def poll_status(
        self,
        paper_or_id: PaperRecord | str,
        *,
        remote_document_id: str = "",
        client: httpx.Client | None = None,
    ) -> SyncOutcome:
        """Query CropCanon document indexing status and persist updates to ``sync_records``."""
        canonical_id = (
            paper_or_id.canonical_id if isinstance(paper_or_id, PaperRecord) else str(paper_or_id)
        )
        existing = self.db.get_sync_record(canonical_id, self.name) if self.db is not None else None
        doc_id = remote_document_id or (existing.remote_document_id if existing else "")
        ds_id = self.collection_id or (existing.remote_dataset_id if existing else "")

        if not self.base_url or not doc_id:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=canonical_id,
                ok=False,
                status="failed",
                remote_document_id=doc_id,
                remote_dataset_id=ds_id,
                detail="Missing CropCanon base_url or remote_document_id",
            )

        endpoint = f"{self.base_url}/api/v1/documents/{doc_id}"
        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.get(endpoint, headers=self._headers())
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            data = body.get("data") if isinstance(body.get("data"), dict) else body
            mapped_status = _map_cropcanon_status(data.get("status"))
            detail = f"CropCanon status={mapped_status}"
            content_sha = existing.content_sha256 if existing else ""

            if self.db is not None:
                self.db.upsert_sync_record(
                    SyncRecord(
                        canonical_id=canonical_id,
                        sink_name=self.name,
                        remote_document_id=doc_id,
                        remote_dataset_id=ds_id,
                        status=mapped_status,
                        content_sha256=content_sha,
                        detail=detail,
                        synced_at=utc_now_iso(),
                    )
                )

            return SyncOutcome(
                sink_name=self.name,
                canonical_id=canonical_id,
                ok=mapped_status != "failed",
                status=mapped_status,
                remote_document_id=doc_id,
                remote_dataset_id=ds_id,
                content_sha256=content_sha,
                detail=detail,
                target_path_or_id=doc_id,
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=canonical_id,
                ok=False,
                status="failed",
                remote_document_id=doc_id,
                remote_dataset_id=ds_id,
                detail=f"CropCanon poll_status failed: {exc}",
            )
        finally:
            if owns_client:
                active_client.close()


__all__ = ["CropCanonSink"]

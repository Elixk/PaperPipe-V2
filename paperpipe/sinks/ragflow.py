"""RAGFlow Dataset REST API sink with bidirectional document ID tracking and idempotent sync."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Literal

import httpx

from paperpipe.core.config import SinkConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, SyncRecord, utc_now_iso

from .base import BaseSink, SyncOutcome


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _map_ragflow_status(raw_run: Any, progress: Any = None) -> Literal["pending", "synced", "parsing", "ready", "failed"]:
    s = str(raw_run or "").strip().upper()
    if s in ("DONE", "READY", "COMPLETED", "1"):
        return "ready"
    if s in ("RUNNING", "PARSING", "PROCESSING"):
        return "parsing"
    if s in ("FAIL", "FAILED", "ERROR"):
        return "failed"
    if s in ("UNSTART", "PENDING", "0", ""):
        try:
            if progress is not None and float(progress) >= 1.0:
                return "ready"
        except (TypeError, ValueError):
            pass
        return "pending" if s in ("UNSTART", "PENDING", "0") else "synced"
    return "synced"


class RAGFlowSink(BaseSink):
    """Bidirectional RAGFlow Dataset REST API adapter with idempotent SHA-256 sync."""

    name = "ragflow"

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        dataset_id: str | None = None,
        *,
        db: PaperPipeDB | None = None,
        cfg: SinkConfig | None = None,
        upload_markdown: bool = False,
        trigger_parse: bool = True,
        client: httpx.Client | None = None,
        timeout_sec: float = 60.0,
    ) -> None:
        raw_base = base_url or (cfg.ragflow_base_url if cfg else "") or os.environ.get("RAGFLOW_BASE_URL", "")
        raw_ds = dataset_id or (cfg.ragflow_dataset_id if cfg else "") or os.environ.get("RAGFLOW_DATASET_ID", "")
        key_env = cfg.ragflow_api_key_env if cfg else "RAGFLOW_API_KEY"
        raw_key = api_key or os.environ.get(key_env, "") or os.environ.get("RAGFLOW_API_KEY", "")

        self.base_url = raw_base.rstrip("/")
        self.dataset_id = raw_ds.strip()
        self.api_key = raw_key.strip()
        self.db = db
        self.upload_markdown = upload_markdown
        self.trigger_parse = trigger_parse
        self._client = client
        self.timeout_sec = timeout_sec

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def push(
        self,
        paper: PaperRecord,
        *,
        force: bool = False,
        client: httpx.Client | None = None,
    ) -> SyncOutcome:
        if not all([self.base_url, self.api_key, self.dataset_id]):
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail="RAGFlow sink not configured (set RAGFLOW_BASE_URL, RAGFLOW_API_KEY, RAGFLOW_DATASET_ID)",
            )

        if self.upload_markdown and paper.md_path:
            src = Path(paper.md_path)
        elif paper.pdf_path:
            src = Path(paper.pdf_path)
        elif paper.md_path:
            src = Path(paper.md_path)
        else:
            src = Path("")

        if not str(src) or not src.is_file():
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail=f"Source file missing: {src}",
            )

        content_sha256 = paper.sha256.strip() or _sha256_file(src)

        if self.db is not None and not force:
            existing = self.db.get_sync_record(paper.canonical_id, self.name)
            if (
                existing is not None
                and existing.content_sha256 == content_sha256
                and existing.remote_document_id
                and existing.remote_dataset_id == self.dataset_id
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
                    detail="Skipped already synced with identical content_sha256",
                    target_path_or_id=existing.remote_document_id,
                )

        upload_url = f"{self.base_url}/api/v1/datasets/{self.dataset_id}/documents"
        parse_url = f"{self.base_url}/api/v1/datasets/{self.dataset_id}/chunks"
        filename = f"{paper.canonical_id}{src.suffix}"

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            with open(src, "rb") as fh:
                resp = active_client.post(
                    upload_url,
                    headers=self._headers(),
                    files={"file": (filename, fh)},
                )
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            if body.get("code") != 0:
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=paper.canonical_id,
                    ok=False,
                    status="failed",
                    remote_dataset_id=self.dataset_id,
                    content_sha256=content_sha256,
                    detail=f"RAGFlow upload error: {body}",
                )

            doc_id = self._extract_document_id(body.get("data"))
            if not doc_id:
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=paper.canonical_id,
                    ok=False,
                    status="failed",
                    remote_dataset_id=self.dataset_id,
                    content_sha256=content_sha256,
                    detail="RAGFlow upload succeeded without document ID",
                )

            sync_status: Literal["pending", "synced", "parsing", "ready", "failed"] = "synced"
            detail = "Uploaded to RAGFlow dataset"
            if self.trigger_parse:
                p_resp = active_client.post(
                    parse_url,
                    headers={**self._headers(), "Content-Type": "application/json"},
                    json={"document_ids": [doc_id]},
                )
                p_resp.raise_for_status()
                p_body: dict[str, Any] = p_resp.json()
                if p_body.get("code") != 0:
                    if self.db is not None:
                        self.db.upsert_sync_record(
                            SyncRecord(
                                canonical_id=paper.canonical_id,
                                sink_name=self.name,
                                remote_document_id=doc_id,
                                remote_dataset_id=self.dataset_id,
                                status="failed",
                                content_sha256=content_sha256,
                                detail=f"Parse trigger error: {p_body}",
                                synced_at=utc_now_iso(),
                            )
                        )
                    return SyncOutcome(
                        sink_name=self.name,
                        canonical_id=paper.canonical_id,
                        ok=False,
                        status="failed",
                        remote_document_id=doc_id,
                        remote_dataset_id=self.dataset_id,
                        content_sha256=content_sha256,
                        detail=f"RAGFlow parse trigger failed: {p_body}",
                        target_path_or_id=doc_id,
                    )
                sync_status = "parsing"
                detail = "Uploaded and triggered async parsing in RAGFlow"

            if self.db is not None:
                self.db.upsert_sync_record(
                    SyncRecord(
                        canonical_id=paper.canonical_id,
                        sink_name=self.name,
                        remote_document_id=doc_id,
                        remote_dataset_id=self.dataset_id,
                        status=sync_status,
                        content_sha256=content_sha256,
                        detail=detail,
                        synced_at=utc_now_iso(),
                    )
                )

            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=True,
                status=sync_status,
                skipped_already_synced=False,
                remote_document_id=doc_id,
                remote_dataset_id=self.dataset_id,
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
                remote_dataset_id=self.dataset_id,
                content_sha256=content_sha256,
                detail=f"RAGFlow push failed: {exc}",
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
        """Query RAGFlow document parsing status and persist updates to ``sync_records``."""
        canonical_id = (
            paper_or_id.canonical_id if isinstance(paper_or_id, PaperRecord) else str(paper_or_id)
        )
        existing = self.db.get_sync_record(canonical_id, self.name) if self.db is not None else None
        doc_id = remote_document_id or (existing.remote_document_id if existing else "")
        dataset_id = self.dataset_id or (existing.remote_dataset_id if existing else "")

        if not all([self.base_url, self.api_key, dataset_id, doc_id]):
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=canonical_id,
                ok=False,
                status="failed",
                remote_document_id=doc_id,
                remote_dataset_id=dataset_id,
                detail="Missing RAGFlow config or remote_document_id for status poll",
            )

        status_url = f"{self.base_url}/api/v1/datasets/{dataset_id}/documents"
        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.get(
                status_url,
                headers=self._headers(),
                params={"id": doc_id},
            )
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            if body.get("code") != 0:
                return SyncOutcome(
                    sink_name=self.name,
                    canonical_id=canonical_id,
                    ok=False,
                    status="failed",
                    remote_document_id=doc_id,
                    remote_dataset_id=dataset_id,
                    detail=f"RAGFlow status error: {body}",
                )

            doc_obj = self._extract_doc_entry(body.get("data"), doc_id)
            mapped_status = _map_ragflow_status(
                doc_obj.get("run") or doc_obj.get("status"),
                doc_obj.get("progress"),
            )
            chunk_count = doc_obj.get("chunk_count")
            detail = f"RAGFlow status={mapped_status}"
            if chunk_count is not None:
                detail += f", chunks={chunk_count}"

            content_sha = existing.content_sha256 if existing else ""
            if self.db is not None:
                self.db.upsert_sync_record(
                    SyncRecord(
                        canonical_id=canonical_id,
                        sink_name=self.name,
                        remote_document_id=doc_id,
                        remote_dataset_id=dataset_id,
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
                remote_dataset_id=dataset_id,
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
                remote_dataset_id=dataset_id,
                detail=f"RAGFlow poll_status failed: {exc}",
            )
        finally:
            if owns_client:
                active_client.close()

    @staticmethod
    def _extract_document_id(data: Any) -> str:
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return str(data[0].get("id") or data[0].get("document_id") or "").strip()
        if isinstance(data, dict):
            if isinstance(data.get("docs"), list) and data["docs"]:
                first = data["docs"][0]
                if isinstance(first, dict):
                    return str(first.get("id") or first.get("document_id") or "").strip()
            return str(data.get("id") or data.get("document_id") or "").strip()
        return ""

    @staticmethod
    def _extract_doc_entry(data: Any, doc_id: str) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        if isinstance(data, dict):
            if isinstance(data.get("docs"), list):
                entries = [d for d in data["docs"] if isinstance(d, dict)]
            else:
                return data
        elif isinstance(data, list):
            entries = [d for d in data if isinstance(d, dict)]
        for item in entries:
            if str(item.get("id") or "") == doc_id:
                return item
        return entries[0] if entries else {}


# Backward-compatible V1 alias
RagflowDatasetSink = RAGFlowSink

__all__ = ["RAGFlowSink", "RagflowDatasetSink"]

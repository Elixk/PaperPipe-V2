"""Structured archival event webhook sink."""

from __future__ import annotations

import os
from typing import Any

import httpx

from paperpipe.core.config import SinkConfig
from paperpipe.core.db import PaperPipeDB
from paperpipe.core.models import PaperRecord, SyncRecord, utc_now_iso

from .base import BaseSink, SyncOutcome


class WebhookSink(BaseSink):
    """Push structured archival events to an external HTTP webhook endpoint."""

    name = "webhook"

    def __init__(
        self,
        url: str | None = None,
        bearer_token: str | None = None,
        *,
        db: PaperPipeDB | None = None,
        cfg: SinkConfig | None = None,
        client: httpx.Client | None = None,
        timeout_sec: float = 20.0,
    ) -> None:
        raw_url = url or (cfg.webhook_url if cfg else "") or os.environ.get("PAPERPIPE_WEBHOOK_URL", "")
        raw_token = bearer_token or os.environ.get("PAPERPIPE_WEBHOOK_TOKEN", "")
        self.url = raw_url.strip()
        self.bearer_token = raw_token.strip()
        self.db = db
        self._client = client
        self.timeout_sec = timeout_sec

    def push(
        self,
        paper: PaperRecord,
        *,
        event: str = "paper.archived",
        client: httpx.Client | None = None,
    ) -> SyncOutcome:
        if not self.url:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail="Webhook URL not configured",
            )

        headers = {"Content-Type": "application/json"}
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"

        payload: dict[str, Any] = {
            "event": event,
            "sent_at": utc_now_iso(),
            "canonical_id": paper.canonical_id,
            "topic_slug": paper.topic_slug,
            "paper": paper.model_dump(),
        }

        owns_client = False
        active_client = client or self._client
        if active_client is None:
            active_client = httpx.Client(timeout=self.timeout_sec, follow_redirects=True)
            owns_client = True

        try:
            resp = active_client.post(self.url, headers=headers, json=payload)
            resp.raise_for_status()
            detail = f"HTTP {resp.status_code}"
            if self.db is not None:
                self.db.upsert_sync_record(
                    SyncRecord(
                        canonical_id=paper.canonical_id,
                        sink_name=self.name,
                        remote_document_id=paper.canonical_id,
                        remote_dataset_id=self.url,
                        status="synced",
                        content_sha256=paper.sha256,
                        detail=detail,
                        synced_at=utc_now_iso(),
                    )
                )
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=True,
                status="synced",
                remote_document_id=paper.canonical_id,
                remote_dataset_id=self.url,
                content_sha256=paper.sha256,
                detail=detail,
                target_path_or_id=self.url,
            )
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            return SyncOutcome(
                sink_name=self.name,
                canonical_id=paper.canonical_id,
                ok=False,
                status="failed",
                detail=f"Webhook failed: {exc}",
            )
        finally:
            if owns_client:
                active_client.close()


__all__ = ["WebhookSink"]

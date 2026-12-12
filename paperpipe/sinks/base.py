"""Base sink abstraction and bidirectional sync outcome model."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel

from paperpipe.core.models import PaperRecord


class SyncOutcome(BaseModel):
    """Structured result of pushing or polling a paper on a downstream sink."""

    sink_name: str
    canonical_id: str = ""
    ok: bool
    status: Literal["pending", "synced", "parsing", "ready", "failed", "quarantined"] = "synced"
    skipped_already_synced: bool = False
    remote_document_id: str = ""
    remote_dataset_id: str = ""
    content_sha256: str = ""
    detail: str = ""
    target_path_or_id: str = ""


# Backward-compatible V1 alias
SinkResult = SyncOutcome


class BaseSink(ABC):
    name: str = "base"

    @abstractmethod
    def push(self, paper: PaperRecord) -> SyncOutcome:
        raise NotImplementedError


__all__ = ["BaseSink", "SinkResult", "SyncOutcome"]

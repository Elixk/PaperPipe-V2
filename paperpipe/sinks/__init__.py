"""Pluggable downstream knowledge-base sinks (RAGFlow, CropCanon, LocalExport, Webhook)."""

from .base import BaseSink, SinkResult, SyncOutcome
from .cropcanon import CropCanonSink
from .cropcanon_files import CropCanonFileSink
from .local_export import LocalExportSink
from .ragflow import RagflowDatasetSink, RAGFlowSink
from .webhook import WebhookSink

__all__ = [
    "BaseSink",
    "CropCanonSink",
    "CropCanonFileSink",
    "LocalExportSink",
    "RAGFlowSink",
    "RagflowDatasetSink",
    "SinkResult",
    "SyncOutcome",
    "WebhookSink",
]

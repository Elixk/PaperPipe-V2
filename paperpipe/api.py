"""Backward-compatible V1 top-level re-export for paperpipe.interfaces.api."""

from __future__ import annotations

from .interfaces.api import FetchPaperRequest, RunTopicRequest, create_app

__all__ = ["FetchPaperRequest", "RunTopicRequest", "create_app"]

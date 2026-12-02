"""Backward-compatible V1 top-level re-export for paperpipe.interfaces.mcp_server."""

from __future__ import annotations

from .interfaces.mcp_server import create_mcp_server, run_mcp_server

__all__ = ["create_mcp_server", "run_mcp_server"]

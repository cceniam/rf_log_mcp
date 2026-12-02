"""Service layer composed from focused domain mixins."""

from __future__ import annotations

from rf_log_mcp.services.analysis import AnalysisServiceMixin
from rf_log_mcp.services.batch import BatchServiceMixin
from rf_log_mcp.services.experience import ExperienceServiceMixin
from rf_log_mcp.services.ingest import IngestServiceMixin


class RfLogService(
    IngestServiceMixin,
    AnalysisServiceMixin,
    BatchServiceMixin,
    ExperienceServiceMixin,
):
    """Unified application service facade for MCP tools, resources, and direct callers."""


__all__ = ["RfLogService"]

"""Pydantic schemas used at MCP boundaries."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from rf_log_mcp.constants import DEFAULT_INPUT_PROFILE, SCHEMA_VERSION


class ErrorPayload(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: bool = False
    error_code: str
    error_message: str
    input_profile: str = DEFAULT_INPUT_PROFILE


class BasePayload(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: bool = True
    input_profile: str
    run_id: int
    estimated_tokens: int
    truncated: bool
    message_truncated: bool = False
    budget_truncated: bool = False
    page_truncated: bool = False


class ParseResultPayload(BasePayload):
    source_format: str
    source_path: str
    generator: str
    generated: str | None
    schemaversion: int | None
    cached: bool
    available_views: list[str]
    resource_uris: list[str]


class SummaryPayload(BasePayload):
    metadata: dict[str, Any]
    statistics: dict[str, Any]
    failed_tests: list[dict[str, Any]]
    errors: list[dict[str, Any]]
    next_cursor: str | None = None


class FailurePathPayload(BasePayload):
    selected_test_id: str
    selected_test_name: str
    failure_chain: list[dict[str, Any]]
    key_messages: list[dict[str, Any]]


class FailureEvidencePayload(BasePayload):
    counts: dict[str, int]
    groups: list[dict[str, Any]]
    next_cursor: str | None = None


class ValidationGapsPayload(BasePayload):
    counts: dict[str, int]
    gaps: list[dict[str, Any]]


class ArtifactManifestPayload(BasePayload):
    artifacts: list[dict[str, Any]]


class SourceReferencesPayload(BasePayload):
    source_path: str | None = None
    references: list[dict[str, Any]]


class AnalysisPayload(BasePayload):
    source_format: str
    source_path: str
    generator: str
    generated: str | None
    schemaversion: int | None
    cached: bool
    mode: str = "root_cause"
    target_tokens: int = 1200
    target_exceeded: bool = False
    counts: dict[str, int]
    failure_groups: list[dict[str, Any]]
    validation_gaps: list[dict[str, Any]]
    artifacts: list[dict[str, Any]]
    source_references: list[dict[str, Any]]
    next_actions: list[dict[str, Any]]
    incidents: list[dict[str, Any]] = Field(default_factory=list)
    causal_graph: dict[str, Any] = Field(default_factory=dict)
    timeline: dict[str, Any] = Field(default_factory=dict)
    cascade_chains: list[dict[str, Any]] = Field(default_factory=list)
    validation_matrix: dict[str, Any] = Field(default_factory=dict)
    source_validation: dict[str, Any] = Field(default_factory=dict)
    data_lineage: list[dict[str, Any]] = Field(default_factory=list)
    three_way_comparison: list[dict[str, Any]] = Field(default_factory=list)
    section_counts: dict[str, Any] = Field(default_factory=dict)


class EventQueryPayload(BasePayload):
    filters: dict[str, Any]
    results: list[dict[str, Any]]
    next_cursor: str | None = None


class RunComparisonPayload(BasePayload):
    target_tokens: int = 1600
    target_exceeded: bool = False
    baseline_run_id: int
    current_run_id: int
    new_incidents: list[dict[str, Any]]
    persistent_incidents: list[dict[str, Any]]
    resolved_incidents: list[dict[str, Any]]
    new_validation_gaps: list[dict[str, Any]]
    resolved_validation_gaps: list[dict[str, Any]]
    first_divergence: dict[str, Any] = Field(default_factory=dict)


class BatchAnalysisPayload(BaseModel):
    schema_version: str = SCHEMA_VERSION
    ok: bool = True
    directory: str
    estimated_tokens: int
    truncated: bool
    target_tokens: int = 2000
    target_exceeded: bool = False
    files_analyzed: int
    files: list[dict[str, Any]]
    aggregate_incidents: list[dict[str, Any]]
    next_cursor: str | None = None


class StepWindowPayload(BasePayload):
    test_id: str
    test_name: str
    selected_node_id: str | None = None
    selected_node_name: str | None = None
    items: list[dict[str, Any]]
    next_cursor: str | None = None


class TreePayload(BasePayload):
    selector: str | None = None
    projection: str
    current_node: dict[str, Any]
    items: list[dict[str, Any]]
    next_cursor: str | None = None


class SearchMessagesPayload(BasePayload):
    query: str
    level: str | None = None
    results: list[dict[str, Any]]
    next_cursor: str | None = None


class TestResourcePayload(BaseModel):
    schema_version: str = SCHEMA_VERSION
    run_id: int
    input_profile: str
    test: dict[str, Any]
    failure_path: list[dict[str, Any]] = Field(default_factory=list)

"""FastMCP application wiring and protocol adapters."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from rf_log_mcp.constants import DB_ENV_VAR, DEFAULT_BUDGET, default_db_path
from rf_log_mcp.domain.schemas import ErrorPayload
from rf_log_mcp.errors import RfLogMcpError
from rf_log_mcp.parsers.json_adapter import parse_output_json
from rf_log_mcp.parsers.xml_adapter import parse_output_xml
from rf_log_mcp.services import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore

LOGGER = logging.getLogger("rf_log_mcp")

__all__ = [
    "RfLogService",
    "SERVICE",
    "configure_logging",
    "get_service",
    "main",
    "mcp",
    "parse_output_json",
    "parse_output_xml",
]


def _db_path() -> Path:
    override = os.getenv(DB_ENV_VAR)
    return Path(override).expanduser().resolve() if override else default_db_path()


def _service() -> RfLogService:
    return RfLogService(RunStore(_db_path()))


SERVICE: RfLogService | None = None


def get_service() -> RfLogService:
    global SERVICE
    if SERVICE is None:
        SERVICE = _service()
    return SERVICE


mcp = FastMCP(
    name="rf-log-mcp",
    instructions=(
        "Inspect Robot Framework XML (schema 3/4/5) and RF 7.2+ JSON result files "
        "with directory triage and minimal evidence views."
    ),
)


def _error_payload(error: RfLogMcpError) -> dict[str, Any]:
    return ErrorPayload(error_code=error.code, error_message=error.message).model_dump()


def _run_tool(name: str, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return action()
    except RfLogMcpError as error:
        LOGGER.warning("%s failed: %s", name, error.message)
        return _error_payload(error)


@mcp.tool(
    description="Parse a Robot Framework output.xml or RF 7.2+ output.json file and index it.",
    structured_output=True,
)
def parse_result(path: str, force_rebuild: bool = False) -> dict[str, Any]:
    return _run_tool(
        "parse_result",
        lambda: get_service().parse_result(path, force_rebuild=force_rebuild),
    )


@mcp.tool(
    description=(
        "Parse and diagnose one Robot result in a single call. Returns semantic "
        "failure clusters, skipped/vacuous validation checks, artifact metadata, "
        "and source references while keeping complete evidence indexed."
    ),
    structured_output=True,
)
def analyze_result(
    path: str,
    source_path: str | None = None,
    mode: str = "root_cause",
    target_tokens: int | None = None,
    budget: int = 1200,
    include_validation_gaps: bool = True,
    artifact_mode: str = "manifest",
    force_rebuild: bool = False,
) -> dict[str, Any]:
    return _run_tool(
        "analyze_result",
        lambda: get_service().analyze_result(
            path,
            source_path=source_path,
            mode=mode,
            target_tokens=target_tokens,
            budget=budget,
            include_validation_gaps=include_validation_gaps,
            artifact_mode=artifact_mode,
            force_rebuild=force_rebuild,
        ),
    )


@mcp.tool(
    description=(
        "Fast-scan a directory of Robot XML/JSON results before full parsing. "
        "Returns failure, malformed, internal-FAIL, repeated-run, and latest-run triage."
    ),
    structured_output=True,
)
def scan_results(
    directory: str,
    recursive: bool = True,
    latest_only: bool = False,
    cursor: str | None = None,
    page_size: int = 20,
    budget: int = 1600,
) -> dict[str, Any]:
    return _run_tool(
        "scan_results",
        lambda: get_service().scan_results(
            directory,
            recursive=recursive,
            latest_only=latest_only,
            cursor=cursor,
            page_size=page_size,
            budget=budget,
        ),
    )


@mcp.tool(
    description=(
        "Select the latest, latest valid, passing, or failing Robot result in a "
        "directory and return a root-cause, audit, triage, or full analysis in one call."
    ),
    structured_output=True,
)
def analyze_latest(
    directory: str,
    recursive: bool = True,
    selection_mode: str = "latest_valid",
    mode: str = "root_cause",
    source_path: str | None = None,
    target_tokens: int = 1200,
) -> dict[str, Any]:
    return _run_tool(
        "analyze_latest",
        lambda: get_service().analyze_latest(
            directory,
            recursive=recursive,
            selection_mode=selection_mode,
            mode=mode,
            source_path=source_path,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Report rf-log-mcp package, schema, SQLite index, FTS, persistent cache, "
        "and in-memory cache status without loading complete runs."
    ),
    structured_output=True,
)
def get_system_status(check_integrity: bool = False) -> dict[str, Any]:
    return _run_tool(
        "get_system_status",
        lambda: get_service().get_system_status(check_integrity=check_integrity),
    )


@mcp.tool(
    description=(
        "Create idempotent experience candidates from root-cause incidents repeated "
        "across independent indexed runs. Candidates are never auto-confirmed."
    ),
    structured_output=True,
)
def learn_from_history(
    max_runs: int = 50,
    min_distinct_runs: int = 2,
    scope: str | None = None,
    target_tokens: int = 1600,
) -> dict[str, Any]:
    return _run_tool(
        "learn_from_history",
        lambda: get_service().learn_from_history(
            max_runs=max_runs,
            min_distinct_runs=min_distinct_runs,
            scope=scope,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Explicitly confirm, reject, deprecate, or reopen review of an experience. "
        "Confirmation requires root cause, resolution, and verification evidence."
    ),
    structured_output=True,
)
def review_experience(
    experience_id: str,
    decision: str,
    root_cause: str | None = None,
    resolution: str | None = None,
    verification: str | None = None,
    applicability: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    return _run_tool(
        "review_experience",
        lambda: get_service().review_experience(
            experience_id,
            decision=decision,
            root_cause=root_cause,
            resolution=resolution,
            verification=verification,
            applicability=applicability,
            note=note,
        ),
    )


@mcp.tool(
    description=(
        "Search the local audited experience library. Confirmed experiences are "
        "returned by default; candidates and rejected entries require explicit status filters."
    ),
    structured_output=True,
)
def search_experiences(
    query: str | None = None,
    statuses: list[str] | None = None,
    scope: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    return _run_tool(
        "search_experiences",
        lambda: get_service().search_experiences(
            query=query,
            statuses=statuses,
            scope=scope,
            limit=limit,
        ),
    )


@mcp.tool(
    description=(
        "Recommend audited experiences for a current incident without changing the "
        "current log-derived confidence or forcing a historical match."
    ),
    structured_output=True,
)
def recommend_experiences(
    run_id: int | str,
    incident_id: str,
    include_candidates: bool = False,
    limit: int = 5,
    min_score: float = 0.6,
) -> dict[str, Any]:
    return _run_tool(
        "recommend_experiences",
        lambda: get_service().recommend_experiences(
            run_id,
            incident_id,
            include_candidates=include_candidates,
            limit=limit,
            min_score=min_score,
        ),
    )


@mcp.tool(
    description=(
        "Record idempotent success or failure feedback for an experience. Repeated "
        "negative evidence moves confirmed experience to needs_review instead of deleting it."
    ),
    structured_output=True,
)
def record_experience_feedback(
    experience_id: str,
    outcome: str,
    feedback_key: str,
    run_id: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    return _run_tool(
        "record_experience_feedback",
        lambda: get_service().record_experience_feedback(
            experience_id,
            outcome=outcome,
            feedback_key=feedback_key,
            run_id=run_id,
            note=note,
        ),
    )


@mcp.tool(
    description="Get one supported view using a numeric run id or an already-parsed file path.",
    structured_output=True,
)
def get_view(
    run_id: int | str,
    view: str,
    selector: str | None = None,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int | None = None,
    projection: str = "all",
) -> dict[str, Any]:
    return _run_tool(
        "get_view",
        lambda: get_service().get_view(
            run_id,
            view=view,
            selector=selector,
            cursor=cursor,
            budget=budget,
            page_size=page_size,
            projection=projection,
        ),
    )


@mcp.tool(
    description="Search indexed messages using a numeric run id or an already-parsed file path.",
    structured_output=True,
)
def search_messages(
    run_id: int | str,
    query: str,
    level: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    return _run_tool(
        "search_messages",
        lambda: get_service().search_messages(
            run_id,
            query=query,
            level=level,
            limit=limit,
            cursor=cursor,
        ),
    )


@mcp.tool(
    description="Group effective leaf failures, excluding handled/expected Robot failures.",
    structured_output=True,
)
def diagnose_failures(
    run_id: int | str,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = 20,
) -> dict[str, Any]:
    return _run_tool(
        "diagnose_failures",
        lambda: get_service().get_view(
            run_id,
            view="failure_evidence",
            cursor=cursor,
            budget=budget,
            page_size=page_size,
        ),
    )


@mcp.tool(
    description=(
        "Query nodes and messages together with structured filters for status, "
        "phase, kind, keyword, variable, test, level, text, and sequence range."
    ),
    structured_output=True,
)
def query_events(
    run_id: int | str,
    text: str | None = None,
    levels: list[str] | None = None,
    statuses: list[str] | None = None,
    phases: list[str] | None = None,
    kinds: list[str] | None = None,
    keyword: str | None = None,
    variable: str | None = None,
    test_id: str | None = None,
    sequence_from: int | None = None,
    sequence_to: int | None = None,
    cursor: str | None = None,
    page_size: int = 50,
) -> dict[str, Any]:
    return _run_tool(
        "query_events",
        lambda: get_service().query_events(
            run_id,
            text=text,
            levels=levels,
            statuses=statuses,
            phases=phases,
            kinds=kinds,
            keyword=keyword,
            variable=variable,
            test_id=test_id,
            sequence_from=sequence_from,
            sequence_to=sequence_to,
            cursor=cursor,
            page_size=page_size,
        ),
    )


@mcp.tool(
    description=(
        "Compare two parsed runs or result paths and report new, persistent, and "
        "resolved root-cause incidents and validation gaps."
    ),
    structured_output=True,
)
def compare_runs(
    baseline: int | str,
    current: int | str,
    target_tokens: int = 1600,
) -> dict[str, Any]:
    return _run_tool(
        "compare_runs",
        lambda: get_service().compare_runs(
            baseline,
            current,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Find exact and semantically similar root-cause incidents in previously "
        "indexed runs using bounded deterministic scoring and evidence URIs."
    ),
    structured_output=True,
)
def find_similar_incidents(
    run_id: int | str,
    incident_id: str,
    max_runs: int = 50,
    limit: int = 10,
    min_score: float = 0.35,
    target_tokens: int = 1200,
) -> dict[str, Any]:
    return _run_tool(
        "find_similar_incidents",
        lambda: get_service().find_similar_incidents(
            run_id,
            incident_id,
            max_runs=max_runs,
            limit=limit,
            min_score=min_score,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Index and deeply triage a page of Robot result files in a directory, "
        "then aggregate recurring root-cause incidents across files."
    ),
    structured_output=True,
)
def batch_analyze(
    directory: str,
    recursive: bool = True,
    latest_only: bool = True,
    selection_mode: str | None = None,
    cursor: str | None = None,
    page_size: int = 20,
    target_tokens: int = 2000,
) -> dict[str, Any]:
    return _run_tool(
        "batch_analyze",
        lambda: get_service().batch_analyze(
            directory,
            recursive=recursive,
            latest_only=latest_only,
            selection_mode=selection_mode,
            cursor=cursor,
            page_size=page_size,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Persist compact hashes and type-aware summaries of artifacts referenced "
        "by a parsed run so evidence survives later cleanup."
    ),
    structured_output=True,
)
def snapshot_artifacts(
    run_id: int | str,
    max_items: int = 20,
    refresh: bool = False,
) -> dict[str, Any]:
    return _run_tool(
        "snapshot_artifacts",
        lambda: get_service().snapshot_artifacts(
            run_id,
            max_items=max_items,
            refresh=refresh,
        ),
    )


@mcp.tool(
    description=(
        "Analyze a chronological series of Robot results, reporting status change "
        "points and recurring root-cause incidents across runs."
    ),
    structured_output=True,
)
def analyze_run_series(
    directory: str,
    recursive: bool = True,
    max_files: int = 100,
    target_tokens: int = 2400,
) -> dict[str, Any]:
    return _run_tool(
        "analyze_run_series",
        lambda: get_service().analyze_run_series(
            directory,
            recursive=recursive,
            max_files=max_files,
            target_tokens=target_tokens,
        ),
    )


@mcp.tool(
    description=(
        "Inspect a referenced artifact through a type-aware adapter for PDF, "
        "ZIP, JSON, CSV/TSV, XML, or text without returning the whole file."
    ),
    structured_output=True,
)
def inspect_artifact(path: str, max_items: int = 20) -> dict[str, Any]:
    return _run_tool(
        "inspect_artifact",
        lambda: get_service().inspect_artifact(path, max_items=max_items),
    )


@mcp.tool(
    description=(
        "Two-stage result indexing. Fast mode streams only bounded run/test/error "
        "metadata; deep mode materializes the complete Robot event model."
    ),
    structured_output=True,
)
def index_result(path: str, deep: bool = False) -> dict[str, Any]:
    return _run_tool(
        "index_result",
        lambda: get_service().index_result(path, deep=deep),
    )


@mcp.tool(
    description="Get one stable root-cause incident with lineage and comparison evidence.",
    structured_output=True,
)
def get_incident(run_id: int | str, incident_id: str) -> dict[str, Any]:
    return _run_tool(
        "get_incident",
        lambda: get_service().get_view(run_id, view="incident", selector=incident_id),
    )


@mcp.tool(
    description="Get one stable semantic failure group by group_id.",
    structured_output=True,
)
def get_failure_group(run_id: int | str, group_id: str) -> dict[str, Any]:
    return _run_tool(
        "get_failure_group",
        lambda: get_service().get_view(run_id, view="failure_group", selector=group_id),
    )


@mcp.tool(
    description=(
        "List bundled and externally configured deterministic diagnostic rules, "
        "their priorities, patterns, classifications, and versions."
    ),
    structured_output=True,
)
def get_rule_catalog() -> dict[str, Any]:
    return _run_tool("get_rule_catalog", lambda: get_service().get_rule_catalog())


@mcp.tool(
    description=(
        "Compare active CHECK calls and assertions planned in Robot source with "
        "runtime execution, ineffective validation, and missing conditional checks."
    ),
    structured_output=True,
)
def analyze_source_coverage(
    run_id: int | str,
    source_path: str | None = None,
) -> dict[str, Any]:
    return _run_tool(
        "analyze_source_coverage",
        lambda: get_service().analyze_source_coverage(
            run_id,
            source_path=source_path,
        ),
    )


@mcp.tool(
    description=(
        "Return a minimal sufficient evidence pack for one incident: causal "
        "neighbors, timeline, representative failures/gaps, source validation, "
        "lineage, three-way values, artifacts, code references, and an exact next query."
    ),
    structured_output=True,
)
def get_evidence_pack(
    run_id: int | str,
    incident_id: str,
    source_path: str | None = None,
    target_tokens: int = 1800,
) -> dict[str, Any]:
    return _run_tool(
        "get_evidence_pack",
        lambda: get_service().get_evidence_pack(
            run_id,
            incident_id,
            source_path=source_path,
            target_tokens=target_tokens,
        ),
    )


@mcp.resource("rf://runs/{run_id}/summary", mime_type="application/json")
def summary_resource(run_id: str) -> dict[str, Any]:
    return get_service().get_view(run_id, view="summary")


@mcp.resource("rf://runs/{run_id}/tests/{test_id}", mime_type="application/json")
def test_resource(run_id: int | str, test_id: str) -> dict[str, Any]:
    return get_service().get_test_resource(run_id, test_id)


@mcp.resource(
    "rf://runs/{run_id}/failure-groups/{group_id}",
    mime_type="application/json",
)
def failure_group_resource(run_id: int | str, group_id: str) -> dict[str, Any]:
    return get_service().get_view(run_id, view="failure_group", selector=group_id)


@mcp.resource(
    "rf://runs/{run_id}/incidents/{incident_id}",
    mime_type="application/json",
)
def incident_resource(run_id: int | str, incident_id: str) -> dict[str, Any]:
    return get_service().get_view(run_id, view="incident", selector=incident_id)


@mcp.resource(
    "rf://runs/{run_id}/evidence-packs/{incident_id}",
    mime_type="application/json",
)
def evidence_pack_resource(run_id: int | str, incident_id: str) -> dict[str, Any]:
    return get_service().get_evidence_pack(run_id, incident_id)


@mcp.resource("rf://experiences/{experience_id}", mime_type="application/json")
def experience_resource(experience_id: str) -> dict[str, Any]:
    return get_service().store.get_experience(experience_id)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )


def main() -> None:
    configure_logging()
    mcp.run(transport="stdio")

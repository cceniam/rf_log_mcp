from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from rf_log_mcp.domain.models import (
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.errors import (
    IncompleteResultError,
    InvalidCursorError,
    InvalidJsonError,
    InvalidProjectionError,
    UnsupportedInputVersionError,
)
from rf_log_mcp.parsers.gating import (
    ensure_file_unchanged,
    file_signature,
    probe_json_input,
    probe_xml_input,
)
from rf_log_mcp.server import app
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore


def _node(
    node_id: str,
    parent_id: str | None,
    kind: str,
    sequence: int,
    *,
    status: str | None = None,
    owner_test_id: str | None = "t1",
) -> NodeRecord:
    return NodeRecord(
        id=node_id,
        parent_id=parent_id,
        owner_test_id=owner_test_id,
        kind=kind,
        name=node_id,
        longname=None,
        status=status,
        message=None,
        keyword_type=kind,
        libname=None,
        start_time=None,
        end_time=None,
        elapsed_ms=None,
        sequence=sequence,
    )


def _run(
    content_hash: str,
    *,
    iteration_count: int = 0,
    interrupted_at: int | None = None,
    interruption_level: str = "WARN",
    message_texts: list[tuple[str, str]] | None = None,
) -> NormalizedRun:
    nodes = [
        _node("run", None, "RUN", 1, owner_test_id=None),
        _node("suite", "run", "SUITE", 2, status="PASS", owner_test_id=None),
        _node("t1", "suite", "TEST", 3, status="PASS"),
        _node("loop", "t1", "FOR", 4, status="PASS"),
    ]
    messages: list[MessageRecord] = []
    for index in range(iteration_count):
        node_id = f"i{index + 1}"
        nodes.append(_node(node_id, "loop", "ITERATION", index + 5, status="PASS"))
        if interrupted_at == index:
            messages.append(
                MessageRecord(
                    id=f"interrupt-{index}",
                    parent_id=node_id,
                    owner_test_id="t1",
                    level=interruption_level,
                    message=f"{interruption_level} inside iteration",
                    timestamp=None,
                    html=False,
                    sequence=1000 + index,
                    ref_uri="",
                )
            )
    for index, (level, text) in enumerate(message_texts or []):
        messages.append(
            MessageRecord(
                id=f"m{index + 1}",
                parent_id="t1",
                owner_test_id="t1",
                level=level,
                message=text,
                timestamp=None,
                html=False,
                sequence=2000 + index,
                ref_uri="",
            )
        )
    return NormalizedRun(
        run_id=None,
        content_hash=content_hash,
        metadata=RunMetadata(
            source_path="synthetic.xml",
            source_name="synthetic.xml",
            source_format="xml",
            generator="Robot 6.1.1",
            generated=None,
            generation_time=None,
            rpa=False,
            schemaversion=4,
            input_profile="rf-output-xml",
        ),
        statistics={},
        nodes=nodes,
        messages=messages,
        errors=[],
    )


def _result_xml(test_name: str) -> str:
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        'generated="2026-01-01T00:00:00.000000" schemaversion="5">'
        f'<suite id="s1" name="suite"><test id="s1-t1" name="{test_name}">'
        '<kw name="Log" library="BuiltIn"><arg>value</arg>'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        '</kw><status status="PASS" start="2026-01-01T00:00:00.000000" '
        'elapsed="0.1"/></test><status status="PASS" '
        'start="2026-01-01T00:00:00.000000" elapsed="0.1"/></suite>'
        '<statistics><total><stat pass="1" fail="0" skip="0">All Tests</stat>'
        '</total><tag/><suite/></statistics><errors/></robot>'
    )


@pytest.mark.parametrize(
    ("iteration_count", "expected_kinds"),
    [
        (24, ["ITERATION"] * 24),
        (25, ["ITERATION_GROUP"]),
        (26, ["ITERATION_GROUP"]),
    ],
)
def test_tree_iteration_compression_boundary(
    tmp_path: Path,
    iteration_count: int,
    expected_kinds: list[str],
) -> None:
    service = RfLogService(RunStore(tmp_path / f"tree-{iteration_count}.sqlite3"))
    run_id = service.store.put_run(
        _run(f"compression-{iteration_count}", iteration_count=iteration_count)
    )

    payload = service.get_view(
        run_id,
        view="tree",
        selector="loop",
        page_size=100,
        budget=10000,
    )

    assert [item["kind"] for item in payload["items"]] == expected_kinds
    if iteration_count >= 25:
        assert payload["items"][0]["count"] == iteration_count


@pytest.mark.parametrize("interruption_level", ["WARN", "FAIL"])
def test_tree_diagnostic_iteration_splits_compression(
    tmp_path: Path,
    interruption_level: str,
) -> None:
    service = RfLogService(RunStore(tmp_path / f"split-{interruption_level}.sqlite3"))
    run_id = service.store.put_run(
        _run(
            f"split-{interruption_level}",
            iteration_count=51,
            interrupted_at=25,
            interruption_level=interruption_level,
        )
    )

    payload = service.get_view(
        run_id,
        view="tree",
        selector="loop",
        page_size=100,
        budget=10000,
    )

    assert [item["kind"] for item in payload["items"]] == [
        "ITERATION_GROUP",
        "ITERATION",
        "ITERATION_GROUP",
    ]
    assert payload["items"][1]["node_id"] == "i26"
    assert payload["items"][1]["max_descendant_level"] == interruption_level


@pytest.mark.parametrize("changed_dimension", ["selector", "run"])
def test_tree_cursor_cannot_cross_query_context(
    tmp_path: Path,
    changed_dimension: str,
) -> None:
    service = RfLogService(RunStore(tmp_path / "cursor-context.sqlite3"))
    first_run = service.store.put_run(_run("cursor-first", message_texts=[("INFO", "one")]))
    second_run = service.store.put_run(
        _run("cursor-second", message_texts=[("INFO", "two")])
    )
    first = service.get_view(
        first_run,
        view="tree",
        selector="t1",
        page_size=1,
        budget=10000,
    )
    assert first["next_cursor"]

    run_id = second_run if changed_dimension == "run" else first_run
    selector = "suite" if changed_dimension == "selector" else "t1"
    with pytest.raises(InvalidCursorError):
        service.get_view(
            run_id,
            view="tree",
            selector=selector,
            cursor=first["next_cursor"],
            budget=10000,
        )


def test_tree_rejects_unknown_projection(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "projection.sqlite3"))
    run_id = service.store.put_run(_run("projection"))

    with pytest.raises(InvalidProjectionError):
        service.get_view(run_id, view="tree", projection="everything")


def test_tree_tiny_budget_keeps_navigable_item_and_cursor(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "tiny-budget.sqlite3"))
    run_id = service.store.put_run(
        _run(
            "tiny-budget",
            message_texts=[("INFO", f"message {index}") for index in range(8)],
        )
    )

    payload = service.get_view(
        run_id,
        view="tree",
        selector="t1",
        page_size=100,
        budget=1,
    )

    assert len(payload["items"]) == 1
    assert payload["next_cursor"]
    assert payload["truncated"] is True
    assert payload["budget_truncated"] is True


@pytest.mark.parametrize("literal", ["%", "_", "\\", '"quoted"'])
def test_message_search_treats_special_characters_as_literals(
    tmp_path: Path,
    literal: str,
) -> None:
    store = RunStore(tmp_path / f"literal-{ord(literal[0])}.sqlite3")
    run_id = store.put_run(
        _run(
            f"literal-{literal}",
            message_texts=[
                ("INFO", f"target {literal} value"),
                ("INFO", "unrelated plain value"),
            ],
        )
    )
    store._fts_available = False

    items, has_more = store.search_messages(
        run_id,
        literal,
        level=None,
        limit=10,
        offset=0,
    )

    assert [item["message"] for item in items] == [f"target {literal} value"]
    assert has_more is False


def test_message_search_preserves_level_filter_and_pagination(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "search-pagination.sqlite3")
    run_id = store.put_run(
        _run(
            "search-pagination",
            message_texts=[
                ("WARN", "needle first"),
                ("INFO", "needle ignored"),
                ("WARN", "needle second"),
                ("WARN", "needle third"),
            ],
        )
    )

    first, has_more = store.search_messages(
        run_id,
        "needle",
        level="warn",
        limit=2,
        offset=0,
    )
    second, second_has_more = store.search_messages(
        run_id,
        "needle",
        level="WARN",
        limit=2,
        offset=2,
    )

    assert [item["message"] for item in first] == ["needle first", "needle second"]
    assert has_more is True
    assert [item["message"] for item in second] == ["needle third"]
    assert second_has_more is False


@pytest.mark.parametrize(
    ("generator", "schema"),
    [
        ("Robot 6.0.2", 3),
        ("Robot 6.1.1", 4),
        ("Robot 7.4.2", 5),
    ],
)
def test_xml_probe_accepts_supported_version_matrix(
    tmp_path: Path,
    generator: str,
    schema: int,
) -> None:
    path = tmp_path / f"rf-{schema}.xml"
    path.write_text(
        f'<robot generator="{generator}" schemaversion="{schema}"></robot>',
        encoding="utf-8",
    )

    probed = probe_xml_input(path)

    assert probed.generator == generator
    assert probed.schemaversion == schema
    assert probed.source_format == "xml"


@pytest.mark.parametrize(
    ("generator", "accepted"),
    [("Robot 7.1.1", False), ("Robot 7.2.0", True)],
)
def test_json_probe_enforces_real_json_support_boundary(
    tmp_path: Path,
    generator: str,
    accepted: bool,
) -> None:
    path = tmp_path / f"{generator[-5:].replace('.', '-')}.json"
    path.write_text(
        f'{{"generator":"{generator}","suite":{{}}}}',
        encoding="utf-8",
    )

    if accepted:
        assert probe_json_input(path).generator == generator
    else:
        with pytest.raises(UnsupportedInputVersionError):
            probe_json_input(path)


@pytest.mark.parametrize(
    "payload",
    [
        '["not", "an", "object"]',
        '{"generator":"Robot 7.2.0"}',
        '{"generator":"Robot 7.2.0","suite":{},"rpa":"false"}',
    ],
)
def test_json_probe_rejects_structurally_misleading_inputs(
    tmp_path: Path,
    payload: str,
) -> None:
    path = tmp_path / "invalid-shape.json"
    path.write_text(payload, encoding="utf-8")

    with pytest.raises(InvalidJsonError):
        probe_json_input(path)


def test_file_disappearance_is_reported_as_incomplete_result(tmp_path: Path) -> None:
    path = tmp_path / "disappearing.xml"
    path.write_text("<robot></robot>", encoding="utf-8")
    before = file_signature(path)
    path.unlink()

    with pytest.raises(IncompleteResultError, match="disappeared"):
        ensure_file_unchanged(path, before)


def test_path_cache_does_not_return_stale_run_when_metadata_is_unchanged(
    tmp_path: Path,
) -> None:
    path = tmp_path / "output.xml"
    first_content = _result_xml("CaseA")
    second_content = _result_xml("CaseB")
    assert len(first_content.encode()) == len(second_content.encode())
    path.write_text(first_content, encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "path-cache.sqlite3"))
    first = service.parse_result(str(path))
    original_stat = path.stat()

    path.write_text(second_content, encoding="utf-8")
    os.utime(
        path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    second = service.parse_result(str(path))
    reloaded = service.store.get_run(second["run_id"])

    assert second["cached"] is False
    assert second["run_id"] != first["run_id"]
    assert [node.name for node in reloaded.test_nodes] == ["CaseB"]


def test_parse_detects_same_metadata_content_change_after_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "changing-output.xml"
    first_content = _result_xml("CaseA")
    second_content = _result_xml("CaseB")
    assert len(first_content.encode()) == len(second_content.encode())
    path.write_text(first_content, encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "parse-change.sqlite3"))
    original_parser = app.parse_output_xml

    def parse_then_replace(probed: object) -> NormalizedRun:
        parsed = original_parser(probed)
        original_stat = path.stat()
        path.write_text(second_content, encoding="utf-8")
        os.utime(
            path,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )
        return parsed

    monkeypatch.setattr(app, "parse_output_xml", parse_then_replace)

    with pytest.raises(IncompleteResultError):
        service.parse_result(str(path))


def test_mcp_registration_contract_is_complete_and_stable() -> None:
    expected_tools = {
        "parse_result",
        "analyze_result",
        "scan_results",
        "analyze_latest",
        "get_system_status",
        "learn_from_history",
        "review_experience",
        "search_experiences",
        "recommend_experiences",
        "record_experience_feedback",
        "get_view",
        "search_messages",
        "diagnose_failures",
        "query_events",
        "compare_runs",
        "find_similar_incidents",
        "batch_analyze",
        "snapshot_artifacts",
        "analyze_run_series",
        "inspect_artifact",
        "index_result",
        "get_incident",
        "get_failure_group",
        "get_rule_catalog",
        "analyze_source_coverage",
        "get_evidence_pack",
    }
    expected_resources = {
        "rf://runs/{run_id}/summary",
        "rf://runs/{run_id}/tests/{test_id}",
        "rf://runs/{run_id}/failure-groups/{group_id}",
        "rf://runs/{run_id}/incidents/{incident_id}",
        "rf://runs/{run_id}/evidence-packs/{incident_id}",
        "rf://experiences/{experience_id}",
    }

    tools = asyncio.run(app.mcp.list_tools())
    resources = asyncio.run(app.mcp.list_resource_templates())

    assert {tool.name for tool in tools} == expected_tools
    assert {resource.uriTemplate for resource in resources} == expected_resources
    assert all(tool.outputSchema is not None for tool in tools)


def test_mcp_wrapper_returns_stable_error_without_traceback() -> None:
    payload = app.get_view(999999999, view="summary")

    assert payload == {
        "ok": False,
        "schema_version": "1.4.0",
        "input_profile": "rf-output-result",
        "error_code": "RUN_NOT_FOUND",
        "error_message": "Run '999999999' does not exist.",
    }

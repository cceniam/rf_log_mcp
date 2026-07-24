from __future__ import annotations

import json
import sqlite3

import pytest

from rf_log_mcp.domain.models import NodeRecord, NormalizedRun, RunMetadata
from rf_log_mcp.errors import (
    InvalidCursorError,
    MissingSelectorError,
    NodeNotFoundError,
    NodeOutsideTestError,
)
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore
from tests.helpers import fixture_path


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


def _iteration_run() -> NormalizedRun:
    nodes = [
        _node("run", None, "RUN", 1, owner_test_id=None),
        _node("suite", "run", "SUITE", 2, status="FAIL", owner_test_id=None),
        _node("t1", "suite", "TEST", 3, status="FAIL"),
        _node("loop", "t1", "FOR", 4, status="FAIL"),
    ]
    for index in range(61):
        status = "FAIL" if index == 30 else "PASS"
        nodes.append(_node(f"i{index + 1}", "loop", "ITERATION", index + 5, status=status))
    return NormalizedRun(
        run_id=None,
        content_hash="synthetic-iteration-run",
        metadata=RunMetadata(
            source_path="synthetic.xml",
            source_name="synthetic.xml",
            source_format="xml",
            generator="Robot 7.4.2",
            generated=None,
            generation_time=None,
            rpa=False,
            schemaversion=5,
            input_profile="rf-output-xml",
        ),
        statistics={},
        nodes=nodes,
        messages=[],
        errors=[],
    )


def test_tree_expands_from_run_and_projects_failed_descendants(
    service: RfLogService,
) -> None:
    parsed = service.parse_result(str(fixture_path("single_failure_611.xml")))
    root = service.get_view(parsed["run_id"], view="tree")
    suite_id = root["items"][0]["node_id"]
    failures = service.get_view(
        parsed["run_id"], view="tree", selector=suite_id, projection="failures"
    )

    assert root["current_node"]["kind"] == "RUN"
    assert [item["kind"] for item in root["items"]] == ["SUITE"]
    assert [item["node_id"] for item in failures["items"]] == ["s1-t2"]
    assert failures["items"][0]["failed_descendant_count"] >= 1


def test_tree_exposes_keyword_fields_and_message_nodes(service: RfLogService) -> None:
    parsed = service.parse_result(str(fixture_path("single_failure_611.xml")))
    test_tree = service.get_view(parsed["run_id"], view="tree", selector="s1-t2")
    fail_keyword = next(item for item in test_tree["items"] if item["status"] == "FAIL")
    message_tree = service.get_view(parsed["run_id"], view="tree", selector=fail_keyword["node_id"])

    assert fail_keyword["args"] == ["Expected 200 but got 503 from upstream"]
    assert message_tree["items"][0]["kind"] == "MESSAGE"
    assert message_tree["items"][0]["level"] == "FAIL"


def test_tree_normalizes_xml_and_json_consistently(service: RfLogService) -> None:
    xml = service.parse_result(str(fixture_path("single_failure_74.xml")))
    json_result = service.parse_result(str(fixture_path("single_failure_72.json")))
    xml_run = service.store.get_run(xml["run_id"])
    json_run = service.store.get_run(json_result["run_id"])

    def semantics(run: NormalizedRun) -> list[tuple[str, str, str | None]]:
        return [(node.kind, node.name, node.status) for node in run.nodes if node.kind != "RUN"]

    assert semantics(xml_run) == semantics(json_run)


def test_tree_places_runtime_errors_under_run_root(service: RfLogService) -> None:
    parsed = service.parse_result(str(fixture_path("errors_and_long_611.xml")))
    root = service.get_view(
        parsed["run_id"], view="tree", projection="all", page_size=100, budget=10000
    )
    errors = [item for item in root["items"] if item["kind"] == "ERROR"]

    assert errors
    assert errors[0]["parent_id"] == "run"


def test_tree_cursor_is_bound_to_query(service: RfLogService) -> None:
    parsed = service.parse_result(str(fixture_path("single_failure_611.xml")))
    first = service.get_view(
        parsed["run_id"], view="tree", selector="s1", projection="all", page_size=1
    )
    assert first["next_cursor"]

    with pytest.raises(InvalidCursorError):
        service.get_view(
            parsed["run_id"],
            view="tree",
            selector="s1",
            projection="failures",
            cursor=first["next_cursor"],
        )


def test_tree_compresses_passing_iterations_and_expands_group(
    service: RfLogService,
) -> None:
    run_id = service.store.put_run(_iteration_run())
    all_iterations = service.get_view(
        run_id, view="tree", selector="loop", projection="all", page_size=100
    )
    failure_iterations = service.get_view(
        run_id, view="tree", selector="loop", projection="failures", page_size=100
    )

    assert [item["kind"] for item in all_iterations["items"]] == [
        "ITERATION_GROUP",
        "ITERATION",
        "ITERATION_GROUP",
    ]
    assert all_iterations["items"][0]["count"] == 30
    assert [item["node_id"] for item in failure_iterations["items"]] == ["i31"]

    group = all_iterations["items"][0]
    expanded = service.get_view(
        run_id,
        view="tree",
        selector=group["expand_selector"],
        projection="all",
        page_size=100,
        budget=10000,
    )
    assert len(expanded["items"]) == 30
    assert all(item["kind"] == "ITERATION" for item in expanded["items"])


def test_step_window_reports_selector_errors_precisely(service: RfLogService) -> None:
    parsed = service.parse_result(str(fixture_path("single_failure_611.xml")))
    with pytest.raises(MissingSelectorError):
        service.get_view(parsed["run_id"], view="step_window")
    with pytest.raises(NodeNotFoundError):
        service.get_view(parsed["run_id"], view="step_window", selector="missing")
    with pytest.raises(NodeOutsideTestError):
        service.get_view(parsed["run_id"], view="step_window", selector="s1")


def test_store_uses_normalized_tables_without_payload_json(tmp_path) -> None:
    db_path = tmp_path / "normalized.sqlite3"
    first_service = RfLogService(RunStore(db_path))
    parsed = first_service.parse_result(str(fixture_path("single_failure_611.xml")))

    with sqlite3.connect(db_path) as connection:
        run_columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
        node_count = connection.execute(
            "SELECT COUNT(*) FROM nodes WHERE run_id = ?", (parsed["run_id"],)
        ).fetchone()[0]
    assert "payload_json" not in run_columns
    assert node_count > 0

    reloaded = RfLogService(RunStore(db_path)).get_view(parsed["run_id"], view="tree")
    assert reloaded["current_node"]["kind"] == "RUN"


def test_store_migrates_payload_schema(tmp_path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    run = _iteration_run()
    payload = run.to_dict()
    payload["nodes"] = [node for node in payload["nodes"] if node["id"] != "run"]
    for node in payload["nodes"]:
        if node["id"] == "suite":
            node["parent_id"] = None
    for node in payload["nodes"]:
        for field in (
            "args",
            "assign",
            "flavor",
            "variables",
            "values",
            "condition",
            "patterns",
            "pattern_type",
            "variable_name",
            "variable_value",
            "scope",
            "separator",
        ):
            node.pop(field, None)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL UNIQUE,
                input_profile TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_name TEXT NOT NULL,
                source_format TEXT NOT NULL,
                generator TEXT NOT NULL,
                generated TEXT,
                schemaversion INTEGER,
                payload_json TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runs (
                id, content_hash, input_profile, source_path, source_name,
                source_format, generator, generated, schemaversion, payload_json
            ) VALUES (7, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.content_hash,
                run.metadata.input_profile,
                run.metadata.source_path,
                run.metadata.source_name,
                run.metadata.source_format,
                run.metadata.generator,
                run.metadata.generated,
                run.metadata.schemaversion,
                json.dumps(payload),
            ),
        )

    migrated = RunStore(db_path).get_run(7)
    assert migrated.content_hash == run.content_hash
    assert len(migrated.nodes) == len(run.nodes)
    assert migrated.nodes[0].kind == "RUN"
    with sqlite3.connect(db_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
    assert "payload_json" not in columns


def test_store_recovers_interrupted_payload_migration(tmp_path) -> None:
    db_path = tmp_path / "interrupted.sqlite3"
    run = _iteration_run()
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE runs_payload_v1 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL UNIQUE,
                input_profile TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_name TEXT NOT NULL,
                source_format TEXT NOT NULL,
                generator TEXT NOT NULL,
                generated TEXT,
                schemaversion INTEGER,
                payload_json TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runs_payload_v1 (
                id, content_hash, input_profile, source_path, source_name,
                source_format, generator, generated, schemaversion, payload_json
            ) VALUES (7, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.content_hash,
                run.metadata.input_profile,
                run.metadata.source_path,
                run.metadata.source_name,
                run.metadata.source_format,
                run.metadata.generator,
                run.metadata.generated,
                run.metadata.schemaversion,
                json.dumps(run.to_dict()),
            ),
        )
        RunStore._create_schema(connection)
        connection.execute(
            """
            INSERT INTO messages (
                run_id, message_id, level, message, html, sequence, ref_uri
            ) VALUES (7, 'orphan', 'INFO', 'partial migration', 0, 1, 'rf://orphan')
            """
        )

    store = RunStore(db_path)

    assert store.get_run(7).content_hash == run.content_hash
    with sqlite3.connect(db_path) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        message_count = connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    assert "runs_payload_v1" not in tables
    assert message_count == 0


def test_store_adds_html_to_existing_normalized_messages_table(tmp_path) -> None:
    db_path = tmp_path / "normalized-without-html.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE messages (
                run_id INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                owner_test_id TEXT,
                node_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, message_id)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO messages (
                run_id, message_id, level, message, sequence, ref_uri
            ) VALUES (1, 'message-1', 'INFO', 'legacy message', 1, 'rfstream://message/1')
            """
        )

    RunStore(db_path)

    with sqlite3.connect(db_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        html = connection.execute(
            "SELECT html FROM messages WHERE message_id = 'message-1'"
        ).fetchone()[0]
    assert "html" in columns
    assert html == 0


def test_failed_rebuild_rolls_back_complete_existing_run(tmp_path) -> None:
    db_path = tmp_path / "atomic.sqlite3"
    store = RunStore(db_path)
    original = _iteration_run()
    run_id = store.put_run(original)
    broken = _iteration_run()
    broken.nodes.append(broken.nodes[-1])

    with pytest.raises(sqlite3.IntegrityError):
        store.put_run(broken, replace_existing=True)

    reloaded = RunStore(db_path).get_run(run_id)
    assert len(reloaded.nodes) == len(original.nodes)

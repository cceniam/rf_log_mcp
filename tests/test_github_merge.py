from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from rf_log_mcp.domain.models import (
    ErrorRecord,
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.errors import IncompatibleDatabaseError, InvalidCursorError
from rf_log_mcp.errors import (
    IncompleteResultError,
    MissingSelectorError,
    NodeNotFoundError,
    NodeOutsideTestError,
)
from rf_log_mcp.parsers.gating import (
    ensure_file_unchanged,
    file_signature,
    probe_json_input,
    probe_xml_input,
)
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
    **details: object,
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
        **details,
    )


def _iteration_run(content_hash: str = "github-merge-run") -> NormalizedRun:
    nodes = [
        _node("run", None, "RUN", 1, owner_test_id=None),
        _node("suite", "run", "SUITE", 2, status="FAIL", owner_test_id=None),
        _node("t1", "suite", "TEST", 3, status="FAIL"),
        _node(
            "loop",
            "t1",
            "FOR",
            4,
            status="FAIL",
            variables=["${item}"],
            values=["@{items}"],
            phase="BODY",
            source="suite.robot",
            line=12,
        ),
    ]
    for index in range(61):
        status = "FAIL" if index == 30 else "PASS"
        nodes.append(
            _node(
                f"i{index + 1}",
                "loop",
                "ITERATION",
                index + 5,
                status=status,
                variables=["${item}"],
                values=[str(index)],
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
        messages=[
            MessageRecord(
                id="m1",
                parent_id="i31",
                owner_test_id="t1",
                level="FAIL",
                message="iteration failed",
                timestamp=None,
                html=True,
                sequence=100,
                ref_uri="",
            )
        ],
        errors=[
            ErrorRecord(
                id="e1",
                parent_id="run",
                level="ERROR",
                message="runtime error",
                timestamp=None,
                sequence=101,
                ref_uri="",
            )
        ],
    )


def test_tree_projects_compresses_and_preserves_diagnostic_fields(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "tree.sqlite3"))
    run_id = service.store.put_run(_iteration_run())

    root = service.get_view(run_id, view="tree", page_size=100, budget=10000)
    loop = service.get_view(
        run_id, view="tree", selector="loop", projection="all", page_size=100, budget=10000
    )
    failures = service.get_view(
        run_id,
        view="tree",
        selector="loop",
        projection="failures",
        page_size=100,
        budget=10000,
    )

    assert root["current_node"]["kind"] == "RUN"
    assert {item["kind"] for item in root["items"]} == {"SUITE", "ERROR"}
    assert [item["kind"] for item in loop["items"]] == [
        "ITERATION_GROUP",
        "ITERATION",
        "ITERATION_GROUP",
    ]
    assert [item["node_id"] for item in failures["items"]] == ["i31"]
    assert "source" not in service.get_view(
        run_id, view="tree", selector="loop"
    )["current_node"]
    expanded = service.get_view(
        run_id,
        view="tree",
        selector=loop["items"][0]["expand_selector"],
        page_size=100,
        budget=10000,
    )
    assert len(expanded["items"]) == 30


def test_tree_cursor_is_bound_to_selector_and_projection(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "cursor.sqlite3"))
    run_id = service.store.put_run(_iteration_run())
    first = service.get_view(
        run_id, view="tree", selector="loop", projection="all", page_size=1
    )
    assert first["next_cursor"]
    with pytest.raises(InvalidCursorError):
        service.get_view(
            run_id,
            view="tree",
            selector="loop",
            projection="failures",
            cursor=first["next_cursor"],
        )


def test_lightweight_views_do_not_materialize_analysis_context(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "lazy-context.sqlite3"))
    run_id = service.store.put_run(_iteration_run())

    service.get_view(run_id, view="summary", budget=10000)
    service.get_view(run_id, view="tree", budget=10000)
    service.get_view(run_id, view="failure_path", selector="t1", budget=10000)
    service.get_view(run_id, view="step_window", selector="loop", budget=10000)
    assert service._contexts == {}

    service.get_view(run_id, view="failure_evidence", budget=10000)
    assert list(service._contexts) == [run_id]


def test_normalized_indexes_and_failed_rebuild_are_atomic(tmp_path: Path) -> None:
    db_path = tmp_path / "atomic.sqlite3"
    store = RunStore(db_path)
    original = _iteration_run()
    run_id = store.put_run(original)

    with sqlite3.connect(db_path) as connection:
        complete = connection.execute(
            "SELECT complete FROM runs WHERE id = ?", (run_id,)
        ).fetchone()[0]
        node_count = connection.execute(
            "SELECT COUNT(*) FROM nodes WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        error_count = connection.execute(
            "SELECT COUNT(*) FROM errors WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        html = connection.execute(
            "SELECT html FROM messages WHERE run_id = ? AND message_id = 'm1'", (run_id,)
        ).fetchone()[0]
        root_json = connection.execute(
            "SELECT details_json, diagnostics_json FROM nodes "
            "WHERE run_id = ? AND node_id = 'run'",
            (run_id,),
        ).fetchone()
        loop_json = connection.execute(
            "SELECT details_json, diagnostics_json FROM nodes "
            "WHERE run_id = ? AND node_id = 'loop'",
            (run_id,),
        ).fetchone()
        run_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(runs)")
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert (complete, node_count, error_count, html) == (1, len(original.nodes), 1, 1)
    assert tuple(root_json) == ("{}", "{}")
    assert '"variables"' in loop_json[0]
    assert '"assign"' not in loop_json[0]
    assert '"source"' in loop_json[1]
    assert '"handled_failure"' not in loop_json[1]
    assert "payload_json" not in run_columns
    assert "tests" not in tables

    broken = _iteration_run()
    broken.nodes.append(broken.nodes[-1])
    with pytest.raises(sqlite3.IntegrityError):
        store.put_run(broken, replace_existing=True)

    reloaded = RunStore(db_path).get_run(run_id)
    assert len(reloaded.nodes) == len(original.nodes)
    reloaded_loop = next(node for node in reloaded.nodes if node.id == "loop")
    assert reloaded_loop.variables == ["${item}"]
    assert reloaded_loop.source == "suite.robot"
    assert reloaded_loop.line == 12
    with sqlite3.connect(db_path) as connection:
        assert connection.execute(
            "SELECT complete FROM runs WHERE id = ?", (run_id,)
        ).fetchone()[0] == 1


def test_payload_only_database_is_rejected_with_rebuild_guidance(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-payload.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY,
                input_profile TEXT NOT NULL,
                source_path TEXT NOT NULL,
                generator TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )

    with pytest.raises(IncompatibleDatabaseError, match="rebuild"):
        RunStore(db_path)
    with sqlite3.connect(db_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
            if not row[0].startswith("sqlite_")
        }
    assert tables == {"runs"}


def test_github_normalized_database_without_payload_json_is_readable(tmp_path: Path) -> None:
    db_path = tmp_path / "github-normalized.sqlite3"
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
                generation_time TEXT,
                rpa INTEGER,
                schemaversion INTEGER,
                statistics_json TEXT NOT NULL,
                node_count INTEGER NOT NULL,
                message_count INTEGER NOT NULL,
                error_count INTEGER NOT NULL,
                complete INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        connection.executescript(
            """
            CREATE TABLE nodes (
                run_id INTEGER NOT NULL,
                node_id TEXT NOT NULL,
                parent_id TEXT,
                owner_test_id TEXT,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                longname TEXT,
                status TEXT,
                message TEXT,
                keyword_type TEXT,
                libname TEXT,
                start_time TEXT,
                end_time TEXT,
                elapsed_ms REAL,
                tags_json TEXT NOT NULL,
                details_json TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, node_id)
            );
            CREATE TABLE messages (
                run_id INTEGER NOT NULL,
                message_id TEXT NOT NULL,
                owner_test_id TEXT,
                node_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT,
                html INTEGER NOT NULL,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, message_id)
            );
            CREATE TABLE errors (
                run_id INTEGER NOT NULL,
                error_id TEXT NOT NULL,
                parent_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, error_id)
            );
            """
        )
        connection.execute(
            """
            INSERT INTO runs (
                id, content_hash, input_profile, source_path, source_name,
                source_format, generator, generated, generation_time, rpa,
                schemaversion, statistics_json, node_count, message_count,
                error_count, complete
            ) VALUES (
                7, 'github-db', 'rf-output-xml', 'old.xml', 'old.xml',
                'xml', 'Robot 7.4.2', NULL, NULL, 0,
                5, '{}', 0, 0, 0, 1
            )
            """
        )

    service = RfLogService(RunStore(db_path))
    tree = service.get_view(7, view="tree", budget=10000)
    assert tree["current_node"]["kind"] == "RUN"
    with sqlite3.connect(db_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert "payload_json" not in columns
    assert "tests" not in tables


def test_incomplete_inputs_and_changed_files_are_reported_precisely(
    tmp_path: Path,
) -> None:
    broken_xml = tmp_path / "broken.xml"
    broken_json = tmp_path / "broken.json"
    changing = tmp_path / "changing.xml"
    broken_xml.write_text(
        '<robot generator="Robot 6.1.1" schemaversion="4"><suite>',
        encoding="utf-8",
    )
    broken_json.write_text('{"generator": "Robot 7.2.2"', encoding="utf-8")
    changing.write_text("<robot></robot>", encoding="utf-8")
    before = file_signature(changing)
    changing.write_text("<robot><errors/></robot>", encoding="utf-8")

    with pytest.raises(IncompleteResultError):
        probe_xml_input(broken_xml)
    with pytest.raises(IncompleteResultError):
        probe_json_input(broken_json)
    with pytest.raises(IncompleteResultError):
        ensure_file_unchanged(changing, before)


def test_step_window_reports_selector_errors_precisely(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "selectors.sqlite3"))
    run_id = service.store.put_run(_iteration_run())

    with pytest.raises(MissingSelectorError):
        service.get_view(run_id, view="step_window")
    with pytest.raises(NodeNotFoundError):
        service.get_view(run_id, view="step_window", selector="missing")
    with pytest.raises(NodeOutsideTestError):
        service.get_view(run_id, view="step_window", selector="suite")

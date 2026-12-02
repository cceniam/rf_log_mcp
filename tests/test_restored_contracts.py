from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from rf_log_mcp.server import app
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore


def _lifecycle_xml() -> str:
    return (
        '<robot generator="Robot 7.4.2" schemaversion="5">'
        '<suite id="s1" name="Lifecycle">'
        '<kw name="Suite Setup Action" owner="Custom" type="SETUP">'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        "</kw>"
        '<test id="s1-t1" name="Case">'
        '<kw name="Test Setup Action" owner="Custom" type="SETUP">'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        "</kw>"
        '<kw name="Body Action" owner="Custom">'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        "</kw>"
        '<kw name="Test Teardown Action" owner="Custom" type="TEARDOWN">'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        "</kw>"
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.3"/>'
        "</test>"
        '<kw name="Suite Teardown Action" owner="Custom" type="TEARDOWN">'
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.1"/>'
        "</kw>"
        '<status status="PASS" start="2026-01-01T00:00:00.000000" elapsed="0.5"/>'
        "</suite>"
        "<statistics><total>"
        '<stat pass="1" fail="0" skip="0">All Tests</stat>'
        "</total><tag/><suite/></statistics><errors/></robot>"
    )


def _single_failure_json() -> str:
    return json.dumps(
        {
            "generator": "Robot 7.4.2",
            "generated": "2026-01-01T00:00:00",
            "rpa": False,
            "suite": {
                "id": "s1",
                "name": "JSON Suite",
                "tests": [
                    {
                        "id": "s1-t1",
                        "name": "JSON Failure",
                        "body": [
                            {
                                "name": "Fail",
                                "owner": "BuiltIn",
                                "args": ["expected failure"],
                                "body": [
                                    {
                                        "type": "MESSAGE",
                                        "message": "expected failure",
                                        "level": "FAIL",
                                        "timestamp": "2026-01-01T00:00:00",
                                    }
                                ],
                                "status": "FAIL",
                                "message": "expected failure",
                                "elapsed_time": 0.0,
                                "start_time": "2026-01-01T00:00:00",
                            }
                        ],
                        "status": "FAIL",
                        "message": "expected failure",
                        "elapsed_time": 0.0,
                        "start_time": "2026-01-01T00:00:00",
                    }
                ],
                "status": "FAIL",
                "elapsed_time": 0.0,
                "start_time": "2026-01-01T00:00:00",
            },
            "statistics": {
                "total": {"label": "All Tests", "pass": 0, "fail": 1, "skip": 0},
                "suites": [
                    {
                        "label": "JSON Suite",
                        "name": "JSON Suite",
                        "id": "s1",
                        "pass": 0,
                        "fail": 1,
                        "skip": 0,
                    }
                ],
                "tags": [],
            },
            "errors": [],
        }
    )


def test_lifecycle_nodes_keep_robot_types_and_tree_hierarchy(tmp_path: Path) -> None:
    result_path = tmp_path / "lifecycle.xml"
    result_path.write_text(_lifecycle_xml(), encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "lifecycle.sqlite3"))
    try:
        parsed = service.parse_result(str(result_path))
        run = service.store.get_run(parsed["run_id"])
        by_name = {node.name: node for node in run.nodes}

        expected = {
            "Suite Setup Action": ("SETUP", "SETUP", "s1"),
            "Test Setup Action": ("SETUP", "SETUP", "s1-t1"),
            "Body Action": ("KEYWORD", "BODY", "s1-t1"),
            "Test Teardown Action": ("TEARDOWN", "TEARDOWN", "s1-t1"),
            "Suite Teardown Action": ("TEARDOWN", "TEARDOWN", "s1"),
        }
        for name, (kind, phase, parent_id) in expected.items():
            node = by_name[name]
            assert (node.kind, node.phase, node.parent_id) == (kind, phase, parent_id)

        suite_tree = service.get_view(
            parsed["run_id"], view="tree", selector="s1", page_size=20, budget=10_000
        )
        test_tree = service.get_view(
            parsed["run_id"], view="tree", selector="s1-t1", page_size=20, budget=10_000
        )
        assert [(item["name"], item["kind"]) for item in suite_tree["items"]] == [
            ("Suite Setup Action", "SETUP"),
            ("Case", "TEST"),
            ("Suite Teardown Action", "TEARDOWN"),
        ]
        assert [(item["name"], item["kind"]) for item in test_tree["items"]] == [
            ("Test Setup Action", "SETUP"),
            ("Body Action", "KEYWORD"),
            ("Test Teardown Action", "TEARDOWN"),
        ]
    finally:
        service.close()


def test_mcp_tools_and_summary_resource_work_for_xml_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml_path = tmp_path / "output.xml"
    json_path = tmp_path / "output.json"
    xml_path.write_text(_lifecycle_xml(), encoding="utf-8")
    json_path.write_text(_single_failure_json(), encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "mcp.sqlite3"))
    monkeypatch.setattr(app, "SERVICE", service)

    async def exercise() -> None:
        for path, source_format in ((xml_path, "xml"), (json_path, "json")):
            _, parsed = await app.mcp.call_tool("parse_result", {"path": str(path)})
            assert parsed["ok"] is True
            assert parsed["source_format"] == source_format

            _, summary = await app.mcp.call_tool(
                "get_view", {"run_id": parsed["run_id"], "view": "summary"}
            )
            _, tree = await app.mcp.call_tool(
                "get_view", {"run_id": parsed["run_id"], "view": "tree"}
            )
            resource = await app.mcp.read_resource(f"rf://runs/{parsed['run_id']}/summary")

            assert summary["ok"] is True
            assert tree["ok"] is True
            assert tree["current_node"]["kind"] == "RUN"
            assert json.loads(resource[0].content)["run_id"] == parsed["run_id"]

    try:
        asyncio.run(exercise())
    finally:
        service.close()


def test_logging_uses_stderr_without_polluting_mcp_stdout(tmp_path: Path) -> None:
    command = (
        "from rf_log_mcp.server.app import configure_logging; "
        "import logging; "
        "configure_logging(); "
        "logging.getLogger('rf_log_mcp').info('stderr contract')"
    )
    environment = os.environ.copy()
    environment["RF_LOG_MCP_DB"] = str(tmp_path / "logging.sqlite3")
    completed = subprocess.run(
        [sys.executable, "-c", command],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stdout == ""
    assert "stderr contract" in completed.stderr


def _foreign_key_signature(connection: sqlite3.Connection, table: str) -> set[tuple[str, ...]]:
    return {
        (row[2], row[3], row[4], row[6])
        for row in connection.execute(f"PRAGMA foreign_key_list({table})")
    }


def test_new_database_adds_run_foreign_keys_and_message_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "new.sqlite3"
    store = RunStore(db_path)
    store.close()

    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        for table in ("messages", "view_cache", "artifact_snapshots", "analysis_cache"):
            assert _foreign_key_signature(connection, table) == {
                ("runs", "run_id", "id", "CASCADE")
            }

        index_names = {row[1] for row in connection.execute("PRAGMA index_list(messages)")}
        assert {"idx_messages_parent", "idx_messages_test"} <= index_names

        orphan_inserts = (
            "INSERT INTO messages(run_id, message_id, level, message, html, sequence, ref_uri) "
            "VALUES (999, 'm1', 'INFO', 'orphan', 0, 1, 'rf://orphan')",
            "INSERT INTO view_cache(run_id, view_name, selector, budget, payload_json) "
            "VALUES (999, 'summary', '', 1200, '{}')",
            "INSERT INTO artifact_snapshots(run_id, path, captured_utc, payload_json) "
            "VALUES (999, 'artifact', '2026-01-01T00:00:00Z', '{}')",
            "INSERT INTO analysis_cache(run_id, cache_key, analyzer_version, payload_json) "
            "VALUES (999, 'key', '1', '{}')",
        )
        for statement in orphan_inserts:
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(statement)


def test_existing_normalized_database_only_gains_safe_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "existing.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY,
                content_hash TEXT NOT NULL UNIQUE,
                statistics_json TEXT NOT NULL,
                node_count INTEGER NOT NULL,
                message_count INTEGER NOT NULL,
                error_count INTEGER NOT NULL,
                complete INTEGER NOT NULL
            );
            CREATE TABLE nodes (
                run_id INTEGER NOT NULL,
                node_id TEXT NOT NULL,
                parent_id TEXT,
                owner_test_id TEXT,
                sequence INTEGER NOT NULL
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
                ref_uri TEXT NOT NULL
            );
            CREATE TABLE errors (run_id INTEGER NOT NULL, error_id TEXT NOT NULL);
            CREATE TABLE view_cache (
                run_id INTEGER NOT NULL,
                view_name TEXT NOT NULL,
                selector TEXT NOT NULL,
                budget INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE artifact_snapshots (
                run_id INTEGER NOT NULL,
                path TEXT NOT NULL,
                captured_utc TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE analysis_cache (
                run_id INTEGER NOT NULL,
                cache_key TEXT NOT NULL,
                analyzer_version TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            """
        )

    store = RunStore(db_path)
    store.close()

    with sqlite3.connect(db_path) as connection:
        for table in ("messages", "view_cache", "artifact_snapshots", "analysis_cache"):
            assert _foreign_key_signature(connection, table) == set()
        index_names = {row[1] for row in connection.execute("PRAGMA index_list(messages)")}
        assert {"idx_messages_parent", "idx_messages_test"} <= index_names

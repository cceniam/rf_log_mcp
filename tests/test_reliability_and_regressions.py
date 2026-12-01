from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO
from xml.etree.ElementTree import Element

import pytest

from rf_log_mcp import scanner
from rf_log_mcp.advanced_analysis import inspect_artifact, snapshot_artifact
from rf_log_mcp.domain.models import NodeRecord, NormalizedRun, RunMetadata
from rf_log_mcp.errors import (
    FailureGroupNotFoundError,
    IncidentNotFoundError,
    InvalidRuleConfigError,
    MissingSelectorError,
)
from rf_log_mcp.parsers.gating import ProbedInput
from rf_log_mcp.rule_engine import load_rule_engine
from rf_log_mcp.server import app
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore
from rf_log_mcp.views import build_tree


def _result_xml(
    *,
    tests: list[tuple[str, str]] | None = None,
    generated: str = "2026-01-01T00:00:00.000000",
) -> str:
    items = tests or [("test-1", "left != right")]
    test_chunks: list[str] = []
    for index, (name, message) in enumerate(items, start=1):
        test_chunks.append(
            f'<test id="s1-t{index}" name="{name}">'
            '<kw name="Should Be Equal As Strings" library="BuiltIn">'
            "<arg>left</arg><arg>right</arg>"
            f'<msg time="{generated}" level="FAIL">{message}</msg>'
            f'<status status="FAIL" start="{generated}" elapsed="0.1">{message}</status>'
            "</kw>"
            f'<status status="FAIL" start="{generated}" elapsed="0.1">{message}</status>'
            "</test>"
        )
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        f'generated="{generated}" schemaversion="5">'
        f'<suite id="s1" name="suite">{"".join(test_chunks)}'
        f'<status status="FAIL" start="{generated}" elapsed="0.1"/>'
        "</suite><statistics><total>"
        f'<stat pass="0" fail="{len(items)}" skip="0">All Tests</stat>'
        "</total><tag/><suite/></statistics><errors/></robot>"
    )


def _synthetic_run(content_hash: str) -> NormalizedRun:
    return NormalizedRun(
        run_id=None,
        content_hash=content_hash,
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
        nodes=[
            NodeRecord(
                id="run",
                parent_id=None,
                owner_test_id=None,
                kind="RUN",
                name="synthetic.xml",
                longname="synthetic.xml",
                status=None,
                message=None,
                keyword_type=None,
                libname=None,
                start_time=None,
                end_time=None,
                elapsed_ms=None,
                sequence=1,
            ),
            NodeRecord(
                id="s1",
                parent_id="run",
                owner_test_id=None,
                kind="SUITE",
                name="suite",
                longname="suite",
                status="PASS",
                message=None,
                keyword_type="SUITE",
                libname=None,
                start_time=None,
                end_time=None,
                elapsed_ms=None,
                sequence=2,
            ),
        ],
        messages=[],
        errors=[],
    )


def test_sqlite_wal_recovery_from_incomplete_run_and_concurrent_put(tmp_path: Path) -> None:
    db_path = tmp_path / "wal.sqlite3"
    store = RunStore(db_path)
    with sqlite3.connect(db_path) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(journal_mode).lower() == "wal"

    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO runs (
                content_hash, input_profile, source_path, source_name,
                source_format, generator, statistics_json, complete
            ) VALUES ('interrupted-hash', 'rf-output-xml', 'a.xml', 'a.xml',
                      'xml', 'Robot 7.4.2', '{}', 0)
            """
        )

    recovered_id = store.put_run(_synthetic_run("interrupted-hash"))
    assert store.get_run(recovered_id).content_hash == "interrupted-hash"

    def worker(_: int) -> int:
        return store.put_run(_synthetic_run("concurrent-hash"))

    with ThreadPoolExecutor(max_workers=6) as pool:
        run_ids = list(pool.map(worker, range(12)))
    assert len(set(run_ids)) == 1


def test_review_experience_allows_rapid_same_second_transitions(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "rapid-review.sqlite3")
    experience, created = store.upsert_experience_candidate(
        experience_id="exp_rapid001",
        scope="module:demo",
        fingerprint="fp-rapid",
        title="Rapid transition test",
        classification="assertion",
        family="assertion",
        fields=["field_a"],
        evidence=[
            {
                "run_id": 1,
                "incident_id": "inc_1",
                "evidence_uri": "rf://runs/1/incidents/inc_1",
                "source_path": "a.xml",
                "occurrence_count": 1,
            },
            {
                "run_id": 2,
                "incident_id": "inc_2",
                "evidence_uri": "rf://runs/2/incidents/inc_2",
                "source_path": "b.xml",
                "occurrence_count": 1,
            },
        ],
    )
    assert created is True
    exp_id = experience["experience_id"]
    store.review_experience(
        exp_id,
        decision="confirmed",
        root_cause="rc",
        resolution="res",
        verification="ver",
    )
    store.review_experience(exp_id, decision="needs_review", note="recheck")
    reconfirmed = store.review_experience(exp_id, decision="confirmed", note="reconfirmed")
    assert reconfirmed["status"] == "confirmed"


def test_recommend_experiences_filters_scope_before_limit(tmp_path: Path) -> None:
    module_dir = tmp_path / "target_mod"
    module_dir.mkdir()
    result_path = module_dir / "output.xml"
    result_path.write_text(_result_xml(), encoding="utf-8")

    store = RunStore(tmp_path / "scope-limit.sqlite3")
    service = RfLogService(store)
    analysis = service.analyze_result(str(result_path), artifact_mode="none")
    incident = analysis["incidents"][0]

    for index in range(105):
        exp_id = f"exp_other_{index:03d}"
        store.upsert_experience_candidate(
            experience_id=exp_id,
            scope=f"module:other_{index:03d}",
            fingerprint=f"fp-other-{index}",
            title=f"Other {index}",
            classification="assertion",
            family="assertion",
            fields=[],
            evidence=[],
        )
        store.review_experience(
            exp_id,
            decision="confirmed",
            root_cause="other rc",
            resolution="other res",
            verification="other ver",
        )
        store.record_experience_feedback(exp_id, outcome="success", feedback_key="ok-1")

    store.upsert_experience_candidate(
        experience_id="exp_target_match",
        scope="module:target_mod",
        fingerprint=incident["fingerprint"],
        title=incident["title"],
        classification=incident["classification"],
        family=incident.get("family"),
        fields=incident.get("fields") or [],
        evidence=[],
    )
    store.review_experience(
        "exp_target_match",
        decision="confirmed",
        root_cause="target rc",
        resolution="target res",
        verification="target ver",
    )

    recommended = service.recommend_experiences(analysis["run_id"], incident["incident_id"])
    assert [item["experience_id"] for item in recommended["recommendations"]] == [
        "exp_target_match"
    ]


def test_get_view_incident_and_failure_group_errors_are_precise(tmp_path: Path) -> None:
    result_path = tmp_path / "output.xml"
    result_path.write_text(_result_xml(), encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "errors.sqlite3"))
    run_id = service.parse_result(str(result_path))["run_id"]

    with pytest.raises(MissingSelectorError):
        service.get_view(run_id, view="incident")
    with pytest.raises(MissingSelectorError):
        service.get_view(run_id, view="failure_group")
    with pytest.raises(IncidentNotFoundError):
        service.get_view(run_id, view="incident", selector="inc_missing")
    with pytest.raises(FailureGroupNotFoundError):
        service.get_view(run_id, view="failure_group", selector="fg_missing")


def test_triage_budget_compaction_preserves_test_count_and_updates_section_counts(
    tmp_path: Path,
) -> None:
    tests = [(f"case-{index}", f"error {index}: alpha != beta") for index in range(1, 15)]
    result_path = tmp_path / "output.xml"
    result_path.write_text(_result_xml(tests=tests), encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "triage-budget.sqlite3"))

    payload = service.analyze_result(
        str(result_path),
        mode="triage",
        target_tokens=400,
    )
    assert payload["incidents"]
    assert all(item["test_count"] >= 1 for item in payload["incidents"])
    assert payload["section_counts"]["incidents"]["returned"] == len(payload["incidents"])
    assert payload["section_counts"]["artifacts"]["returned"] == len(payload["artifacts"])
    assert payload["section_counts"]["source_references"]["returned"] == len(
        payload["source_references"]
    )
    assert payload["section_counts"]["timeline_events"]["returned"] == len(
        payload["timeline"].get("events", [])
    )


def test_xml_without_source_attribute_hits_cache_without_reparsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result_path = tmp_path / "output.xml"
    result_path.write_text(_result_xml(), encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "xml-cache.sqlite3"))

    first = service.parse_result(str(result_path))
    assert first["cached"] is False

    parse_calls = 0
    original = app.parse_output_xml

    def counted_parse(probed: object) -> NormalizedRun:
        nonlocal parse_calls
        parse_calls += 1
        return original(probed)

    monkeypatch.setattr(app, "parse_output_xml", counted_parse)
    service._path_cache.clear()
    second = service.parse_result(str(result_path))
    assert second["cached"] is True
    assert parse_calls == 0


def test_inspect_and_snapshot_artifact_handle_bad_zip_and_size_limits(tmp_path: Path) -> None:
    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(b"not a zip archive")
    zip_result = inspect_artifact(str(bad_zip))
    assert zip_result["exists"] is True
    assert "error" in zip_result

    large_json = tmp_path / "big.json"
    large_json.write_text(json.dumps({"items": list(range(100))}), encoding="utf-8")
    json_result = inspect_artifact(str(large_json), max_parse_bytes=20)
    assert json_result["summary"]["skipped_reason"] == "file_too_large"

    large_log = tmp_path / "big.log"
    large_log.write_text("line\n" * 50, encoding="utf-8")
    log_result = inspect_artifact(str(large_log), max_parse_bytes=20)
    assert log_result["summary"]["truncated_file"] is True
    assert len(log_result["summary"]["preview"]) <= 2000

    snap = snapshot_artifact(str(large_log), max_hash_bytes=10)
    assert "sha256" not in snap
    assert snap["hash_skipped_reason"] == "file_too_large"


def test_rule_engine_tracks_env_and_file_changes_and_rejects_bad_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules_file = tmp_path / "custom-rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "version": "1.0",
                "rules": [
                    {
                        "id": "custom.first",
                        "priority": 200,
                        "patterns": ["needle_one"],
                        "classification": "custom_cls",
                        "title": "First",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RF_LOG_MCP_RULES", str(rules_file))
    engine_v1 = load_rule_engine()
    assert engine_v1.classify("hit needle_one")["rule_id"] == "custom.first"

    rules_file.write_text(
        json.dumps(
            {
                "version": "2.0",
                "rules": [
                    {
                        "id": "custom.second",
                        "priority": 200,
                        "patterns": ["needle_two_longer"],
                        "classification": "custom_cls",
                        "title": "Second",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    engine_v2 = load_rule_engine()
    assert engine_v2.classify("hit needle_two_longer")["rule_id"] == "custom.second"

    bad_rules = tmp_path / "bad-rules.json"
    bad_rules.write_text(
        json.dumps(
            {
                "version": "bad",
                "rules": [
                    {
                        "id": "broken.regex",
                        "patterns": ["[unclosed"],
                        "classification": "broken",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("RF_LOG_MCP_RULES", str(bad_rules))
    with pytest.raises(InvalidRuleConfigError):
        load_rule_engine()

    mcp_error = app.get_rule_catalog()
    assert mcp_error["ok"] is False
    assert mcp_error["error_code"] == "INVALID_RULE_CONFIG"


def test_tree_handles_deep_nesting_without_recursion_error() -> None:
    depth = 1200
    nodes: list[NodeRecord] = [
        NodeRecord(
            id="run",
            parent_id=None,
            owner_test_id=None,
            kind="RUN",
            name="deep.xml",
            longname="deep.xml",
            status=None,
            message=None,
            keyword_type=None,
            libname=None,
            start_time=None,
            end_time=None,
            elapsed_ms=None,
            sequence=1,
        )
    ]
    parent_id = "run"
    for index in range(1, depth + 1):
        node_id = f"n{index}"
        status = "FAIL" if index == depth else "PASS"
        nodes.append(
            NodeRecord(
                id=node_id,
                parent_id=parent_id,
                owner_test_id="n1",
                kind="KEYWORD" if index > 1 else "TEST",
                name=node_id,
                longname=node_id,
                status=status,
                message=None,
                keyword_type="KEYWORD",
                libname=None,
                start_time=None,
                end_time=None,
                elapsed_ms=None,
                sequence=index + 1,
            )
        )
        parent_id = node_id
    run = NormalizedRun(
        run_id=1,
        content_hash="deep-hash",
        metadata=RunMetadata(
            source_path="deep.xml",
            source_name="deep.xml",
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
    tree = build_tree(run, selector="run", projection="failures", budget=10000)
    assert tree.items[0]["node_id"] == "n1"
    assert tree.items[0]["failed_descendant_count"] == 1


def test_find_similar_incidents_uses_persistent_cache_without_loading_runs(
    tmp_path: Path,
) -> None:
    first = tmp_path / "output-1.xml"
    second = tmp_path / "output-2.xml"
    first.write_text(_result_xml(generated="2026-01-01T00:00:00.000000"), encoding="utf-8")
    second.write_text(_result_xml(generated="2026-01-02T00:00:00.000000"), encoding="utf-8")
    store = RunStore(tmp_path / "fast-history.sqlite3")
    service = RfLogService(store)
    a1 = service.analyze_result(str(first), mode="triage")
    a2 = service.analyze_result(str(second), mode="triage")
    # Clear in-memory caches so only SQLite analysis_cache remains
    service._contexts.clear()
    store._cache.clear()

    payload = service.find_similar_incidents(
        a1["run_id"],
        a1["incidents"][0]["incident_id"],
        max_runs=10,
        min_score=0.9,
    )
    assert len(payload["matches"]) == 1
    assert payload["matches"][0]["run_id"] == a2["run_id"]
    assert a2["run_id"] not in store._cache


def test_importing_server_app_has_no_disk_side_effects(tmp_path: Path) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", "import rf_log_mcp.server.app"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert not (tmp_path / ".rf_log_mcp").exists()


def test_analysis_uses_updated_rules_in_same_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "output.xml"
    path.write_text(_result_xml(), encoding="utf-8")
    rule_file = tmp_path / "rules.json"
    monkeypatch.setenv("RF_LOG_MCP_RULES", str(rule_file))
    service = RfLogService(RunStore(tmp_path / "rules.sqlite3"))
    rule = {"id": "custom", "priority": 200, "patterns": ["left"], "classification": "first"}
    rule_file.write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    first = service.analyze_result(str(path), mode="triage")
    assert first["incidents"][0]["classification"] == "first"

    rule["classification"] = "updated"
    rule_file.write_text(json.dumps({"rules": [rule]}), encoding="utf-8")
    updated = service.analyze_result(str(path), mode="triage")
    assert updated["run_id"] == first["run_id"]
    assert updated["incidents"][0]["classification"] == "updated"


@pytest.mark.parametrize("restart_service", [False, True], ids=["path-cache", "sqlite-cache"])
def test_parse_repairs_legacy_source_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart_service: bool
) -> None:
    path = tmp_path / "output.xml"
    xml = _result_xml().replace(
        '<suite id="s1" name="suite">',
        '<suite name="root"><suite name="suite" source="suite.robot">',
    )
    path.write_text(
        xml.replace("</suite><statistics>", "</suite></suite><statistics>"), encoding="utf-8"
    )
    db_path = tmp_path / "legacy.sqlite3"
    service = RfLogService(RunStore(db_path))
    parse = app.parse_output_xml

    def legacy_parse(probed: ProbedInput) -> NormalizedRun:
        run = parse(probed)
        for node in run.nodes:
            node.source = None
        return run

    monkeypatch.setattr(app, "parse_output_xml", legacy_parse)
    run_id = service.parse_result(str(path))["run_id"]
    assert service._context(run_id).run.test_nodes[0].source is None
    if restart_service:
        service = RfLogService(RunStore(db_path))

    calls = 0

    def counted_parse(probed: ProbedInput) -> NormalizedRun:
        nonlocal calls
        calls += 1
        return parse(probed)

    monkeypatch.setattr(app, "parse_output_xml", counted_parse)
    repaired = service.parse_result(str(path))
    assert repaired["run_id"] == run_id
    assert repaired["cached"] is False
    assert service._context(run_id).run.test_nodes[0].source == "suite.robot"
    assert RunStore(db_path).get_run(run_id).test_nodes[0].source == "suite.robot"
    assert service.parse_result(str(path))["cached"] is True
    assert calls == 1


def test_xml_source_text_and_empty_sibling_suite_do_not_trigger_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "output.xml"
    xml = _result_xml(tests=[("case", 'message contains source="example.robot"')])
    xml = xml.replace("<test id=", '<suite name="empty" source="empty.robot"/><test id=')
    path.write_text(xml, encoding="utf-8")
    service = RfLogService(RunStore(tmp_path / "no-test-source.sqlite3"))
    parsed = service.parse_result(str(path))
    assert service.store.get_run(parsed["run_id"]).test_nodes[0].source is None
    monkeypatch.setattr(app, "parse_output_xml", lambda _: pytest.fail("Unexpected reparse"))
    assert service.parse_result(str(path))["cached"] is True


def test_business_connections_use_synchronous_normal(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "connections.sqlite3")
    with store._connection() as first, store._connection() as second:
        for connection in (first, second):
            assert connection.execute("PRAGMA synchronous").fetchone()[0] == 1


def test_fts_startup_checks_ids_linearly_and_backfills_only_missing_rows(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "fts.sqlite3")
    with store._connection() as connection:
        try:
            connection.execute("CREATE VIRTUAL TABLE temp.probe USING fts5(x, tokenize='trigram')")
        except sqlite3.OperationalError as exc:
            pytest.skip(f"SQLite lacks FTS5 with the trigram tokenizer: {exc}")
        assert store._experience_fts_available

        def populate(start: int, stop: int) -> None:
            connection.executemany(
                """
                INSERT INTO experiences(experience_id, scope, fingerprint, title, classification,
                                        status, created_utc, updated_utc)
                VALUES (?, 'global', ?, ?, 'assertion', 'candidate', '', '')
                """,
                ((f"exp_{i}", str(i), f"title {i}") for i in range(start, stop)),
            )
            store._initialize_fts(connection)

        def startup_steps() -> int:
            calls = 0

            def count_steps() -> int:
                nonlocal calls
                calls += 1
                return 0

            connection.set_progress_handler(count_steps, 10)
            try:
                store._initialize_fts(connection)
            finally:
                connection.set_progress_handler(None, 0)
            return calls

        populate(0, 32)
        small = startup_steps()
        populate(32, 128)
        # Count SQLite VM instructions, independent of machine speed.
        assert startup_steps() < 6 * small

        connection.execute(
            "UPDATE experiences_fts SET experience_id='orphan' WHERE experience_id='exp_0'"
        )
        before = dict(connection.execute("SELECT rowid, experience_id FROM experiences_fts"))
        store._initialize_fts(connection)
        after = dict(connection.execute("SELECT rowid, experience_id FROM experiences_fts"))
        assert before.items() <= after.items()
        assert len(after) == len(before) + 1
        restored = connection.execute(
            "SELECT title FROM experiences_fts WHERE experience_id='exp_0'"
        ).fetchone()
        assert restored["title"] == "title 0"


def test_scanner_releases_messages_under_a_single_keyword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "output.xml"
    message = "x" * 1024
    pairs = 4096
    messages = (f'<msg level="FAIL">{message}</msg><msg level="ERROR">{message}</msg>') * pairs
    path.write_text(
        f'<robot xmlns="urn:rf"><suite><test><kw>{messages}<status status="FAIL"/></kw>'
        '<status status="PASS"/></test></suite></robot>',
        encoding="utf-8",
    )
    iterparse = scanner.iterparse
    retained_children = []

    def observe(stream: BinaryIO, events: tuple[str, ...]) -> Iterator[tuple[str, Element]]:
        for event, element in iterparse(stream, events=events):
            if event == "end" and element.tag == "{urn:rf}kw":
                retained_children.append(len(element))
            yield event, element

    monkeypatch.setattr(scanner, "iterparse", observe)
    item = scanner.scan_result_file(path)
    assert item["malformed"] is False
    assert item["tests"] == item["passed_tests"] == 1
    assert item["failed_tests"] == 0
    assert item["raw_fail_messages"] == item["raw_error_messages"] == pairs
    assert item["attention"] == "pass_with_internal_fail"
    assert retained_children == [0]


def test_utf16_rule_file_returns_invalid_rule_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule_file = tmp_path / "utf16.json"
    rule_file.write_text('{"rules": []}', encoding="utf-16")
    monkeypatch.setenv("RF_LOG_MCP_RULES", str(rule_file))
    monkeypatch.setattr(app, "SERVICE", RfLogService(RunStore(tmp_path / "rules.sqlite3")))
    result = app.get_rule_catalog()
    assert result["ok"] is False
    assert result["error_code"] == "INVALID_RULE_CONFIG"
    assert "UTF-8" in result["error_message"]


def test_lock_uses_official_pypi_registry_and_artifacts() -> None:
    lock = (Path(__file__).resolve().parents[1] / "uv.lock").read_text(encoding="utf-8")
    assert set(re.findall(r'registry = "([^"]+)"', lock)) == {"https://pypi.org/simple"}
    urls = re.findall(r'url = "([^"]+)"', lock)
    assert urls and all(url.startswith("https://files.pythonhosted.org/") for url in urls)

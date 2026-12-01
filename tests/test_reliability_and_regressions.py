from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from rf_log_mcp.advanced_analysis import inspect_artifact, snapshot_artifact
from rf_log_mcp.domain.models import NodeRecord, NormalizedRun, RunMetadata
from rf_log_mcp.errors import (
    FailureGroupNotFoundError,
    IncidentNotFoundError,
    InvalidRuleConfigError,
    MissingSelectorError,
)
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

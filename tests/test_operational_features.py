from __future__ import annotations

import os
from pathlib import Path

import pytest

from rf_log_mcp.errors import InvalidQueryError
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore


def _result_xml(
    *,
    status: str,
    message: str = "",
    generated: str = "2026-01-01T00:00:00.000000",
) -> str:
    failure_message = (
        f'<msg time="{generated}" level="FAIL">{message}</msg>' if message else ""
    )
    status_message = message if status == "FAIL" else ""
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        f'generated="{generated}" schemaversion="5">'
        '<suite id="s1" name="suite"><test id="s1-t1" name="test">'
        '<kw name="Should Be Equal As Strings" library="BuiltIn">'
        '<arg>${actual}</arg><arg>${expected}</arg>'
        f'{failure_message}<status status="{status}" start="{generated}" elapsed="0.1">'
        f"{status_message}</status></kw>"
        f'<status status="{status}" start="{generated}" elapsed="0.1">'
        f"{status_message}</status></test>"
        f'<status status="{status}" start="{generated}" elapsed="0.1"/>'
        '</suite><statistics><total>'
        f'<stat pass="{1 if status == "PASS" else 0}" '
        f'fail="{1 if status == "FAIL" else 0}" skip="0">All Tests</stat>'
        '</total><tag/><suite/></statistics><errors/></robot>'
    )


def test_analyze_latest_skips_newer_malformed_result(tmp_path: Path) -> None:
    valid = tmp_path / "output-1.xml"
    malformed = tmp_path / "output-2.xml"
    valid.write_text(
        _result_xml(status="FAIL", message="left != right"),
        encoding="utf-8",
    )
    malformed.write_text("<robot>", encoding="utf-8")
    os.utime(valid, (1, 1))
    os.utime(malformed, (2, 2))
    service = RfLogService(RunStore(tmp_path / "latest.sqlite3"))

    payload = service.analyze_latest(
        str(tmp_path),
        selection_mode="latest_valid",
        mode="triage",
        target_tokens=500,
    )

    assert Path(payload["selected_path"]).name == valid.name
    assert payload["selected_status"] == "FAIL"
    assert payload["skipped_newer"] == 1
    assert payload["skipped"][0]["status"] == "MALFORMED"
    assert payload["analysis"]["mode"] == "triage"
    assert payload["analysis"]["incidents"]


def test_analyze_latest_counts_skipped_files_beyond_detail_limit(
    tmp_path: Path,
) -> None:
    valid = tmp_path / "output-00.xml"
    valid.write_text(
        _result_xml(status="FAIL", message="left != right"),
        encoding="utf-8",
    )
    os.utime(valid, (1, 1))
    for index in range(12):
        malformed = tmp_path / f"output-{index + 1:02d}.xml"
        malformed.write_text("<robot>", encoding="utf-8")
        os.utime(malformed, (index + 2, index + 2))
    service = RfLogService(RunStore(tmp_path / "skipped-count.sqlite3"))

    payload = service.analyze_latest(
        str(tmp_path),
        selection_mode="latest_valid",
        mode="triage",
        target_tokens=2000,
    )

    assert payload["skipped_newer"] == 12
    assert len(payload["skipped"]) == 10
    assert payload["skipped_details_truncated"] is True
    assert payload["truncated"] is True


def test_system_status_reports_index_without_loading_runs(tmp_path: Path) -> None:
    result = tmp_path / "output.xml"
    result.write_text(_result_xml(status="PASS"), encoding="utf-8")
    store = RunStore(tmp_path / "status.sqlite3")
    service = RfLogService(store)
    parsed = service.parse_result(str(result))
    run = store.get_run(parsed["run_id"])
    store._cache.clear()

    payload = service.get_system_status(check_integrity=True)

    assert payload["package_version"] == "0.2.1"
    assert payload["database"]["integrity"] == "ok"
    assert payload["database"]["runs"] == 1
    assert payload["database"]["nodes"] == len(run.nodes)
    assert payload["database"]["messages"] == len(run.messages)
    assert payload["database"]["fts_available"] is True
    assert store._cache == {}


def test_find_similar_incidents_matches_exact_root_cause_across_runs(
    tmp_path: Path,
) -> None:
    first = tmp_path / "output-1.xml"
    second = tmp_path / "output-2.xml"
    unrelated = tmp_path / "output-3.xml"
    first.write_text(
        _result_xml(
            status="FAIL",
            message="left != right",
            generated="2026-01-01T00:00:00.000000",
        ),
        encoding="utf-8",
    )
    second.write_text(
        _result_xml(
            status="FAIL",
            message="left != right",
            generated="2026-01-02T00:00:00.000000",
        ),
        encoding="utf-8",
    )
    unrelated.write_text(
        _result_xml(
            status="FAIL",
            message="port 22 connection failed",
            generated="2026-01-03T00:00:00.000000",
        ),
        encoding="utf-8",
    )
    service = RfLogService(RunStore(tmp_path / "similar.sqlite3"))
    first_analysis = service.analyze_result(str(first), artifact_mode="none")
    second_run_id = service.parse_result(str(second))["run_id"]
    service.parse_result(str(unrelated))
    incident_id = first_analysis["incidents"][0]["incident_id"]

    payload = service.find_similar_incidents(
        first_analysis["run_id"],
        incident_id,
        max_runs=10,
        min_score=0.9,
    )

    assert payload["scanned_runs"] == 2
    assert len(payload["matches"]) == 1
    assert payload["matches"][0]["run_id"] == second_run_id
    assert payload["matches"][0]["score"] == 1.0
    assert payload["matches"][0]["match_reasons"] == ["exact_fingerprint"]
    assert payload["matches"][0]["evidence_uri"].startswith(
        f"rf://runs/{second_run_id}/incidents/"
    )


def test_find_similar_incidents_rejects_unknown_incident(tmp_path: Path) -> None:
    result = tmp_path / "output.xml"
    result.write_text(
        _result_xml(status="FAIL", message="left != right"),
        encoding="utf-8",
    )
    service = RfLogService(RunStore(tmp_path / "unknown.sqlite3"))
    run_id = service.parse_result(str(result))["run_id"]

    with pytest.raises(InvalidQueryError, match="does not exist"):
        service.find_similar_incidents(run_id, "inc_missing")

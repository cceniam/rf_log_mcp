from __future__ import annotations

from pathlib import Path

import pytest

from rf_log_mcp.errors import InvalidQueryError
from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore


def _result_xml(message: str, generated: str) -> str:
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        f'generated="{generated}" schemaversion="5">'
        '<suite id="s1" name="suite"><test id="s1-t1" name="test">'
        '<kw name="Should Be Equal As Strings" library="BuiltIn">'
        '<arg>left</arg><arg>right</arg>'
        f'<msg time="{generated}" level="FAIL">{message}</msg>'
        f'<status status="FAIL" start="{generated}" elapsed="0.1">'
        f"{message}</status></kw>"
        f'<status status="FAIL" start="{generated}" elapsed="0.1">'
        f"{message}</status></test>"
        f'<status status="FAIL" start="{generated}" elapsed="0.1"/>'
        '</suite><statistics><total>'
        '<stat pass="0" fail="1" skip="0">All Tests</stat>'
        '</total><tag/><suite/></statistics><errors/></robot>'
    )


def _repeated_incident_service(
    tmp_path: Path,
) -> tuple[RfLogService, int, dict[str, object]]:
    service = RfLogService(RunStore(tmp_path / "experience.sqlite3"))
    first = tmp_path / "output-1.xml"
    second = tmp_path / "output-2.xml"
    first.write_text(
        _result_xml("left != right", "2026-01-01T00:00:00.000000"),
        encoding="utf-8",
    )
    second.write_text(
        _result_xml("left != right", "2026-01-02T00:00:00.000000"),
        encoding="utf-8",
    )
    first_analysis = service.analyze_result(str(first), artifact_mode="none")
    service.analyze_result(str(second), artifact_mode="none")
    incident = first_analysis["incidents"][0]
    return service, first_analysis["run_id"], incident


def _learn_matching_experience(
    service: RfLogService,
    incident: dict[str, object],
) -> dict[str, object]:
    learned = service.learn_from_history(max_runs=10, min_distinct_runs=2)
    return next(
        item
        for item in learned["candidates"]
        if item["fingerprint"] == incident["fingerprint"]
    )


def test_learning_requires_independent_runs_and_is_idempotent(tmp_path: Path) -> None:
    service = RfLogService(RunStore(tmp_path / "idempotent.sqlite3"))
    first = tmp_path / "output-1.xml"
    second = tmp_path / "output-2.xml"
    first.write_text(
        _result_xml("left != right", "2026-01-01T00:00:00.000000"),
        encoding="utf-8",
    )
    second.write_text(
        _result_xml("left != right", "2026-01-02T00:00:00.000000"),
        encoding="utf-8",
    )
    first_analysis = service.analyze_result(str(first), artifact_mode="none")

    one_run = service.learn_from_history(max_runs=10, min_distinct_runs=2)
    assert one_run["created"] == 0

    service.analyze_result(str(second), artifact_mode="none")
    incident = first_analysis["incidents"][0]
    candidate = _learn_matching_experience(service, incident)
    experience_id = candidate["experience_id"]
    before = service.store.get_experience(experience_id)
    repeated = service.learn_from_history(max_runs=10, min_distinct_runs=2)
    after = service.store.get_experience(experience_id)

    assert repeated["created"] == 0
    assert before["distinct_runs"] == after["distinct_runs"] == 2
    assert before["occurrence_count"] == after["occurrence_count"]
    assert len(before["evidence"]) == len(after["evidence"]) == 2


def test_candidates_are_not_recommended_until_explicit_confirmation(
    tmp_path: Path,
) -> None:
    service, run_id, incident = _repeated_incident_service(tmp_path)
    candidate = _learn_matching_experience(service, incident)
    experience_id = candidate["experience_id"]

    assert service.search_experiences()["experiences"] == []
    assert service.recommend_experiences(
        run_id, incident["incident_id"]
    )["recommendations"] == []
    with pytest.raises(InvalidQueryError, match="requires root_cause"):
        service.review_experience(experience_id, decision="confirmed")

    reviewed = service.review_experience(
        experience_id,
        decision="confirmed",
        root_cause="The producer returned the wrong business value.",
        resolution="Correct the producer mapping before the assertion.",
        verification="Re-run and compare independent expected and actual values.",
        applicability={"module": "asset-management"},
    )
    recommended = service.recommend_experiences(
        run_id,
        incident["incident_id"],
    )

    assert reviewed["experience"]["status"] == "confirmed"
    assert len(service.search_experiences()["experiences"]) == 1
    assert service.search_experiences(query="producer")["experiences"][0][
        "experience_id"
    ] == experience_id
    assert service.search_experiences(query="missing phrase")["experiences"] == []
    assert recommended["recommendations"][0]["experience_id"] == experience_id
    assert recommended["recommendations"][0]["advisory_only"] is True
    assert recommended["recommendations"][0]["uncertainty"] == {
        "level": "medium",
        "reasons": ["no_application_feedback"],
        "does_not_change_current_evidence": True,
    }
    assert recommended["experience_policy"]["changes_current_evidence_confidence"] is False
    assert recommended["current_evidence"]["confidence"] == incident["confidence"]


def test_feedback_is_idempotent_and_negative_history_stops_default_recommendation(
    tmp_path: Path,
) -> None:
    service, run_id, incident = _repeated_incident_service(tmp_path)
    candidate = _learn_matching_experience(service, incident)
    experience_id = candidate["experience_id"]
    service.review_experience(
        experience_id,
        decision="confirmed",
        root_cause="Known root cause.",
        resolution="Known resolution.",
        verification="Independent re-run passed.",
    )

    first = service.record_experience_feedback(
        experience_id,
        outcome="failure",
        feedback_key="attempt-1",
        run_id=run_id,
    )
    duplicate = service.record_experience_feedback(
        experience_id,
        outcome="failure",
        feedback_key="attempt-1",
        run_id=run_id,
    )
    second = service.record_experience_feedback(
        experience_id,
        outcome="failure",
        feedback_key="attempt-2",
        run_id=run_id,
    )

    assert first["feedback_recorded"] is True
    assert duplicate["feedback_recorded"] is False
    assert duplicate["experience"]["failure_count"] == 1
    assert second["experience"]["failure_count"] == 2
    assert second["experience"]["status"] == "needs_review"
    assert service.recommend_experiences(
        run_id, incident["incident_id"]
    )["recommendations"] == []


def test_same_fingerprint_in_different_scopes_is_not_forced_to_merge(
    tmp_path: Path,
) -> None:
    service, _, incident = _repeated_incident_service(tmp_path)
    first = service.learn_from_history(scope="module:a")
    second = service.learn_from_history(scope="module:b")
    first_match = next(
        item for item in first["candidates"] if item["fingerprint"] == incident["fingerprint"]
    )
    second_match = next(
        item for item in second["candidates"] if item["fingerprint"] == incident["fingerprint"]
    )

    assert first_match["experience_id"] != second_match["experience_id"]
    assert first_match["scope"] == "module:a"
    assert second_match["scope"] == "module:b"

    service.review_experience(
        first_match["experience_id"],
        decision="confirmed",
        root_cause="Only valid for module A.",
        resolution="Apply module A correction.",
        verification="Module A independent re-run passed.",
    )
    assert service.recommend_experiences(
        1, incident["incident_id"]
    )["recommendations"] == []

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from rf_log_mcp.server.app import RfLogService
from rf_log_mcp.storage.sqlite_store import RunStore


def result_xml(status: str, message: str = "") -> str:
    keyword_message = (
        f'<msg time="2026-01-01T00:00:00.000000" level="FAIL">{message}</msg>'
        if message
        else ""
    )
    escaped_status_message = message if status == "FAIL" else ""
    return (
        '<robot generator="Robot 7.4.2 (Python 3.11 on win32)" '
        'generated="2026-01-01T00:00:00.000000" schemaversion="5">'
        '<suite id="s1" name="s"><test id="s1-t1" name="t">'
        '<kw name="Should Be Equal As Strings" library="BuiltIn">'
        '<arg>${a}</arg><arg>${b}</arg>'
        f"{keyword_message}<status status=\"{status}\" "
        'start="2026-01-01T00:00:00.000000" elapsed="0.1">'
        f"{escaped_status_message}</status></kw>"
        f'<status status="{status}" start="2026-01-01T00:00:00.000000" '
        f'elapsed="0.1">{escaped_status_message}</status></test>'
        f'<status status="{status}" start="2026-01-01T00:00:00.000000" '
        'elapsed="0.1"/></suite><statistics><total>'
        f'<stat pass="{1 if status == "PASS" else 0}" '
        f'fail="{1 if status == "FAIL" else 0}" skip="0">All Tests</stat>'
        '</total><tag/><suite/></statistics><errors/></robot>'
    )


class ServiceFeatureTests(unittest.TestCase):
    def test_modes_query_compare_batch_and_artifact_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            failed_dir = root / "failed"
            passed_dir = root / "passed"
            failed_dir.mkdir()
            passed_dir.mkdir()
            failed = failed_dir / "output-failed.xml"
            passed = passed_dir / "output-passed.xml"
            failed.write_text(result_xml("FAIL", "left != right"), encoding="utf-8")
            passed.write_text(result_xml("PASS"), encoding="utf-8")
            artifact = root / "evidence.json"
            artifact.write_text(
                json.dumps({"result": "left", "expected": "right"}),
                encoding="utf-8",
            )
            service = RfLogService(RunStore(root / "store.sqlite3"))
            try:
                root_cause = service.analyze_result(
                    str(failed),
                    mode="root_cause",
                    target_tokens=400,
                )
                triage = service.analyze_result(
                    str(failed),
                    mode="triage",
                    target_tokens=400,
                )
                self.assertEqual(root_cause["mode"], "root_cause")
                self.assertTrue(root_cause["incidents"])
                self.assertTrue(root_cause["incidents"][0]["incident_id"].startswith("inc_"))
                self.assertTrue(root_cause["failure_groups"][0]["group_id"].startswith("fg_"))
                self.assertEqual(triage["failure_groups"], [])
                self.assertEqual(
                    len(triage["incidents"]),
                    triage["section_counts"]["incidents"]["total"],
                )

                query = service.query_events(
                    root_cause["run_id"],
                    levels=["FAIL"],
                )
                self.assertEqual({item["type"] for item in query["results"]}, {"message"})

                comparison = service.compare_runs(str(failed), str(passed))
                self.assertTrue(comparison["resolved_incidents"])
                self.assertFalse(comparison["new_incidents"])
                self.assertEqual(
                    comparison["first_divergence"]["first_actionable_divergence"]["kind"],
                    "failure_message",
                )

                pack = service.get_evidence_pack(
                    root_cause["run_id"],
                    root_cause["incidents"][0]["incident_id"],
                    target_tokens=1200,
                )
                self.assertEqual(pack["incident_id"], root_cause["incidents"][0]["incident_id"])
                self.assertTrue(pack["next_actions"])

                batch = service.batch_analyze(
                    str(root),
                    latest_only=True,
                    page_size=10,
                )
                self.assertEqual(batch["files_analyzed"], 2)
                self.assertTrue(batch["aggregate_incidents"])

                inspected = service.inspect_artifact(str(artifact))
                self.assertEqual(inspected["adapter"], "json")
                self.assertEqual(inspected["summary"]["length"], 2)

                fast = service.index_result(str(failed))
                self.assertEqual(fast["stage"], "fast")
                self.assertFalse(fast["full_model_materialized"])
                self.assertEqual(fast["scan"]["failed_tests"], 1)

                found = service.search_messages(
                    root_cause["run_id"],
                    query="left",
                )
                self.assertTrue(found["results"])

                service._contexts.clear()
                service._analysis_components(
                    root_cause["run_id"],
                    artifact_mode="none",
                    include_source_references=False,
                    include_source_validation=False,
                )
                connection = sqlite3.connect(root / "store.sqlite3")
                try:
                    cached_rows = connection.execute(
                        "SELECT count(*) FROM analysis_cache"
                    ).fetchone()[0]
                finally:
                    connection.close()
                self.assertGreater(cached_rows, 0)
            finally:
                service.close()

    def test_latest_valid_selection_and_run_series(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            group = root / "group"
            group.mkdir()
            failed = group / "output-1.xml"
            passed = group / "output-2.xml"
            malformed = group / "output-3.xml"
            failed.write_text(result_xml("FAIL", "first failure"), encoding="utf-8")
            passed.write_text(result_xml("PASS"), encoding="utf-8")
            malformed.write_text("<robot>", encoding="utf-8")
            os.utime(failed, (1, 1))
            os.utime(passed, (2, 2))
            os.utime(malformed, (3, 3))
            service = RfLogService(RunStore(root / "store.sqlite3"))
            try:
                selected = service.batch_analyze(
                    str(root),
                    selection_mode="latest_valid",
                )
                self.assertEqual(Path(selected["files"][0]["path"]).name, passed.name)
                self.assertEqual(
                    selected["files"][0]["selection"]["skipped_newer"],
                    1,
                )
                series = service.analyze_run_series(str(root))
                self.assertEqual(series["files_analyzed"], 3)
                self.assertEqual(
                    [item["status"] for item in series["runs"]],
                    ["FAIL", "PASS", "MALFORMED"],
                )
                self.assertEqual(len(series["change_points"]), 2)
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()

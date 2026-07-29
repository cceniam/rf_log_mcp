from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rf_log_mcp.advanced_analysis import (
    build_artifact_manifest,
    build_source_references,
    build_validation_gaps,
)
from rf_log_mcp.analysis_context import AnalysisContext
from rf_log_mcp.diagnostics import (
    build_causal_graph,
    build_incidents,
    build_validation_matrix,
)
from rf_log_mcp.rule_engine import load_rule_engine
from rf_log_mcp.source_validation import build_source_validation_coverage
from rf_log_mcp.domain.models import (
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.views import build_failure_evidence


def make_node(
    node_id: str,
    parent_id: str | None,
    kind: str,
    status: str,
    sequence: int,
    *,
    name: str,
    owner_test_id: str | None = "t1",
    args: list[str] | None = None,
    assign: list[str] | None = None,
    condition: str | None = None,
    source: str | None = None,
    line: int | None = None,
) -> NodeRecord:
    return NodeRecord(
        id=node_id,
        parent_id=parent_id,
        owner_test_id=owner_test_id,
        kind=kind,
        name=name,
        longname=None,
        status=status,
        message=None,
        keyword_type=kind,
        libname=None,
        start_time=None,
        end_time=None,
        elapsed_ms=None,
        sequence=sequence,
        ref_uri=f"rf://runs/1/nodes/{node_id}",
        args=args or [],
        assign=assign or [],
        phase="BODY",
        condition=condition,
        source=source,
        line=line,
    )


def make_message(
    message_id: str,
    parent_id: str,
    text: str,
    sequence: int,
    *,
    level: str = "INFO",
) -> MessageRecord:
    return MessageRecord(
        id=message_id,
        parent_id=parent_id,
        owner_test_id="t1",
        level=level,
        message=text,
        timestamp=None,
        html=False,
        sequence=sequence,
        ref_uri=f"rf://runs/1/nodes/{message_id}",
    )


def make_run(nodes: list[NodeRecord], messages: list[MessageRecord]) -> NormalizedRun:
    return NormalizedRun(
        run_id=1,
        content_hash="hash",
        metadata=RunMetadata(
            source_path="output.xml",
            source_name="output.xml",
            source_format="xml",
            generator="Robot 7.4.2",
            generated=None,
            generation_time=None,
            rpa=False,
            schemaversion=5,
            input_profile="rf-output-xml",
        ),
        statistics={"total": {"pass": 0, "fail": 1, "skip": 0}},
        nodes=nodes,
        messages=messages,
        errors=[],
    )


class AdvancedAnalysisTests(unittest.TestCase):
    def test_declarative_rules_and_causal_graph(self) -> None:
        nodes = [
            make_node("s1", None, "SUITE", "FAIL", 1, name="suite", owner_test_id=None),
            make_node("t1", "s1", "TEST", "FAIL", 2, name="test"),
            make_node("t1-k1", "t1", "KEYWORD", "FAIL", 3, name="connect"),
            make_node("t1-k2", "t1", "KEYWORD", "FAIL", 5, name="add ldap"),
            make_node("t1-k3", "t1", "KEYWORD", "FAIL", 7, name="read result"),
        ]
        context = AnalysisContext(make_run(nodes, []))
        groups = [
            {
                "group_id": "fg_connection",
                "fingerprint": "Connection error. != Success.",
                "message": "Connection error. != Success.",
                "classification": "connection",
                "fields": [],
                "phases": ["BODY"],
                "occurrence_count": 1,
                "occurrences": [
                    {"test_id": "t1", "node_id": "t1-k1", "ref_uri": "rf://x/1"}
                ],
            },
            {
                "group_id": "fg_ldap",
                "fingerprint": "LDAP server does not exist",
                "message": "The LDAP server does not exist.",
                "classification": "assertion",
                "fields": [],
                "phases": ["BODY"],
                "occurrence_count": 2,
                "occurrences": [
                    {"test_id": "t1", "node_id": "t1-k2", "ref_uri": "rf://x/2"}
                ],
            },
            {
                "group_id": "fg_cascade",
                "fingerprint": "none not subscriptable",
                "message": "Variable is None and not subscriptable",
                "classification": "cascade",
                "fields": [],
                "phases": ["BODY"],
                "occurrence_count": 3,
                "occurrences": [
                    {"test_id": "t1", "node_id": "t1-k3", "ref_uri": "rf://x/3"}
                ],
            },
        ]
        incidents = build_incidents(
            context.run,
            groups=groups,
            validation_gaps=[],
            artifacts=[],
            source_references=[],
            context=context,
        )
        graph = build_causal_graph(incidents)

        self.assertEqual(load_rule_engine().catalog()["rule_count"], 7)
        self.assertEqual(len(incidents), 3)
        self.assertEqual(graph["counts"]["edges"], 2)
        self.assertEqual(
            graph["root_candidates"][0]["title"],
            "连接或登录失败",
        )
        self.assertEqual(graph["root_candidates"][0]["explained_incident_count"], 3)

    def test_source_validation_only_uses_active_check_scope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.robot"
            source.write_text(
                "*** Test Cases ***\n"
                "Case\n"
                "    CHECK1    expected one\n"
                "    # CHECK2    disabled\n\n"
                "*** Keywords ***\n"
                "CHECK1\n"
                "    Should Be Equal As Strings    ${a}    ${b}    msg=value mismatch\n"
                "    IF    ${flag}\n"
                "        Should Be True    ${ready}    msg=ready mismatch\n"
                "    END\n\n"
                "CHECK2\n"
                "    Should Be True    ${forbidden}\n",
                encoding="utf-8",
            )
            nodes = [
                make_node("s1", None, "SUITE", "PASS", 1, name="suite", owner_test_id=None),
                make_node(
                    "t1",
                    "s1",
                    "TEST",
                    "PASS",
                    2,
                    name="Case",
                    source=str(source),
                ),
                make_node("t1-k1", "t1", "KEYWORD", "PASS", 3, name="CHECK1"),
                make_node(
                    "t1-k1-k1",
                    "t1-k1",
                    "KEYWORD",
                    "PASS",
                    4,
                    name="Should Be Equal As Strings",
                    args=["${a}", "${b}", "msg=value mismatch"],
                ),
            ]
            context = AnalysisContext(make_run(nodes, []))
            coverage = build_source_validation_coverage(
                context,
                source_path=str(source),
                validation_gaps=[],
            )

            self.assertEqual(coverage["active_check_count"], 1)
            self.assertEqual(coverage["counts"]["planned_assertions"], 2)
            self.assertEqual(coverage["counts"]["EXECUTED"], 1)
            self.assertEqual(
                coverage["counts"]["CONDITION_NEVER_SATISFIED"],
                1,
            )

    def test_semantic_failure_groups_dynamic_values_by_difference_shape(self) -> None:
        nodes = [
            make_node("s1", None, "SUITE", "FAIL", 1, name="suite", owner_test_id=None),
            make_node("t1", "s1", "TEST", "FAIL", 2, name="test"),
        ]
        messages: list[MessageRecord] = []
        failures = [
            (
                "序列号A001 硬盘槽位号不一致: FIST=Front 0, HDM=Front0: "
                "'Front0' does not contain 'Front 0'",
                "Should Contain",
            ),
            (
                "序列号A002 硬盘槽位号不一致: FIST=Front 1, HDM=Front1: "
                "'Front1' does not contain 'Front 1'",
                "Should Contain",
            ),
            (
                "序列号A003 硬盘型号不一致: FIST=Micron_5300_MT FD, "
                "HDM=Micron_5300_MTFD: values differ",
                "Should Be Equal As Strings",
            ),
            (
                "序列号A004 硬盘型号不一致: FIST=447.131GiB(480, "
                "HDM=RSYE3836T-480G: values differ",
                "Should Be Equal As Strings",
            ),
            (
                "序列号A004 硬盘槽位号不一致: FIST=RSYE3836T-480G Front, "
                "HDM=Front6: values differ",
                "Should Contain",
            ),
        ]
        for index, (text, name) in enumerate(failures, start=1):
            node_id = f"t1-k{index}"
            nodes.append(
                make_node(
                    node_id,
                    "t1",
                    "KEYWORD",
                    "FAIL",
                    10 + index * 2,
                    name=name,
                    args=["${actual}", "${expected}"],
                )
            )
            messages.append(
                make_message(
                    f"m{index}",
                    node_id,
                    text,
                    11 + index * 2,
                    level="FAIL",
                )
            )

        payload = build_failure_evidence(make_run(nodes, messages), budget=10_000)

        self.assertEqual(payload.counts["failure_groups"], 4)
        counts = {
            (group["classification"], group["difference_type"], tuple(group["fields"])): group[
                "occurrence_count"
            ]
            for group in payload.groups
        }
        self.assertEqual(counts[("formatting", "whitespace_only", ("槽位号",))], 2)
        self.assertEqual(counts[("formatting", "whitespace_only", ("型号",))], 1)
        self.assertEqual(counts[("data_mapping", "suspected_column_shift", ("型号",))], 1)
        self.assertEqual(counts[("data_mapping", "suspected_column_shift", ("槽位号",))], 1)

        context = AnalysisContext(make_run(nodes, messages))
        incidents = build_incidents(
            context.run,
            groups=payload.groups,
            validation_gaps=[],
            artifacts=[],
            source_references=[],
            context=context,
        )
        mapping = [
            incident
            for incident in incidents
            if incident["classification"] == "data_mapping"
        ]
        self.assertEqual(len(mapping), 1)
        self.assertEqual(mapping[0]["occurrence_count"], 2)
        self.assertEqual(mapping[0]["fields"], ["型号", "槽位号"])
        self.assertTrue(mapping[0]["incident_id"].startswith("inc_"))

    def test_validation_audit_finds_skipped_and_vacuous_checks(self) -> None:
        nodes = [
            make_node("s1", None, "SUITE", "PASS", 1, name="suite", owner_test_id=None),
            make_node("t1", "s1", "TEST", "PASS", 2, name="test"),
            make_node("t1-it1", "t1", "FOR ITERATION", "PASS", 3, name="iteration"),
            make_node(
                "t1-it1-k1",
                "t1-it1",
                "KEYWORD",
                "PASS",
                4,
                name="Evaluate",
                assign=["${cap_result}"],
            ),
            make_node(
                "t1-it1-k2",
                "t1-it1",
                "IF",
                "NOT RUN",
                6,
                name="IF $cap_result is not None",
                condition="$cap_result is not None",
            ),
            make_node(
                "t1-it1-k2-k1",
                "t1-it1-k2",
                "KEYWORD",
                "NOT RUN",
                7,
                name="Run Keyword And Continue On Failure",
                args=[
                    "Should Be True",
                    "${cap_consistent}",
                    "msg=硬盘容量不一致",
                ],
            ),
            make_node(
                "t1-it1-k3",
                "t1-it1",
                "KEYWORD",
                "PASS",
                8,
                name="Set Variable",
                assign=["${fist_fw}"],
            ),
            make_node(
                "t1-it1-k4",
                "t1-it1",
                "KEYWORD",
                "PASS",
                10,
                name="Set Variable",
                assign=["${hdm_fw}"],
            ),
            make_node(
                "t1-it1-k5",
                "t1-it1",
                "KEYWORD",
                "PASS",
                12,
                name="Should Be Equal As Strings",
                args=[
                    "${fist_fw}",
                    "${hdm_fw}",
                    "msg=硬盘固件版本不一致",
                ],
            ),
        ]
        messages = [
            make_message("m1", "t1-it1-k1", "${cap_result} = None", 5),
            make_message("m2", "t1-it1-k3", "${fist_fw} = ", 9),
            make_message("m3", "t1-it1-k4", "${hdm_fw} = ", 11),
        ]

        payload = build_validation_gaps(make_run(nodes, messages), budget=10_000)

        self.assertEqual(payload.counts["PARSE_FAILED_THEN_SKIPPED"], 1)
        self.assertEqual(payload.counts["EMPTY_EQUALS_EMPTY"], 1)
        self.assertEqual(payload.counts["gap_occurrences"], 2)
        context = AnalysisContext(make_run(nodes, messages))
        matrix = build_validation_matrix(
            context.run,
            validation_gaps=payload.gaps,
            context=context,
        )
        self.assertEqual(matrix["totals"]["ineffective_pass"], 1)
        self.assertEqual(matrix["totals"]["skipped_due_invalid_input"], 1)

    def test_artifacts_and_source_references_are_grounded_in_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / "scripts"
            python_dir = root / "resource" / "python"
            scripts.mkdir()
            python_dir.mkdir(parents=True)
            pdf = scripts / "serverReport.pdf"
            pdf.write_bytes(b"%PDF-test")
            robot = scripts / "case.robot"
            robot.write_text(
                "*** Test Cases ***\nCase\n    Compare Disks\n\n"
                "*** Keywords ***\nCompare Disks\n    No Operation\n",
                encoding="utf-8",
            )
            fist = python_dir / "FIST.py"
            fist.write_text(
                "def _sr_parse_disk(text):\n    return text\n\n"
                "def _parse_section(text):\n    return _sr_parse_disk(text)\n\n"
                "def parse_server_report(path):\n    return _parse_section(path)\n",
                encoding="utf-8",
            )
            nodes = [
                make_node("s1", None, "SUITE", "FAIL", 1, name="suite", owner_test_id=None),
                make_node(
                    "t1",
                    "s1",
                    "TEST",
                    "FAIL",
                    2,
                    name="Case",
                    source=str(robot),
                    line=2,
                ),
                make_node(
                    "t1-k1",
                    "t1",
                    "KEYWORD",
                    "PASS",
                    3,
                    name="Evaluate",
                    args=["FIST.parse_server_report($pdf_path)"],
                ),
                make_node(
                    "t1-k2",
                    "t1",
                    "KEYWORD",
                    "FAIL",
                    5,
                    name="Compare Disks",
                ),
            ]
            messages = [
                make_message("m1", "t1-k1", f"${{pdf_path}} = {pdf}", 4),
                make_message("m2", "t1-k2", "disk mismatch", 6, level="FAIL"),
            ]
            run = make_run(nodes, messages)
            artifact_payload = build_artifact_manifest(run, budget=10_000)
            source_payload = build_source_references(
                run,
                source_path=str(robot),
                failure_groups=[
                    {
                        "message": "硬盘型号不一致",
                        "field": "型号",
                        "signature": "型号|value_mismatch",
                        "occurrences": [{"node": "Compare Disks", "path": ["Compare Disks"]}],
                    }
                ],
                budget=10_000,
            )

            self.assertTrue(artifact_payload.artifacts[0]["exists"])
            refs = {(item["name"], item["line"]) for item in source_payload.references}
            self.assertIn(("Compare Disks", 6), refs)
            self.assertIn(("parse_server_report", 7), refs)
            self.assertIn(("_parse_section", 4), refs)
            self.assertIn(("_sr_parse_disk", 1), refs)
            disk_ref = next(
                item
                for item in source_payload.references
                if item["name"] == "_sr_parse_disk"
            )
            self.assertEqual(
                disk_ref["call_path"],
                ["parse_server_report", "_parse_section", "_sr_parse_disk"],
            )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest

from rf_log_mcp.domain.models import (
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.views import (
    build_failure_evidence,
    build_step_window,
    build_summary,
)


def node(
    node_id: str,
    parent_id: str | None,
    kind: str,
    status: str,
    sequence: int,
    *,
    owner_test_id: str | None = None,
    name: str | None = None,
    phase: str = "BODY",
    handled_failure: bool = False,
) -> NodeRecord:
    return NodeRecord(
        id=node_id,
        parent_id=parent_id,
        owner_test_id=owner_test_id,
        kind=kind,
        name=name or node_id,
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
        phase=phase,
        handled_failure=handled_failure,
    )


def message(
    message_id: str,
    parent_id: str,
    owner_test_id: str | None,
    text: str,
    sequence: int,
) -> MessageRecord:
    return MessageRecord(
        id=message_id,
        parent_id=parent_id,
        owner_test_id=owner_test_id,
        level="FAIL",
        message=text,
        timestamp=None,
        html=False,
        sequence=sequence,
        ref_uri=f"rf://runs/1/nodes/{message_id}",
    )


def sample_run() -> NormalizedRun:
    metadata = RunMetadata(
        source_path="output.xml",
        source_name="output.xml",
        source_format="xml",
        generator="Robot 7.4.2",
        generated=None,
        generation_time=None,
        rpa=False,
        schemaversion=5,
        input_profile="rf-output-xml",
    )
    nodes = [
        node("s1", None, "SUITE", "FAIL", 1, phase="SUITE"),
        node("t1", "s1", "TEST", "FAIL", 2, owner_test_id="t1"),
        node("k1", "t1", "KEYWORD", "FAIL", 3, owner_test_id="t1"),
        node("t2", "s1", "TEST", "FAIL", 5, owner_test_id="t2"),
        node("expected", "t2", "KEYWORD", "PASS", 6, owner_test_id="t2"),
        node(
            "handled",
            "expected",
            "KEYWORD",
            "FAIL",
            7,
            owner_test_id="t2",
            handled_failure=True,
        ),
        node("suite-teardown", "s1", "KEYWORD", "FAIL", 9, phase="TEARDOWN"),
    ]
    messages = [
        message("m1", "k1", "t1", "hdm login failed!!: 0 != -1", 4),
        message("m2", "handled", "t2", "expected failure", 8),
        message("m3", "suite-teardown", None, "409 != 200", 10),
    ]
    return NormalizedRun(
        run_id=1,
        content_hash="hash",
        metadata=metadata,
        statistics={
            "total": {"pass": 0, "fail": 2, "skip": 0},
            "suites": [{"label": "x" * 5000}],
            "tags": [{"label": "y" * 5000}],
        },
        nodes=nodes,
        messages=messages,
        errors=[],
    )


class ImprovedViewTests(unittest.TestCase):
    def test_failure_evidence_filters_handled_and_tracks_suite_impact(self) -> None:
        payload = build_failure_evidence(sample_run(), budget=5000).model_dump()

        self.assertEqual(payload["counts"]["handled_leaf_failures"], 1)
        self.assertEqual(payload["counts"]["effective_leaf_failures"], 2)
        self.assertEqual(payload["counts"]["tests_with_direct_failures"], 1)
        self.assertEqual(payload["counts"]["tests_inherited_only"], 1)
        suite_group = next(
            group for group in payload["groups"] if group["message"] == "409 != 200"
        )
        self.assertEqual(suite_group["scope"], "suite")
        self.assertEqual(suite_group["test_count"], 2)

    def test_summary_honors_budget_by_compacting_statistics(self) -> None:
        payload = build_summary(sample_run(), budget=800).model_dump()

        self.assertEqual(set(payload["statistics"]), {"total"})
        self.assertLessEqual(payload["estimated_tokens"], 800)

    def test_teardown_connection_state_is_ranked_after_body_root_cause(self) -> None:
        run = sample_run()
        run.nodes.append(
            node(
                "teardown-connection",
                "s1",
                "KEYWORD",
                "FAIL",
                11,
                phase="TEARDOWN",
            )
        )
        run.messages.append(
            message(
                "m4",
                "teardown-connection",
                None,
                "Connection not open",
                12,
            )
        )

        groups = build_failure_evidence(run, budget=5000).model_dump()["groups"]
        body_index = next(
            index
            for index, group in enumerate(groups)
            if group["message"] == "hdm login failed!!: 0 != -1"
        )
        teardown_index = next(
            index
            for index, group in enumerate(groups)
            if group["message"] == "Connection not open"
        )

        self.assertEqual(groups[teardown_index]["classification"], "cascade")
        self.assertLess(body_index, teardown_index)

    def test_failed_empty_test_uses_status_fallback(self) -> None:
        run = sample_run()
        run.nodes = [
            node("s1", None, "SUITE", "FAIL", 1, phase="SUITE"),
            node(
                "t1",
                "s1",
                "TEST",
                "FAIL",
                2,
                owner_test_id="t1",
            ),
        ]
        run.nodes[1].message = "Test cannot be empty."
        run.messages = []

        payload = build_failure_evidence(run, budget=2000).model_dump()

        self.assertEqual(payload["counts"]["fallback_failures"], 1)
        self.assertEqual(payload["groups"][0]["classification"], "structural")
        self.assertEqual(payload["groups"][0]["message"], "Test cannot be empty.")

    def test_step_window_keeps_selected_node_when_budget_shrinks(self) -> None:
        run = sample_run()
        for index in range(20):
            run.messages.append(
                MessageRecord(
                    id=f"extra-{index}",
                    parent_id="k1",
                    owner_test_id="t1",
                    level="INFO",
                    message="x" * 300,
                    timestamp=None,
                    html=False,
                    sequence=20 + index,
                    ref_uri=f"rf://runs/1/nodes/extra-{index}",
                )
            )
        payload = build_step_window(
            run,
            selector="k1",
            cursor=None,
            budget=500,
            page_size=25,
        ).model_dump()

        self.assertTrue(
            any(item.get("node_id") == "k1" for item in payload["items"])
        )


if __name__ == "__main__":
    unittest.main()

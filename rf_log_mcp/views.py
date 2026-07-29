"""View builders and cursor helpers."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections import defaultdict
from typing import Any

from rf_log_mcp.analysis_context import AnalysisContext
from rf_log_mcp.constants import DEFAULT_BUDGET, DEFAULT_PAGE_SIZE
from rf_log_mcp.domain.models import MessageRecord, NodeRecord, NormalizedRun
from rf_log_mcp.domain.schemas import (
    FailureEvidencePayload,
    FailurePathPayload,
    SearchMessagesPayload,
    StepWindowPayload,
    SummaryPayload,
)
from rf_log_mcp.errors import InvalidCursorError, TestNotFoundError


def estimate_tokens(payload: dict[str, Any]) -> int:
    return max(1, len(json.dumps(payload, ensure_ascii=False)) // 4)


def truncate_text(value: str | None, max_chars: int) -> str | None:
    if value is None or len(value) <= max_chars:
        return value
    if max_chars <= 3:
        return value[:max_chars]
    return f"{value[: max_chars - 3]}..."


def encode_cursor(offset: int) -> str:
    raw = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    padding = "=" * (-len(cursor) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(f"{cursor}{padding}").decode("utf-8"))
    except Exception as exc:  # pragma: no cover - defensive branch
        raise InvalidCursorError() from exc
    offset = data.get("offset")
    if not isinstance(offset, int) or offset < 0:
        raise InvalidCursorError()
    return offset


def _clamp_page_size(page_size: int, *, default: int, maximum: int = 100) -> int:
    return min(max(page_size or default, 1), maximum)


def _level_severity(level: str | None) -> int:
    return {
        "ERROR": 4,
        "FAIL": 3,
        "WARN": 2,
        "WARNING": 2,
        "INFO": 1,
        "DEBUG": 0,
        "TRACE": 0,
    }.get((level or "").upper(), 0)


def _shrink_messages(items: list[dict[str, Any]], max_chars: int) -> bool:
    changed = False
    for item in items:
        message = item.get("message")
        if not isinstance(message, str):
            continue
        shortened = truncate_text(message, max_chars)
        if shortened != message:
            item["message"] = shortened
            changed = True
    return changed


def build_summary(
    run: NormalizedRun,
    *,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = 10,
) -> SummaryPayload:
    message_truncated = False
    budget_truncated = False
    offset = decode_cursor(cursor)
    size = _clamp_page_size(page_size, default=10)
    failed_nodes = run.failed_tests
    page_nodes = failed_nodes[offset : offset + size]
    next_cursor = (
        encode_cursor(offset + len(page_nodes))
        if offset + len(page_nodes) < len(failed_nodes)
        else None
    )
    failed_tests = []
    for node in page_nodes:
        shortened = truncate_text(node.message, 320)
        if shortened != node.message:
            message_truncated = True
        failed_tests.append(
            {
                "test_id": node.id,
                "name": node.name,
                "longname": node.longname,
                "status": node.status,
                "message": shortened,
                "ref_uri": node.ref_uri,
            }
        )
    errors = []
    for item in run.errors[:10]:
        shortened = truncate_text(item.message, 320)
        if shortened != item.message:
            message_truncated = True
        errors.append(
            {
                "error_id": item.id,
                "level": item.level,
                "message": shortened,
                "ref_uri": item.ref_uri,
            }
        )
    page_truncated = next_cursor is not None
    payload = SummaryPayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=message_truncated or budget_truncated or page_truncated,
        message_truncated=message_truncated,
        budget_truncated=budget_truncated,
        page_truncated=page_truncated,
        metadata={
            "source_path": run.metadata.source_path,
            "source_name": run.metadata.source_name,
            "source_format": run.metadata.source_format,
            "generator": run.metadata.generator,
            "generated": run.metadata.generated,
            "generation_time": run.metadata.generation_time,
            "schemaversion": run.metadata.schemaversion,
            "rpa": run.metadata.rpa,
        },
        statistics=run.statistics,
        failed_tests=failed_tests,
        errors=errors,
        next_cursor=next_cursor,
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > budget:
        budget_truncated = True
        # Robot's suite and tag statistics can be much larger than the actual
        # failure summary. Keep the aggregate total when the caller supplied a
        # response budget; detailed statistics remain available from the run.
        if isinstance(payload.statistics, dict) and set(payload.statistics) != {"total"}:
            payload.statistics = {"total": payload.statistics.get("total", {})}
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        for max_chars in (160, 80, 40):
            failed_messages_truncated = _shrink_messages(payload.failed_tests, max_chars)
            error_messages_truncated = _shrink_messages(payload.errors, max_chars)
            message_truncated = (
                failed_messages_truncated or error_messages_truncated or message_truncated
            )
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
            if payload.estimated_tokens <= budget:
                break
        while payload.estimated_tokens > budget and (
            len(payload.failed_tests) > 1 or len(payload.errors) > 1
        ):
            if len(payload.failed_tests) >= len(payload.errors) and len(payload.failed_tests) > 1:
                payload.failed_tests = payload.failed_tests[
                    : max(1, len(payload.failed_tests) // 2)
                ]
            elif len(payload.errors) > 1:
                payload.errors = payload.errors[: max(1, len(payload.errors) // 2)]
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.next_cursor = (
            encode_cursor(offset + len(payload.failed_tests))
            if offset + len(payload.failed_tests) < len(failed_nodes)
            else None
        )
        payload.page_truncated = payload.next_cursor is not None
        payload.budget_truncated = True
        payload.message_truncated = message_truncated
        payload.truncated = (
            payload.message_truncated or payload.budget_truncated or payload.page_truncated
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    return payload


_IPV4_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_UUID_PATTERN = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_SERIAL_PREFIX_PATTERN = re.compile(r"序列号[^\s:：]+")
_FIST_HDM_MISMATCH_PATTERN = re.compile(
    r"(?P<label>[^:：]{1,160}?不一致)\s*[:：]\s*"
    r"FIST(?:\([^)]*\))?=(?P<fist>.*?),\s*HDM=(?P<hdm>.*?)"
    r"(?::|$)",
    re.IGNORECASE,
)
_CAPACITY_VALUE_PATTERN = re.compile(
    r"^\s*\d+(?:\.\d+)?\s*(?:GiB|GB|TB|MiB|MB|TiB)\b",
    re.IGNORECASE,
)
_MODEL_TOKEN_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9_./-]{7,}", re.IGNORECASE)


def _failure_signature(message: str) -> str:
    normalized = _UUID_PATTERN.sub("<UUID>", message)
    normalized = _IPV4_PATTERN.sub("<IP>", normalized)
    normalized = _SERIAL_PREFIX_PATTERN.sub("序列号<SERIAL>", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _mismatch_field(label: str) -> str:
    cleaned = _SERIAL_PREFIX_PATTERN.sub("", label).strip()
    match = re.search(r"硬盘(.+?)不一致", cleaned)
    if match:
        return match.group(1).strip()
    return cleaned.removesuffix("不一致").strip() or "unknown"


def _looks_like_slot(value: str) -> bool:
    return bool(
        re.search(r"(?:front|rear)(?:\s*slot)?\s*\d", value, re.IGNORECASE)
        or re.search(r"\bslot\s*\d", value, re.IGNORECASE)
        or re.search(r"槽位.*?\d", value)
    )


def _difference_type(field: str, fist_value: str, hdm_value: str) -> str:
    left = fist_value.strip()
    right = hdm_value.strip()
    if (
        ("型号" in field and _CAPACITY_VALUE_PATTERN.search(left))
        or (
            "槽位" in field
            and _looks_like_slot(right)
            and bool(_MODEL_TOKEN_PATTERN.search(left))
            and re.search(r"[A-Za-z]", left)
        )
    ):
        return "suspected_column_shift"
    if left.casefold() != right.casefold() and re.sub(
        r"\s+", "", left
    ).casefold() == re.sub(r"\s+", "", right).casefold():
        return "whitespace_only"
    compact_left = re.sub(r"[\W_]+", "", left, flags=re.UNICODE).casefold()
    compact_right = re.sub(r"[\W_]+", "", right, flags=re.UNICODE).casefold()
    if compact_left and compact_left == compact_right:
        return "punctuation_only"
    if not left or not right:
        return "empty_operand"
    return "value_mismatch"


def _semantic_failure_details(
    message: str,
    node: NodeRecord,
) -> tuple[str, str | None, str | None, str | None]:
    match = _FIST_HDM_MISMATCH_PATTERN.search(message)
    if match is None:
        return _failure_signature(message), None, None, None
    field = _mismatch_field(match.group("label"))
    difference = _difference_type(field, match.group("fist"), match.group("hdm"))
    if difference == "suspected_column_shift":
        return (
            f"data_mapping|suspected_column_shift|{field}|{node.name.casefold()}",
            "data_mapping",
            difference,
            field,
        )
    classification = "formatting" if difference in {
        "whitespace_only",
        "punctuation_only",
    } else "assertion"
    assertion = node.name.casefold()
    signature = f"{field}|{difference}|{assertion}"
    return signature, classification, difference, field


def _ancestor_nodes(
    node: NodeRecord,
    node_lookup: dict[str, NodeRecord],
    context: AnalysisContext | None = None,
) -> list[NodeRecord]:
    if context is not None:
        return context.ancestors(node)
    ancestors: list[NodeRecord] = []
    current = node
    seen: set[str] = set()
    while current.parent_id and current.parent_id not in seen:
        seen.add(current.parent_id)
        parent = node_lookup.get(current.parent_id)
        if parent is None:
            break
        ancestors.append(parent)
        current = parent
    return ancestors


def _is_handled_failure(
    node: NodeRecord,
    node_lookup: dict[str, NodeRecord],
    context: AnalysisContext | None = None,
) -> bool:
    if node.handled_failure:
        return True
    for parent in _ancestor_nodes(node, node_lookup, context):
        if parent.kind in {"TEST", "SUITE"}:
            break
        if (parent.status or "").upper() == "PASS":
            return True
    return False


def _failure_classification(message: str) -> tuple[str, bool]:
    lowered = message.lower()
    if "test cannot be empty" in lowered:
        return "structural", False
    cascade_markers = (
        "nonetype",
        "not list or list-like",
        "not subscriptable",
        "could not get length",
        "variable '${",
        "variable '@{",
        "variable not found",
        "no open connection",
        "connection not open",
    )
    if any(marker in lowered for marker in cascade_markers):
        return "cascade", True
    if any(
        marker in lowered
        for marker in (
            "connection",
            "login failed",
            "timed out",
            "timeouterror",
            "connectionreseterror",
            "not reachable",
        )
    ):
        return "connection", False
    if "upgrade is in progress" in lowered or "409 != 200" in lowered:
        return "service_busy", False
    if "evaluating expression" in lowered or "syntaxerror" in lowered:
        return "parsing", False
    return "assertion", False


def build_failure_evidence(
    run: NormalizedRun,
    *,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = 20,
    context: AnalysisContext | None = None,
) -> FailureEvidencePayload:
    """Return deduplicated, structurally effective leaf failures.

    Robot records expected/handled failures as FAIL messages too. A failed leaf
    below a PASS ancestor is therefore excluded from the effective groups while
    still being reported in the coverage counters.
    """

    analysis_context = context or AnalysisContext(run)
    node_lookup = analysis_context.nodes_by_id
    messages_lookup = analysis_context.messages_by_parent
    failed_nodes = [
        node for node in run.nodes if (node.status or "").upper() == "FAIL"
    ]
    failed_parent_ids = {
        node.parent_id for node in failed_nodes if node.parent_id is not None
    }
    leaf_nodes = [
        node
        for node in failed_nodes
        if node.id not in failed_parent_ids and node.kind not in {"TEST", "SUITE"}
    ]
    handled_nodes = [
        node
        for node in leaf_nodes
        if _is_handled_failure(node, node_lookup, analysis_context)
    ]
    effective_nodes = [
        node
        for node in leaf_nodes
        if not _is_handled_failure(node, node_lookup, analysis_context)
    ]

    failed_test_ids = {node.id for node in run.failed_tests}
    suite_nodes = [node for node in run.nodes if node.kind == "SUITE"]
    suite_failed_tests: dict[str, set[str]] = defaultdict(set)
    for suite in suite_nodes:
        suite_failed_tests[suite.id].update(
            test.id
            for test in run.failed_tests
            if test.id.startswith(f"{suite.id}-")
            or suite.id
            in {
                ancestor.id
                for ancestor in _ancestor_nodes(test, node_lookup, analysis_context)
                if ancestor.kind == "SUITE"
            }
        )

    from rf_log_mcp.advanced_analysis import (
        resolved_context_for_failure,
    )
    grouped: dict[str, dict[str, Any]] = {}
    direct_test_ids: set[str] = set()
    suite_level_failures = 0
    evidence_leaf_count = 0
    for node in effective_nodes:
        direct_messages = [
            message
            for message in messages_lookup.get(node.id, [])
            if (message.level or "").upper() in {"FAIL", "ERROR"}
        ]
        evidence_message = (
            direct_messages[0].message
            if direct_messages
            else (node.message or "").strip()
        )
        if not evidence_message:
            continue
        evidence_leaf_count += 1
        (
            signature,
            semantic_classification,
            difference_type,
            business_field,
        ) = _semantic_failure_details(evidence_message, node)
        classification, likely_cascade = _failure_classification(evidence_message)
        if semantic_classification:
            classification = semantic_classification
        group = grouped.setdefault(
            signature,
            {
                "signature": signature,
                "message": evidence_message,
                "occurrence_count": 0,
                "phases": set(),
                "test_ids": set(),
                "impact_test_ids": set(),
                "scopes": set(),
                "classification": classification,
                "difference_type": difference_type,
                "fields": {business_field} if business_field else set(),
                "likely_cascade": likely_cascade,
                "first_sequence": node.sequence,
                "occurrences": [],
            },
        )
        group["occurrence_count"] += 1
        if business_field:
            group["fields"].add(business_field)
        group["phases"].add(node.phase)
        if node.owner_test_id:
            direct_test_ids.add(node.owner_test_id)
            group["test_ids"].add(node.owner_test_id)
            group["impact_test_ids"].add(node.owner_test_id)
            group["scopes"].add("test")
        else:
            suite_level_failures += 1
            group["scopes"].add("suite")
            nearest_suite = max(
                (
                    suite
                    for suite in suite_nodes
                    if node.id.startswith(f"{suite.id}-")
                ),
                key=lambda suite: len(suite.id),
                default=None,
            )
            if nearest_suite is None:
                nearest_suite = next(
                    (
                        ancestor
                        for ancestor in _ancestor_nodes(
                            node,
                            node_lookup,
                            analysis_context,
                        )
                        if ancestor.kind == "SUITE"
                    ),
                    None,
                )
            if nearest_suite is not None:
                group["impact_test_ids"].update(
                    suite_failed_tests.get(nearest_suite.id, set())
                )
        if len(group["occurrences"]) < 3:
            ancestors = list(
                reversed(_ancestor_nodes(node, node_lookup, analysis_context))
            )
            group["occurrences"].append(
                {
                    "test_id": node.owner_test_id,
                    "node_id": node.id,
                    "node": node.name,
                    "library": node.libname,
                    "phase": node.phase,
                    "args": [truncate_text(value, 160) for value in node.args[:6]],
                    "resolved_context": resolved_context_for_failure(
                        run,
                        node,
                        evidence_message,
                        context=analysis_context,
                    ),
                    "path": [
                        truncate_text(item.name, 100)
                        for item in ancestors[-6:]
                        if item.kind != "SUITE"
                    ],
                    "ref_uri": node.ref_uri,
                }
            )

    groups: list[dict[str, Any]] = []
    for group in grouped.values():
        fingerprint = group["signature"]
        group_id = "fg_" + hashlib.sha1(
            fingerprint.encode("utf-8")
        ).hexdigest()[:12]
        groups.append(
            {
                "group_id": group_id,
                "fingerprint": fingerprint,
                "evidence_uri": f"rf://runs/{run.run_id}/failure-groups/{group_id}",
                "signature": group["signature"],
                "message": group["message"],
                "occurrence_count": group["occurrence_count"],
                "phases": sorted(group["phases"]),
                "scope": "suite" if "suite" in group["scopes"] else "test",
                "test_count": len(group["impact_test_ids"]),
                "classification": group["classification"],
                "difference_type": group["difference_type"],
                "field": (
                    next(iter(group["fields"]))
                    if len(group["fields"]) == 1
                    else "multiple"
                ),
                "fields": sorted(group["fields"]),
                "likely_cascade": group["likely_cascade"],
                "first_sequence": group["first_sequence"],
                "occurrences": group["occurrences"],
            }
        )
    if not groups:
        fallback_items: list[tuple[str, str, str, str | None, int]] = [
            (
                test.message or "Failed test has no executable failure evidence.",
                "test",
                test.id,
                test.owner_test_id,
                test.sequence,
            )
            for test in run.failed_tests
        ]
        fallback_items.extend(
            (
                error.message,
                "run",
                error.id,
                None,
                index,
            )
            for index, error in enumerate(run.errors, start=len(run.nodes) + 1)
            if error.message
        )
        for message, scope, node_id, test_id, sequence in fallback_items:
            signature = _failure_signature(message)
            classification, likely_cascade = _failure_classification(message)
            group_id = "fg_" + hashlib.sha1(
                signature.encode("utf-8")
            ).hexdigest()[:12]
            groups.append(
                {
                    "group_id": group_id,
                    "fingerprint": signature,
                    "evidence_uri": f"rf://runs/{run.run_id}/failure-groups/{group_id}",
                    "signature": signature,
                    "message": message,
                    "occurrence_count": 1,
                    "phases": ["BODY"] if scope == "test" else ["RUN"],
                    "scope": scope,
                    "test_count": 1 if test_id else 0,
                    "classification": classification,
                    "difference_type": None,
                    "field": None,
                    "fields": [],
                    "likely_cascade": likely_cascade,
                    "first_sequence": sequence,
                    "occurrences": [
                        {
                            "test_id": test_id,
                            "node_id": node_id,
                            "node": "test status" if scope == "test" else "execution error",
                            "library": None,
                            "phase": "BODY" if scope == "test" else "RUN",
                            "args": [],
                            "path": [],
                            "ref_uri": (
                                f"rf://runs/{run.run_id}/tests/{node_id}"
                                if scope == "test"
                                else f"rf://runs/{run.run_id}/errors/{node_id}"
                            ),
                        }
                    ],
                }
            )
    groups.sort(
        key=lambda item: (
            item["likely_cascade"],
            "BODY" not in item["phases"],
            item["first_sequence"],
            -item["test_count"],
            -item["occurrence_count"],
            item["signature"],
        )
    )

    offset = decode_cursor(cursor)
    size = _clamp_page_size(page_size, default=20, maximum=5000)
    page = groups[offset : offset + size]
    next_cursor = (
        encode_cursor(offset + len(page))
        if offset + len(page) < len(groups)
        else None
    )
    payload = FailureEvidencePayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=next_cursor is not None,
        page_truncated=next_cursor is not None,
        counts={
            "failed_tests": len(failed_test_ids),
            "tests_with_direct_failures": len(direct_test_ids & failed_test_ids),
            "tests_inherited_only": len(failed_test_ids - direct_test_ids),
            "all_fail_messages": sum(
                1
                for message in run.messages
                if (message.level or "").upper() == "FAIL"
            ),
            "leaf_failures": len(leaf_nodes),
            "handled_leaf_failures": len(handled_nodes),
            "effective_leaf_failures": evidence_leaf_count,
            "suite_level_failures": suite_level_failures,
            "failure_groups": len(groups),
            "fallback_failures": sum(
                group["scope"] == "run"
                or (
                    group["occurrences"]
                    and group["occurrences"][0].get("node") == "test status"
                )
                for group in groups
            ),
        },
        groups=page,
        next_cursor=next_cursor,
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > max(budget, 200):
        for group in payload.groups:
            group.pop("first_sequence", None)
            group["message"] = truncate_text(group["message"], 240)
            group["signature"] = truncate_text(group["signature"], 240)
            group["occurrences"] = group["occurrences"][:1]
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        while (
            payload.estimated_tokens > max(budget, 200)
            and len(payload.groups) > 1
        ):
            payload.groups.pop()
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.next_cursor = (
            encode_cursor(offset + len(payload.groups))
            if offset + len(payload.groups) < len(groups)
            else None
        )
        payload.budget_truncated = True
        payload.page_truncated = payload.next_cursor is not None
        payload.truncated = True
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    else:
        for group in payload.groups:
            group.pop("first_sequence", None)
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    return payload


def _node_lookup(run: NormalizedRun) -> dict[str, NodeRecord]:
    return {node.id: node for node in run.nodes}


def _children_lookup(run: NormalizedRun) -> dict[str | None, list[NodeRecord]]:
    children: dict[str | None, list[NodeRecord]] = defaultdict(list)
    for node in sorted(run.nodes, key=lambda item: item.sequence):
        children[node.parent_id].append(node)
    return children


def _messages_by_parent(run: NormalizedRun) -> dict[str | None, list[MessageRecord]]:
    messages: dict[str | None, list[MessageRecord]] = defaultdict(list)
    for item in sorted(run.messages, key=lambda value: value.sequence):
        messages[item.parent_id].append(item)
    return messages


def _find_test(run: NormalizedRun, selector: str | None) -> NodeRecord:
    tests = {node.id: node for node in run.test_nodes}
    if selector:
        try:
            return tests[selector]
        except KeyError as exc:
            raise TestNotFoundError(selector) from exc
    failed = run.failed_tests
    if failed:
        return failed[0]
    if run.test_nodes:
        return run.test_nodes[0]
    raise TestNotFoundError(selector or "<no-tests>")


def _branch_severity(
    branch: list[NodeRecord],
    messages_lookup: dict[str | None, list[MessageRecord]],
) -> int:
    severity = 0
    for node in branch:
        if (node.status or "").upper() == "FAIL" and node.message:
            severity = max(severity, _level_severity("FAIL"))
        for message in messages_lookup.get(node.id, []):
            severity = max(severity, _level_severity(message.level))
    return severity


def _best_failed_branch(
    test_node: NodeRecord,
    children: dict[str | None, list[NodeRecord]],
    messages_lookup: dict[str | None, list[MessageRecord]],
) -> list[NodeRecord]:
    best_branch: list[NodeRecord] | None = None
    best_score: tuple[int, int, tuple[int, ...]] | None = None

    def score(branch: list[NodeRecord]) -> tuple[int, int, tuple[int, ...]]:
        return (
            len(branch),
            -_branch_severity(branch, messages_lookup),
            tuple(node.sequence for node in branch),
        )

    def visit(node: NodeRecord, path: list[NodeRecord]) -> None:
        nonlocal best_branch, best_score
        failed_children = [
            child for child in children.get(node.id, []) if (child.status or "").upper() == "FAIL"
        ]
        if not failed_children:
            branch_score = score(path)
            if best_score is None or branch_score < best_score:
                best_branch = list(path)
                best_score = branch_score
            return
        for child in failed_children:
            path.append(child)
            visit(child, path)
            path.pop()

    visit(test_node, [test_node])
    return best_branch or [test_node]


def build_failure_path(
    run: NormalizedRun,
    *,
    selector: str | None,
    budget: int = DEFAULT_BUDGET,
) -> FailurePathPayload:
    children = _children_lookup(run)
    messages_lookup = _messages_by_parent(run)
    test_node = _find_test(run, selector)
    chain = _best_failed_branch(test_node, children, messages_lookup)
    seen_messages: set[str] = set()
    key_messages: list[dict[str, Any]] = []
    message_truncated = False
    budget_truncated = False
    for node in chain:
        for message in messages_lookup.get(node.id, []):
            normalized = message.message.strip()
            if not normalized or normalized in seen_messages:
                continue
            seen_messages.add(normalized)
            shortened = truncate_text(message.message, 360)
            if shortened != message.message:
                message_truncated = True
            key_messages.append(
                {
                    "message_id": message.id,
                    "level": message.level,
                    "message": shortened,
                    "ref_uri": message.ref_uri,
                }
            )
    if test_node.message and test_node.message not in seen_messages:
        shortened = truncate_text(test_node.message, 360)
        if shortened != test_node.message:
            message_truncated = True
        key_messages.append(
            {
                "message_id": f"{test_node.id}-message",
                "level": "FAIL",
                "message": shortened,
                "ref_uri": test_node.ref_uri,
            }
        )
    payload = FailurePathPayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=message_truncated or budget_truncated,
        message_truncated=message_truncated,
        budget_truncated=budget_truncated,
        page_truncated=False,
        selected_test_id=test_node.id,
        selected_test_name=test_node.longname or test_node.name,
        failure_chain=[
            {
                "node_id": node.id,
                "kind": node.kind,
                "name": node.name,
                "status": node.status,
                "ref_uri": node.ref_uri,
            }
            for node in chain
        ],
        key_messages=key_messages[:10],
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > budget:
        for max_chars in (180, 90, 45):
            message_truncated = (
                _shrink_messages(payload.key_messages, max_chars) or message_truncated
            )
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
            if payload.estimated_tokens <= budget:
                break
        while payload.estimated_tokens > budget and len(payload.key_messages) > 1:
            payload.key_messages = payload.key_messages[: max(1, len(payload.key_messages) // 2)]
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.budget_truncated = True
        payload.message_truncated = message_truncated
        payload.truncated = (
            payload.message_truncated or payload.budget_truncated or payload.page_truncated
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    return payload


def _find_node(run: NormalizedRun, selector: str) -> NodeRecord:
    try:
        return _node_lookup(run)[selector]
    except KeyError as exc:
        raise TestNotFoundError(selector) from exc


def build_step_window(
    run: NormalizedRun,
    *,
    selector: str,
    cursor: str | None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> StepWindowPayload:
    selected_node = _find_node(run, selector)
    test_node = (
        selected_node
        if selected_node.kind == "TEST"
        else _find_test(run, selected_node.owner_test_id)
    )
    offset = decode_cursor(cursor)
    size = _clamp_page_size(page_size, default=DEFAULT_PAGE_SIZE)
    items: list[dict[str, Any]] = []
    message_truncated = False
    budget_truncated = False
    for node in sorted(run.nodes, key=lambda item: item.sequence):
        if node.owner_test_id != test_node.id:
            continue
        items.append(
            {
                "kind": "node",
                "node_id": node.id,
                "node_kind": node.kind,
                "name": node.name,
                "status": node.status,
                "message": truncate_text(node.message, 240),
                "library": node.libname,
                "args": [truncate_text(value, 160) for value in node.args[:6]],
                "assign": node.assign,
                "phase": node.phase,
                "parent_id": node.parent_id,
                "elapsed_ms": node.elapsed_ms,
                "sequence": node.sequence,
                "ref_uri": node.ref_uri,
            }
        )
    for message in sorted(run.messages, key=lambda item: item.sequence):
        if message.owner_test_id != test_node.id:
            continue
        shortened = truncate_text(message.message, 240)
        if shortened != message.message:
            message_truncated = True
        items.append(
            {
                "kind": "message",
                "message_id": message.id,
                "level": message.level,
                "message": shortened,
                "sequence": message.sequence,
                "ref_uri": message.ref_uri,
            }
        )
    items.sort(key=lambda item: item["sequence"])
    if cursor is None and selected_node.id != test_node.id:
        selected_index = next(
            (
                index
                for index, item in enumerate(items)
                if item.get("kind") == "node" and item.get("node_id") == selected_node.id
            ),
            0,
        )
        offset = max(0, selected_index - size // 2)
    page = items[offset : offset + size]
    next_cursor = encode_cursor(offset + size) if offset + size < len(items) else None
    page_truncated = next_cursor is not None
    payload = StepWindowPayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=message_truncated or budget_truncated or page_truncated,
        message_truncated=message_truncated,
        budget_truncated=budget_truncated,
        page_truncated=page_truncated,
        test_id=test_node.id,
        test_name=test_node.longname or test_node.name,
        selected_node_id=selected_node.id,
        selected_node_name=selected_node.longname or selected_node.name,
        items=page,
        next_cursor=next_cursor,
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > budget:
        for max_chars in (120, 60, 30):
            message_truncated = _shrink_messages(payload.items, max_chars) or message_truncated
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
            if payload.estimated_tokens <= budget:
                break
        while payload.estimated_tokens > budget and len(payload.items) > 1:
            new_size = max(1, len(payload.items) // 2)
            selected_index = next(
                (
                    index
                    for index, item in enumerate(payload.items)
                    if item.get("kind") == "node"
                    and item.get("node_id") == selected_node.id
                ),
                0,
            )
            start = max(
                0,
                min(
                    selected_index - new_size // 2,
                    len(payload.items) - new_size,
                ),
            )
            payload.items = payload.items[start : start + new_size]
            offset += start
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.next_cursor = (
            encode_cursor(offset + len(payload.items))
            if offset + len(payload.items) < len(items)
            else None
        )
        payload.budget_truncated = True
        payload.page_truncated = payload.next_cursor is not None
        payload.message_truncated = message_truncated
        payload.truncated = (
            payload.message_truncated or payload.budget_truncated or payload.page_truncated
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    return payload


def build_search_payload(
    run: NormalizedRun,
    *,
    query: str,
    level: str | None,
    results: list[dict[str, Any]],
    has_more: bool,
    offset: int,
) -> SearchMessagesPayload:
    payload = SearchMessagesPayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=False,
        message_truncated=False,
        budget_truncated=False,
        page_truncated=has_more,
        query=query,
        level=level,
        results=[],
        next_cursor=encode_cursor(offset + len(results)) if has_more else None,
    )
    for item in results:
        shortened = truncate_text(item["message"], 240)
        if shortened != item["message"]:
            payload.message_truncated = True
        payload.results.append(
            {
                "message_id": item["message_id"],
                "owner_test_id": item["owner_test_id"],
                "node_id": item["node_id"],
                "level": item["level"],
                "message": shortened,
                "timestamp": item["timestamp"],
                "ref_uri": item["ref_uri"],
            }
        )
    payload.truncated = (
        payload.message_truncated or payload.budget_truncated or payload.page_truncated
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    return payload

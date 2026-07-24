"""View builders and cursor helpers."""

from __future__ import annotations

import base64
import json
from collections import defaultdict
from typing import Any

from rf_log_mcp.constants import (
    DEFAULT_BUDGET,
    DEFAULT_PAGE_SIZE,
    ITERATION_COMPRESSION_THRESHOLD,
)
from rf_log_mcp.domain.models import ErrorRecord, MessageRecord, NodeRecord, NormalizedRun
from rf_log_mcp.domain.schemas import (
    FailurePathPayload,
    SearchMessagesPayload,
    StepWindowPayload,
    SummaryPayload,
    TreePayload,
)
from rf_log_mcp.errors import (
    InvalidCursorError,
    InvalidProjectionError,
    NodeNotFoundError,
    NodeOutsideTestError,
    TestNotFoundError,
)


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


def _encode_tree_cursor(
    offset: int, *, run_id: int, selector: str | None, projection: str
) -> str:
    raw = json.dumps(
        {
            "offset": offset,
            "run_id": run_id,
            "selector": selector,
            "projection": projection,
            "sort": "sequence",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_tree_cursor(
    cursor: str | None, *, run_id: int, selector: str | None, projection: str
) -> int:
    if not cursor:
        return 0
    padding = "=" * (-len(cursor) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(f"{cursor}{padding}").decode("utf-8"))
    except Exception as exc:
        raise InvalidCursorError() from exc
    expected = {
        "run_id": run_id,
        "selector": selector,
        "projection": projection,
        "sort": "sequence",
    }
    if any(data.get(key) != value for key, value in expected.items()):
        raise InvalidCursorError("Cursor does not belong to this tree query.")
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
        raise NodeNotFoundError(selector) from exc


def build_step_window(
    run: NormalizedRun,
    *,
    selector: str,
    cursor: str | None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> StepWindowPayload:
    selected_node = _find_node(run, selector)
    if selected_node.kind == "TEST":
        test_node = selected_node
    elif selected_node.owner_test_id:
        test_node = _find_test(run, selected_node.owner_test_id)
    else:
        raise NodeOutsideTestError(selected_node.id)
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
            payload.items = payload.items[: max(1, len(payload.items) // 2)]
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


def _entry_severity(level: str | None, status: str | None = None) -> int:
    severity = _level_severity(level)
    if (status or "").upper() == "FAIL":
        severity = max(severity, _level_severity("FAIL"))
    return severity


def _tree_indexes(run: NormalizedRun) -> tuple[
    dict[str, NodeRecord],
    dict[str, list[NodeRecord]],
    dict[str, list[MessageRecord]],
    dict[str, list[ErrorRecord]],
]:
    nodes = _node_lookup(run)
    children: dict[str, list[NodeRecord]] = defaultdict(list)
    messages: dict[str, list[MessageRecord]] = defaultdict(list)
    errors: dict[str, list[ErrorRecord]] = defaultdict(list)
    for node in sorted(run.nodes, key=lambda item: item.sequence):
        if node.parent_id is not None:
            children[node.parent_id].append(node)
    for item in sorted(run.messages, key=lambda value: value.sequence):
        messages[item.parent_id or "run"].append(item)
    for item in sorted(run.errors, key=lambda value: value.sequence):
        errors[item.parent_id or "run"].append(item)
    return nodes, children, messages, errors


def _tree_aggregates(
    nodes: dict[str, NodeRecord],
    children: dict[str, list[NodeRecord]],
    messages: dict[str, list[MessageRecord]],
    errors: dict[str, list[ErrorRecord]],
) -> dict[str, tuple[int, int]]:
    result: dict[str, tuple[int, int]] = {}
    visiting: set[str] = set()

    def visit(node_id: str) -> tuple[int, int]:
        if node_id in result:
            return result[node_id]
        if node_id in visiting:  # Defensive protection for corrupt imported data.
            return 0, 0
        visiting.add(node_id)
        node = nodes[node_id]
        severity = _entry_severity(None, node.status)
        failed_count = int((node.status or "").upper() == "FAIL")
        for message in messages.get(node_id, []):
            severity = max(severity, _entry_severity(message.level))
        for error in errors.get(node_id, []):
            severity = max(severity, _entry_severity(error.level))
            failed_count += int(error.level.upper() in {"ERROR", "FAIL"})
        for child in children.get(node_id, []):
            child_severity, child_failures = visit(child.id)
            severity = max(severity, child_severity)
            failed_count += child_failures
        visiting.remove(node_id)
        result[node_id] = severity, failed_count
        return result[node_id]

    for node_id in nodes:
        visit(node_id)
    return result


def _severity_name(severity: int) -> str | None:
    return {4: "ERROR", 3: "FAIL", 2: "WARN", 1: "INFO"}.get(severity)


def _node_tree_item(
    node: NodeRecord,
    *,
    children: dict[str, list[NodeRecord]],
    messages: dict[str, list[MessageRecord]],
    errors: dict[str, list[ErrorRecord]],
    aggregates: dict[str, tuple[int, int]],
) -> dict[str, Any]:
    severity, failures = aggregates[node.id]
    direct_count = (
        len(children.get(node.id, []))
        + len(messages.get(node.id, []))
        + len(errors.get(node.id, []))
    )
    item: dict[str, Any] = {
        "node_id": node.id,
        "parent_id": node.parent_id,
        "owner_test_id": node.owner_test_id,
        "sequence": node.sequence,
        "kind": node.kind,
        "keyword_type": node.keyword_type,
        "name": node.name,
        "status": node.status,
        "elapsed_ms": node.elapsed_ms,
        "libname": node.libname,
        "child_count": direct_count,
        "failed_descendant_count": failures
        - int((node.status or "").upper() == "FAIL"),
        "max_descendant_level": _severity_name(severity),
        "has_children": direct_count > 0,
        "ref_uri": node.ref_uri,
        "expand_selector": node.id if direct_count else None,
    }
    optional = {
        "args": node.args,
        "assign": node.assign,
        "flavor": node.flavor,
        "variables": node.variables,
        "values": node.values,
        "condition": node.condition,
        "patterns": node.patterns,
        "pattern_type": node.pattern_type,
        "variable_name": node.variable_name,
        "variable_value": node.variable_value,
        "scope": node.scope,
        "separator": node.separator,
    }
    item.update({key: value for key, value in optional.items() if value not in (None, [], "")})
    return {key: value for key, value in item.items() if value is not None}


def _message_tree_item(message: MessageRecord) -> dict[str, Any]:
    return {
        "node_id": message.id,
        "parent_id": message.parent_id,
        "owner_test_id": message.owner_test_id,
        "sequence": message.sequence,
        "kind": "MESSAGE",
        "name": truncate_text(message.message, 240),
        "level": message.level,
        "timestamp": message.timestamp,
        "is_html": message.html,
        "child_count": 0,
        "failed_descendant_count": 0,
        "max_descendant_level": message.level.upper(),
        "has_children": False,
        "ref_uri": message.ref_uri,
    }


def _error_tree_item(error: ErrorRecord) -> dict[str, Any]:
    return {
        "node_id": error.id,
        "parent_id": error.parent_id,
        "owner_test_id": None,
        "sequence": error.sequence,
        "kind": "ERROR",
        "name": truncate_text(error.message, 240),
        "status": "FAIL",
        "level": error.level,
        "timestamp": error.timestamp,
        "child_count": 0,
        "failed_descendant_count": 0,
        "max_descendant_level": error.level.upper(),
        "has_children": False,
        "ref_uri": error.ref_uri,
    }


def _raw_tree_items(
    parent_id: str,
    *,
    children: dict[str, list[NodeRecord]],
    messages: dict[str, list[MessageRecord]],
    errors: dict[str, list[ErrorRecord]],
    aggregates: dict[str, tuple[int, int]],
) -> list[dict[str, Any]]:
    items = [
        _node_tree_item(
            node,
            children=children,
            messages=messages,
            errors=errors,
            aggregates=aggregates,
        )
        for node in children.get(parent_id, [])
    ]
    items.extend(_message_tree_item(item) for item in messages.get(parent_id, []))
    items.extend(_error_tree_item(item) for item in errors.get(parent_id, []))
    return sorted(items, key=lambda item: item["sequence"])


def _project_tree_items(items: list[dict[str, Any]], projection: str) -> list[dict[str, Any]]:
    if projection == "all":
        return items
    threshold = _level_severity("FAIL" if projection == "failures" else "WARN")
    return [
        item
        for item in items
        if _entry_severity(item.get("level"), item.get("status")) >= threshold
        or _level_severity(item.get("max_descendant_level")) >= threshold
        or (projection == "failures" and item.get("failed_descendant_count", 0) > 0)
    ]


def _compress_iterations(
    items: list[dict[str, Any]], parent_id: str
) -> list[dict[str, Any]]:
    compressed: list[dict[str, Any]] = []
    index = 0
    while index < len(items):
        item = items[index]
        if not (
            item.get("kind") == "ITERATION"
            and item.get("status") == "PASS"
            and _level_severity(item.get("max_descendant_level")) < _level_severity("WARN")
        ):
            compressed.append(item)
            index += 1
            continue
        end = index + 1
        while end < len(items):
            candidate = items[end]
            if not (
                candidate.get("kind") == "ITERATION"
                and candidate.get("status") == "PASS"
                and _level_severity(candidate.get("max_descendant_level"))
                < _level_severity("WARN")
            ):
                break
            end += 1
        run = items[index:end]
        if len(run) < ITERATION_COMPRESSION_THRESHOLD:
            compressed.extend(run)
        else:
            group_id = f"ig:{parent_id}:{run[0]['sequence']}-{run[-1]['sequence']}"
            compressed.append(
                {
                    "group_id": group_id,
                    "node_id": group_id,
                    "parent_id": parent_id,
                    "sequence": run[0]["sequence"],
                    "kind": "ITERATION_GROUP",
                    "name": f"{len(run)} passing iterations",
                    "status": "PASS",
                    "count": len(run),
                    "first_node_id": run[0]["node_id"],
                    "last_node_id": run[-1]["node_id"],
                    "child_count": len(run),
                    "failed_descendant_count": 0,
                    "has_children": True,
                    "expand_selector": group_id,
                }
            )
        index = end
    return compressed


def build_tree(
    run: NormalizedRun,
    *,
    selector: str | None,
    projection: str = "all",
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> TreePayload:
    projection = projection.lower()
    if projection not in {"all", "failures", "warnings"}:
        raise InvalidProjectionError(projection)
    if run.run_id is None:  # pragma: no cover - builders receive stored runs
        raise ValueError("Tree view requires a stored run.")
    nodes, children, messages, errors = _tree_indexes(run)
    aggregates = _tree_aggregates(nodes, children, messages, errors)

    group_items: list[dict[str, Any]] | None = None
    group_summary: dict[str, Any] | None = None
    if selector and selector.startswith("ig:"):
        for parent_id in nodes:
            raw = _raw_tree_items(
                parent_id,
                children=children,
                messages=messages,
                errors=errors,
                aggregates=aggregates,
            )
            for item in _compress_iterations(raw, parent_id):
                if item.get("group_id") == selector:
                    first = item["first_node_id"]
                    last = item["last_node_id"]
                    first_index = next(
                        i for i, raw_item in enumerate(raw) if raw_item["node_id"] == first
                    )
                    last_index = next(
                        i for i, raw_item in enumerate(raw) if raw_item["node_id"] == last
                    )
                    group_items = raw[first_index : last_index + 1]
                    group_summary = item
                    break
            if group_items is not None:
                break
        if group_items is None or group_summary is None:
            raise NodeNotFoundError(selector)
        current_node = group_summary
        all_items = group_items
    else:
        selected_id = selector or "run"
        try:
            selected = nodes[selected_id]
        except KeyError as exc:
            raise NodeNotFoundError(selected_id) from exc
        current_node = _node_tree_item(
            selected,
            children=children,
            messages=messages,
            errors=errors,
            aggregates=aggregates,
        )
        raw = _raw_tree_items(
            selected_id,
            children=children,
            messages=messages,
            errors=errors,
            aggregates=aggregates,
        )
        all_items = _compress_iterations(_project_tree_items(raw, projection), selected_id)

    offset = _decode_tree_cursor(
        cursor,
        run_id=run.run_id,
        selector=selector,
        projection=projection,
    )
    size = _clamp_page_size(page_size, default=DEFAULT_PAGE_SIZE)
    page = all_items[offset : offset + size]
    consumed = len(page)
    next_cursor = (
        _encode_tree_cursor(
            offset + consumed,
            run_id=run.run_id,
            selector=selector,
            projection=projection,
        )
        if offset + consumed < len(all_items)
        else None
    )
    message_truncated = any(
        item.get("kind") in {"MESSAGE", "ERROR"} and str(item.get("name", "")).endswith("...")
        for item in page
    )
    payload = TreePayload(
        input_profile=run.metadata.input_profile,
        run_id=run.run_id,
        estimated_tokens=0,
        truncated=message_truncated or next_cursor is not None,
        message_truncated=message_truncated,
        budget_truncated=False,
        page_truncated=next_cursor is not None,
        selector=selector,
        projection=projection,
        current_node=current_node,
        items=page,
        next_cursor=next_cursor,
    )
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    while payload.estimated_tokens > budget and len(payload.items) > 1:
        payload.items = payload.items[: max(1, len(payload.items) // 2)]
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > budget or len(payload.items) < consumed:
        payload.next_cursor = (
            _encode_tree_cursor(
                offset + len(payload.items),
                run_id=run.run_id,
                selector=selector,
                projection=projection,
            )
            if offset + len(payload.items) < len(all_items)
            else None
        )
        payload.budget_truncated = True
        payload.page_truncated = payload.next_cursor is not None
        payload.truncated = True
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

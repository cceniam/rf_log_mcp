"""Shared, linear-time indexes for all higher-level analysis views."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from rf_log_mcp.domain.models import MessageRecord, NodeRecord, NormalizedRun

_ASSIGNMENT_RE = re.compile(r"^\s*([$@&]\{[^}]+\})\s*=\s?(.*)\Z", re.DOTALL)
_VARIABLE_RE = re.compile(r"[$@&]\{([^}]+)\}")
_DOLLAR_VARIABLE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def base_variable(token: str) -> str:
    match = _VARIABLE_RE.search(token)
    if not match:
        dollar = _DOLLAR_VARIABLE_RE.search(token)
        return "${" + dollar.group(1) + "}" if dollar else token
    body = re.split(r"[.\[]", match.group(1), maxsplit=1)[0]
    return "${" + body + "}"


def variables_in(values: Iterable[str | None]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not value:
            continue
        for match in _VARIABLE_RE.finditer(value):
            variable = base_variable(match.group(0))
            if variable.casefold() not in seen:
                seen.add(variable.casefold())
                result.append(variable)
        for match in _DOLLAR_VARIABLE_RE.finditer(value):
            variable = "${" + match.group(1) + "}"
            if variable.casefold() not in seen:
                seen.add(variable.casefold())
                result.append(variable)
    return result


def is_descendant_id(node_id: str, parent_id: str) -> bool:
    return node_id == parent_id or node_id.startswith(f"{parent_id}-")


@dataclass(slots=True)
class AssignmentEvent:
    variable: str
    value: str
    sequence: int
    node_id: str
    owner_test_id: str | None
    iteration_id: str | None
    ref_uri: str
    producer: str
    source_kind: str
    expression: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "variable": self.variable,
            "value": self.value,
            "sequence": self.sequence,
            "node_id": self.node_id,
            "owner_test_id": self.owner_test_id,
            "iteration_id": self.iteration_id,
            "ref_uri": self.ref_uri,
            "producer": self.producer,
            "source_kind": self.source_kind,
            "expression": self.expression,
        }


@dataclass(slots=True)
class AnalysisContext:
    run: NormalizedRun
    ordered_nodes: list[NodeRecord] = field(init=False)
    node_sequences: list[int] = field(init=False)
    nodes_by_id: dict[str, NodeRecord] = field(init=False)
    messages_by_parent: dict[str | None, list[MessageRecord]] = field(init=False)
    children_by_parent: dict[str | None, list[NodeRecord]] = field(init=False)
    effective_parent_by_id: dict[str, str | None] = field(init=False)
    iteration_by_node_id: dict[str, str | None] = field(init=False)
    assignments: list[AssignmentEvent] = field(init=False)
    assignment_history: dict[tuple[str, str], list[AssignmentEvent]] = field(init=False)
    assignment_sequences: dict[tuple[str, str], list[int]] = field(init=False)
    cache: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        ordered = sorted(self.run.nodes, key=lambda item: item.sequence)
        self.ordered_nodes = ordered
        self.node_sequences = [node.sequence for node in ordered]
        self.nodes_by_id = {node.id: node for node in ordered}
        self.messages_by_parent = defaultdict(list)
        for message in sorted(self.run.messages, key=lambda item: item.sequence):
            self.messages_by_parent[message.parent_id].append(message)
        self.children_by_parent = defaultdict(list)
        self.effective_parent_by_id = {}
        known_ids = set(self.nodes_by_id)
        for node in ordered:
            parent_id = node.parent_id if node.parent_id in known_ids else None
            if parent_id is None:
                parts = node.id.split("-")
                for length in range(len(parts) - 1, 0, -1):
                    candidate = "-".join(parts[:length])
                    if candidate in known_ids:
                        parent_id = candidate
                        break
            self.effective_parent_by_id[node.id] = parent_id
            self.children_by_parent[parent_id].append(node)

        iteration_ids = {
            node.id
            for node in ordered
            if "ITERATION" in node.kind.upper()
        }
        self.iteration_by_node_id = {}
        for node in ordered:
            iteration_id = None
            parts = node.id.split("-")
            for length in range(len(parts), 0, -1):
                candidate = "-".join(parts[:length])
                if candidate in iteration_ids:
                    iteration_id = candidate
                    break
            self.iteration_by_node_id[node.id] = iteration_id

        self.assignments = self._collect_assignments(ordered)
        history: dict[tuple[str, str], list[AssignmentEvent]] = defaultdict(list)
        for event in self.assignments:
            for scope in self._event_scopes(event):
                history[(scope, event.variable.casefold())].append(event)
        self.assignment_history = dict(history)
        self.assignment_sequences = {
            key: [event.sequence for event in events]
            for key, events in self.assignment_history.items()
        }

    def _collect_assignments(
        self,
        ordered_nodes: list[NodeRecord],
    ) -> list[AssignmentEvent]:
        events: list[AssignmentEvent] = []
        for node in ordered_nodes:
            if not node.assign:
                continue
            direct_messages = self.messages_by_parent.get(node.id, [])
            parsed: dict[str, tuple[str, MessageRecord]] = {}
            for message in direct_messages:
                match = _ASSIGNMENT_RE.match(message.message)
                if match:
                    parsed[base_variable(match.group(1)).casefold()] = (
                        match.group(2),
                        message,
                    )
            for variable in node.assign:
                normalized = base_variable(variable)
                value_and_message = parsed.get(normalized.casefold())
                if value_and_message is None and len(node.assign) == 1 and direct_messages:
                    fallback = _ASSIGNMENT_RE.match(direct_messages[-1].message)
                    if fallback:
                        value_and_message = (fallback.group(2), direct_messages[-1])
                if value_and_message is None:
                    continue
                value, message = value_and_message
                source_kind = self._infer_source_kind(node.name, node.args)
                events.append(
                    AssignmentEvent(
                        variable=normalized,
                        value=value,
                        sequence=node.sequence,
                        node_id=node.id,
                        owner_test_id=node.owner_test_id,
                        iteration_id=self.iteration_by_node_id.get(node.id),
                        ref_uri=message.ref_uri,
                        producer=node.name,
                        source_kind=source_kind,
                        expression=list(node.args),
                    )
                )
        return events

    @staticmethod
    def _infer_source_kind(producer: str, expression: list[str]) -> str:
        text = " ".join((producer, *expression)).casefold()
        if any(
            marker in text
            for marker in (
                "parse_server_report",
                "解析巡检",
                "pdf",
                "report",
                "fist_info",
                "${fist_",
                "$fist_",
            )
        ):
            return "artifact_parsed"
        if any(
            marker in text
            for marker in (
                "redfish",
                "hdm",
                "rest ",
                "api",
                "get_server",
                "fist_get",
                "fist_post",
                "${hdm_",
                "$hdm_",
            )
        ):
            return "system_api"
        if variables_in(expression):
            return "derived"
        if producer.casefold() == "evaluate":
            return "derived"
        return "runtime"

    @staticmethod
    def _scope_name(
        iteration_id: str | None,
        owner_test_id: str | None,
    ) -> str:
        if iteration_id:
            return f"iteration:{iteration_id}"
        if owner_test_id:
            return f"test:{owner_test_id}"
        return "run"

    def _event_scopes(self, event: AssignmentEvent) -> list[str]:
        scopes = [
            self._scope_name(event.iteration_id, event.owner_test_id),
        ]
        if event.iteration_id and event.owner_test_id:
            scopes.append(f"test:{event.owner_test_id}")
        scopes.append("run")
        return list(dict.fromkeys(scopes))

    def scopes_for_node(self, node: NodeRecord) -> list[str]:
        iteration_id = self.iteration_by_node_id.get(node.id)
        scopes = [self._scope_name(iteration_id, node.owner_test_id)]
        if iteration_id and node.owner_test_id:
            scopes.append(f"test:{node.owner_test_id}")
        scopes.append("run")
        return list(dict.fromkeys(scopes))

    def latest_assignment(
        self,
        node: NodeRecord,
        variable: str,
    ) -> AssignmentEvent | None:
        key = base_variable(variable).casefold()
        for scope in self.scopes_for_node(node):
            events = self.assignment_history.get((scope, key), [])
            if not events:
                continue
            sequences = self.assignment_sequences[(scope, key)]
            index = bisect_right(sequences, node.sequence) - 1
            if index >= 0:
                return events[index]
        return None

    def resolve_context(
        self,
        node: NodeRecord,
        variables: Iterable[str],
        *,
        limit: int = 8,
        max_value_chars: int = 120,
    ) -> dict[str, str]:
        result: dict[str, str] = {}
        seen: set[str] = set()
        for value in variables:
            variable = base_variable(value)
            if variable.casefold() in seen:
                continue
            seen.add(variable.casefold())
            event = self.latest_assignment(node, variable)
            if event is None:
                continue
            text = event.value
            if len(text) > max_value_chars:
                text = f"{text[: max_value_chars - 3]}..."
            result[variable] = text
            if len(result) >= limit:
                break
        return result

    def ancestors(self, node: NodeRecord) -> list[NodeRecord]:
        ancestors: list[NodeRecord] = []
        current_id = node.id
        seen: set[str] = set()
        while current_id not in seen:
            seen.add(current_id)
            parent_id = self.effective_parent_by_id.get(current_id)
            if not parent_id:
                break
            parent = self.nodes_by_id.get(parent_id)
            if parent is None:
                break
            ancestors.append(parent)
            current_id = parent.id
        return ancestors

    def descendants(self, node_id: str) -> list[NodeRecord]:
        result: list[NodeRecord] = []
        stack = list(reversed(self.children_by_parent.get(node_id, [])))
        while stack:
            node = stack.pop()
            result.append(node)
            stack.extend(reversed(self.children_by_parent.get(node.id, [])))
        return result

    def trace_variable(
        self,
        node: NodeRecord,
        variable: str,
        *,
        max_depth: int = 4,
    ) -> list[dict[str, Any]]:
        steps: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def visit(current_node: NodeRecord, current_variable: str, depth: int) -> None:
            if depth > max_depth:
                return
            normalized = base_variable(current_variable)
            key = (current_node.id, normalized.casefold())
            if key in seen:
                return
            seen.add(key)
            event = self.latest_assignment(current_node, normalized)
            if event is None:
                return
            steps.append(
                {
                    "depth": depth,
                    "variable": event.variable,
                    "value": (
                        event.value
                        if len(event.value) <= 160
                        else f"{event.value[:157]}..."
                    ),
                    "producer": event.producer,
                    "source_kind": event.source_kind,
                    "expression": event.expression[:4],
                    "node_id": event.node_id,
                    "ref_uri": event.ref_uri,
                }
            )
            producer_node = self.nodes_by_id.get(event.node_id, current_node)
            for upstream in variables_in(event.expression):
                visit(producer_node, upstream, depth + 1)

        visit(node, variable, 0)
        return steps

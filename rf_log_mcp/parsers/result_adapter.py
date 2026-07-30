"""Robot Framework result parsing shared by XML and JSON inputs."""

from __future__ import annotations

import warnings
from collections.abc import Iterable, Mapping
from typing import Any

from robot.api import ExecutionResult, ResultVisitor
from robot.errors import DataError

from rf_log_mcp.domain.models import (
    ErrorRecord,
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.errors import InvalidJsonError, InvalidXmlError
from rf_log_mcp.parsers.gating import ProbedInput, sha256_file

_DEPRECATED_CONTROL_FLOW_CLASSES = {
    "Break",
    "Continue",
    "For",
    "ForIteration",
    "Group",
    "If",
    "IfBranch",
    "Return",
    "Try",
    "TryBranch",
    "Var",
    "While",
    "WhileIteration",
}

_KIND_ALIASES = {
    "FOR ITERATION": "ITERATION",
    "WHILE ITERATION": "WHILE_ITERATION",
    "IF/ELSE ROOT": "IF",
    "TRY/EXCEPT ROOT": "TRY",
}


def _model_class_name(model: Any) -> str:
    return model.__class__.__name__


def _safe_attr(model: Any, name: str, default: Any = None) -> Any:
    if _model_class_name(model) in _DEPRECATED_CONTROL_FLOW_CLASSES and name in {
        "args",
        "assign",
        "variables",
    }:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return getattr(model, name, default)
    return getattr(model, name, default)


def _uses_deprecated_keyword_metadata(model: Any) -> bool:
    return _model_class_name(model) in _DEPRECATED_CONTROL_FLOW_CLASSES


def _ref_uri(run_id: int | str, node_id: str) -> str:
    return f"rf://runs/{run_id}/nodes/{node_id}"


def _node_name(model: Any) -> str:
    class_name = _model_class_name(model)
    if class_name == "If":
        return "IF"
    if class_name == "Try":
        return "TRY"
    if class_name == "IfBranch":
        return f"IF {condition}" if (condition := _safe_attr(model, "condition")) else "IF"
    if class_name == "Return":
        return "RETURN"
    if class_name == "For":
        return "FOR"
    if class_name == "ForIteration":
        return "FOR ITERATION"
    if class_name == "TryBranch":
        return str(getattr(model, "type", None) or "TRY BRANCH")
    if class_name == "Break":
        return "BREAK"
    if class_name == "Continue":
        return "CONTINUE"
    return (
        _safe_attr(model, "kwname")
        or _safe_attr(model, "name")
        or _safe_attr(model, "type")
        or model.__class__.__name__
    )


def _node_longname(model: Any) -> str | None:
    return getattr(model, "longname", None) or getattr(model, "full_name", None)


def _node_libname(model: Any) -> str | None:
    if _uses_deprecated_keyword_metadata(model):
        return None
    return getattr(model, "libname", None)


def _node_tags(model: Any) -> list[str]:
    if _uses_deprecated_keyword_metadata(model):
        return []
    return list(getattr(model, "tags", []) or [])


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return [str(item) for item in value]
    except TypeError:
        return [str(value)]


def _node_kind(model: Any, fallback: str | None = None) -> str:
    raw = str(_safe_attr(model, "type") or fallback or _model_class_name(model)).upper()
    return _KIND_ALIASES.get(raw, raw.replace(" ", "_"))


def _node_args(model: Any) -> list[str]:
    if _model_class_name(model) != "Keyword":
        return []
    return _string_list(getattr(model, "args", []))


def _node_assign(model: Any) -> list[str]:
    if _model_class_name(model) not in {"Keyword", "For", "ForIteration", "Var"}:
        return []
    return _string_list(getattr(model, "assign", []))


def _node_source(model: Any) -> str | None:
    source = getattr(model, "source", None)
    return str(source) if source else None


def _node_line(model: Any) -> int | None:
    line = getattr(model, "lineno", None)
    try:
        return int(line) if line is not None else None
    except (TypeError, ValueError):
        return None


def _node_phase(model: Any) -> str:
    current = model
    while current is not None:
        node_type = str(getattr(current, "type", "") or "").upper()
        if node_type in {"SETUP", "TEARDOWN"}:
            return node_type
        if node_type == "TEST":
            return "BODY"
        current = getattr(current, "parent", None)
    return "SUITE"


def _node_failure_is_handled(model: Any) -> bool:
    current = getattr(model, "parent", None)
    while current is not None:
        node_type = str(getattr(current, "type", "") or "").upper()
        if node_type in {"TEST", "SUITE"}:
            break
        if str(getattr(current, "status", "") or "").upper() == "PASS":
            return True
        current = getattr(current, "parent", None)
    return False


def _owner_test_id(model: Any) -> str | None:
    current = model
    while current is not None:
        if getattr(current, "type", None) == "TEST":
            return getattr(current, "id", None)
        current = getattr(current, "parent", None)
    return None


def _elapsed_ms(model: Any) -> float | None:
    elapsed = getattr(model, "elapsed_time", None)
    if elapsed is None:
        return None
    try:
        return float(elapsed.total_seconds() * 1000)
    except AttributeError:
        return None


class _ResultCollector(ResultVisitor):
    def __init__(self, run_id: str, source_name: str) -> None:
        self.run_id = run_id
        self.sequence = 0
        self.nodes: list[NodeRecord] = [
            NodeRecord(
                id="run",
                parent_id=None,
                owner_test_id=None,
                kind="RUN",
                name=source_name,
                longname=source_name,
                status=None,
                message=None,
                keyword_type=None,
                libname=None,
                start_time=None,
                end_time=None,
                elapsed_ms=None,
                sequence=self._next_sequence(),
                ref_uri=_ref_uri(run_id, "run"),
            )
        ]
        self.messages: list[MessageRecord] = []
        self._synthetic_ids: dict[int, str] = {}

    def _next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence

    def _model_id(self, model: Any, *, create: bool = False) -> str | None:
        if model is None:
            return None
        model_id = _safe_attr(model, "id")
        if model_id:
            return str(model_id)
        identity = id(model)
        if create and identity not in self._synthetic_ids:
            self._synthetic_ids[identity] = f"synthetic-{len(self._synthetic_ids) + 1}"
        return self._synthetic_ids.get(identity)

    def _add_node(self, model: Any, *, kind: str | None = None) -> None:
        node_id = self._model_id(model, create=True)
        assert node_id is not None
        parent = _safe_attr(model, "parent")
        parent_id = self._model_id(parent) or "run"
        node_kind = _node_kind(model, kind)
        raw_assign = (
            _safe_attr(model, "assign")
            or _safe_attr(model, "variables")
            or _safe_attr(model, "variable")
        )
        variables = (
            [str(value) for value in raw_assign.keys()]
            if isinstance(raw_assign, Mapping)
            else _string_list(raw_assign)
        )
        raw_values = _safe_attr(model, "values")
        values = (
            [str(value) for value in raw_assign.values()]
            if node_kind == "ITERATION" and isinstance(raw_assign, Mapping)
            else _string_list(raw_values)
        )
        self.nodes.append(
            NodeRecord(
                id=node_id,
                parent_id=parent_id,
                owner_test_id=_owner_test_id(model),
                kind=kind or node_kind,
                name=_node_name(model),
                longname=_node_longname(model),
                status=_safe_attr(model, "status"),
                message=_safe_attr(model, "message"),
                keyword_type=_safe_attr(model, "type"),
                libname=_node_libname(model),
                start_time=_stringify_time(_safe_attr(model, "start_time")),
                end_time=_stringify_time(_safe_attr(model, "end_time")),
                elapsed_ms=_elapsed_ms(model),
                tags=_node_tags(model),
                sequence=self._next_sequence(),
                ref_uri=_ref_uri(self.run_id, node_id),
                args=_node_args(model),
                assign=variables,
                flavor=(
                    str(_safe_attr(model, "flavor"))
                    if _safe_attr(model, "flavor") is not None
                    else None
                ),
                variables=variables,
                values=values,
                phase=_node_phase(model),
                condition=(
                    str(_safe_attr(model, "condition"))
                    if _safe_attr(model, "condition") is not None
                    else None
                ),
                patterns=_string_list(_safe_attr(model, "patterns")),
                pattern_type=(
                    str(_safe_attr(model, "pattern_type"))
                    if _safe_attr(model, "pattern_type") is not None
                    else None
                ),
                variable_name=(
                    str(_safe_attr(model, "name"))
                    if node_kind == "VAR" and _safe_attr(model, "name") is not None
                    else None
                ),
                variable_value=(
                    _string_list(_safe_attr(model, "value")) if node_kind == "VAR" else []
                ),
                scope=(
                    str(_safe_attr(model, "scope"))
                    if _safe_attr(model, "scope") is not None
                    else None
                ),
                separator=(
                    str(_safe_attr(model, "separator"))
                    if _safe_attr(model, "separator") is not None
                    else None
                ),
                handled_failure=_node_failure_is_handled(model),
                source=_node_source(model),
                line=_node_line(model),
            )
        )

    def _add_message(self, model: Any) -> None:
        message_id = getattr(model, "id", None)
        if not message_id:
            return
        parent = getattr(model, "parent", None)
        parent_id = getattr(parent, "id", None)
        self.messages.append(
            MessageRecord(
                id=message_id,
                parent_id=parent_id,
                owner_test_id=_owner_test_id(model),
                level=getattr(model, "level", "INFO"),
                message=getattr(model, "message", ""),
                timestamp=_stringify_time(getattr(model, "timestamp", None)),
                html=bool(getattr(model, "html", False)),
                sequence=self._next_sequence(),
                ref_uri=_ref_uri(self.run_id, message_id),
            )
        )

    def start_suite(self, suite: Any) -> None:
        self._add_node(suite, kind="SUITE")

    def start_test(self, test: Any) -> None:
        self._add_node(test, kind="TEST")

    def start_keyword(self, keyword: Any) -> None:
        self._add_node(keyword, kind="KEYWORD")

    def start_for(self, node: Any) -> None:
        self._add_node(node)

    def start_for_iteration(self, node: Any) -> None:
        self._add_node(node)

    def start_if(self, node: Any) -> None:
        self._add_node(node)

    def start_if_branch(self, node: Any) -> None:
        self._add_node(node)

    def start_try(self, node: Any) -> None:
        self._add_node(node)

    def start_try_branch(self, node: Any) -> None:
        self._add_node(node)

    def start_while(self, node: Any) -> None:
        self._add_node(node)

    def start_while_iteration(self, node: Any) -> None:
        self._add_node(node)

    def start_group(self, node: Any) -> None:
        self._add_node(node)

    def start_break(self, node: Any) -> None:
        self._add_node(node)

    def start_continue(self, node: Any) -> None:
        self._add_node(node)

    def start_return(self, node: Any) -> None:
        self._add_node(node)

    def start_var(self, node: Any) -> None:
        self._add_node(node)

    def start_message(self, message: Any) -> None:
        self._add_message(message)


def _stringify_time(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _collect_errors(
    run_id: str, errors: Iterable[Any], collector: _ResultCollector
) -> list[ErrorRecord]:
    records: list[ErrorRecord] = []
    for item in errors:
        item_id = getattr(item, "id", None) or f"error-{len(records) + 1}"
        records.append(
            ErrorRecord(
                id=item_id,
                level=getattr(item, "level", "ERROR"),
                message=getattr(item, "message", ""),
                timestamp=_stringify_time(getattr(item, "timestamp", None)),
                ref_uri=_ref_uri(run_id, item_id),
                parent_id="run",
                sequence=collector._next_sequence(),
            )
        )
    return records


def _statistics_to_dict(statistics: Any) -> dict[str, Any]:
    """Normalize Robot 6 and Robot 7 statistics without version branching."""

    to_dict = getattr(statistics, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    total = getattr(statistics, "total", None)
    if total is None:
        return {}
    return {
        "total": {
            "total": int(getattr(total, "total", 0)),
            "pass": int(getattr(total, "passed", 0)),
            "fail": int(getattr(total, "failed", 0)),
            "skip": int(getattr(total, "skipped", 0)),
        }
    }


def parse_output_result(probed: ProbedInput) -> NormalizedRun:
    content_hash = probed.content_hash or sha256_file(probed.path)
    try:
        result = ExecutionResult(str(probed.path))
    except DataError as exc:
        if probed.source_format == "json":
            raise InvalidJsonError(str(exc)) from exc
        raise InvalidXmlError(str(exc)) from exc

    collector = _ResultCollector(content_hash, probed.path.name)
    result.visit(collector)
    metadata = RunMetadata(
        source_path=str(probed.path),
        source_name=probed.path.name,
        source_format=probed.source_format,
        generator=getattr(result, "generator", None) or probed.generator,
        generated=probed.generated,
        generation_time=_stringify_time(getattr(result, "generation_time", None)),
        rpa=probed.rpa if probed.rpa is not None else getattr(result, "rpa", None),
        schemaversion=probed.schemaversion,
        input_profile=probed.input_profile,
    )
    return NormalizedRun(
        run_id=None,
        content_hash=content_hash,
        metadata=metadata,
        statistics=_statistics_to_dict(result.statistics),
        nodes=collector.nodes,
        messages=collector.messages,
        errors=_collect_errors(content_hash, result.errors, collector),
    )

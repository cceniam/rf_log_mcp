"""Compare validation planned in Robot source with runtime execution evidence."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rf_log_mcp.advanced_analysis import _business_field
from rf_log_mcp.analysis_context import AnalysisContext

_CELL_SPLIT_RE = re.compile(r"(?:\t+|\s{2,})")
_CHECK_RE = re.compile(r"^check(?:[_\s-]*\d+)?$", re.IGNORECASE)
_WRAPPERS = {
    "runkeyword",
    "runkeywordandcontinueonfailure",
    "runkeywordandignoreerror",
    "runkeywordandreturnstatus",
}


def _normal(value: str) -> str:
    return re.sub(r"[\s_]+", "", value).casefold()


def _cells(line: str) -> list[str]:
    return [cell for cell in _CELL_SPLIT_RE.split(line.strip()) if cell]


def _is_assignment(cell: str) -> bool:
    return bool(re.fullmatch(r"[$@&]\{[^}]+\}=?|[$@&]\{[^}]+\}", cell))


def _is_assertion(name: str) -> bool:
    normalized = _normal(name)
    return (
        "should" in normalized
        or normalized in {"fail", "fatalerror"}
        or normalized.startswith("elementmust")
    )


def _unwrap(cells: list[str]) -> tuple[str, list[str]]:
    remaining = list(cells)
    while remaining and _is_assignment(remaining[0]):
        remaining.pop(0)
    if not remaining:
        return "", []
    name = remaining[0]
    args = remaining[1:]
    if _normal(name) in _WRAPPERS and args:
        name = args[0]
        args = args[1:]
    return name, args


def _signature(name: str, args: list[str]) -> str:
    message = next(
        (
            value
            for value in args
            if value.casefold().startswith(("msg=", "message="))
        ),
        "",
    )
    if message:
        return f"{_normal(name)}|{_normal(message)}"
    stable_args = [
        re.sub(r"\s+", " ", value.strip()).casefold()
        for value in args[:3]
    ]
    return f"{_normal(name)}|{'|'.join(stable_args)}"


@dataclass(slots=True)
class SourceStatement:
    line: int
    indent: int
    cells: list[str]
    conditions: list[str] = field(default_factory=list)

    @property
    def call(self) -> tuple[str, list[str]]:
        return _unwrap(self.cells)


@dataclass(slots=True)
class SourceBlock:
    name: str
    line: int
    kind: str
    statements: list[SourceStatement] = field(default_factory=list)


def parse_robot_source(path: Path) -> tuple[list[SourceBlock], dict[str, SourceBlock]]:
    lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    section = ""
    blocks: list[SourceBlock] = []
    current: SourceBlock | None = None
    conditions: list[tuple[int, str]] = []
    for line_number, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if stripped.startswith("***") and stripped.endswith("***"):
            section = stripped.strip("* ").casefold()
            current = None
            conditions.clear()
            continue
        if not stripped or stripped.startswith("#"):
            continue
        if section not in {"test cases", "tasks", "keywords"}:
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent == 0:
            current = SourceBlock(
                name=_cells(raw)[0],
                line=line_number,
                kind="test" if section in {"test cases", "tasks"} else "keyword",
            )
            blocks.append(current)
            conditions.clear()
            continue
        if current is None:
            continue
        cells = _cells(raw)
        if not cells:
            continue
        if cells[0] == "...":
            if current.statements:
                current.statements[-1].cells.extend(cells[1:])
            continue
        token = cells[0].upper()
        if token == "END":
            while conditions and conditions[-1][0] >= indent:
                conditions.pop()
            continue
        while conditions and conditions[-1][0] >= indent:
            conditions.pop()
        if token in {"IF", "ELSE IF"}:
            conditions.append((indent, " ".join(cells[1:])))
            continue
        if token == "ELSE":
            conditions.append((indent, "ELSE"))
            continue
        statement = SourceStatement(
            line=line_number,
            indent=indent,
            cells=cells,
            conditions=[value for _, value in conditions],
        )
        current.statements.append(statement)
    keywords = {
        _normal(block.name): block for block in blocks if block.kind == "keyword"
    }
    return [block for block in blocks if block.kind == "test"], keywords


def _reachable_keywords(
    root_name: str,
    keywords: dict[str, SourceBlock],
) -> list[tuple[list[str], SourceBlock]]:
    result: list[tuple[list[str], SourceBlock]] = []
    seen: set[str] = set()

    def visit(name: str, path: list[str]) -> None:
        normalized = _normal(name)
        if normalized in seen:
            return
        seen.add(normalized)
        block = keywords.get(normalized)
        if block is None:
            return
        call_path = [*path, block.name]
        result.append((call_path, block))
        for statement in block.statements:
            called_name, _ = statement.call
            if _normal(called_name) in keywords:
                visit(called_name, call_path)

    visit(root_name, [])
    return result


def _runtime_assertions_by_check(
    context: AnalysisContext,
    check_names: set[str],
) -> tuple[dict[str, list[Any]], list[Any]]:
    by_check: dict[str, list[Any]] = {name: [] for name in check_names}
    check_nodes = []
    for node in context.ordered_nodes:
        normalized = _normal(node.name)
        if normalized in check_names:
            check_nodes.append(node)
        if not _is_assertion(node.name):
            continue
        ancestor_names = {
            _normal(ancestor.name) for ancestor in context.ancestors(node)
        }
        for check_name in check_names & ancestor_names:
            by_check[check_name].append(node)
    return by_check, check_nodes


def build_source_validation_coverage(
    context: AnalysisContext,
    *,
    source_path: str | None,
    validation_gaps: list[dict[str, Any]],
) -> dict[str, Any]:
    run = context.run
    candidates = [Path(source_path).expanduser()] if source_path else [
        Path(node.source)
        for node in run.test_nodes
        if node.source
    ]
    source = next((path.resolve() for path in candidates if path.is_file()), None)
    if source is None:
        return {
            "source_path": source_path,
            "available": False,
            "reason": "Robot source file was not provided or is unavailable.",
            "checks": [],
            "counts": {},
        }
    tests, keywords = parse_robot_source(source)
    active_calls: list[dict[str, Any]] = []
    for test in tests:
        for statement in test.statements:
            called_name, args = statement.call
            if _CHECK_RE.fullmatch(called_name.strip()):
                active_calls.append(
                    {
                        "test_name": test.name,
                        "check_name": called_name,
                        "line": statement.line,
                        "args": args,
                    }
                )
    check_names = {_normal(item["check_name"]) for item in active_calls}
    runtime_by_check, runtime_check_nodes = _runtime_assertions_by_check(
        context,
        check_names,
    )
    executed_checks = {_normal(node.name) for node in runtime_check_nodes}
    gaps_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for gap in validation_gaps:
        key = (
            _normal(str(gap.get("assertion", ""))),
            str(gap.get("field", "")),
        )
        gaps_by_key.setdefault(key, []).append(gap)
    checks: list[dict[str, Any]] = []
    status_counts: dict[str, int] = {}
    matched_runtime_ids: set[str] = set()
    for call in active_calls:
        normalized_check = _normal(call["check_name"])
        assertions: list[dict[str, Any]] = []
        for call_path, block in _reachable_keywords(call["check_name"], keywords):
            for statement in block.statements:
                assertion_name, args = statement.call
                if not _is_assertion(assertion_name):
                    continue
                signature = _signature(assertion_name, args)
                matches = [
                    node
                    for node in runtime_by_check.get(normalized_check, [])
                    if _signature(node.name, list(node.args)) == signature
                ]
                matched_runtime_ids.update(node.id for node in matches)
                statuses = [(node.status or "NOT RUN").upper() for node in matches]
                source_field = _business_field(args)
                matching_gaps = gaps_by_key.get(
                    (_normal(assertion_name), source_field),
                    [],
                )
                gap_occurrences = sum(
                    int(gap.get("occurrence_count", 0))
                    for gap in matching_gaps
                )
                gap_types = sorted({str(gap.get("type")) for gap in matching_gaps})
                if normalized_check not in executed_checks:
                    status = "CHECK_KEYWORD_NOT_ENTERED"
                elif not matches:
                    status = (
                        "CONDITION_NEVER_SATISFIED"
                        if statement.conditions
                        else "PLANNED_CHECK_MISSING"
                    )
                elif all(value == "NOT RUN" for value in statuses):
                    status = "CONDITION_NEVER_SATISFIED"
                elif matching_gaps:
                    status = (
                        "INEFFECTIVE_EXECUTION"
                        if set(gap_types) == {"EMPTY_EQUALS_EMPTY"}
                        and gap_occurrences >= len(matches)
                        else "PARTIALLY_INEFFECTIVE"
                    )
                else:
                    status = "EXECUTED"
                status_counts[status] = status_counts.get(status, 0) + 1
                assertion_id = "vp_" + hashlib.sha1(
                    f"{source}|{statement.line}|{signature}".encode("utf-8")
                ).hexdigest()[:12]
                assertions.append(
                    {
                        "validation_point_id": assertion_id,
                        "assertion": assertion_name,
                        "args": args[:6],
                        "source_line": statement.line,
                        "keyword_path": call_path,
                        "conditions": statement.conditions,
                        "status": status,
                        "runtime_counts": {
                            value: statuses.count(value)
                            for value in sorted(set(statuses))
                        },
                        "validation_gap_types": gap_types,
                        "validation_gap_occurrences": gap_occurrences,
                        "runtime_node_ids": [node.id for node in matches[:20]],
                        "evidence_uris": [node.ref_uri for node in matches[:5]],
                    }
                )
        checks.append(
            {
                **call,
                "executed": normalized_check in executed_checks,
                "planned_assertions": len(assertions),
                "assertions": assertions,
            }
        )
    all_runtime_assertions = [
        node
        for values in runtime_by_check.values()
        for node in values
    ]
    unmapped_runtime = [
        {
            "node_id": node.id,
            "name": node.name,
            "status": node.status,
            "args": node.args[:6],
            "ref_uri": node.ref_uri,
        }
        for node in all_runtime_assertions
        if node.id not in matched_runtime_ids
    ]
    return {
        "source_path": str(source),
        "available": True,
        "active_check_count": len(active_calls),
        "active_checks": [
            {
                "test_name": item["test_name"],
                "check_name": item["check_name"],
                "line": item["line"],
            }
            for item in active_calls
        ],
        "checks": checks,
        "unmapped_runtime_assertions": unmapped_runtime[:50],
        "counts": {
            "planned_assertions": sum(
                check["planned_assertions"] for check in checks
            ),
            "runtime_assertions": len(all_runtime_assertions),
            "unmapped_runtime_assertions": len(unmapped_runtime),
            **status_counts,
        },
    }

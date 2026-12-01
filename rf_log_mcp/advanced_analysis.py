"""Higher-level evidence analysis built on the complete normalized run."""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import os
import re
import zipfile
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from rf_log_mcp.analysis_context import (
    AnalysisContext,
    base_variable,
    is_descendant_id,
    variables_in,
)
from rf_log_mcp.domain.models import MessageRecord, NodeRecord, NormalizedRun
from rf_log_mcp.domain.schemas import (
    ArtifactManifestPayload,
    SourceReferencesPayload,
    ValidationGapsPayload,
)
from rf_log_mcp.utils import (
    estimate_tokens as _estimate_tokens,
)
from rf_log_mcp.utils import (
    normalize_keyword_name as _normal_keyword,
)

_ASSIGNMENT_RE = re.compile(r"^\s*([$@&]\{[^}]+\})\s*=\s?(.*)\Z", re.DOTALL)
_VARIABLE_RE = re.compile(r"[$@&]\{([^}]+)\}")
_ARTIFACT_RE = re.compile(
    r"(?i)(?:file://)?"
    r"((?:[A-Z]:[\\/]|/)[^<>\"'\r\n]*?\."
    r"(?:pdf|zip|png|jpe?g|gif|bmp|csv|tsv|json|xml|log|txt|html?))"
)
_PYTHON_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_BUILTIN_LIBRARIES = {
    "builtins",
    "builtin",
    "collections",
    "datetime",
    "json",
    "math",
    "os",
    "pathlib",
    "re",
    "string",
    "sys",
    "time",
}
_EMPTY_VALUES = {"", "none", "${empty}", "null"}


def _node_lookup(run: NormalizedRun) -> dict[str, NodeRecord]:
    return {node.id: node for node in run.nodes}


def _messages_by_parent(run: NormalizedRun) -> dict[str | None, list[MessageRecord]]:
    result: dict[str | None, list[MessageRecord]] = defaultdict(list)
    for message in sorted(run.messages, key=lambda item: item.sequence):
        result[message.parent_id].append(message)
    return result


def _is_descendant_id(node_id: str, parent_id: str) -> bool:
    return is_descendant_id(node_id, parent_id)


def _base_variable(token: str) -> str:
    return base_variable(token)


def _variables_in(values: Iterable[str | None]) -> list[str]:
    return variables_in(values)


def _nearest_iteration(
    node: NodeRecord,
    run: NormalizedRun,
    *,
    context: AnalysisContext | None = None,
) -> str | None:
    analysis_context = context or AnalysisContext(run)
    return analysis_context.iteration_by_node_id.get(node.id)


def collect_assignment_events(
    run: NormalizedRun,
    *,
    context: AnalysisContext | None = None,
) -> list[dict[str, Any]]:
    analysis_context = context or AnalysisContext(run)
    return [event.to_dict() for event in analysis_context.assignments]


def _resolve_context(
    run: NormalizedRun,
    node: NodeRecord,
    variables: Iterable[str],
    *,
    events: list[dict[str, Any]] | None = None,
    context: AnalysisContext | None = None,
    limit: int = 8,
) -> dict[str, str]:
    del events
    analysis_context = context or AnalysisContext(run)
    return analysis_context.resolve_context(node, variables, limit=limit)


def resolved_context_for_failure(
    run: NormalizedRun,
    node: NodeRecord,
    message: str,
    *,
    events: list[dict[str, Any]] | None = None,
    context: AnalysisContext | None = None,
) -> dict[str, str]:
    variables = _variables_in([*node.args, node.condition, message])
    return _resolve_context(
        run,
        node,
        variables,
        events=events,
        context=context,
    )


def _assertion_spec(node: NodeRecord) -> tuple[str, list[str]] | None:
    name = node.name.strip()
    if name.casefold().startswith("should "):
        return name, list(node.args)
    if name.casefold() == "run keyword and continue on failure" and node.args:
        assertion = node.args[0].strip()
        if assertion.casefold().startswith("should "):
            return assertion, list(node.args[1:])
    return None


def _is_empty(value: str | None) -> bool:
    return value is None or value.strip().casefold() in _EMPTY_VALUES


def _business_field(values: Iterable[str]) -> str:
    text = " ".join(values)
    for pattern in (
        r"硬盘([^:：]{1,20}?)(?:不一致|为空|无法解析)",
        r"([^:：]{1,20}?)(?:不一致|为空|无法解析)",
    ):
        match = re.search(pattern, text)
        if match:
            field = match.group(1).strip()
            field = re.sub(r"^.*?硬盘", "", field)
            if field:
                return field
    return "unknown"


def _gap_key(gap_type: str, field: str, assertion: str) -> str:
    return "|".join((gap_type, field, assertion.casefold()))


def build_validation_gaps(
    run: NormalizedRun,
    *,
    budget: int = 1200,
    context: AnalysisContext | None = None,
) -> ValidationGapsPayload:
    """Detect checks that passed vacuously or were skipped after bad inputs."""

    analysis_context = context or AnalysisContext(run)
    parent_ids = {node.parent_id for node in run.nodes if node.parent_id}
    grouped: dict[str, dict[str, Any]] = {}

    def add_gap(
        gap_type: str,
        *,
        node: NodeRecord,
        assertion: str,
        field: str,
        context: dict[str, str],
        reason: str,
        fallback_only: bool = False,
    ) -> None:
        key = _gap_key(gap_type, field, assertion)
        gap = grouped.setdefault(
            key,
            {
                "type": gap_type,
                "severity": "high" if gap_type != "REQUIRED_OPERAND_EMPTY" else "warning",
                "field": field,
                "assertion": assertion,
                "reason": reason,
                "occurrence_count": 0,
                "fallback_only": False,
                "examples": [],
            },
        )
        gap["occurrence_count"] += 1
        gap["fallback_only"] = gap["fallback_only"] or fallback_only
        if len(gap["examples"]) < 2:
            gap["examples"].append(
                {
                    "test_id": node.owner_test_id,
                    "node_id": node.id,
                    "condition": node.condition,
                    "resolved_context": context,
                    "ref_uri": node.ref_uri,
                }
            )

    # A passing equality check with two empty resolved operands is not evidence.
    for node in run.nodes:
        if node.id in parent_ids or (node.status or "").upper() != "PASS":
            continue
        spec = _assertion_spec(node)
        if spec is None:
            continue
        assertion, args = spec
        if "equal" not in assertion.casefold() or len(args) < 2:
            continue
        operand_vars = [_base_variable(arg) for arg in args[:2]]
        if any(not _VARIABLE_RE.search(arg) for arg in args[:2]):
            continue
        resolved = _resolve_context(
            run,
            node,
            operand_vars,
            context=analysis_context,
        )
        if len(resolved) != 2 or not all(_is_empty(value) for value in resolved.values()):
            continue
        field = _business_field(args)
        add_gap(
            "EMPTY_EQUALS_EMPTY",
            node=node,
            assertion=assertion,
            field=field,
            context=resolved,
            reason="Both resolved operands are empty, so the PASS does not validate data.",
        )

    # A NOT RUN IF branch containing an assertion can hide an unvalidated field.
    for branch in run.nodes:
        if branch.kind.upper() != "IF" or (branch.status or "").upper() != "NOT RUN":
            continue
        descendants = [
            node
            for node in analysis_context.descendants(branch.id)
            if (node.status or "").upper() == "NOT RUN" and _assertion_spec(node) is not None
        ]
        if not descendants:
            continue
        condition_vars = _variables_in([branch.condition])
        condition_context = _resolve_context(
            run,
            branch,
            condition_vars,
            context=analysis_context,
        )
        for assertion_node in descendants[:1]:
            assertion, args = _assertion_spec(assertion_node) or ("assertion", [])
            all_vars = condition_vars + _variables_in(args)
            resolved = _resolve_context(
                run,
                branch,
                all_vars,
                context=analysis_context,
            )
            field = _business_field(args)
            has_none = any(
                value.strip().casefold() == "none" for value in condition_context.values()
            )
            empty_values = [value for value in condition_context.values() if _is_empty(value)]
            non_empty_values = [
                value for value in condition_context.values() if not _is_empty(value)
            ]
            if has_none:
                gap_type = "PARSE_FAILED_THEN_SKIPPED"
                reason = "A parser result is None and the guarded assertion was NOT RUN."
            elif empty_values and non_empty_values:
                gap_type = "REQUIRED_OPERAND_EMPTY"
                reason = "One required operand is empty and the guarded assertion was NOT RUN."
            else:
                continue
            iteration_id = _nearest_iteration(
                branch,
                run,
                context=analysis_context,
            )
            fallback_only = any(
                node.name.casefold() == "log"
                and (node.status or "").upper() == "PASS"
                and (not iteration_id or _is_descendant_id(node.id, iteration_id))
                and branch.sequence <= node.sequence <= branch.sequence + 12
                for node in analysis_context.ordered_nodes[
                    bisect_right(
                        analysis_context.node_sequences, branch.sequence - 1
                    ) : bisect_right(analysis_context.node_sequences, branch.sequence + 12)
                ]
            )
            add_gap(
                gap_type,
                node=branch,
                assertion=assertion,
                field=field,
                context=resolved,
                reason=reason,
                fallback_only=fallback_only,
            )

    gaps = sorted(
        grouped.values(),
        key=lambda item: (
            item["severity"] != "high",
            -item["occurrence_count"],
            item["type"],
            item["field"],
        ),
    )
    counts_by_type: dict[str, int] = defaultdict(int)
    for gap in gaps:
        counts_by_type[gap["type"]] += gap["occurrence_count"]
    payload = ValidationGapsPayload(
        input_profile=run.metadata.input_profile,
        run_id=int(run.run_id or 0),
        estimated_tokens=0,
        truncated=False,
        counts={
            "gap_groups": len(gaps),
            "gap_occurrences": sum(item["occurrence_count"] for item in gaps),
            **dict(counts_by_type),
        },
        gaps=gaps,
    )
    payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > max(budget, 250):
        for gap in payload.gaps:
            gap["examples"] = gap["examples"][:1]
        while payload.estimated_tokens > max(budget, 250) and len(payload.gaps) > 1:
            payload.gaps.pop()
            payload.estimated_tokens = _estimate_tokens(payload.model_dump())
        payload.truncated = True
        payload.budget_truncated = True
    payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    return payload


def _artifact_mentions(
    run: NormalizedRun,
) -> Iterable[tuple[str, str, bool | None, int]]:
    for message in run.messages:
        for match in _ARTIFACT_RE.finditer(message.message):
            lowered = message.message.casefold()
            observed: bool | None = None
            if "does not exist" in lowered or "不存在" in message.message:
                observed = False
            elif "exists" in lowered or "存在" in message.message:
                observed = True
            yield match.group(1), message.ref_uri, observed, message.sequence
    for node in run.nodes:
        for arg in node.args:
            for match in _ARTIFACT_RE.finditer(arg):
                yield match.group(1), node.ref_uri, None, node.sequence


def collect_artifacts(run: NormalizedRun, *, limit: int = 20) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for raw_path, ref_uri, observed, sequence in _artifact_mentions(run):
        cleaned = raw_path.replace("/", os.sep).replace("\\", os.sep)
        path = Path(cleaned)
        key = os.path.normcase(os.path.normpath(str(path)))
        record = grouped.setdefault(
            key,
            {
                "path": str(path),
                "extension": path.suffix.lower(),
                "exists": False,
                "observed_during_run": None,
                "lifecycle_state": "unknown",
                "size_bytes": None,
                "modified_utc": None,
                "first_mention_sequence": sequence,
                "mentioned_by": [],
            },
        )
        record["first_mention_sequence"] = min(
            record["first_mention_sequence"],
            sequence,
        )
        if observed is not None:
            record["observed_during_run"] = observed
        if ref_uri not in record["mentioned_by"] and len(record["mentioned_by"]) < 3:
            record["mentioned_by"].append(ref_uri)
    for record in grouped.values():
        path = Path(record["path"])
        try:
            stat = path.stat()
        except OSError:
            stat = None
        if stat is not None:
            record["exists"] = path.is_file()
            record["size_bytes"] = stat.st_size
            record["modified_utc"] = datetime.fromtimestamp(
                stat.st_mtime,
                tz=timezone.utc,
            ).isoformat()
            try:
                record["path"] = str(path.resolve())
            except OSError:
                pass
        if record["observed_during_run"] is True and record["exists"]:
            record["lifecycle_state"] = "preserved"
        elif record["observed_during_run"] is True and not record["exists"]:
            record["lifecycle_state"] = "removed_after_run"
        elif record["observed_during_run"] is False and record["exists"]:
            record["lifecycle_state"] = "appeared_after_run"
        elif record["observed_during_run"] is False:
            record["lifecycle_state"] = "missing_during_and_after_run"
        elif record["exists"]:
            record["lifecycle_state"] = "exists_now"
    return sorted(
        grouped.values(),
        key=lambda item: (not item["exists"], item["extension"], item["path"].casefold()),
    )[:limit]


_MAX_ARTIFACT_PARSE_BYTES = 25 * 1024 * 1024
_MAX_ARTIFACT_HASH_BYTES = 100 * 1024 * 1024
_MAX_TEXT_PREVIEW_CHARS = 2000


def _read_text_summary(
    candidate: Path,
    *,
    preview_chars: int = _MAX_TEXT_PREVIEW_CHARS,
) -> dict[str, Any]:
    preview_chunks: list[str] = []
    preview_len = 0
    line_breaks = 0
    has_content = False
    with candidate.open("r", encoding="utf-8-sig", errors="replace") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            has_content = True
            line_breaks += chunk.count("\n")
            if preview_len < preview_chars:
                remaining = preview_chars - preview_len
                piece = chunk[:remaining]
                preview_chunks.append(piece)
                preview_len += len(piece)
    return {
        "line_count": line_breaks + 1 if has_content else 0,
        "preview": "".join(preview_chunks),
    }


def inspect_artifact(
    path: str,
    *,
    max_items: int = 20,
    max_parse_bytes: int = _MAX_ARTIFACT_PARSE_BYTES,
) -> dict[str, Any]:
    """Inspect a local run artifact without invoking product code."""

    candidate = Path(path).expanduser()
    result: dict[str, Any] = {
        "path": str(candidate),
        "exists": candidate.is_file(),
        "adapter": None,
        "supported": False,
        "summary": {},
    }
    if not candidate.is_file():
        return result
    stat = candidate.stat()
    result["size_bytes"] = stat.st_size
    suffix = candidate.suffix.casefold()
    too_large = stat.st_size > max_parse_bytes
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(candidate) as archive:
                members = archive.infolist()
                result["adapter"] = "zip"
                result["supported"] = True
                result["summary"] = {
                    "member_count": len(members),
                    "members": [
                        {"name": item.filename, "size": item.file_size}
                        for item in members[:max_items]
                    ],
                }
        elif suffix == ".json":
            result["adapter"] = "json"
            if too_large:
                result["summary"] = {
                    "skipped_reason": "file_too_large",
                    "max_parse_bytes": max_parse_bytes,
                }
            else:
                data = json.loads(candidate.read_text(encoding="utf-8-sig"))
                result["supported"] = True
                result["summary"] = {
                    "type": type(data).__name__,
                    "keys": list(data)[:max_items] if isinstance(data, dict) else [],
                    "length": len(data) if isinstance(data, dict | list) else None,
                }
        elif suffix in {".csv", ".tsv"}:
            delimiter = "\t" if suffix == ".tsv" else ","
            with candidate.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
                rows = [
                    row
                    for _, row in zip(
                        range(max_items + 1),
                        csv.reader(handle, delimiter=delimiter),
                        strict=False,
                    )
                ]
            result["adapter"] = suffix.lstrip(".")
            result["supported"] = True
            result["summary"] = {
                "headers": rows[0] if rows else [],
                "sample_rows": rows[1:max_items],
            }
        elif suffix == ".xml":
            result["adapter"] = "xml"
            if too_large:
                result["summary"] = {
                    "skipped_reason": "file_too_large",
                    "max_parse_bytes": max_parse_bytes,
                }
            else:
                root = ElementTree.parse(candidate).getroot()
                result["supported"] = True
                result["summary"] = {
                    "root": root.tag,
                    "attributes": dict(root.attrib),
                    "child_tags": [child.tag for child in list(root)[:max_items]],
                }
        elif suffix in {".txt", ".log", ".html", ".htm"}:
            result["adapter"] = "text"
            result["supported"] = True
            if too_large:
                with candidate.open("r", encoding="utf-8-sig", errors="replace") as handle:
                    preview = handle.read(_MAX_TEXT_PREVIEW_CHARS)
                result["summary"] = {
                    "line_count": None,
                    "preview": preview,
                    "truncated_file": True,
                    "max_parse_bytes": max_parse_bytes,
                }
            else:
                result["summary"] = _read_text_summary(candidate)
        elif suffix == ".pdf":
            if too_large:
                result["adapter"] = "pdf_metadata_only"
                result["summary"] = {
                    "skipped_reason": "file_too_large",
                    "max_parse_bytes": max_parse_bytes,
                }
            else:
                reader_class = None
                try:
                    from pypdf import PdfReader as reader_class
                except ImportError:
                    try:
                        from PyPDF2 import PdfReader as reader_class
                    except ImportError:
                        reader_class = None
                if reader_class is not None:
                    reader = reader_class(str(candidate))
                    preview = ""
                    if reader.pages:
                        preview = (reader.pages[0].extract_text() or "")[:_MAX_TEXT_PREVIEW_CHARS]
                    result["adapter"] = "pdf"
                    result["supported"] = True
                    result["summary"] = {
                        "page_count": len(reader.pages),
                        "first_page_preview": preview,
                    }
                else:
                    result["adapter"] = "pdf_metadata_only"
                    result["summary"] = {"note": "Install pypdf for PDF text and page inspection."}
    except (
        OSError,
        ValueError,
        json.JSONDecodeError,
        ElementTree.ParseError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
    ) as exc:
        result["error"] = str(exc)
    except Exception as exc:
        if suffix == ".pdf":
            result["error"] = f"{type(exc).__name__}: {exc}"
        else:
            raise
    return result


def snapshot_artifact(
    path: str,
    *,
    max_items: int = 20,
    max_hash_bytes: int = _MAX_ARTIFACT_HASH_BYTES,
) -> dict[str, Any]:
    """Capture compact, durable evidence about an artifact without copying its contents."""

    candidate = Path(path).expanduser()
    captured = datetime.now(tz=timezone.utc).isoformat()
    inspected = inspect_artifact(str(candidate), max_items=max_items)
    snapshot: dict[str, Any] = {
        "path": str(candidate),
        "captured_utc": captured,
        "exists_at_capture": bool(inspected.get("exists")),
        "adapter": inspected.get("adapter"),
        "supported": bool(inspected.get("supported")),
        "size_bytes": inspected.get("size_bytes"),
        "summary": inspected.get("summary", {}),
    }
    if inspected.get("error"):
        snapshot["error"] = inspected["error"]
    if candidate.is_file():
        size_bytes = inspected.get("size_bytes")
        if size_bytes is None or int(size_bytes) <= max_hash_bytes:
            digest = hashlib.sha256()
            with candidate.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            snapshot["sha256"] = digest.hexdigest()
        else:
            snapshot["hash_skipped_reason"] = "file_too_large"
        try:
            snapshot["path"] = str(candidate.resolve())
        except OSError:
            pass
    return snapshot


def build_artifact_manifest(
    run: NormalizedRun,
    *,
    budget: int = 800,
) -> ArtifactManifestPayload:
    artifacts = collect_artifacts(run)
    payload = ArtifactManifestPayload(
        input_profile=run.metadata.input_profile,
        run_id=int(run.run_id or 0),
        estimated_tokens=0,
        truncated=False,
        artifacts=artifacts,
    )
    payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    while payload.estimated_tokens > max(budget, 200) and len(payload.artifacts) > 1:
        payload.artifacts.pop()
        payload.truncated = True
        payload.budget_truncated = True
        payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    return payload


def _project_root(source_path: Path) -> Path:
    current = source_path.parent
    for candidate in (current, *current.parents):
        if (candidate / "resource").is_dir() and (candidate / "scripts").is_dir():
            return candidate
    return current


def _robot_definitions(path: Path) -> list[tuple[str, int]]:
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    section = ""
    definitions: list[tuple[str, int]] = []
    for line_number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("***") and stripped.endswith("***"):
            section = stripped.strip("* ").casefold()
            continue
        if "keywords" not in section or not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace():
            continue
        definitions.append((re.split(r"\s{2,}|\t+", stripped, maxsplit=1)[0], line_number))
    return definitions


def _index_python_files(root: Path, *, max_files: int = 5000) -> dict[str, Path]:
    index: dict[str, Path] = {}
    visited = 0
    for directory, dirs, files in os.walk(root):
        dirs[:] = [
            item
            for item in dirs
            if item.casefold()
            not in {".git", ".venv", "venv", "__pycache__", "node_modules", ".tox"}
        ]
        for filename in files:
            visited += 1
            if filename.casefold().endswith(".py"):
                index.setdefault(filename.casefold(), Path(directory) / filename)
            if visited >= max_files:
                return index
    return index


def _find_module_file(
    root: Path,
    module_name: str,
    *,
    max_files: int = 5000,
    file_index: dict[str, Path] | None = None,
) -> Path | None:
    target = f"{module_name}.py".casefold()
    if file_index is not None:
        return file_index.get(target)
    return _index_python_files(root, max_files=max_files).get(target)


def _python_function_references(
    path: Path,
    function_name: str,
    *,
    relevant_internal_names: set[str] | None = None,
    max_depth: int = 5,
    parsed_ast: ast.Module | None = None,
) -> list[dict[str, Any]]:
    tree = parsed_ast
    if tree is None:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, SyntaxError):
            return []
    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    selected = functions.get(function_name)
    if selected is None:
        return []
    references = [
        {
            "kind": "python_function",
            "name": function_name,
            "path": str(path),
            "line": selected.lineno,
            "relation": "direct_log_call",
            "depth": 0,
            "call_path": [function_name],
        }
    ]
    call_graph: dict[str, set[str]] = {}
    for name, function in functions.items():
        call_graph[name] = {
            child.func.id
            for child in ast.walk(function)
            if isinstance(child, ast.Call)
            and isinstance(child.func, ast.Name)
            and child.func.id in functions
            and child.func.id != name
        }
    paths: list[list[str]] = []

    def walk(name: str, path_names: list[str]) -> None:
        if len(path_names) - 1 >= max_depth:
            return
        for called_name in sorted(call_graph.get(name, set())):
            if called_name in path_names:
                continue
            call_path = [*path_names, called_name]
            paths.append(call_path)
            walk(called_name, call_path)

    walk(function_name, [function_name])
    if relevant_internal_names:
        normalized_targets = {name.casefold() for name in relevant_internal_names}
        selected_paths = [
            call_path for call_path in paths if call_path[-1].casefold() in normalized_targets
        ]
        included_names = {name for call_path in selected_paths for name in call_path[1:]}
        paths = [call_path for call_path in paths if call_path[-1] in included_names]
    best_path_by_name: dict[str, list[str]] = {}
    for call_path in paths:
        called_name = call_path[-1]
        previous = best_path_by_name.get(called_name)
        if previous is None or len(call_path) < len(previous):
            best_path_by_name[called_name] = call_path
    for called_name, call_path in sorted(
        best_path_by_name.items(),
        key=lambda item: (len(item[1]), item[1]),
    ):
        called = functions[called_name]
        references.append(
            {
                "kind": "python_function",
                "name": called_name,
                "path": str(path),
                "line": called.lineno,
                "relation": f"called_by:{call_path[-2]}",
                "depth": len(call_path) - 1,
                "call_path": call_path,
            }
        )
    return references


def collect_source_references(
    run: NormalizedRun,
    *,
    source_path: str | None = None,
    failure_groups: list[dict[str, Any]] | None = None,
    limit: int = 20,
) -> tuple[str | None, list[dict[str, Any]]]:
    failed_test_ids = {node.id for node in run.failed_tests}
    source_candidates = (
        [Path(source_path).expanduser()]
        if source_path
        else [Path(node.source) for node in run.failed_tests if node.source]
    )
    source_file = next((path for path in source_candidates if path.is_file()), None)
    references: list[dict[str, Any]] = []
    for node in run.failed_tests:
        if node.source:
            references.append(
                {
                    "kind": "robot_test",
                    "name": node.name,
                    "path": node.source,
                    "line": node.line,
                    "relation": "native_result_location",
                }
            )

    target_names: set[str] = set()
    for group in failure_groups or []:
        for occurrence in group.get("occurrences", []):
            target_names.update(
                value for value in [occurrence.get("node"), *occurrence.get("path", [])] if value
            )
    target_names.update(
        node.name
        for node in run.nodes
        if node.owner_test_id in failed_test_ids
        and (node.status or "").upper() == "FAIL"
        and node.kind.upper() == "KEYWORD"
        and not node.libname
    )
    if source_file is not None:
        targets = {_normal_keyword(value) for value in target_names}
        for name, line in _robot_definitions(source_file):
            if _normal_keyword(name) in targets:
                references.append(
                    {
                        "kind": "robot_keyword",
                        "name": name,
                        "path": str(source_file),
                        "line": line,
                        "relation": "failure_path_definition",
                    }
                )

        root = _project_root(source_file)
        evidence_text = " ".join(
            str(value)
            for group in failure_groups or []
            for value in (
                group.get("message", ""),
                group.get("field", ""),
                group.get("signature", ""),
            )
        ).casefold()
        relevant_internal_names: set[str] = set()
        if "硬盘" in evidence_text or any(
            term in evidence_text for term in ("型号", "槽位", "容量", "固件", "disk")
        ):
            relevant_internal_names.add("_sr_parse_disk")
        if "nvme" in evidence_text:
            relevant_internal_names.add("_sr_parse_nvme")
        calls: set[tuple[str, str]] = set()
        for node in run.nodes:
            if node.owner_test_id not in failed_test_ids:
                continue
            for arg in node.args:
                for module_name, function_name in _PYTHON_CALL_RE.findall(arg):
                    if module_name.casefold() not in _BUILTIN_LIBRARIES:
                        calls.add((module_name, function_name))
        if calls:
            python_index = _index_python_files(root)
            ast_cache: dict[Path, ast.Module | None] = {}
            for module_name, function_name in sorted(calls):
                module_file = _find_module_file(root, module_name, file_index=python_index)
                if module_file is None:
                    continue
                if module_file not in ast_cache:
                    try:
                        ast_cache[module_file] = ast.parse(
                            module_file.read_text(encoding="utf-8-sig", errors="replace")
                        )
                    except (OSError, SyntaxError):
                        ast_cache[module_file] = None
                parsed_ast = ast_cache[module_file]
                if parsed_ast is None:
                    continue
                references.extend(
                    _python_function_references(
                        module_file,
                        function_name,
                        relevant_internal_names=relevant_internal_names,
                        parsed_ast=parsed_ast,
                    )
                )

    deduplicated: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int | None, str]] = set()
    for reference in references:
        key = (
            reference["kind"],
            os.path.normcase(reference["path"]),
            reference.get("line"),
            reference["name"],
        )
        if key not in seen:
            seen.add(key)
            deduplicated.append(reference)
    deduplicated.sort(
        key=lambda item: (
            {
                "robot_keyword": 0,
                "python_function": 1,
                "robot_test": 2,
            }.get(item["kind"], 3),
            item.get("depth", 0),
            item["path"].casefold(),
            item.get("line") or 0,
        )
    )
    return (str(source_file) if source_file else None), deduplicated[:limit]


def build_source_references(
    run: NormalizedRun,
    *,
    source_path: str | None = None,
    failure_groups: list[dict[str, Any]] | None = None,
    budget: int = 800,
) -> SourceReferencesPayload:
    resolved_source, references = collect_source_references(
        run,
        source_path=source_path,
        failure_groups=failure_groups,
    )
    payload = SourceReferencesPayload(
        input_profile=run.metadata.input_profile,
        run_id=int(run.run_id or 0),
        estimated_tokens=0,
        truncated=False,
        source_path=resolved_source,
        references=references,
    )
    payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    while payload.estimated_tokens > max(budget, 200) and len(payload.references) > 1:
        payload.references.pop()
        payload.truncated = True
        payload.budget_truncated = True
        payload.estimated_tokens = _estimate_tokens(payload.model_dump())
    return payload

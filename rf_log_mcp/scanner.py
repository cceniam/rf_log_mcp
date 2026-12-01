"""Fast directory-level triage for Robot Framework result files."""

from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO
from xml.etree.ElementTree import Element, iterparse

from rf_log_mcp.constants import SCHEMA_VERSION
from rf_log_mcp.errors import InvalidCursorError, InvalidQueryError
from rf_log_mcp.views import decode_cursor, encode_cursor, estimate_tokens


def _status_label(item: dict[str, Any]) -> str:
    if item["malformed"]:
        return "MALFORMED"
    if item["failed_tests"]:
        return "FAIL"
    if item["passed_tests"]:
        return "PASS"
    if item["skipped_tests"]:
        return "SKIP"
    return "EMPTY"


def _xml_events(stream: BinaryIO) -> Iterator[tuple[str, Element, Element | None]]:
    """Yield each element with its parent, releasing children after their end event."""
    stack: list[Element] = []
    for event, element in iterparse(stream, events=("start", "end")):
        if event == "end":
            stack.pop()
        parent = stack[-1] if stack else None
        yield event, element, parent
        if event == "start":
            stack.append(element)
        else:
            if parent is not None:
                parent.remove(element)
            element.clear()


def xml_has_test_source(path: Path) -> bool:
    """Robot test cases take their source from their immediate suite."""
    with path.open("rb") as stream:
        return any(
            event == "start"
            and element.tag == "test"
            and parent is not None
            and parent.get("source")
            for event, element, parent in _xml_events(stream)
        )


def _scan_xml(path: Path) -> dict[str, Any]:
    stat = path.stat()
    item: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "bytes": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "source_format": "xml",
        "generator": None,
        "generated": None,
        "schemaversion": None,
        "tests": 0,
        "passed_tests": 0,
        "failed_tests": 0,
        "skipped_tests": 0,
        "raw_fail_messages": 0,
        "raw_error_messages": 0,
        "malformed": False,
        "error": None,
    }
    try:
        with path.open("rb") as stream:
            for event, element, parent in _xml_events(stream):
                tag = element.tag.rsplit("}", 1)[-1]
                if event == "start":
                    if parent is None:
                        item["generator"] = element.attrib.get("generator")
                        item["generated"] = element.attrib.get("generated")
                        item["schemaversion"] = element.attrib.get("schemaversion")
                    continue

                if tag == "msg":
                    level = element.attrib.get("level", "").upper()
                    if level == "FAIL":
                        item["raw_fail_messages"] += 1
                    elif level == "ERROR":
                        item["raw_error_messages"] += 1
                elif (
                    tag == "status"
                    and parent is not None
                    and parent.tag.rsplit("}", 1)[-1] == "test"
                ):
                    item["tests"] += 1
                    status = element.attrib.get("status", "").upper()
                    if status == "PASS":
                        item["passed_tests"] += 1
                    elif status == "FAIL":
                        item["failed_tests"] += 1
                    elif status in {"SKIP", "NOT RUN"}:
                        item["skipped_tests"] += 1
    except Exception as exc:
        item["malformed"] = True
        item["error"] = f"{type(exc).__name__}: {exc}"
    item["status"] = _status_label(item)
    item["attention"] = (
        "malformed"
        if item["malformed"]
        else "empty_result"
        if item["tests"] == 0
        else "failed"
        if item["failed_tests"]
        else "pass_with_internal_fail"
        if item["passed_tests"] and item["raw_fail_messages"]
        else None
    )
    return item


def _scan_json(path: Path) -> dict[str, Any]:
    stat = path.stat()
    item: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "bytes": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "source_format": "json",
        "generator": None,
        "generated": None,
        "schemaversion": None,
        "tests": 0,
        "passed_tests": 0,
        "failed_tests": 0,
        "skipped_tests": 0,
        "raw_fail_messages": 0,
        "raw_error_messages": 0,
        "malformed": False,
        "error": None,
    }
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or not isinstance(data.get("suite"), dict):
            raise ValueError("Top-level JSON must contain a suite object.")
        item["generator"] = data.get("generator")
        item["generated"] = data.get("generated")
        _walk_json(data["suite"], item)
        for error in data.get("errors") or []:
            if isinstance(error, dict):
                level = str(error.get("level", "")).upper()
                item["raw_fail_messages"] += level == "FAIL"
                item["raw_error_messages"] += level == "ERROR"
    except Exception as exc:
        item["malformed"] = True
        item["error"] = f"{type(exc).__name__}: {exc}"
    item["status"] = _status_label(item)
    item["attention"] = (
        "malformed"
        if item["malformed"]
        else "empty_result"
        if item["tests"] == 0
        else "failed"
        if item["failed_tests"]
        else "pass_with_internal_fail"
        if item["passed_tests"] and item["raw_fail_messages"]
        else None
    )
    return item


def scan_result_file(path: str | Path) -> dict[str, Any]:
    """Return bounded metadata for one result without materializing its Robot model."""

    candidate = Path(path).expanduser().resolve()
    if not candidate.is_file() or candidate.suffix.casefold() not in {".xml", ".json"}:
        raise InvalidQueryError(f"Unsupported or missing result file: {candidate}")
    return _scan_xml(candidate) if candidate.suffix.casefold() == ".xml" else _scan_json(candidate)


def _walk_json(value: Any, item: dict[str, Any]) -> None:
    if isinstance(value, dict):
        if "level" in value and "message" in value:
            level = str(value.get("level", "")).upper()
            item["raw_fail_messages"] += level == "FAIL"
            item["raw_error_messages"] += level == "ERROR"
        for key, child in value.items():
            if key == "tests" and isinstance(child, list):
                for test in child:
                    if not isinstance(test, dict):
                        continue
                    item["tests"] += 1
                    status_value = test.get("status", "")
                    if isinstance(status_value, dict):
                        status_value = status_value.get("status", "")
                    status = str(status_value).upper()
                    if status == "PASS":
                        item["passed_tests"] += 1
                    elif status == "FAIL":
                        item["failed_tests"] += 1
                    elif status in {"SKIP", "NOT RUN"}:
                        item["skipped_tests"] += 1
            _walk_json(child, item)
    elif isinstance(value, list):
        for child in value:
            _walk_json(child, item)


def _sequence(statuses: list[str]) -> str:
    if not statuses:
        return ""
    chunks: list[str] = []
    for status in statuses:
        if chunks and chunks[-1].startswith(f"{status}×"):
            count = int(chunks[-1].split("×", 1)[1]) + 1
            chunks[-1] = f"{status}×{count}"
        elif chunks and chunks[-1] == status:
            chunks[-1] = f"{status}×2"
        else:
            chunks.append(status)
    return "→".join(chunks)


def scan_result_directory(
    directory: str | Path,
    *,
    recursive: bool = True,
    latest_only: bool = False,
    cursor: str | None = None,
    page_size: int = 20,
    budget: int = 1600,
) -> dict[str, Any]:
    """Scan a result directory without building full Robot execution models."""
    started = time.perf_counter()
    root = Path(directory).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise InvalidQueryError(f"Directory '{root}' does not exist or is not a directory.")
    try:
        offset = decode_cursor(cursor)
    except InvalidCursorError:
        raise
    size = min(max(page_size, 1), 100)
    iterator = root.rglob("*") if recursive else root.glob("*")
    paths = sorted(
        path for path in iterator if path.is_file() and path.suffix.lower() in {".xml", ".json"}
    )
    items = [
        _scan_xml(path) if path.suffix.lower() == ".xml" else _scan_json(path) for path in paths
    ]

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[str(Path(item["path"]).parent)].append(item)

    groups: list[dict[str, Any]] = []
    for parent, group_items in grouped.items():
        chronological = sorted(group_items, key=lambda value: (value["modified"], value["name"]))
        counts = Counter(value["status"] for value in chronological)
        latest = chronological[-1]
        groups.append(
            {
                "name": Path(parent).name,
                "path": parent,
                "files": len(chronological),
                "status_counts": dict(counts),
                "failed_tests": sum(value["failed_tests"] for value in chronological),
                "raw_fail_messages": sum(value["raw_fail_messages"] for value in chronological),
                "unstable": counts["PASS"] > 0 and counts["FAIL"] > 0,
                "status_sequence": _sequence([value["status"] for value in chronological[-12:]]),
                "latest": {
                    "path": latest["path"],
                    "status": latest["status"],
                    "failed_tests": latest["failed_tests"],
                    "raw_fail_messages": latest["raw_fail_messages"],
                },
            }
        )
    groups.sort(
        key=lambda value: (
            not value["unstable"],
            -value["failed_tests"],
            -value["raw_fail_messages"],
            value["name"],
        )
    )

    selected = (
        [
            max(group, key=lambda value: (value["modified"], value["name"]))
            for group in grouped.values()
        ]
        if latest_only
        else items
    )
    selected.sort(
        key=lambda value: (
            value["malformed"],
            value["status"] == "EMPTY",
            value["failed_tests"] > 0,
            value["passed_tests"] > 0 and value["raw_fail_messages"] > 0,
            value["failed_tests"],
            value["raw_fail_messages"],
            value["modified"],
        ),
        reverse=True,
    )
    page = selected[offset : offset + size]
    next_cursor = encode_cursor(offset + len(page)) if offset + len(page) < len(selected) else None
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": True,
        "input_profile": "rf-result-directory",
        "directory": str(root),
        "recursive": recursive,
        "latest_only": latest_only,
        "scan": {
            "files": len(items),
            "selected_files": len(selected),
            "bytes": sum(value["bytes"] for value in items),
            "tests": sum(value["tests"] for value in items),
            "passed_tests": sum(value["passed_tests"] for value in items),
            "failed_tests": sum(value["failed_tests"] for value in items),
            "skipped_tests": sum(value["skipped_tests"] for value in items),
            "malformed_files": sum(value["malformed"] for value in items),
            "empty_result_files": sum(
                not value["malformed"] and value["tests"] == 0 for value in items
            ),
            "raw_fail_messages": sum(value["raw_fail_messages"] for value in items),
            "pass_with_internal_fail_files": sum(
                value["attention"] == "pass_with_internal_fail" for value in items
            ),
            "unstable_groups": sum(value["unstable"] for value in groups),
            "elapsed_ms": round((time.perf_counter() - started) * 1000),
        },
        "groups": groups,
        "files": page,
        "next_cursor": next_cursor,
        "estimated_tokens": 0,
        "truncated": next_cursor is not None,
        "budget_truncated": False,
        "page_truncated": next_cursor is not None,
    }
    payload["estimated_tokens"] = estimate_tokens(payload)
    if payload["estimated_tokens"] > budget:
        payload["groups"] = [
            {
                "name": group["name"],
                "files": group["files"],
                "status_counts": group["status_counts"],
                "unstable": group["unstable"],
                "status_sequence": group["status_sequence"],
                "latest": {
                    **group["latest"],
                    "path": Path(group["latest"]["path"]).name,
                },
            }
            for group in groups[:12]
        ]
        for item in payload["files"]:
            item.pop("generator", None)
            item.pop("generated", None)
            item.pop("modified", None)
            item.pop("schemaversion", None)
            item.pop("raw_error_messages", None)
            if isinstance(item.get("error"), str) and len(item["error"]) > 160:
                item["error"] = f"{item['error'][:157]}..."
        payload["budget_truncated"] = True
        payload["truncated"] = True
        payload["estimated_tokens"] = estimate_tokens(payload)
    while payload["estimated_tokens"] > budget and len(payload["groups"]) > 5:
        payload["groups"].pop()
        payload["budget_truncated"] = True
        payload["truncated"] = True
        payload["estimated_tokens"] = estimate_tokens(payload)
    while payload["estimated_tokens"] > budget and len(payload["files"]) > 3:
        payload["files"].pop()
        payload["page_truncated"] = True
        payload["truncated"] = True
        payload["estimated_tokens"] = estimate_tokens(payload)
    while payload["estimated_tokens"] > budget and payload["groups"]:
        payload["groups"].pop()
        payload["budget_truncated"] = True
        payload["truncated"] = True
        payload["estimated_tokens"] = estimate_tokens(payload)
    while payload["estimated_tokens"] > budget and len(payload["files"]) > 1:
        payload["files"].pop()
        payload["page_truncated"] = True
        payload["truncated"] = True
        payload["estimated_tokens"] = estimate_tokens(payload)
    returned = len(payload["files"])
    payload["next_cursor"] = (
        encode_cursor(offset + returned) if offset + returned < len(selected) else None
    )
    payload["page_truncated"] = payload["next_cursor"] is not None
    payload["truncated"] = payload["budget_truncated"] or payload["page_truncated"]
    payload["estimated_tokens"] = estimate_tokens(payload)
    return payload

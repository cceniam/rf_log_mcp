"""Directory-level selection, batch analysis, and chronological run-series workflows."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from rf_log_mcp.constants import SCHEMA_VERSION
from rf_log_mcp.domain.schemas import BatchAnalysisPayload
from rf_log_mcp.errors import InvalidQueryError, RfLogMcpError
from rf_log_mcp.scanner import scan_result_file
from rf_log_mcp.services.base import ServiceBase
from rf_log_mcp.utils import estimate_tokens
from rf_log_mcp.views import decode_cursor, encode_cursor


class BatchServiceMixin(ServiceBase):
    """Multi-file selection, batch triage, and chronological run series."""

    def analyze_latest(
        self,
        directory: str,
        *,
        recursive: bool = True,
        selection_mode: str = "latest_valid",
        mode: str = "root_cause",
        source_path: str | None = None,
        target_tokens: int = 1200,
    ) -> dict[str, Any]:
        """Select one result deterministically and analyze it in a single call."""

        if selection_mode not in {"latest", "latest_valid", "latest_pass", "latest_fail"}:
            raise InvalidQueryError(
                "selection_mode must be latest, latest_valid, latest_pass, or latest_fail."
            )
        candidates = self._result_candidates(directory, recursive=recursive)
        if not candidates:
            raise InvalidQueryError("No output XML or JSON result files were found.")
        selected: tuple[Path, dict[str, Any]] | None = None
        skipped: list[dict[str, Any]] = []
        skipped_count = 0
        for path in candidates:
            scan = scan_result_file(path)
            matches = (
                selection_mode == "latest"
                or (
                    selection_mode == "latest_valid" and not scan["malformed"] and scan["tests"] > 0
                )
                or (selection_mode == "latest_pass" and scan["status"] == "PASS")
                or (selection_mode == "latest_fail" and scan["status"] == "FAIL")
            )
            if matches:
                selected = (path, scan)
                break
            skipped_count += 1
            if len(skipped) < 10:
                skipped.append(
                    {
                        "path": str(path),
                        "status": scan["status"],
                        "reason": scan.get("attention") or "selection_mismatch",
                    }
                )
        if selected is None:
            raise InvalidQueryError(f"No result matched selection_mode='{selection_mode}'.")
        selected_path, selected_scan = selected
        analysis = self.analyze_result(  # type: ignore[attr-defined]
            str(selected_path),
            source_path=source_path,
            mode=mode,
            target_tokens=max(target_tokens, 400),
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "directory": str(Path(directory).expanduser().resolve()),
            "selection_mode": selection_mode,
            "candidate_files": len(candidates),
            "selected_path": str(selected_path),
            "selected_status": selected_scan["status"],
            "skipped_newer": skipped_count,
            "skipped_details_truncated": skipped_count > len(skipped),
            "skipped": skipped,
            "analysis": analysis,
            "target_tokens": max(target_tokens, 400),
            "truncated": bool(analysis.get("truncated")) or skipped_count > len(skipped),
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["skipped"] = payload["skipped"][:3]
            payload["skipped_details_truncated"] = skipped_count > len(payload["skipped"])
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def batch_analyze(
        self,
        directory: str,
        *,
        recursive: bool = True,
        latest_only: bool = True,
        selection_mode: str | None = None,
        cursor: str | None = None,
        page_size: int = 20,
        target_tokens: int = 2000,
    ) -> dict[str, Any]:
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            raise InvalidQueryError(f"Directory does not exist: {root}")
        candidates = self._result_candidates(str(root), recursive=recursive)
        mode = selection_mode or ("latest" if latest_only else "all")
        if mode not in {"all", "latest", "latest_valid", "latest_pass", "latest_fail"}:
            raise InvalidQueryError(
                "selection_mode must be all, latest, latest_valid, latest_pass, or latest_fail."
            )
        selections: dict[str, dict[str, Any]] = {}
        if mode != "all":
            by_directory: dict[Path, list[Path]] = defaultdict(list)
            for path in candidates:
                by_directory[path.parent].append(path)
            selected: list[Path] = []
            for _parent, paths in by_directory.items():
                chosen: tuple[Path, dict[str, Any]] | None = None
                skipped_newer = 0
                for path in paths:
                    scan = scan_result_file(path)
                    if mode == "latest":
                        chosen = (path, scan)
                        break
                    if mode == "latest_valid" and not scan["malformed"] and scan["tests"] > 0:
                        chosen = (path, scan)
                        break
                    if mode == "latest_pass" and scan["status"] == "PASS":
                        chosen = (path, scan)
                        break
                    if mode == "latest_fail" and scan["status"] == "FAIL":
                        chosen = (path, scan)
                        break
                    skipped_newer += 1
                if chosen is None:
                    continue
                selected.append(chosen[0])
                selections[str(chosen[0])] = {
                    "mode": mode,
                    "latest_candidate": str(paths[0]),
                    "selected": str(chosen[0]),
                    "selected_status": chosen[1]["status"],
                    "skipped_newer": skipped_newer,
                }
            candidates = selected
        offset = decode_cursor(cursor)
        limit = min(max(page_size, 1), 100)
        page = candidates[offset : offset + limit]
        files: list[dict[str, Any]] = []
        aggregate: dict[str, dict[str, Any]] = {}
        for path in page:
            try:
                parsed = self.parse_result(str(path))  # type: ignore[attr-defined]
                components = self._analysis_components(
                    parsed["run_id"],
                    artifact_mode="none",
                    include_source_references=False,
                    include_source_validation=False,
                )
                incidents = components["incidents"]
                gaps = components["validation"]["gaps"]
                files.append(
                    {
                        "path": str(path),
                        "run_id": parsed["run_id"],
                        "cached": parsed["cached"],
                        "selection": selections.get(str(path)),
                        "status": (
                            "FAIL" if components["failures"]["counts"]["failed_tests"] else "PASS"
                        ),
                        "counts": {
                            "failed_tests": components["failures"]["counts"]["failed_tests"],
                            "incidents": len(incidents),
                            "validation_gap_groups": len(gaps),
                            "validation_gap_occurrences": sum(
                                item.get("occurrence_count", 0) for item in gaps
                            ),
                        },
                        "top_incidents": [
                            {
                                key: incident.get(key)
                                for key in (
                                    "incident_id",
                                    "fingerprint",
                                    "title",
                                    "classification",
                                    "confidence",
                                    "occurrence_count",
                                )
                            }
                            for incident in incidents[:3]
                        ],
                    }
                )
                for incident in incidents:
                    entry = aggregate.setdefault(
                        incident["fingerprint"],
                        {
                            "fingerprint": incident["fingerprint"],
                            "title": incident["title"],
                            "classification": incident["classification"],
                            "files": 0,
                            "occurrences": 0,
                            "paths": [],
                        },
                    )
                    entry["files"] += 1
                    entry["occurrences"] += incident.get("occurrence_count", 0)
                    entry["paths"].append(str(path))
            except RfLogMcpError as error:
                files.append(
                    {
                        "path": str(path),
                        "status": "ERROR",
                        "error_code": error.code,
                        "error_message": error.message,
                    }
                )
        has_more = offset + len(page) < len(candidates)
        aggregate_incidents = sorted(
            aggregate.values(),
            key=lambda item: (-item["files"], -item["occurrences"], item["title"]),
        )
        payload = BatchAnalysisPayload(
            directory=str(root),
            estimated_tokens=0,
            truncated=has_more,
            target_tokens=max(target_tokens, 400),
            files_analyzed=len(files),
            files=files,
            aggregate_incidents=aggregate_incidents,
            next_cursor=encode_cursor(offset + len(page)) if has_more else None,
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > payload.target_tokens:
            for item in payload.files:
                item["top_incidents"] = item.get("top_incidents", [])[:1]
            for incident in payload.aggregate_incidents:
                incident["paths"] = incident.get("paths", [])[:1]
            payload.truncated = True
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.target_exceeded = payload.estimated_tokens > payload.target_tokens
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        result = payload.model_dump()
        result["selection_mode"] = mode
        result["candidate_files"] = len(candidates)
        result["estimated_tokens"] = estimate_tokens(result)
        return result

    def analyze_run_series(
        self,
        directory: str,
        *,
        recursive: bool = True,
        max_files: int = 100,
        target_tokens: int = 2400,
    ) -> dict[str, Any]:
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            raise InvalidQueryError(f"Directory does not exist: {root}")
        candidates = list(reversed(self._result_candidates(str(root), recursive=recursive)))[
            -min(max(max_files, 1), 500) :
        ]
        runs: list[dict[str, Any]] = []
        recurring: dict[str, dict[str, Any]] = {}
        previous_status: str | None = None
        changes: list[dict[str, Any]] = []
        for path in candidates:
            scan = scan_result_file(path)
            entry: dict[str, Any] = {
                "path": str(path),
                "modified": scan["modified"],
                "generated": scan.get("generated"),
                "status": scan["status"],
                "tests": scan["tests"],
                "failed_tests": scan["failed_tests"],
                "malformed": scan["malformed"],
                "incident_fingerprints": [],
            }
            if not scan["malformed"] and scan["tests"]:
                try:
                    parsed = self.parse_result(str(path))  # type: ignore[attr-defined]
                    components = self._analysis_components(
                        parsed["run_id"],
                        artifact_mode="none",
                        include_source_references=False,
                        include_source_validation=False,
                    )
                    for incident in components["incidents"]:
                        fingerprint = incident["fingerprint"]
                        entry["incident_fingerprints"].append(fingerprint)
                        aggregate = recurring.setdefault(
                            fingerprint,
                            {
                                "fingerprint": fingerprint,
                                "title": incident["title"],
                                "classification": incident["classification"],
                                "runs_affected": 0,
                                "occurrences": 0,
                                "first_seen": str(path),
                                "last_seen": str(path),
                            },
                        )
                        aggregate["runs_affected"] += 1
                        aggregate["occurrences"] += incident.get("occurrence_count", 0)
                        aggregate["last_seen"] = str(path)
                except RfLogMcpError as error:
                    entry["status"] = "ERROR"
                    entry["error_code"] = error.code
                    entry["error_message"] = error.message
            if previous_status is not None and previous_status != entry["status"]:
                changes.append(
                    {
                        "from": previous_status,
                        "to": entry["status"],
                        "path": str(path),
                    }
                )
            previous_status = entry["status"]
            runs.append(entry)
        recurring_items = sorted(
            recurring.values(),
            key=lambda item: (-item["runs_affected"], -item["occurrences"], item["title"]),
        )
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "directory": str(root),
            "files_analyzed": len(runs),
            "status_sequence": "→".join(item["status"] for item in runs),
            "change_points": changes,
            "recurring_incidents": recurring_items,
            "runs": runs,
            "truncated": False,
            "target_tokens": max(target_tokens, 500),
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["runs"] = [
                {key: item[key] for key in ("path", "modified", "status", "tests", "failed_tests")}
                for item in runs
            ]
            payload["recurring_incidents"] = recurring_items[:20]
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
        return payload

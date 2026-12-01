"""Result ingestion, fast indexing, directory scanning, and artifact snapshots."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rf_log_mcp.advanced_analysis import (
    build_artifact_manifest,
    snapshot_artifact,
)
from rf_log_mcp.advanced_analysis import (
    inspect_artifact as inspect_artifact_file,
)
from rf_log_mcp.constants import SCHEMA_VERSION
from rf_log_mcp.domain.models import NormalizedRun
from rf_log_mcp.domain.schemas import ParseResultPayload
from rf_log_mcp.parsers.gating import (
    ProbedInput,
    ensure_file_unchanged,
    file_signature,
    probe_input,
    sha256_file,
)
from rf_log_mcp.parsers.json_adapter import parse_output_json
from rf_log_mcp.parsers.xml_adapter import parse_output_xml
from rf_log_mcp.scanner import scan_result_directory, scan_result_file, xml_has_test_source
from rf_log_mcp.services.base import ServiceBase
from rf_log_mcp.utils import estimate_tokens


def _resolve_parser(source_format: str) -> Callable[[ProbedInput], NormalizedRun]:
    """Honor parser overrides monkeypatched on rf_log_mcp.server.app when loaded."""
    app_module = sys.modules.get("rf_log_mcp.server.app")
    if source_format == "json":
        if app_module is not None and hasattr(app_module, "parse_output_json"):
            return app_module.parse_output_json
        return parse_output_json
    if app_module is not None and hasattr(app_module, "parse_output_xml"):
        return app_module.parse_output_xml
    return parse_output_xml


def _needs_source_rebuild(run: NormalizedRun, path: Path) -> bool:
    if run.metadata.source_format != "xml":
        return False
    tests = run.test_nodes
    return bool(tests) and not any(node.source for node in tests) and xml_has_test_source(path)


class IngestServiceMixin(ServiceBase):
    """Parsing, indexing, scanning, and artifact inspection operations."""

    @staticmethod
    def _parse_result_payload(run: Any, *, cached: bool) -> dict[str, Any]:
        payload = ParseResultPayload(
            input_profile=run.metadata.input_profile,
            run_id=run.run_id,
            estimated_tokens=0,
            truncated=False,
            source_format=run.metadata.source_format,
            source_path=run.metadata.source_path,
            generator=run.metadata.generator,
            generated=run.metadata.generated,
            schemaversion=run.metadata.schemaversion,
            cached=cached,
            available_views=[
                "summary",
                "failure_evidence",
                "validation_gaps",
                "artifact_manifest",
                "source_references",
                "incidents",
                "causal_graph",
                "timeline",
                "validation_matrix",
                "source_validation",
                "data_lineage",
                "three_way_comparison",
                "failure_path",
                "step_window",
                "tree",
            ],
            resource_uris=[f"rf://runs/{run.run_id}/summary"]
            + [f"rf://runs/{run.run_id}/tests/{node.id}" for node in run.test_nodes],
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        return payload.model_dump()

    def parse_result(self, path: str, force_rebuild: bool = False) -> dict[str, Any]:
        candidate = Path(path).expanduser().resolve()
        try:
            before = file_signature(candidate)
        except OSError:
            probe_input(candidate)
            raise
        path_key = os.path.normcase(str(candidate))
        cached_path = self._path_cache.get(path_key)
        content_hash: str | None = None
        if (
            not force_rebuild
            and cached_path is not None
            and cached_path[:2] == (before.modified_ns, before.size)
        ):
            content_hash = sha256_file(candidate)
            ensure_file_unchanged(candidate, before)
            if content_hash == cached_path[3]:
                self._path_cache.move_to_end(path_key)
                run = self.store.get_run(cached_path[2])
                if not _needs_source_rebuild(run, candidate):
                    return self._parse_result_payload(run, cached=True)
                force_rebuild = True
        probed = probe_input(path)
        if content_hash is None:
            content_hash = sha256_file(probed.path)
            ensure_file_unchanged(probed.path, before)
        probed.content_hash = content_hash
        existing_run_id = self.store.get_run_id_by_hash(content_hash)
        cached = existing_run_id is not None
        if cached and not force_rebuild:
            run = self.store.get_run(existing_run_id)
            force_rebuild = _needs_source_rebuild(run, probed.path)
        if not cached or force_rebuild:
            parser = _resolve_parser(probed.source_format)
            run = parser(probed)
            ensure_file_unchanged(
                probed.path,
                before,
                expected_hash=content_hash,
            )
            run_id = self.store.put_run(run, replace_existing=force_rebuild)
            self._invalidate_context(run_id)
            run = self.store.get_run(run_id)
        self._path_cache[path_key] = (
            before.modified_ns,
            before.size,
            int(run.run_id or 0),
            content_hash,
        )
        self._path_cache.move_to_end(path_key)
        while len(self._path_cache) > self._path_cache_size:
            self._path_cache.popitem(last=False)
        return self._parse_result_payload(
            run,
            cached=cached and not force_rebuild,
        )

    def scan_results(
        self,
        directory: str,
        recursive: bool = True,
        latest_only: bool = False,
        cursor: str | None = None,
        page_size: int = 20,
        budget: int = 1600,
    ) -> dict[str, Any]:
        return scan_result_directory(
            directory,
            recursive=recursive,
            latest_only=latest_only,
            cursor=cursor,
            page_size=page_size,
            budget=budget,
        )

    def snapshot_artifacts(
        self,
        run_id: int | str,
        *,
        max_items: int = 20,
        refresh: bool = False,
    ) -> dict[str, Any]:
        resolved_run_id = self.store.resolve_run_ref(run_id)
        run = self.store.get_run(resolved_run_id)
        artifacts = build_artifact_manifest(run, budget=1_000_000).artifacts
        saved = self.store.get_artifact_snapshots(resolved_run_id)
        captured = 0
        results: list[dict[str, Any]] = []
        for artifact in artifacts[: min(max(max_items, 1), 100)]:
            key = artifact["path"]
            snapshot = saved.get(key)
            if refresh or snapshot is None:
                snapshot = snapshot_artifact(key)
                self.store.put_artifact_snapshot(
                    resolved_run_id,
                    key,
                    snapshot["captured_utc"],
                    snapshot,
                )
                captured += 1
            results.append(snapshot)
        self._contexts.pop(resolved_run_id, None)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "run_id": resolved_run_id,
            "artifacts_found": len(artifacts),
            "snapshots_returned": len(results),
            "snapshots_captured": captured,
            "snapshots": results,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def inspect_artifact(self, path: str, max_items: int = 20) -> dict[str, Any]:
        payload = inspect_artifact_file(path, max_items=min(max(max_items, 1), 100))
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def index_result(self, path: str, *, deep: bool = False) -> dict[str, Any]:
        scan = scan_result_file(path)
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "ok": not scan["malformed"],
            "stage": "deep" if deep else "fast",
            "full_model_materialized": deep,
            "scan": scan,
        }
        if deep and not scan["malformed"]:
            payload["parsed"] = self.parse_result(path)
        elif not scan["malformed"] and scan["tests"]:
            payload["next_action"] = {
                "tool": "index_result",
                "arguments": {"path": str(Path(path).expanduser().resolve()), "deep": True},
                "reason": (
                    "Materialize the full event model only when detailed diagnosis is needed."
                ),
            }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

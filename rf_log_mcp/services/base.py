"""Core service state, context caching, and shared derived-analysis orchestration."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from pathlib import Path
from typing import Any

from rf_log_mcp import __version__
from rf_log_mcp.advanced_analysis import (
    build_artifact_manifest,
    build_source_references,
    build_validation_gaps,
    snapshot_artifact,
)
from rf_log_mcp.analysis_context import AnalysisContext
from rf_log_mcp.constants import SCHEMA_VERSION
from rf_log_mcp.diagnostics import (
    build_cascade_chains,
    build_causal_graph,
    build_data_lineage,
    build_incidents,
    build_three_way_comparison,
    build_timeline,
    build_validation_matrix,
)
from rf_log_mcp.errors import InvalidQueryError
from rf_log_mcp.rule_engine import load_rule_engine
from rf_log_mcp.source_validation import build_source_validation_coverage
from rf_log_mcp.storage.sqlite_store import RunStore
from rf_log_mcp.utils import estimate_tokens
from rf_log_mcp.views import build_failure_evidence


class ServiceBase:
    """Shared caches, candidate discovery, and derived analysis component builder."""

    def __init__(self, store: RunStore) -> None:
        self.store = store
        self._contexts: OrderedDict[int, AnalysisContext] = OrderedDict()
        self._context_cache_size = 8
        self._path_cache: OrderedDict[str, tuple[int, int, int, str]] = OrderedDict()
        self._path_cache_size = 64

    def close(self) -> None:
        self._contexts.clear()
        self._path_cache.clear()
        self.store.close()

    def _context(self, run_id: int) -> AnalysisContext:
        cached = self._contexts.get(run_id)
        if cached is not None:
            self._contexts.move_to_end(run_id)
            return cached
        context = AnalysisContext(self.store.get_run(run_id))
        self._contexts[run_id] = context
        self._contexts.move_to_end(run_id)
        while len(self._contexts) > self._context_cache_size:
            self._contexts.popitem(last=False)
        return context

    def _invalidate_context(self, run_id: int | None) -> None:
        if run_id is not None:
            self._contexts.pop(run_id, None)

    @staticmethod
    def _result_candidates(directory: str, *, recursive: bool) -> list[Path]:
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            raise InvalidQueryError(f"Directory does not exist: {root}")
        iterator = root.rglob("*") if recursive else root.glob("*")
        return sorted(
            {
                path.resolve()
                for path in iterator
                if path.is_file()
                and path.suffix.casefold() in {".xml", ".json"}
                and path.name.casefold().startswith("output")
            },
            key=lambda path: (path.stat().st_mtime_ns, str(path).casefold()),
            reverse=True,
        )

    @staticmethod
    def _experience_scope(source_path: str) -> str:
        parent = Path(source_path).expanduser().parent.name.strip().casefold()
        return f"module:{parent}" if parent else "global"

    @staticmethod
    def _incident_similarity(
        target: dict[str, Any],
        candidate: dict[str, Any],
    ) -> tuple[float, list[str]]:
        if target.get("fingerprint") == candidate.get("fingerprint"):
            return 1.0, ["exact_fingerprint"]
        score = 0.0
        reasons: list[str] = []
        if target.get("classification") == candidate.get("classification"):
            score += 0.35
            reasons.append("same_classification")
        if target.get("family") and target.get("family") == candidate.get("family"):
            score += 0.25
            reasons.append("same_rule_family")
        if target.get("title") and target.get("title") == candidate.get("title"):
            score += 0.20
            reasons.append("same_title")
        target_fields = set(target.get("fields") or [])
        candidate_fields = set(candidate.get("fields") or [])
        if target_fields or candidate_fields:
            overlap = len(target_fields & candidate_fields) / len(target_fields | candidate_fields)
            if overlap:
                score += 0.20 * overlap
                reasons.append(f"field_overlap:{overlap:.2f}")
        return round(min(score, 1.0), 3), reasons

    def get_system_status(self, *, check_integrity: bool = False) -> dict[str, Any]:
        database = self.store.get_status(check_integrity=check_integrity)
        learning = self.store.get_learning_status()
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": database.get("integrity") in {None, "ok"},
            "package_version": __version__,
            "database": database,
            "learning": learning,
            "memory_cache": {
                "analysis_contexts": len(self._contexts),
                "analysis_context_capacity": self._context_cache_size,
                "path_entries": len(self._path_cache),
                "path_capacity": self._path_cache_size,
            },
            "capabilities": {
                "supported_xml_schemas": [3, 4, 5],
                "minimum_json_generator": "7.2",
                "analysis_modes": ["triage", "root_cause", "audit", "full"],
            },
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    @staticmethod
    def get_rule_catalog() -> dict[str, Any]:
        payload = load_rule_engine().catalog()
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def _cached_incidents(self, run_id: int) -> list[dict[str, Any]]:
        """Read cached incidents directly from persistent cache without loading the run."""
        empty_artifact_sig = hashlib.sha1(b"[]").hexdigest()[:12]
        derived_key = f"derived:True:{empty_artifact_sig}:False:False:"
        rule_engine = load_rule_engine()
        analyzer_version = f"{SCHEMA_VERSION}:{rule_engine.signature}"
        cached = self.store.get_analysis_cache(run_id, derived_key, analyzer_version)
        if cached is not None and isinstance(cached.get("incidents"), list):
            return cached["incidents"]
        components = self._analysis_components(
            run_id,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=False,
        )
        return components["incidents"]

    def _analysis_components(
        self,
        run_id: int,
        *,
        source_path: str | None = None,
        include_validation_gaps: bool = True,
        artifact_mode: str = "manifest",
        include_source_references: bool = True,
        include_source_validation: bool = True,
    ) -> dict[str, Any]:
        context = self._context(run_id)
        run = context.run
        failures = context.cache.get("failure_evidence_full")
        if failures is None:
            failures = build_failure_evidence(
                run,
                budget=1_000_000,
                page_size=5000,
                context=context,
            ).model_dump()
            context.cache["failure_evidence_full"] = failures
        if include_validation_gaps:
            validation = context.cache.get("validation_gaps_full")
            if validation is None:
                validation = build_validation_gaps(
                    run,
                    budget=1_000_000,
                    context=context,
                ).model_dump()
                context.cache["validation_gaps_full"] = validation
        else:
            validation = {
                "counts": {"gap_groups": 0, "gap_occurrences": 0},
                "gaps": [],
            }
        if artifact_mode == "manifest":
            artifacts = context.cache.get("artifact_manifest")
            if artifacts is None:
                artifacts = build_artifact_manifest(run, budget=1_000_000).artifacts
                snapshots = self.store.get_artifact_snapshots(run_id)
                for artifact in artifacts:
                    key = artifact["path"]
                    saved = snapshots.get(key)
                    if saved is None and artifact.get("exists"):
                        saved = snapshot_artifact(key)
                        self.store.put_artifact_snapshot(
                            run_id,
                            key,
                            saved["captured_utc"],
                            saved,
                        )
                    if saved is not None:
                        artifact["snapshot"] = saved
                        if not artifact.get("exists"):
                            artifact["lifecycle_state"] = "removed_after_snapshot"
                context.cache["artifact_manifest"] = artifacts
        else:
            artifacts = []
        if include_source_references:
            source_key = f"source_references:{source_path or ''}"
            source_references = context.cache.get(source_key)
            if source_references is None:
                source_references = build_source_references(
                    run,
                    source_path=source_path,
                    failure_groups=failures["groups"],
                    budget=1_000_000,
                ).references
                context.cache[source_key] = source_references
        else:
            source_references = []
        source_validation_key = f"source_validation:{source_path or ''}"
        if include_source_validation:
            source_validation = context.cache.get(source_validation_key)
            if source_validation is None:
                source_validation = build_source_validation_coverage(
                    context,
                    source_path=source_path,
                    validation_gaps=validation["gaps"],
                )
                context.cache[source_validation_key] = source_validation
        else:
            source_validation = {
                "available": False,
                "reason": "Source validation was not requested for this analysis.",
                "checks": [],
                "counts": {},
            }
        artifact_signature = hashlib.sha1(
            repr(
                [
                    (
                        item.get("path"),
                        item.get("exists"),
                        item.get("size_bytes"),
                        item.get("lifecycle_state"),
                    )
                    for item in artifacts
                ]
            ).encode("utf-8")
        ).hexdigest()[:12]
        derived_key = (
            f"derived:{include_validation_gaps}:{artifact_signature}:"
            f"{include_source_references}:{include_source_validation}:{source_path or ''}"
        )
        rule_engine = load_rule_engine()
        analyzer_version = f"{SCHEMA_VERSION}:{rule_engine.signature}"
        memory_key = f"{analyzer_version}:{derived_key}"
        derived = context.cache.get(memory_key)
        if (
            derived is None
            and artifact_mode == "none"
            and not include_source_references
            and not include_source_validation
        ):
            derived = self.store.get_analysis_cache(
                run_id,
                derived_key,
                analyzer_version,
            )
            if derived is not None:
                context.cache[memory_key] = derived
        if derived is not None:
            return {
                "context": context,
                "run": run,
                "failures": failures,
                "validation": validation,
                "artifacts": artifacts,
                "source_references": source_references,
                "source_validation": source_validation,
                **derived,
            }
        incidents = build_incidents(
            run,
            groups=failures["groups"],
            validation_gaps=validation["gaps"],
            artifacts=artifacts,
            source_references=source_references,
            context=context,
            rule_engine=rule_engine,
        )
        causal_graph = build_causal_graph(incidents)
        timeline = build_timeline(
            run,
            groups=failures["groups"],
            validation_gaps=validation["gaps"],
            incidents=incidents,
            context=context,
        )
        validation_matrix = build_validation_matrix(
            run,
            validation_gaps=validation["gaps"],
            context=context,
        )
        data_lineage = build_data_lineage(
            incidents,
            failures["groups"],
            context=context,
        )
        three_way = build_three_way_comparison(
            incidents,
            failures["groups"],
            artifacts=artifacts,
            context=context,
        )
        derived = {
            "incidents": incidents,
            "causal_graph": causal_graph,
            "timeline": timeline,
            "cascade_chains": build_cascade_chains(incidents),
            "validation_matrix": validation_matrix,
            "data_lineage": data_lineage,
            "three_way_comparison": three_way,
        }
        context.cache[memory_key] = derived
        if (
            artifact_mode == "none"
            and not include_source_references
            and not include_source_validation
        ):
            self.store.set_analysis_cache(
                run_id,
                derived_key,
                analyzer_version,
                derived,
            )
        return {
            "context": context,
            "run": run,
            "failures": failures,
            "validation": validation,
            "artifacts": artifacts,
            "source_references": source_references,
            "source_validation": source_validation,
            **derived,
        }

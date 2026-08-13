"""FastMCP application wiring."""

from __future__ import annotations

import hashlib
import logging
import os
import sys
from collections import OrderedDict, defaultdict
from copy import deepcopy
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from rf_log_mcp import __version__
from rf_log_mcp.advanced_analysis import (
    build_artifact_manifest,
    build_source_references,
    build_validation_gaps,
    snapshot_artifact,
)
from rf_log_mcp.advanced_analysis import (
    inspect_artifact as inspect_artifact_file,
)
from rf_log_mcp.analysis_context import AnalysisContext
from rf_log_mcp.constants import (
    DB_ENV_VAR,
    DEFAULT_BUDGET,
    DEFAULT_PAGE_SIZE,
    SCHEMA_VERSION,
    default_db_path,
)
from rf_log_mcp.diagnostics import (
    build_cascade_chains,
    build_causal_graph,
    build_data_lineage,
    build_first_divergence,
    build_incidents,
    build_three_way_comparison,
    build_timeline,
    build_validation_matrix,
    query_context,
)
from rf_log_mcp.domain.schemas import (
    AnalysisPayload,
    BatchAnalysisPayload,
    ErrorPayload,
    EventQueryPayload,
    ParseResultPayload,
    RunComparisonPayload,
    TestResourcePayload,
)
from rf_log_mcp.errors import (
    InvalidQueryError,
    InvalidViewError,
    MissingSelectorError,
    RfLogMcpError,
    TestNotFoundError,
)
from rf_log_mcp.parsers.gating import (
    ensure_file_unchanged,
    file_signature,
    probe_input,
    sha256_file,
)
from rf_log_mcp.parsers.json_adapter import parse_output_json
from rf_log_mcp.parsers.xml_adapter import parse_output_xml
from rf_log_mcp.rule_engine import load_rule_engine
from rf_log_mcp.scanner import scan_result_directory, scan_result_file
from rf_log_mcp.source_validation import build_source_validation_coverage
from rf_log_mcp.storage.sqlite_store import RunStore
from rf_log_mcp.views import (
    build_failure_evidence,
    build_failure_path,
    build_search_payload,
    build_step_window,
    build_summary,
    build_tree,
    decode_cursor,
    encode_cursor,
    estimate_tokens,
)

LOGGER = logging.getLogger("rf_log_mcp")


class RfLogService:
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
            resource_uris=[
                f"rf://runs/{run.run_id}/summary",
            ]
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
                return self._parse_result_payload(run, cached=True)
        probed = probe_input(path)
        existing_run_id: int | None = None
        if content_hash is None:
            content_hash = sha256_file(probed.path)
            ensure_file_unchanged(probed.path, before)
        probed.content_hash = content_hash
        existing_run_id = self.store.get_run_id_by_hash(content_hash)
        cached = existing_run_id is not None
        if cached and not force_rebuild:
            run = self.store.get_run(existing_run_id)
            if (
                run.metadata.source_format == "xml"
                and run.test_nodes
                and not any(node.source for node in run.test_nodes)
            ):
                probed.content_hash = run.content_hash
                parser = parse_output_json if probed.source_format == "json" else parse_output_xml
                run = parser(probed)
                ensure_file_unchanged(
                    probed.path,
                    before,
                    expected_hash=content_hash,
                )
                run_id = self.store.put_run(run, replace_existing=True)
                self._invalidate_context(run_id)
                run = self.store.get_run(run_id)
                cached = False
        else:
            parser = parse_output_json if probed.source_format == "json" else parse_output_xml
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
                    selection_mode == "latest_valid"
                    and not scan["malformed"]
                    and scan["tests"] > 0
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
            raise InvalidQueryError(
                f"No result matched selection_mode='{selection_mode}'."
            )
        selected_path, selected_scan = selected
        analysis = self.analyze_result(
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
            "truncated": bool(analysis.get("truncated"))
            or skipped_count > len(skipped),
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["skipped"] = payload["skipped"][:3]
            payload["skipped_details_truncated"] = skipped_count > len(
                payload["skipped"]
            )
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = (
            payload["estimated_tokens"] > payload["target_tokens"]
        )
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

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
    def _experience_scope(source_path: str) -> str:
        parent = Path(source_path).expanduser().parent.name.strip().casefold()
        return f"module:{parent}" if parent else "global"

    def learn_from_history(
        self,
        *,
        max_runs: int = 50,
        min_distinct_runs: int = 2,
        scope: str | None = None,
        target_tokens: int = 1600,
    ) -> dict[str, Any]:
        """Create idempotent candidates from incidents repeated across runs."""

        bounded_runs = min(max(max_runs, 2), 100)
        threshold = min(max(min_distinct_runs, 2), bounded_runs)
        summaries = self.store.list_run_summaries(limit=bounded_runs)
        buckets: dict[tuple[str, str], dict[str, Any]] = {}
        for summary in summaries:
            run_id = int(summary["id"])
            components = self._analysis_components(
                run_id,
                artifact_mode="none",
                include_source_references=False,
                include_source_validation=False,
            )
            resolved_scope = scope or self._experience_scope(summary["source_path"])
            for incident in components["incidents"]:
                key = (resolved_scope, str(incident["fingerprint"]))
                bucket = buckets.setdefault(
                    key,
                    {
                        "scope": resolved_scope,
                        "fingerprint": incident["fingerprint"],
                        "title": incident["title"],
                        "classification": incident["classification"],
                        "family": incident.get("family"),
                        "fields": set(),
                        "evidence": {},
                    },
                )
                bucket["fields"].update(incident.get("fields") or [])
                evidence_key = (run_id, str(incident["incident_id"]))
                bucket["evidence"][evidence_key] = {
                    "run_id": run_id,
                    "incident_id": incident["incident_id"],
                    "evidence_uri": (
                        f"rf://runs/{run_id}/incidents/{incident['incident_id']}"
                    ),
                    "source_path": summary["source_path"],
                    "occurrence_count": incident.get("occurrence_count", 0),
                }
        learned: list[dict[str, Any]] = []
        created = 0
        updated = 0
        below_threshold = 0
        for bucket in buckets.values():
            evidence = list(bucket["evidence"].values())
            if len({item["run_id"] for item in evidence}) < threshold:
                below_threshold += 1
                continue
            raw_id = f"{bucket['scope']}\x1f{bucket['fingerprint']}".encode()
            experience_id = f"exp_{hashlib.sha1(raw_id).hexdigest()[:12]}"
            experience, was_created = self.store.upsert_experience_candidate(
                experience_id=experience_id,
                scope=bucket["scope"],
                fingerprint=bucket["fingerprint"],
                title=bucket["title"],
                classification=bucket["classification"],
                family=bucket["family"],
                fields=sorted(bucket["fields"]),
                evidence=evidence,
            )
            created += int(was_created)
            updated += int(not was_created)
            learned.append(
                {
                    key: experience.get(key)
                    for key in (
                        "experience_id",
                        "scope",
                        "fingerprint",
                        "title",
                        "classification",
                        "status",
                        "distinct_runs",
                        "occurrence_count",
                        "resource_uri",
                    )
                }
            )
        learned.sort(
            key=lambda item: (
                -int(item["distinct_runs"]),
                -int(item["occurrence_count"]),
                str(item["experience_id"]),
            )
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "runs_scanned": len(summaries),
            "min_distinct_runs": threshold,
            "created": created,
            "updated": updated,
            "below_threshold": below_threshold,
            "candidates": learned,
            "target_tokens": max(target_tokens, 400),
            "truncated": False,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["candidates"] = payload["candidates"][:10]
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = (
            payload["estimated_tokens"] > payload["target_tokens"]
        )
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def review_experience(
        self,
        experience_id: str,
        *,
        decision: str,
        root_cause: str | None = None,
        resolution: str | None = None,
        verification: str | None = None,
        applicability: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        experience = self.store.review_experience(
            experience_id,
            decision=decision,
            root_cause=root_cause,
            resolution=resolution,
            verification=verification,
            applicability=applicability,
            note=note,
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "experience": experience,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def search_experiences(
        self,
        *,
        query: str | None = None,
        statuses: list[str] | None = None,
        scope: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        experiences = self.store.search_experiences(
            query=query,
            statuses=statuses,
            scope=scope,
            limit=limit,
        )
        items = [
            {
                key: item.get(key)
                for key in (
                    "experience_id",
                    "scope",
                    "fingerprint",
                    "title",
                    "classification",
                    "status",
                    "root_cause",
                    "resolution",
                    "verification",
                    "distinct_runs",
                    "occurrence_count",
                    "success_count",
                    "failure_count",
                    "updated_utc",
                )
            }
            | {"resource_uri": f"rf://experiences/{item['experience_id']}"}
            for item in experiences
        ]
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "query": query,
            "statuses": statuses or ["confirmed"],
            "scope": scope,
            "experiences": items,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def recommend_experiences(
        self,
        run_id: int | str,
        incident_id: str,
        *,
        include_candidates: bool = False,
        limit: int = 5,
        min_score: float = 0.6,
    ) -> dict[str, Any]:
        if not 0 <= min_score <= 1:
            raise InvalidQueryError("min_score must be between 0 and 1.")
        resolved_run_id = self.store.resolve_run_ref(run_id)
        components = self._analysis_components(
            resolved_run_id,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=False,
        )
        incident = next(
            (
                item
                for item in components["incidents"]
                if item.get("incident_id") == incident_id
            ),
            None,
        )
        if incident is None:
            raise InvalidQueryError(
                f"Incident '{incident_id}' does not exist in run '{resolved_run_id}'."
            )
        current_scope = self._experience_scope(components["run"].metadata.source_path)
        statuses = ["confirmed", "candidate"] if include_candidates else ["confirmed"]
        experiences = self.store.search_experiences(statuses=statuses, limit=100)
        recommendations: list[dict[str, Any]] = []
        for experience in experiences:
            match_score, reasons = self._incident_similarity(incident, experience)
            if match_score < 0.35:
                continue
            if experience["scope"] == current_scope:
                scope_score = 1.0
                reasons.append("same_scope")
            elif experience["scope"] == "global":
                scope_score = 0.6
                reasons.append("global_scope")
            else:
                continue
            successes = int(experience.get("success_count") or 0)
            failures = int(experience.get("failure_count") or 0)
            history_score = (
                successes / (successes + failures)
                if successes + failures
                else 0.5
            )
            score = round(
                0.65 * match_score + 0.20 * scope_score + 0.15 * history_score,
                3,
            )
            if score < min_score:
                continue
            uncertainty_reasons: list[str] = []
            if successes + failures == 0:
                uncertainty_reasons.append("no_application_feedback")
            if failures:
                uncertainty_reasons.append("has_negative_feedback")
            if experience["scope"] == "global":
                uncertainty_reasons.append("global_scope_is_less_specific")
            if experience["status"] == "candidate":
                uncertainty_reasons.append("unconfirmed_candidate")
            uncertainty_level = (
                "high"
                if experience["status"] == "candidate"
                else "medium"
                if uncertainty_reasons
                else "low"
            )
            recommendations.append(
                {
                    "experience_id": experience["experience_id"],
                    "status": experience["status"],
                    "recommendation_score": score,
                    "incident_match_score": match_score,
                    "scope_score": scope_score,
                    "verified_history_score": round(history_score, 3),
                    "match_reasons": reasons,
                    "title": experience["title"],
                    "root_cause": experience.get("root_cause"),
                    "resolution": experience.get("resolution"),
                    "verification": experience.get("verification"),
                    "applicability": experience.get("applicability", {}),
                    "success_count": successes,
                    "failure_count": failures,
                    "advisory_only": True,
                    "uncertainty": {
                        "level": uncertainty_level,
                        "reasons": uncertainty_reasons,
                        "does_not_change_current_evidence": True,
                    },
                    "resource_uri": f"rf://experiences/{experience['experience_id']}",
                }
            )
        recommendations.sort(
            key=lambda item: (
                -item["recommendation_score"],
                -item["incident_match_score"],
                item["experience_id"],
            )
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "run_id": resolved_run_id,
            "incident_id": incident_id,
            "current_evidence": {
                "title": incident.get("title"),
                "classification": incident.get("classification"),
                "confidence": incident.get("confidence"),
                "evidence_uri": incident.get("evidence_uri"),
            },
            "experience_policy": {
                "advisory_only": True,
                "changes_current_evidence_confidence": False,
                "candidates_included": include_candidates,
                "no_forced_match": True,
            },
            "current_scope": current_scope,
            "recommendations": recommendations[: min(max(limit, 1), 20)],
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def record_experience_feedback(
        self,
        experience_id: str,
        *,
        outcome: str,
        feedback_key: str,
        run_id: int | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        experience, created = self.store.record_experience_feedback(
            experience_id,
            outcome=outcome,
            feedback_key=feedback_key,
            run_id=run_id,
            note=note,
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "feedback_recorded": created,
            "experience": experience,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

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
                artifacts = build_artifact_manifest(
                    run,
                    budget=1_000_000,
                ).artifacts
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
        rule_signature = hashlib.sha1(
            repr(rule_engine.catalog()).encode("utf-8")
        ).hexdigest()[:12]
        analyzer_version = f"{SCHEMA_VERSION}:{rule_signature}"
        derived = context.cache.get(derived_key)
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
                context.cache[derived_key] = derived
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
        context.cache[derived_key] = derived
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

    def get_view(
        self,
        run_id: int | str,
        view: str,
        selector: str | None = None,
        cursor: str | None = None,
        budget: int = DEFAULT_BUDGET,
        page_size: int | None = None,
        projection: str = "all",
    ) -> dict[str, Any]:
        resolved_run_id = self.store.resolve_run_ref(run_id)
        if view not in {
            "summary",
            "failure_evidence",
            "validation_gaps",
            "artifact_manifest",
            "source_references",
            "failure_group",
            "incident",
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
        }:
            raise InvalidViewError(view)
        cacheable = view == "failure_path"
        if cacheable:
            cached = self.store.get_cached_view(resolved_run_id, view, selector, budget)
            if cached is not None and "message_truncated" in cached:
                return cached
        run = self.store.get_run(resolved_run_id)
        context = (
            self._context(resolved_run_id)
            if view in {"failure_evidence", "validation_gaps", "source_references"}
            else None
        )
        if view == "summary":
            payload = build_summary(
                run,
                cursor=cursor,
                budget=budget,
                page_size=page_size or 10,
            ).model_dump()
        elif view == "failure_evidence":
            assert context is not None
            payload = build_failure_evidence(
                run,
                cursor=cursor,
                budget=budget,
                page_size=page_size or 20,
                context=context,
            ).model_dump()
        elif view == "failure_path":
            payload = build_failure_path(run, selector=selector, budget=budget).model_dump()
        elif view == "tree":
            payload = build_tree(
                run,
                selector=selector,
                projection=projection,
                cursor=cursor,
                budget=budget,
                page_size=page_size or DEFAULT_PAGE_SIZE,
            ).model_dump()
        elif view == "validation_gaps":
            assert context is not None
            payload = build_validation_gaps(
                run,
                budget=budget,
                context=context,
            ).model_dump()
        elif view == "artifact_manifest":
            payload = build_artifact_manifest(run, budget=budget).model_dump()
        elif view == "source_references":
            assert context is not None
            failure_groups = build_failure_evidence(
                run,
                budget=max(budget, 4000),
                page_size=50,
                context=context,
            ).groups
            payload = build_source_references(
                run,
                source_path=selector,
                failure_groups=failure_groups,
                budget=budget,
            ).model_dump()
        elif view in {
            "failure_group",
            "incident",
            "incidents",
            "causal_graph",
            "timeline",
            "validation_matrix",
            "source_validation",
            "data_lineage",
            "three_way_comparison",
        }:
            components = self._analysis_components(
                resolved_run_id,
                source_path=(
                    selector
                    if view in {"source_references", "source_validation"}
                    else None
                ),
            )
            if view == "failure_group":
                if not selector:
                    raise TestNotFoundError("<missing-group-id>")
                item = next(
                    (
                        group
                        for group in components["failures"]["groups"]
                        if group.get("group_id") == selector
                    ),
                    None,
                )
                if item is None:
                    raise TestNotFoundError(selector)
                value: Any = item
            elif view == "incident":
                if not selector:
                    raise TestNotFoundError("<missing-incident-id>")
                value = next(
                    (
                        incident
                        for incident in components["incidents"]
                        if incident["incident_id"] == selector
                    ),
                    None,
                )
                if value is None:
                    raise TestNotFoundError(selector)
                value = {
                    **value,
                    "data_lineage": [
                        item
                        for item in components["data_lineage"]
                        if item["incident_id"] == selector
                    ],
                    "three_way_comparison": [
                        item
                        for item in components["three_way_comparison"]
                        if item["incident_id"] == selector
                    ],
                }
            else:
                key = {
                    "incidents": "incidents",
                    "causal_graph": "causal_graph",
                    "timeline": "timeline",
                    "validation_matrix": "validation_matrix",
                    "source_validation": "source_validation",
                    "data_lineage": "data_lineage",
                    "three_way_comparison": "three_way_comparison",
                }[view]
                value = components[key]
            payload = {
                "schema_version": components["failures"]["schema_version"],
                "ok": True,
                "input_profile": run.metadata.input_profile,
                "run_id": resolved_run_id,
                "view": view,
                "estimated_tokens": 0,
                "truncated": False,
                "data": value,
            }
            payload["estimated_tokens"] = estimate_tokens(payload)
        else:
            if not selector:
                raise MissingSelectorError()
            payload = build_step_window(
                run,
                selector=selector,
                cursor=cursor,
                budget=budget,
                page_size=page_size or DEFAULT_PAGE_SIZE,
            ).model_dump()
        if cacheable:
            self.store.set_cached_view(resolved_run_id, view, selector, budget, payload)
        return payload

    def analyze_result(
        self,
        path: str,
        *,
        source_path: str | None = None,
        mode: str = "root_cause",
        target_tokens: int | None = None,
        budget: int = 1200,
        include_validation_gaps: bool = True,
        artifact_mode: str = "manifest",
        force_rebuild: bool = False,
    ) -> dict[str, Any]:
        supported_modes = {"triage", "root_cause", "audit", "full"}
        if mode not in supported_modes:
            raise InvalidQueryError(
                f"Mode '{mode}' is invalid; choose triage, root_cause, audit, or full."
            )
        if artifact_mode not in {"manifest", "none"}:
            raise InvalidQueryError(
                "artifact_mode must be 'manifest' or 'none'."
            )
        parsed = self.parse_result(path, force_rebuild=force_rebuild)
        components = self._analysis_components(
            parsed["run_id"],
            source_path=source_path,
            include_validation_gaps=include_validation_gaps,
            artifact_mode="none" if mode == "triage" else artifact_mode,
            include_source_references=mode not in {"triage", "audit"} or bool(source_path),
            include_source_validation=mode != "triage",
        )
        run = components["run"]
        failures = deepcopy(components["failures"])
        validation = deepcopy(components["validation"])
        all_incidents = deepcopy(components["incidents"])
        all_causal_graph = deepcopy(components["causal_graph"])
        all_timeline = deepcopy(components["timeline"])
        all_cascades = deepcopy(components["cascade_chains"])
        all_matrix = deepcopy(components["validation_matrix"])
        all_source_validation = deepcopy(components["source_validation"])
        all_lineage = deepcopy(components["data_lineage"])
        all_three_way = deepcopy(components["three_way_comparison"])
        all_artifacts = deepcopy(components["artifacts"])
        all_sources = deepcopy(components["source_references"])

        def compact_group(group: dict[str, Any], occurrence_limit: int) -> dict[str, Any]:
            compact = {
                key: deepcopy(value)
                for key, value in group.items()
                if key not in {"signature", "occurrences"}
            }
            compact["occurrences"] = [
                {
                    key: occurrence.get(key)
                    for key in (
                        "test_id",
                        "node_id",
                        "node",
                        "phase",
                        "resolved_context",
                        "ref_uri",
                    )
                    if occurrence.get(key) is not None
                }
                for occurrence in group.get("occurrences", [])[:occurrence_limit]
            ]
            return compact

        def compact_gap(gap: dict[str, Any], example_limit: int) -> dict[str, Any]:
            compact = {key: deepcopy(value) for key, value in gap.items() if key != "examples"}
            compact["examples"] = [
                {
                    key: example.get(key)
                    for key in (
                        "test_id",
                        "node_id",
                        "condition",
                        "resolved_context",
                        "ref_uri",
                    )
                    if example.get(key) is not None
                }
                for example in gap.get("examples", [])[:example_limit]
            ]
            return compact

        def incident_summary(incident: dict[str, Any]) -> dict[str, Any]:
            return {
                key: deepcopy(incident.get(key))
                for key in (
                    "incident_id",
                    "fingerprint",
                    "title",
                    "classification",
                    "family",
                    "confidence",
                    "applicability",
                    "fields",
                    "occurrence_count",
                    "first_sequence",
                    "caused_by_incident_id",
                    "root_incident_id",
                    "evidence_uri",
                )
                if incident.get(key) is not None
            } | {
                "test_count": len(incident.get("test_ids", [])),
                "symptom_count": len(incident.get("symptoms", [])),
            }

        def compact_source_validation(
            value: dict[str, Any],
            *,
            include_executed: bool,
        ) -> dict[str, Any]:
            checks = []
            for check in value.get("checks", []):
                assertions = [
                    assertion
                    for assertion in check.get("assertions", [])
                    if include_executed or assertion.get("status") != "EXECUTED"
                ]
                checks.append(
                    {
                        key: deepcopy(check.get(key))
                        for key in (
                            "test_name",
                            "check_name",
                            "line",
                            "executed",
                            "planned_assertions",
                        )
                    }
                    | {"assertions": assertions}
                )
            return {
                "available": value.get("available", False),
                "source_path": value.get("source_path"),
                "active_check_count": value.get("active_check_count", 0),
                "counts": deepcopy(value.get("counts", {})),
                "checks": checks,
                "unmapped_runtime_assertions": (
                    value.get("unmapped_runtime_assertions", [])[:20]
                    if include_executed
                    else []
                ),
            }

        if mode == "triage":
            failure_groups: list[dict[str, Any]] = []
            validation_gaps: list[dict[str, Any]] = []
            incidents = [incident_summary(item) for item in all_incidents]
            timeline = {
                "first_anomaly": all_timeline.get("first_anomaly"),
                "event_count": all_timeline.get("event_count", 0),
                "events": [],
                "truncated": bool(all_timeline.get("event_count")),
            }
            cascades: list[dict[str, Any]] = []
            causal_graph = {
                "counts": all_causal_graph.get("counts", {}),
                "root_candidates": all_causal_graph.get("root_candidates", [])[:5],
                "unexplained_incident_ids": all_causal_graph.get(
                    "unexplained_incident_ids",
                    [],
                ),
            }
            validation_matrix = {"totals": all_matrix.get("totals", {})}
            source_validation = {}
            data_lineage: list[dict[str, Any]] = []
            three_way: list[dict[str, Any]] = []
            artifacts: list[dict[str, Any]] = []
            source_references: list[dict[str, Any]] = []
        elif mode == "audit":
            failure_groups = [
                compact_group(group, 1)
                for group in failures["groups"]
                if group.get("classification") in {"validation", "structural"}
            ]
            validation_gaps = [
                compact_gap(gap, 2) for gap in validation["gaps"]
            ]
            incidents = [
                incident
                for incident in all_incidents
                if incident.get("classification") in {"validation", "structural"}
                or any(
                    symptom.get("kind") == "validation_gap"
                    for symptom in incident.get("symptoms", [])
                )
            ]
            timeline = {
                **all_timeline,
                "events": [
                    event
                    for event in all_timeline.get("events", [])
                    if event.get("kind") == "validation_gap"
                ][:15],
            }
            cascades = []
            causal_graph = {
                "counts": all_causal_graph.get("counts", {}),
                "root_candidates": all_causal_graph.get("root_candidates", [])[:5],
            }
            validation_matrix = all_matrix
            source_validation = compact_source_validation(
                all_source_validation,
                include_executed=True,
            )
            data_lineage = []
            three_way = []
            artifacts = all_artifacts[:4]
            source_references = all_sources[:4]
        elif mode == "full":
            failure_groups = [
                compact_group(group, len(group.get("occurrences", [])))
                for group in failures["groups"]
            ]
            validation_gaps = [
                compact_gap(gap, len(gap.get("examples", [])))
                for gap in validation["gaps"]
            ]
            incidents = all_incidents
            timeline = all_timeline
            cascades = all_cascades
            causal_graph = all_causal_graph
            validation_matrix = all_matrix
            source_validation = all_source_validation
            data_lineage = all_lineage
            three_way = all_three_way
            artifacts = all_artifacts
            source_references = all_sources
        else:
            failure_groups = [
                compact_group(group, 2) for group in failures["groups"]
            ]
            validation_gaps = [
                compact_gap(gap, 1) for gap in validation["gaps"]
            ]
            incidents = all_incidents
            timeline = {
                **all_timeline,
                "events": all_timeline.get("events", [])[:10],
            }
            cascades = all_cascades
            causal_graph = all_causal_graph
            validation_matrix = {
                "totals": all_matrix.get("totals", {}),
                "fields": all_matrix.get("fields", [])[:10],
                "oracle_warning_count": all_matrix.get("oracle_warning_count", 0),
                "oracle_warnings": all_matrix.get("oracle_warnings", [])[:5],
            }
            source_validation = compact_source_validation(
                all_source_validation,
                include_executed=False,
            )
            data_lineage = all_lineage[:4]
            three_way = all_three_way[:8]
            artifacts = all_artifacts[:8]
            source_references = all_sources[:8]

        next_actions: list[dict[str, Any]] = []
        if incidents:
            primary_root = next(
                (
                    incident
                    for candidate in causal_graph.get("root_candidates", [])
                    for incident in incidents
                    if incident["incident_id"] == candidate["incident_id"]
                ),
                incidents[0],
            )
            next_actions.append(
                {
                    "priority": 1,
                    "action": "get_incident",
                    "incident_id": primary_root["incident_id"],
                    "resource_uri": primary_root["evidence_uri"],
                    "reason": "Inspect the highest-coverage root-cause candidate.",
                }
            )
        if validation["counts"].get("gap_occurrences", 0):
            next_actions.append(
                {
                    "priority": 2,
                    "action": "get_view",
                    "view": "validation_matrix",
                    "reason": "Review ineffective, skipped, and missing validation by field.",
                }
            )
        if artifacts:
            next_actions.append(
                {
                    "priority": 3,
                    "action": "inspect_artifact",
                    "path": artifacts[0]["path"],
                    "reason": "A run artifact is available for independent verification.",
                }
            )
        if source_references:
            next_actions.append(
                {
                    "priority": 4,
                    "action": "get_view",
                    "view": "source_references",
                    "reason": "Trace the implicated keyword or function into source code.",
                }
            )
        target_budget = max(target_tokens if target_tokens is not None else budget, 400)
        section_counts = {
            "failure_groups": {
                "total": len(failures["groups"]),
                "returned": len(failure_groups),
            },
            "validation_gaps": {
                "total": len(validation["gaps"]),
                "returned": len(validation_gaps),
            },
            "incidents": {"total": len(all_incidents), "returned": len(incidents)},
            "timeline_events": {
                "total": all_timeline.get("event_count", 0),
                "returned": len(timeline.get("events", [])),
            },
            "artifacts": {"total": len(all_artifacts), "returned": len(artifacts)},
            "source_references": {
                "total": len(all_sources),
                "returned": len(source_references),
            },
        }
        payload = AnalysisPayload(
            input_profile=run.metadata.input_profile,
            run_id=int(run.run_id or 0),
            estimated_tokens=0,
            truncated=False,
            source_format=run.metadata.source_format,
            source_path=run.metadata.source_path,
            generator=run.metadata.generator,
            generated=run.metadata.generated,
            schemaversion=run.metadata.schemaversion,
            cached=bool(parsed["cached"]),
            mode=mode,
            target_tokens=target_budget,
            counts={
                "failed_tests": failures["counts"]["failed_tests"],
                "effective_leaf_failures": failures["counts"]["effective_leaf_failures"],
                "failure_groups": failures["counts"]["failure_groups"],
                "validation_gap_groups": validation["counts"].get("gap_groups", 0),
                "validation_gap_occurrences": validation["counts"].get(
                    "gap_occurrences", 0
                ),
                "artifacts": len(all_artifacts),
                "source_references": len(all_sources),
                "incidents": len(all_incidents),
            },
            failure_groups=failure_groups,
            validation_gaps=validation_gaps,
            artifacts=artifacts,
            source_references=source_references,
            next_actions=next_actions,
            incidents=incidents,
            causal_graph=causal_graph,
            timeline=timeline,
            cascade_chains=cascades,
            validation_matrix=validation_matrix,
            source_validation=source_validation,
            data_lineage=data_lineage,
            three_way_comparison=three_way,
            section_counts=section_counts,
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > target_budget:
            # The target is soft: retain every returned incident and every returned
            # validation-gap summary, and remove only expandable evidence.
            for group in payload.failure_groups:
                group["occurrences"] = group.get("occurrences", [])[:1]
                group["message"] = (
                    group["message"][:217] + "..."
                    if len(group.get("message", "")) > 220
                    else group.get("message")
                )
            for gap in payload.validation_gaps:
                gap["examples"] = gap.get("examples", [])[:1]
            for incident in payload.incidents:
                incident["source_references"] = []
                incident["artifact_paths"] = incident.get("artifact_paths", [])[:1]
                incident["symptoms"] = incident.get("symptoms", [])[:2]
                incident["test_count"] = len(incident.get("test_ids", []))
                incident["test_ids"] = incident.get("test_ids", [])[:1]
            for lineage in payload.data_lineage:
                lineage["traces"] = [
                    {**trace, "steps": trace.get("steps", [])[:2]}
                    for trace in lineage.get("traces", [])[:2]
                ]
            payload.timeline["events"] = payload.timeline.get("events", [])[:5]
            payload.source_references = payload.source_references[:4]
            payload.artifacts = [
                artifact for artifact in payload.artifacts if artifact.get("exists")
            ][:2]
            payload.truncated = True
            payload.budget_truncated = True
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > target_budget:
            for group in payload.failure_groups:
                if group.get("classification") != "data_mapping":
                    group["occurrences"] = []
                if len(group.get("message", "")) > 140:
                    group["message"] = group["message"][:137] + "..."
            payload.source_references = payload.source_references[:2]
            payload.artifacts = [
                artifact for artifact in payload.artifacts if artifact.get("exists")
            ][:1]
            payload.next_actions = payload.next_actions[:2]
            payload.data_lineage = []
            payload.three_way_comparison = payload.three_way_comparison[:2]
            if "fields" in payload.validation_matrix:
                payload.validation_matrix["fields"] = payload.validation_matrix["fields"][:3]
            if "oracle_warnings" in payload.validation_matrix:
                payload.validation_matrix["oracle_warnings"] = []
            for check in payload.source_validation.get("checks", []):
                check["assertions"] = check.get("assertions", [])[:5]
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > target_budget:
            for group in payload.failure_groups:
                group["occurrences"] = []
                if len(group.get("message", "")) > 80:
                    group["message"] = group["message"][:77] + "..."
            payload.source_references = []
            payload.artifacts = []
            payload.next_actions = payload.next_actions[:1]
            payload.timeline["events"] = []
            payload.cascade_chains = []
            payload.causal_graph = {
                "counts": payload.causal_graph.get("counts", {}),
                "root_candidates": payload.causal_graph.get(
                    "root_candidates",
                    [],
                )[:3],
            }
            payload.three_way_comparison = []
            for incident in payload.incidents:
                incident.pop("symptoms", None)
                incident.pop("test_ids", None)
                incident.pop("phases", None)
            for gap in payload.validation_gaps:
                gap["examples"] = []
            if "fields" in payload.validation_matrix:
                payload.validation_matrix["fields"] = []
            if payload.source_validation:
                payload.source_validation = {
                    "available": payload.source_validation.get("available", False),
                    "source_path": payload.source_validation.get("source_path"),
                    "counts": payload.source_validation.get("counts", {}),
                }
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.target_exceeded = payload.estimated_tokens > target_budget
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        return payload.model_dump()

    def query_events(
        self,
        run_id: int | str,
        *,
        text: str | None = None,
        levels: list[str] | None = None,
        statuses: list[str] | None = None,
        phases: list[str] | None = None,
        kinds: list[str] | None = None,
        keyword: str | None = None,
        variable: str | None = None,
        test_id: str | None = None,
        sequence_from: int | None = None,
        sequence_to: int | None = None,
        cursor: str | None = None,
        page_size: int = 50,
    ) -> dict[str, Any]:
        if not any(
            (
                text,
                levels,
                statuses,
                phases,
                kinds,
                keyword,
                variable,
                test_id,
                sequence_from is not None,
                sequence_to is not None,
            )
        ):
            raise InvalidQueryError("At least one structured filter is required.")
        resolved_run_id = self.store.resolve_run_ref(run_id)
        context = self._context(resolved_run_id)
        offset = decode_cursor(cursor)
        limit = min(max(page_size, 1), 200)
        results, has_more = query_context(
            context,
            text=text,
            levels=levels,
            statuses=statuses,
            phases=phases,
            kinds=kinds,
            keyword=keyword,
            variable=variable,
            test_id=test_id,
            sequence_from=sequence_from,
            sequence_to=sequence_to,
            offset=offset,
            limit=limit,
        )
        filters = {
            key: value
            for key, value in {
                "text": text,
                "levels": levels,
                "statuses": statuses,
                "phases": phases,
                "kinds": kinds,
                "keyword": keyword,
                "variable": variable,
                "test_id": test_id,
                "sequence_from": sequence_from,
                "sequence_to": sequence_to,
            }.items()
            if value not in (None, [], "")
        }
        payload = EventQueryPayload(
            input_profile=context.run.metadata.input_profile,
            run_id=resolved_run_id,
            estimated_tokens=0,
            truncated=has_more,
            page_truncated=has_more,
            filters=filters,
            results=results,
            next_cursor=encode_cursor(offset + len(results)) if has_more else None,
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        return payload.model_dump()

    @staticmethod
    def _gap_fingerprint(gap: dict[str, Any]) -> str:
        return "|".join(
            (
                str(gap.get("type", "")),
                str(gap.get("field", "")),
                str(gap.get("assertion", "")),
            )
        )

    def compare_runs(
        self,
        baseline: int | str,
        current: int | str,
        *,
        target_tokens: int = 1600,
    ) -> dict[str, Any]:
        baseline_id = (
            self.parse_result(str(baseline))["run_id"]
            if isinstance(baseline, str) and Path(baseline).is_file()
            else self.store.resolve_run_ref(baseline)
        )
        current_id = (
            self.parse_result(str(current))["run_id"]
            if isinstance(current, str) and Path(current).is_file()
            else self.store.resolve_run_ref(current)
        )
        before = self._analysis_components(
            baseline_id,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=False,
        )
        after = self._analysis_components(
            current_id,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=False,
        )
        before_incidents = {
            item["fingerprint"]: item for item in before["incidents"]
        }
        after_incidents = {
            item["fingerprint"]: item for item in after["incidents"]
        }
        before_gaps = {
            self._gap_fingerprint(item): item
            for item in before["validation"]["gaps"]
        }
        after_gaps = {
            self._gap_fingerprint(item): item
            for item in after["validation"]["gaps"]
        }
        persistent = []
        for fingerprint in sorted(before_incidents.keys() & after_incidents.keys()):
            old = before_incidents[fingerprint]
            new = deepcopy(after_incidents[fingerprint])
            new["baseline_occurrence_count"] = old.get("occurrence_count", 0)
            new["occurrence_delta"] = (
                new.get("occurrence_count", 0) - old.get("occurrence_count", 0)
            )
            persistent.append(new)
        payload = RunComparisonPayload(
            input_profile=after["run"].metadata.input_profile,
            run_id=current_id,
            estimated_tokens=0,
            truncated=False,
            target_tokens=max(target_tokens, 400),
            baseline_run_id=baseline_id,
            current_run_id=current_id,
            new_incidents=[
                after_incidents[key]
                for key in sorted(after_incidents.keys() - before_incidents.keys())
            ],
            persistent_incidents=persistent,
            resolved_incidents=[
                before_incidents[key]
                for key in sorted(before_incidents.keys() - after_incidents.keys())
            ],
            new_validation_gaps=[
                after_gaps[key]
                for key in sorted(after_gaps.keys() - before_gaps.keys())
            ],
            resolved_validation_gaps=[
                before_gaps[key]
                for key in sorted(before_gaps.keys() - after_gaps.keys())
            ],
            first_divergence=build_first_divergence(
                before["context"],
                after["context"],
            ),
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > payload.target_tokens:
            for incident in (
                payload.new_incidents
                + payload.persistent_incidents
                + payload.resolved_incidents
            ):
                incident["symptoms"] = incident.get("symptoms", [])[:2]
                incident["source_references"] = []
                incident["artifact_paths"] = incident.get("artifact_paths", [])[:1]
            for gap in payload.new_validation_gaps + payload.resolved_validation_gaps:
                gap["examples"] = gap.get("examples", [])[:1]
            payload.truncated = True
            payload.budget_truncated = True
            payload.estimated_tokens = estimate_tokens(payload.model_dump())
        payload.target_exceeded = payload.estimated_tokens > payload.target_tokens
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        return payload.model_dump()

    @staticmethod
    def _incident_similarity(
        target: dict[str, Any], candidate: dict[str, Any]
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
            overlap = len(target_fields & candidate_fields) / len(
                target_fields | candidate_fields
            )
            if overlap:
                score += 0.20 * overlap
                reasons.append(f"field_overlap:{overlap:.2f}")
        return round(min(score, 1.0), 3), reasons

    def find_similar_incidents(
        self,
        run_id: int | str,
        incident_id: str,
        *,
        max_runs: int = 50,
        limit: int = 10,
        min_score: float = 0.35,
        target_tokens: int = 1200,
    ) -> dict[str, Any]:
        """Find deterministic historical matches for one root-cause incident."""

        if not 0 <= min_score <= 1:
            raise InvalidQueryError("min_score must be between 0 and 1.")
        resolved_run_id = self.store.resolve_run_ref(run_id)
        target_components = self._analysis_components(
            resolved_run_id,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=False,
        )
        target = next(
            (
                item
                for item in target_components["incidents"]
                if item.get("incident_id") == incident_id
            ),
            None,
        )
        if target is None:
            raise InvalidQueryError(
                f"Incident '{incident_id}' does not exist in run '{resolved_run_id}'."
            )
        bounded_max_runs = min(max(max_runs, 1), 100)
        bounded_limit = min(max(limit, 1), 50)
        summaries = self.store.list_run_summaries(limit=bounded_max_runs + 1)
        matches: list[dict[str, Any]] = []
        scanned_runs = 0
        for summary in summaries:
            candidate_run_id = int(summary["id"])
            if candidate_run_id == resolved_run_id:
                continue
            if scanned_runs >= bounded_max_runs:
                break
            scanned_runs += 1
            components = self._analysis_components(
                candidate_run_id,
                artifact_mode="none",
                include_source_references=False,
                include_source_validation=False,
            )
            for candidate in components["incidents"]:
                score, reasons = self._incident_similarity(target, candidate)
                if score < min_score:
                    continue
                matches.append(
                    {
                        "score": score,
                        "match_reasons": reasons,
                        "run_id": candidate_run_id,
                        "source_path": summary["source_path"],
                        "generated": summary.get("generated"),
                        "incident_id": candidate.get("incident_id"),
                        "fingerprint": candidate.get("fingerprint"),
                        "title": candidate.get("title"),
                        "classification": candidate.get("classification"),
                        "family": candidate.get("family"),
                        "fields": candidate.get("fields", []),
                        "confidence": candidate.get("confidence"),
                        "occurrence_count": candidate.get("occurrence_count", 0),
                        "evidence_uri": (
                            f"rf://runs/{candidate_run_id}/incidents/"
                            f"{candidate.get('incident_id')}"
                        ),
                    }
                )
        matches.sort(
            key=lambda item: (
                -item["score"],
                -float(item.get("confidence") or 0),
                -int(item["run_id"]),
                str(item.get("incident_id")),
            )
        )
        matches = matches[:bounded_limit]
        payload = {
            "schema_version": SCHEMA_VERSION,
            "ok": True,
            "run_id": resolved_run_id,
            "incident_id": incident_id,
            "target": {
                key: target.get(key)
                for key in (
                    "incident_id",
                    "fingerprint",
                    "title",
                    "classification",
                    "family",
                    "fields",
                    "confidence",
                )
            },
            "scanned_runs": scanned_runs,
            "matches": matches,
            "target_tokens": max(target_tokens, 400),
            "truncated": False,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            for item in payload["matches"]:
                item.pop("fields", None)
                item.pop("family", None)
                item["match_reasons"] = item["match_reasons"][:2]
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = (
            payload["estimated_tokens"] > payload["target_tokens"]
        )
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
        patterns = ("output*.xml", "output*.json")
        candidates: list[Path] = []
        for pattern in patterns:
            candidates.extend(root.rglob(pattern) if recursive else root.glob(pattern))
        candidates = sorted(
            {path.resolve() for path in candidates},
            key=lambda path: (path.stat().st_mtime_ns, str(path).casefold()),
            reverse=True,
        )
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
                scans = [(path, scan_result_file(path)) for path in paths]
                chosen: tuple[Path, dict[str, Any]] | None = None
                for path, scan in scans:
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
                if chosen is None:
                    continue
                selected.append(chosen[0])
                selections[str(chosen[0])] = {
                    "mode": mode,
                    "latest_candidate": str(scans[0][0]),
                    "selected": str(chosen[0]),
                    "selected_status": chosen[1]["status"],
                    "skipped_newer": sum(
                        1
                        for path, _ in scans
                        if path != chosen[0]
                        and path.stat().st_mtime_ns > chosen[0].stat().st_mtime_ns
                    ),
                }
            candidates = selected
        offset = decode_cursor(cursor)
        limit = min(max(page_size, 1), 100)
        page = candidates[offset : offset + limit]
        files: list[dict[str, Any]] = []
        aggregate: dict[str, dict[str, Any]] = {}
        for path in page:
            try:
                parsed = self.parse_result(str(path))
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
                            "FAIL"
                            if components["failures"]["counts"]["failed_tests"]
                            else "PASS"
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
        iterator = root.rglob("*") if recursive else root.glob("*")
        candidates = sorted(
            (
                path.resolve()
                for path in iterator
                if path.is_file()
                and path.suffix.casefold() in {".xml", ".json"}
                and path.name.casefold().startswith("output")
            ),
            key=lambda path: (path.stat().st_mtime_ns, str(path).casefold()),
        )[-min(max(max_files, 1), 500):]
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
                parsed = self.parse_result(str(path))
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
                {
                    key: item[key]
                    for key in ("path", "modified", "status", "tests", "failed_tests")
                }
                for item in runs
            ]
            payload["recurring_incidents"] = recurring_items[:20]
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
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

    def analyze_source_coverage(
        self,
        run_id: int | str,
        *,
        source_path: str | None = None,
    ) -> dict[str, Any]:
        resolved_run_id = self.store.resolve_run_ref(run_id)
        components = self._analysis_components(
            resolved_run_id,
            source_path=source_path,
            artifact_mode="none",
            include_source_references=False,
            include_source_validation=True,
        )
        payload = {
            "schema_version": components["failures"]["schema_version"],
            "ok": True,
            "input_profile": components["run"].metadata.input_profile,
            "run_id": resolved_run_id,
            "view": "source_validation",
            "estimated_tokens": 0,
            "truncated": False,
            "data": components["source_validation"],
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def get_evidence_pack(
        self,
        run_id: int | str,
        incident_id: str,
        *,
        source_path: str | None = None,
        target_tokens: int = 1800,
    ) -> dict[str, Any]:
        resolved_run_id = self.store.resolve_run_ref(run_id)
        components = self._analysis_components(
            resolved_run_id,
            source_path=source_path,
        )
        incident = next(
            (
                item
                for item in components["incidents"]
                if item["incident_id"] == incident_id
            ),
            None,
        )
        if incident is None:
            raise TestNotFoundError(incident_id)
        symptom_ids = {
            symptom.get("id") for symptom in incident.get("symptoms", [])
        }
        groups = [
            group
            for group in components["failures"]["groups"]
            if group.get("group_id") in symptom_ids
        ]
        gap_descriptors = {
            (
                symptom.get("type"),
                symptom.get("field"),
            )
            for symptom in incident.get("symptoms", [])
            if symptom.get("kind") == "validation_gap"
        }
        gaps = [
            gap
            for gap in components["validation"]["gaps"]
            if (gap.get("type"), gap.get("field")) in gap_descriptors
        ]
        graph = components["causal_graph"]
        graph_edges = [
            edge
            for edge in graph.get("edges", [])
            if incident_id
            in {
                edge.get("cause_incident_id"),
                edge.get("effect_incident_id"),
            }
        ]
        neighbor_ids = {
            incident_id,
            *(
                edge["cause_incident_id"] for edge in graph_edges
            ),
            *(
                edge["effect_incident_id"] for edge in graph_edges
            ),
        }
        graph_nodes = [
            node
            for node in graph.get("nodes", [])
            if node.get("incident_id") in neighbor_ids
        ]
        events = [
            event
            for event in components["timeline"].get("events", [])
            if event.get("incident_id") == incident_id
        ]
        fields = {value.casefold() for value in incident.get("fields", [])}
        source_checks = []
        for check in components["source_validation"].get("checks", []):
            assertions = [
                assertion
                for assertion in check.get("assertions", [])
                if (
                    fields
                    and any(
                        field in " ".join(assertion.get("args", [])).casefold()
                        for field in fields
                    )
                )
                or assertion.get("status") != "EXECUTED"
            ]
            if assertions:
                source_checks.append(
                    {
                        "check_name": check.get("check_name"),
                        "line": check.get("line"),
                        "assertions": assertions[:8],
                    }
                )
        first_event = events[0] if events else components["timeline"].get(
            "first_anomaly"
        )
        next_actions: list[dict[str, Any]] = []
        if first_event and first_event.get("sequence") is not None:
            sequence = int(first_event["sequence"])
            next_actions.append(
                {
                    "tool": "query_events",
                    "arguments": {
                        "run_id": resolved_run_id,
                        "test_id": first_event.get("test_id"),
                        "sequence_from": max(0, sequence - 8),
                        "sequence_to": sequence + 12,
                        "page_size": 30,
                    },
                    "expected_information": (
                        "Confirm the producer and immediate downstream effects."
                    ),
                    "stop_condition": "The first invalid value or failing operation is identified.",
                }
            )
        payload = {
            "schema_version": components["failures"]["schema_version"],
            "ok": True,
            "input_profile": components["run"].metadata.input_profile,
            "run_id": resolved_run_id,
            "incident_id": incident_id,
            "estimated_tokens": 0,
            "truncated": False,
            "target_tokens": max(target_tokens, 600),
            "target_exceeded": False,
            "incident": deepcopy(incident),
            "causal_neighborhood": {
                "nodes": graph_nodes,
                "edges": graph_edges,
                "competing_roots": [
                    candidate
                    for candidate in graph.get("root_candidates", [])[:5]
                    if candidate["incident_id"] != incident_id
                ],
            },
            "timeline_events": events[:8],
            "failure_groups": deepcopy(groups),
            "validation_gaps": deepcopy(gaps),
            "source_validation": source_checks,
            "data_lineage": [
                item
                for item in components["data_lineage"]
                if item["incident_id"] == incident_id
            ],
            "three_way_comparison": [
                item
                for item in components["three_way_comparison"]
                if item["incident_id"] == incident_id
            ],
            "artifacts": components["artifacts"][:4],
            "source_references": incident.get("source_references", [])[:8],
            "next_actions": next_actions,
        }
        payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            for group in payload["failure_groups"]:
                group["occurrences"] = group.get("occurrences", [])[:1]
            for gap in payload["validation_gaps"]:
                gap["examples"] = gap.get("examples", [])[:1]
            for lineage in payload["data_lineage"]:
                lineage["traces"] = [
                    {**trace, "steps": trace.get("steps", [])[:3]}
                    for trace in lineage.get("traces", [])[:3]
                ]
            payload["source_references"] = payload["source_references"][:3]
            payload["artifacts"] = payload["artifacts"][:2]
            payload["truncated"] = True
            payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["three_way_comparison"] = payload["three_way_comparison"][:1]
            payload["source_validation"] = [
                {
                    **check,
                    "assertions": check.get("assertions", [])[:2],
                }
                for check in payload["source_validation"][:2]
            ]
            payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["incident"] = {
                key: payload["incident"].get(key)
                for key in (
                    "incident_id",
                    "title",
                    "classification",
                    "family",
                    "confidence",
                    "why_confidence",
                    "missing_evidence",
                    "fields",
                    "occurrence_count",
                    "root_incident_id",
                    "evidence_uri",
                )
                if payload["incident"].get(key) is not None
            }
            payload["failure_groups"] = [
                {
                    key: group.get(key)
                    for key in (
                        "group_id",
                        "message",
                        "classification",
                        "difference_type",
                        "fields",
                        "occurrence_count",
                        "evidence_uri",
                    )
                }
                | {"occurrences": group.get("occurrences", [])[:1]}
                for group in payload["failure_groups"]
            ]
            for lineage in payload["data_lineage"]:
                lineage["traces"] = [
                    {**trace, "steps": trace.get("steps", [])[:2]}
                    for trace in lineage.get("traces", [])[:1]
                ]
            for comparison in payload["three_way_comparison"]:
                comparison.pop("provenance", None)
            payload["causal_neighborhood"]["competing_roots"] = payload[
                "causal_neighborhood"
            ].get("competing_roots", [])[:3]
            payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["timeline_events"] = payload["timeline_events"][:1]
            payload["causal_neighborhood"]["competing_roots"] = payload[
                "causal_neighborhood"
            ].get("competing_roots", [])[:1]
            for group in payload["failure_groups"]:
                group["occurrences"] = [
                    {
                        key: occurrence.get(key)
                        for key in (
                            "test_id",
                            "node_id",
                            "resolved_context",
                            "ref_uri",
                        )
                    }
                    for occurrence in group.get("occurrences", [])[:1]
                ]
            payload["source_validation"] = [
                {
                    "check_name": check.get("check_name"),
                    "line": check.get("line"),
                    "assertions": [
                        {
                            key: assertion.get(key)
                            for key in (
                                "validation_point_id",
                                "assertion",
                                "source_line",
                                "status",
                                "validation_gap_types",
                                "validation_gap_occurrences",
                                "evidence_uris",
                            )
                        }
                        for assertion in check.get("assertions", [])[:2]
                    ],
                }
                for check in payload["source_validation"][:1]
            ]
            payload["artifacts"] = [
                {
                    key: artifact.get(key)
                    for key in (
                        "path",
                        "exists",
                        "lifecycle_state",
                        "size_bytes",
                    )
                }
                for artifact in payload["artifacts"][:1]
            ]
            payload["source_references"] = payload["source_references"][:2]
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = (
            payload["estimated_tokens"] > payload["target_tokens"]
        )
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    @staticmethod
    def get_rule_catalog() -> dict[str, Any]:
        payload = load_rule_engine().catalog()
        payload["estimated_tokens"] = estimate_tokens(payload)
        return payload

    def search_messages(
        self,
        run_id: int | str,
        query: str,
        level: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not query.strip():
            raise InvalidQueryError()
        from rf_log_mcp.views import decode_cursor

        resolved_run_id = self.store.resolve_run_ref(run_id)
        offset = decode_cursor(cursor)
        run = self.store.get_run(resolved_run_id)
        results, has_more = self.store.search_messages(
            resolved_run_id,
            query,
            level=level.upper() if level else None,
            limit=min(max(limit, 1), 100),
            offset=offset,
        )
        payload = build_search_payload(
            run,
            query=query,
            level=level.upper() if level else None,
            results=results,
            has_more=has_more,
            offset=offset,
        )
        return payload.model_dump()

    def get_test_resource(self, run_id: int | str, test_id: str) -> dict[str, Any]:
        resolved_run_id = self.store.resolve_run_ref(run_id)
        run = self.store.get_run(resolved_run_id)
        node = next((item for item in run.test_nodes if item.id == test_id), None)
        if node is None:
            raise TestNotFoundError(test_id)
        failure_path = build_failure_path(run, selector=test_id).failure_chain
        payload = TestResourcePayload(
            run_id=resolved_run_id,
            input_profile=run.metadata.input_profile,
            test={
                "test_id": node.id,
                "name": node.name,
                "longname": node.longname,
                "status": node.status,
                "message": node.message,
                "tags": node.tags,
                "ref_uri": node.ref_uri,
            },
            failure_path=failure_path,
        )
        return payload.model_dump()


def _db_path() -> Path:
    override = os.getenv(DB_ENV_VAR)
    return Path(override).expanduser().resolve() if override else default_db_path()


def _service() -> RfLogService:
    return RfLogService(RunStore(_db_path()))


SERVICE = _service()
mcp = FastMCP(
    name="rf-log-mcp",
    instructions=(
        "Inspect Robot Framework XML (schema 3/4/5) and RF 7.2+ JSON result files "
        "with directory triage and minimal evidence views."
    ),
)


def _error_payload(error: RfLogMcpError) -> dict[str, Any]:
    return ErrorPayload(error_code=error.code, error_message=error.message).model_dump()


@mcp.tool(
    description="Parse a Robot Framework output.xml or RF 7.2+ output.json file and index it.",
    structured_output=True,
)
def parse_result(path: str, force_rebuild: bool = False) -> dict[str, Any]:
    try:
        return SERVICE.parse_result(path, force_rebuild=force_rebuild)
    except RfLogMcpError as error:
        LOGGER.warning("parse_result failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Parse and diagnose one Robot result in a single call. Returns semantic "
        "failure clusters, skipped/vacuous validation checks, artifact metadata, "
        "and source references while keeping complete evidence indexed."
    ),
    structured_output=True,
)
def analyze_result(
    path: str,
    source_path: str | None = None,
    mode: str = "root_cause",
    target_tokens: int | None = None,
    budget: int = 1200,
    include_validation_gaps: bool = True,
    artifact_mode: str = "manifest",
    force_rebuild: bool = False,
) -> dict[str, Any]:
    try:
        return SERVICE.analyze_result(
            path,
            source_path=source_path,
            mode=mode,
            target_tokens=target_tokens,
            budget=budget,
            include_validation_gaps=include_validation_gaps,
            artifact_mode=artifact_mode,
            force_rebuild=force_rebuild,
        )
    except RfLogMcpError as error:
        LOGGER.warning("analyze_result failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Fast-scan a directory of Robot XML/JSON results before full parsing. "
        "Returns failure, malformed, internal-FAIL, repeated-run, and latest-run triage."
    ),
    structured_output=True,
)
def scan_results(
    directory: str,
    recursive: bool = True,
    latest_only: bool = False,
    cursor: str | None = None,
    page_size: int = 20,
    budget: int = 1600,
) -> dict[str, Any]:
    try:
        return SERVICE.scan_results(
            directory,
            recursive=recursive,
            latest_only=latest_only,
            cursor=cursor,
            page_size=page_size,
            budget=budget,
        )
    except RfLogMcpError as error:
        LOGGER.warning("scan_results failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Select the latest, latest valid, passing, or failing Robot result in a "
        "directory and return a root-cause, audit, triage, or full analysis in one call."
    ),
    structured_output=True,
)
def analyze_latest(
    directory: str,
    recursive: bool = True,
    selection_mode: str = "latest_valid",
    mode: str = "root_cause",
    source_path: str | None = None,
    target_tokens: int = 1200,
) -> dict[str, Any]:
    try:
        return SERVICE.analyze_latest(
            directory,
            recursive=recursive,
            selection_mode=selection_mode,
            mode=mode,
            source_path=source_path,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("analyze_latest failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Report rf-log-mcp package, schema, SQLite index, FTS, persistent cache, "
        "and in-memory cache status without loading complete runs."
    ),
    structured_output=True,
)
def get_system_status(check_integrity: bool = False) -> dict[str, Any]:
    try:
        return SERVICE.get_system_status(check_integrity=check_integrity)
    except RfLogMcpError as error:
        LOGGER.warning("get_system_status failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Create idempotent experience candidates from root-cause incidents repeated "
        "across independent indexed runs. Candidates are never auto-confirmed."
    ),
    structured_output=True,
)
def learn_from_history(
    max_runs: int = 50,
    min_distinct_runs: int = 2,
    scope: str | None = None,
    target_tokens: int = 1600,
) -> dict[str, Any]:
    try:
        return SERVICE.learn_from_history(
            max_runs=max_runs,
            min_distinct_runs=min_distinct_runs,
            scope=scope,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("learn_from_history failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Explicitly confirm, reject, deprecate, or reopen review of an experience. "
        "Confirmation requires root cause, resolution, and verification evidence."
    ),
    structured_output=True,
)
def review_experience(
    experience_id: str,
    decision: str,
    root_cause: str | None = None,
    resolution: str | None = None,
    verification: str | None = None,
    applicability: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    try:
        return SERVICE.review_experience(
            experience_id,
            decision=decision,
            root_cause=root_cause,
            resolution=resolution,
            verification=verification,
            applicability=applicability,
            note=note,
        )
    except RfLogMcpError as error:
        LOGGER.warning("review_experience failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Search the local audited experience library. Confirmed experiences are "
        "returned by default; candidates and rejected entries require explicit status filters."
    ),
    structured_output=True,
)
def search_experiences(
    query: str | None = None,
    statuses: list[str] | None = None,
    scope: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    try:
        return SERVICE.search_experiences(
            query=query,
            statuses=statuses,
            scope=scope,
            limit=limit,
        )
    except RfLogMcpError as error:
        LOGGER.warning("search_experiences failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Recommend audited experiences for a current incident without changing the "
        "current log-derived confidence or forcing a historical match."
    ),
    structured_output=True,
)
def recommend_experiences(
    run_id: int | str,
    incident_id: str,
    include_candidates: bool = False,
    limit: int = 5,
    min_score: float = 0.6,
) -> dict[str, Any]:
    try:
        return SERVICE.recommend_experiences(
            run_id,
            incident_id,
            include_candidates=include_candidates,
            limit=limit,
            min_score=min_score,
        )
    except RfLogMcpError as error:
        LOGGER.warning("recommend_experiences failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Record idempotent success or failure feedback for an experience. Repeated "
        "negative evidence moves confirmed experience to needs_review instead of deleting it."
    ),
    structured_output=True,
)
def record_experience_feedback(
    experience_id: str,
    outcome: str,
    feedback_key: str,
    run_id: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    try:
        return SERVICE.record_experience_feedback(
            experience_id,
            outcome=outcome,
            feedback_key=feedback_key,
            run_id=run_id,
            note=note,
        )
    except RfLogMcpError as error:
        LOGGER.warning("record_experience_feedback failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description="Get one supported view using a numeric run id or an already-parsed file path.",
    structured_output=True,
)
def get_view(
    run_id: int | str,
    view: str,
    selector: str | None = None,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int | None = None,
    projection: str = "all",
) -> dict[str, Any]:
    try:
        return SERVICE.get_view(
            run_id,
            view=view,
            selector=selector,
            cursor=cursor,
            budget=budget,
            page_size=page_size,
            projection=projection,
        )
    except RfLogMcpError as error:
        LOGGER.warning("get_view failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description="Search indexed messages using a numeric run id or an already-parsed file path.",
    structured_output=True,
)
def search_messages(
    run_id: int | str,
    query: str,
    level: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> dict[str, Any]:
    try:
        return SERVICE.search_messages(run_id, query=query, level=level, limit=limit, cursor=cursor)
    except RfLogMcpError as error:
        LOGGER.warning("search_messages failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description="Group effective leaf failures, excluding handled/expected Robot failures.",
    structured_output=True,
)
def diagnose_failures(
    run_id: int | str,
    cursor: str | None = None,
    budget: int = DEFAULT_BUDGET,
    page_size: int = 20,
) -> dict[str, Any]:
    try:
        return SERVICE.get_view(
            run_id,
            view="failure_evidence",
            cursor=cursor,
            budget=budget,
            page_size=page_size,
        )
    except RfLogMcpError as error:
        LOGGER.warning("diagnose_failures failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Query nodes and messages together with structured filters for status, "
        "phase, kind, keyword, variable, test, level, text, and sequence range."
    ),
    structured_output=True,
)
def query_events(
    run_id: int | str,
    text: str | None = None,
    levels: list[str] | None = None,
    statuses: list[str] | None = None,
    phases: list[str] | None = None,
    kinds: list[str] | None = None,
    keyword: str | None = None,
    variable: str | None = None,
    test_id: str | None = None,
    sequence_from: int | None = None,
    sequence_to: int | None = None,
    cursor: str | None = None,
    page_size: int = 50,
) -> dict[str, Any]:
    try:
        return SERVICE.query_events(
            run_id,
            text=text,
            levels=levels,
            statuses=statuses,
            phases=phases,
            kinds=kinds,
            keyword=keyword,
            variable=variable,
            test_id=test_id,
            sequence_from=sequence_from,
            sequence_to=sequence_to,
            cursor=cursor,
            page_size=page_size,
        )
    except RfLogMcpError as error:
        LOGGER.warning("query_events failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Compare two parsed runs or result paths and report new, persistent, and "
        "resolved root-cause incidents and validation gaps."
    ),
    structured_output=True,
)
def compare_runs(
    baseline: int | str,
    current: int | str,
    target_tokens: int = 1600,
) -> dict[str, Any]:
    try:
        return SERVICE.compare_runs(
            baseline,
            current,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("compare_runs failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Find exact and semantically similar root-cause incidents in previously "
        "indexed runs using bounded deterministic scoring and evidence URIs."
    ),
    structured_output=True,
)
def find_similar_incidents(
    run_id: int | str,
    incident_id: str,
    max_runs: int = 50,
    limit: int = 10,
    min_score: float = 0.35,
    target_tokens: int = 1200,
) -> dict[str, Any]:
    try:
        return SERVICE.find_similar_incidents(
            run_id,
            incident_id,
            max_runs=max_runs,
            limit=limit,
            min_score=min_score,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("find_similar_incidents failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Index and deeply triage a page of Robot result files in a directory, "
        "then aggregate recurring root-cause incidents across files."
    ),
    structured_output=True,
)
def batch_analyze(
    directory: str,
    recursive: bool = True,
    latest_only: bool = True,
    selection_mode: str | None = None,
    cursor: str | None = None,
    page_size: int = 20,
    target_tokens: int = 2000,
) -> dict[str, Any]:
    try:
        return SERVICE.batch_analyze(
            directory,
            recursive=recursive,
            latest_only=latest_only,
            selection_mode=selection_mode,
            cursor=cursor,
            page_size=page_size,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("batch_analyze failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Persist compact hashes and type-aware summaries of artifacts referenced "
        "by a parsed run so evidence survives later cleanup."
    ),
    structured_output=True,
)
def snapshot_artifacts(
    run_id: int | str,
    max_items: int = 20,
    refresh: bool = False,
) -> dict[str, Any]:
    try:
        return SERVICE.snapshot_artifacts(
            run_id,
            max_items=max_items,
            refresh=refresh,
        )
    except RfLogMcpError as error:
        LOGGER.warning("snapshot_artifacts failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Analyze a chronological series of Robot results, reporting status change "
        "points and recurring root-cause incidents across runs."
    ),
    structured_output=True,
)
def analyze_run_series(
    directory: str,
    recursive: bool = True,
    max_files: int = 100,
    target_tokens: int = 2400,
) -> dict[str, Any]:
    try:
        return SERVICE.analyze_run_series(
            directory,
            recursive=recursive,
            max_files=max_files,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("analyze_run_series failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Inspect a referenced artifact through a type-aware adapter for PDF, "
        "ZIP, JSON, CSV/TSV, XML, or text without returning the whole file."
    ),
    structured_output=True,
)
def inspect_artifact(path: str, max_items: int = 20) -> dict[str, Any]:
    try:
        return SERVICE.inspect_artifact(path, max_items=max_items)
    except RfLogMcpError as error:
        LOGGER.warning("inspect_artifact failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Two-stage result indexing. Fast mode streams only bounded run/test/error "
        "metadata; deep mode materializes the complete Robot event model."
    ),
    structured_output=True,
)
def index_result(path: str, deep: bool = False) -> dict[str, Any]:
    try:
        return SERVICE.index_result(path, deep=deep)
    except RfLogMcpError as error:
        LOGGER.warning("index_result failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description="Get one stable root-cause incident with lineage and comparison evidence.",
    structured_output=True,
)
def get_incident(run_id: int | str, incident_id: str) -> dict[str, Any]:
    try:
        return SERVICE.get_view(run_id, view="incident", selector=incident_id)
    except RfLogMcpError as error:
        LOGGER.warning("get_incident failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description="Get one stable semantic failure group by group_id.",
    structured_output=True,
)
def get_failure_group(run_id: int | str, group_id: str) -> dict[str, Any]:
    try:
        return SERVICE.get_view(run_id, view="failure_group", selector=group_id)
    except RfLogMcpError as error:
        LOGGER.warning("get_failure_group failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "List bundled and externally configured deterministic diagnostic rules, "
        "their priorities, patterns, classifications, and versions."
    ),
    structured_output=True,
)
def get_rule_catalog() -> dict[str, Any]:
    return SERVICE.get_rule_catalog()


@mcp.tool(
    description=(
        "Compare active CHECK calls and assertions planned in Robot source with "
        "runtime execution, ineffective validation, and missing conditional checks."
    ),
    structured_output=True,
)
def analyze_source_coverage(
    run_id: int | str,
    source_path: str | None = None,
) -> dict[str, Any]:
    try:
        return SERVICE.analyze_source_coverage(
            run_id,
            source_path=source_path,
        )
    except RfLogMcpError as error:
        LOGGER.warning("analyze_source_coverage failed: %s", error.message)
        return _error_payload(error)


@mcp.tool(
    description=(
        "Return a minimal sufficient evidence pack for one incident: causal "
        "neighbors, timeline, representative failures/gaps, source validation, "
        "lineage, three-way values, artifacts, code references, and an exact next query."
    ),
    structured_output=True,
)
def get_evidence_pack(
    run_id: int | str,
    incident_id: str,
    source_path: str | None = None,
    target_tokens: int = 1800,
) -> dict[str, Any]:
    try:
        return SERVICE.get_evidence_pack(
            run_id,
            incident_id,
            source_path=source_path,
            target_tokens=target_tokens,
        )
    except RfLogMcpError as error:
        LOGGER.warning("get_evidence_pack failed: %s", error.message)
        return _error_payload(error)


@mcp.resource("rf://runs/{run_id}/summary", mime_type="application/json")
def summary_resource(run_id: str) -> dict[str, Any]:
    return SERVICE.get_view(run_id, view="summary")


@mcp.resource("rf://runs/{run_id}/tests/{test_id}", mime_type="application/json")
def test_resource(run_id: int | str, test_id: str) -> dict[str, Any]:
    return SERVICE.get_test_resource(run_id, test_id)


@mcp.resource(
    "rf://runs/{run_id}/failure-groups/{group_id}",
    mime_type="application/json",
)
def failure_group_resource(run_id: int | str, group_id: str) -> dict[str, Any]:
    return SERVICE.get_view(run_id, view="failure_group", selector=group_id)


@mcp.resource(
    "rf://runs/{run_id}/incidents/{incident_id}",
    mime_type="application/json",
)
def incident_resource(run_id: int | str, incident_id: str) -> dict[str, Any]:
    return SERVICE.get_view(run_id, view="incident", selector=incident_id)


@mcp.resource(
    "rf://runs/{run_id}/evidence-packs/{incident_id}",
    mime_type="application/json",
)
def evidence_pack_resource(run_id: int | str, incident_id: str) -> dict[str, Any]:
    return SERVICE.get_evidence_pack(run_id, incident_id)


@mcp.resource("rf://experiences/{experience_id}", mime_type="application/json")
def experience_resource(experience_id: str) -> dict[str, Any]:
    return SERVICE.store.get_experience(experience_id)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )


def main() -> None:
    configure_logging()
    mcp.run(transport="stdio")

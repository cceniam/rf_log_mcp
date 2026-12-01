"""Single-run analysis, views, queries, run comparison, and evidence packs."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from rf_log_mcp.advanced_analysis import (
    build_artifact_manifest,
    build_source_references,
    build_validation_gaps,
)
from rf_log_mcp.constants import DEFAULT_BUDGET, DEFAULT_PAGE_SIZE, SCHEMA_VERSION
from rf_log_mcp.diagnostics import build_first_divergence, query_context
from rf_log_mcp.domain.schemas import (
    AnalysisPayload,
    EventQueryPayload,
    RunComparisonPayload,
    TestResourcePayload,
)
from rf_log_mcp.errors import (
    FailureGroupNotFoundError,
    IncidentNotFoundError,
    InvalidQueryError,
    InvalidViewError,
    MissingSelectorError,
    TestNotFoundError,
)
from rf_log_mcp.services.base import ServiceBase
from rf_log_mcp.utils import estimate_tokens
from rf_log_mcp.views import (
    build_failure_evidence,
    build_failure_path,
    build_search_payload,
    build_step_window,
    build_summary,
    build_tree,
    decode_cursor,
    encode_cursor,
)

_SUPPORTED_VIEWS = frozenset(
    {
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
    }
)


def _compact_group(group: dict[str, Any], occurrence_limit: int) -> dict[str, Any]:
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


def _compact_gap(gap: dict[str, Any], example_limit: int) -> dict[str, Any]:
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


def _incident_summary(incident: dict[str, Any]) -> dict[str, Any]:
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


def _compact_source_validation(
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
            value.get("unmapped_runtime_assertions", [])[:20] if include_executed else []
        ),
    }


def _apply_analysis_budget(payload: AnalysisPayload, target_budget: int) -> None:
    """Compact expandable evidence progressively without dropping returned summaries."""
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    if payload.estimated_tokens > target_budget:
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
            if "test_ids" in incident:
                incident["test_count"] = len(incident.get("test_ids", []))
                incident["test_ids"] = incident.get("test_ids", [])[:1]
        for lineage in payload.data_lineage:
            lineage["traces"] = [
                {**trace, "steps": trace.get("steps", [])[:2]}
                for trace in lineage.get("traces", [])[:2]
            ]
        payload.timeline["events"] = payload.timeline.get("events", [])[:5]
        payload.source_references = payload.source_references[:4]
        payload.artifacts = [artifact for artifact in payload.artifacts if artifact.get("exists")][
            :2
        ]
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
        payload.artifacts = [artifact for artifact in payload.artifacts if artifact.get("exists")][
            :1
        ]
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
            "root_candidates": payload.causal_graph.get("root_candidates", [])[:3],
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
    payload.section_counts["failure_groups"]["returned"] = len(payload.failure_groups)
    payload.section_counts["validation_gaps"]["returned"] = len(payload.validation_gaps)
    payload.section_counts["incidents"]["returned"] = len(payload.incidents)
    payload.section_counts["timeline_events"]["returned"] = len(payload.timeline.get("events", []))
    payload.section_counts["artifacts"]["returned"] = len(payload.artifacts)
    payload.section_counts["source_references"]["returned"] = len(payload.source_references)
    payload.estimated_tokens = estimate_tokens(payload.model_dump())
    payload.target_exceeded = payload.estimated_tokens > target_budget


class AnalysisServiceMixin(ServiceBase):
    """Views, deep diagnosis, event queries, run comparison, and evidence packs."""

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
        if view not in _SUPPORTED_VIEWS:
            raise InvalidViewError(view)
        cacheable = view == "failure_path"
        if cacheable:
            cached = self.store.get_cached_view(resolved_run_id, view, selector, budget)
            if cached is not None and "message_truncated" in cached:
                return cached
        run = self.store.get_run(resolved_run_id)
        if view == "summary":
            payload = build_summary(
                run,
                cursor=cursor,
                budget=budget,
                page_size=page_size or 10,
            ).model_dump()
        elif view == "failure_evidence":
            context = self._context(resolved_run_id)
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
            context = self._context(resolved_run_id)
            payload = build_validation_gaps(
                run,
                budget=budget,
                context=context,
            ).model_dump()
        elif view == "artifact_manifest":
            payload = build_artifact_manifest(run, budget=budget).model_dump()
        elif view == "source_references":
            context = self._context(resolved_run_id)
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
                    selector if view in {"source_references", "source_validation"} else None
                ),
            )
            if view == "failure_group":
                if not selector:
                    raise MissingSelectorError()
                item = next(
                    (
                        group
                        for group in components["failures"]["groups"]
                        if group.get("group_id") == selector
                    ),
                    None,
                )
                if item is None:
                    raise FailureGroupNotFoundError(selector)
                value: Any = item
            elif view == "incident":
                if not selector:
                    raise MissingSelectorError()
                value = next(
                    (
                        incident
                        for incident in components["incidents"]
                        if incident["incident_id"] == selector
                    ),
                    None,
                )
                if value is None:
                    raise IncidentNotFoundError(selector)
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
                value = components[view]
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
            raise InvalidQueryError("artifact_mode must be 'manifest' or 'none'.")
        parsed = self.parse_result(path, force_rebuild=force_rebuild)  # type: ignore[attr-defined]
        components = self._analysis_components(
            parsed["run_id"],
            source_path=source_path,
            include_validation_gaps=include_validation_gaps,
            artifact_mode="none" if mode == "triage" else artifact_mode,
            include_source_references=mode not in {"triage", "audit"} or bool(source_path),
            include_source_validation=mode != "triage",
        )
        run = components["run"]
        failures = components["failures"]
        validation = components["validation"]
        all_incidents = components["incidents"]
        all_causal_graph = components["causal_graph"]
        all_timeline = components["timeline"]
        all_cascades = components["cascade_chains"]
        all_matrix = components["validation_matrix"]
        all_source_validation = components["source_validation"]
        all_lineage = components["data_lineage"]
        all_three_way = components["three_way_comparison"]
        all_artifacts = components["artifacts"]
        all_sources = components["source_references"]

        if mode == "triage":
            failure_groups: list[dict[str, Any]] = []
            validation_gaps: list[dict[str, Any]] = []
            incidents = [_incident_summary(item) for item in all_incidents]
            timeline = {
                "first_anomaly": deepcopy(all_timeline.get("first_anomaly")),
                "event_count": all_timeline.get("event_count", 0),
                "events": [],
                "truncated": bool(all_timeline.get("event_count")),
            }
            cascades: list[dict[str, Any]] = []
            causal_graph = {
                "counts": deepcopy(all_causal_graph.get("counts", {})),
                "root_candidates": deepcopy(all_causal_graph.get("root_candidates", [])[:5]),
                "unexplained_incident_ids": list(
                    all_causal_graph.get("unexplained_incident_ids", [])
                ),
            }
            validation_matrix = {"totals": deepcopy(all_matrix.get("totals", {}))}
            source_validation: dict[str, Any] = {}
            data_lineage: list[dict[str, Any]] = []
            three_way: list[dict[str, Any]] = []
            artifacts: list[dict[str, Any]] = []
            source_references: list[dict[str, Any]] = []
        elif mode == "audit":
            failure_groups = [
                _compact_group(group, 1)
                for group in failures["groups"]
                if group.get("classification") in {"validation", "structural"}
            ]
            validation_gaps = [_compact_gap(gap, 2) for gap in validation["gaps"]]
            incidents = [
                deepcopy(incident)
                for incident in all_incidents
                if incident.get("classification") in {"validation", "structural"}
                or any(
                    symptom.get("kind") == "validation_gap"
                    for symptom in incident.get("symptoms", [])
                )
            ]
            timeline = {
                **deepcopy(all_timeline),
                "events": deepcopy(
                    [
                        event
                        for event in all_timeline.get("events", [])
                        if event.get("kind") == "validation_gap"
                    ][:15]
                ),
            }
            cascades = []
            causal_graph = {
                "counts": deepcopy(all_causal_graph.get("counts", {})),
                "root_candidates": deepcopy(all_causal_graph.get("root_candidates", [])[:5]),
            }
            validation_matrix = deepcopy(all_matrix)
            source_validation = _compact_source_validation(
                all_source_validation,
                include_executed=True,
            )
            data_lineage = []
            three_way = []
            artifacts = deepcopy(all_artifacts[:4])
            source_references = deepcopy(all_sources[:4])
        elif mode == "full":
            failure_groups = [
                _compact_group(group, len(group.get("occurrences", [])))
                for group in failures["groups"]
            ]
            validation_gaps = [
                _compact_gap(gap, len(gap.get("examples", []))) for gap in validation["gaps"]
            ]
            incidents = deepcopy(all_incidents)
            timeline = deepcopy(all_timeline)
            cascades = deepcopy(all_cascades)
            causal_graph = deepcopy(all_causal_graph)
            validation_matrix = deepcopy(all_matrix)
            source_validation = deepcopy(all_source_validation)
            data_lineage = deepcopy(all_lineage)
            three_way = deepcopy(all_three_way)
            artifacts = deepcopy(all_artifacts)
            source_references = deepcopy(all_sources)
        else:
            failure_groups = [_compact_group(group, 2) for group in failures["groups"]]
            validation_gaps = [_compact_gap(gap, 1) for gap in validation["gaps"]]
            incidents = deepcopy(all_incidents)
            timeline = {
                **deepcopy(all_timeline),
                "events": deepcopy(all_timeline.get("events", [])[:10]),
            }
            cascades = deepcopy(all_cascades)
            causal_graph = deepcopy(all_causal_graph)
            validation_matrix = {
                "totals": deepcopy(all_matrix.get("totals", {})),
                "fields": deepcopy(all_matrix.get("fields", [])[:10]),
                "oracle_warning_count": all_matrix.get("oracle_warning_count", 0),
                "oracle_warnings": deepcopy(all_matrix.get("oracle_warnings", [])[:5]),
            }
            source_validation = _compact_source_validation(
                all_source_validation,
                include_executed=False,
            )
            data_lineage = deepcopy(all_lineage[:4])
            three_way = deepcopy(all_three_way[:8])
            artifacts = deepcopy(all_artifacts[:8])
            source_references = deepcopy(all_sources[:8])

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
                "validation_gap_occurrences": validation["counts"].get("gap_occurrences", 0),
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
        _apply_analysis_budget(payload, target_budget)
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
            self.parse_result(str(baseline))["run_id"]  # type: ignore[attr-defined]
            if isinstance(baseline, str) and Path(baseline).is_file()
            else self.store.resolve_run_ref(baseline)
        )
        current_id = (
            self.parse_result(str(current))["run_id"]  # type: ignore[attr-defined]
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
        before_incidents = {item["fingerprint"]: item for item in before["incidents"]}
        after_incidents = {item["fingerprint"]: item for item in after["incidents"]}
        before_gaps = {self._gap_fingerprint(item): item for item in before["validation"]["gaps"]}
        after_gaps = {self._gap_fingerprint(item): item for item in after["validation"]["gaps"]}
        persistent = []
        for fingerprint in sorted(before_incidents.keys() & after_incidents.keys()):
            old = before_incidents[fingerprint]
            new = deepcopy(after_incidents[fingerprint])
            new["baseline_occurrence_count"] = old.get("occurrence_count", 0)
            new["occurrence_delta"] = new.get("occurrence_count", 0) - old.get(
                "occurrence_count", 0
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
                deepcopy(after_incidents[key])
                for key in sorted(after_incidents.keys() - before_incidents.keys())
            ],
            persistent_incidents=persistent,
            resolved_incidents=[
                deepcopy(before_incidents[key])
                for key in sorted(before_incidents.keys() - after_incidents.keys())
            ],
            new_validation_gaps=[
                deepcopy(after_gaps[key]) for key in sorted(after_gaps.keys() - before_gaps.keys())
            ],
            resolved_validation_gaps=[
                deepcopy(before_gaps[key]) for key in sorted(before_gaps.keys() - after_gaps.keys())
            ],
            first_divergence=build_first_divergence(
                before["context"],
                after["context"],
            ),
        )
        payload.estimated_tokens = estimate_tokens(payload.model_dump())
        if payload.estimated_tokens > payload.target_tokens:
            for incident in (
                payload.new_incidents + payload.persistent_incidents + payload.resolved_incidents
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
            for candidate in self._cached_incidents(candidate_run_id):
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
                            f"rf://runs/{candidate_run_id}/incidents/{candidate.get('incident_id')}"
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
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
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
            (item for item in components["incidents"] if item.get("incident_id") == incident_id),
            None,
        )
        if incident is None:
            raise IncidentNotFoundError(incident_id)
        symptom_ids = {symptom.get("id") for symptom in incident.get("symptoms", [])}
        groups = [
            group
            for group in components["failures"]["groups"]
            if group.get("group_id") in symptom_ids
        ]
        gap_descriptors = {
            (symptom.get("type"), symptom.get("field"))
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
            if incident_id in {edge.get("cause_incident_id"), edge.get("effect_incident_id")}
        ]
        neighbor_ids = {
            incident_id,
            *(edge["cause_incident_id"] for edge in graph_edges),
            *(edge["effect_incident_id"] for edge in graph_edges),
        }
        graph_nodes = [
            node for node in graph.get("nodes", []) if node.get("incident_id") in neighbor_ids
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
                        field in " ".join(assertion.get("args", [])).casefold() for field in fields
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
        first_event = events[0] if events else components["timeline"].get("first_anomaly")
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
                    "stop_condition": (
                        "The first invalid value or failing operation is identified."
                    ),
                }
            )
        payload: dict[str, Any] = {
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
                deepcopy(item)
                for item in components["data_lineage"]
                if item["incident_id"] == incident_id
            ],
            "three_way_comparison": [
                deepcopy(item)
                for item in components["three_way_comparison"]
                if item["incident_id"] == incident_id
            ],
            "artifacts": deepcopy(components["artifacts"][:4]),
            "source_references": deepcopy(incident.get("source_references", [])[:8]),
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
                {**check, "assertions": check.get("assertions", [])[:2]}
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
            payload["causal_neighborhood"]["competing_roots"] = payload["causal_neighborhood"].get(
                "competing_roots", []
            )[:3]
            payload["estimated_tokens"] = estimate_tokens(payload)
        if payload["estimated_tokens"] > payload["target_tokens"]:
            payload["timeline_events"] = payload["timeline_events"][:1]
            payload["causal_neighborhood"]["competing_roots"] = payload["causal_neighborhood"].get(
                "competing_roots", []
            )[:1]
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
                    for key in ("path", "exists", "lifecycle_state", "size_bytes")
                }
                for artifact in payload["artifacts"][:1]
            ]
            payload["source_references"] = payload["source_references"][:2]
            payload["estimated_tokens"] = estimate_tokens(payload)
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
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

"""Root-cause incidents, validation coverage, timelines, and data lineage."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Any

from rf_log_mcp.advanced_analysis import _assertion_spec, _business_field
from rf_log_mcp.analysis_context import AnalysisContext, base_variable
from rf_log_mcp.domain.models import NodeRecord, NormalizedRun
from rf_log_mcp.rule_engine import RuleEngine, load_rule_engine


def estimate_tokens(value: Any) -> int:
    return max(1, len(json.dumps(value, ensure_ascii=False)) // 4)


def stable_id(prefix: str, *parts: str) -> str:
    raw = "\x1f".join(parts).encode("utf-8")
    return f"{prefix}_{hashlib.sha1(raw).hexdigest()[:12]}"


def _node_sequence(context: AnalysisContext, node_id: str | None) -> int:
    if not node_id:
        return 10**12
    node = context.nodes_by_id.get(node_id)
    return node.sequence if node else 10**12


def _test_ids_from_group(group: dict[str, Any]) -> set[str]:
    return {
        occurrence["test_id"]
        for occurrence in group.get("occurrences", [])
        if occurrence.get("test_id")
    }


def _incident_title(classification: str, fields: set[str], symptom: str) -> str:
    field_text = "、".join(sorted(fields)) if fields else ""
    if classification == "data_mapping":
        return f"{field_text or '数据'}解析或映射错位"
    if classification == "formatting":
        return f"{field_text or '字段'}格式标准化差异"
    if classification == "validation":
        return f"{field_text or '字段'}验证未有效执行"
    if classification == "connection":
        return "连接或登录失败"
    if classification == "service_busy":
        return "服务忙或状态冲突"
    if classification == "cascade":
        return "上游失败引发的级联错误"
    if classification == "structural":
        return "测试结构异常"
    if classification == "parsing":
        if "byte indices" in symptom.casefold():
            return "返回值类型异常导致表达式解析失败"
        return "表达式或返回数据解析失败"
    if classification == "assertion" and len(symptom) <= 40:
        return f"断言不一致：{symptom}"
    return symptom[:100] or "执行失败"


def _confidence_for(
    classification: str,
    gap_type: str | None = None,
) -> float:
    if gap_type == "PARSE_FAILED_THEN_SKIPPED":
        return 0.99
    if gap_type == "EMPTY_EQUALS_EMPTY":
        return 0.98
    if gap_type == "REQUIRED_OPERAND_EMPTY":
        return 0.72
    return {
        "data_mapping": 0.93,
        "formatting": 0.98,
        "connection": 0.95,
        "service_busy": 0.92,
        "cascade": 0.85,
        "structural": 0.99,
        "assertion": 0.82,
    }.get(classification, 0.75)


def build_incidents(
    run: NormalizedRun,
    *,
    groups: list[dict[str, Any]],
    validation_gaps: list[dict[str, Any]],
    artifacts: list[dict[str, Any]],
    source_references: list[dict[str, Any]],
    context: AnalysisContext,
    rule_engine: RuleEngine | None = None,
) -> list[dict[str, Any]]:
    engine = rule_engine or load_rule_engine()
    buckets: dict[str, dict[str, Any]] = {}
    data_mapping_by_test: dict[str, str] = {}

    def bucket_for(
        key: str,
        *,
        classification: str,
        confidence: float,
        symptom: str,
        title_override: str | None = None,
        family: str | None = None,
        rule_id: str | None = None,
    ) -> dict[str, Any]:
        bucket = buckets.setdefault(
            key,
            {
                "key": key,
                "classification": classification,
                "confidence": confidence,
                "fields": set(),
                "test_ids": set(),
                "phases": set(),
                "occurrence_count": 0,
                "first_sequence": 10**12,
                "symptom_text": symptom,
                "symptoms": [],
                "title_override": title_override,
                "families": set(),
                "rule_ids": set(),
            },
        )
        if title_override and not bucket.get("title_override"):
            bucket["title_override"] = title_override
        if family:
            bucket["families"].add(family)
        if rule_id:
            bucket["rule_ids"].add(rule_id)
        return bucket

    for group in groups:
        classification = group.get("classification") or "assertion"
        message = str(group.get("message", ""))
        matched_rule = engine.classify(
            " ".join((message, str(group.get("fingerprint", ""))))
        )
        family = None
        title_override = None
        rule_id = None
        rule_confidence = None
        if matched_rule:
            classification = matched_rule["classification"]
            family = matched_rule["family"]
            title_override = matched_rule["title"]
            rule_id = matched_rule["rule_id"]
            rule_confidence = matched_rule["confidence"]
        fields = set(group.get("fields") or [])
        tests = _test_ids_from_group(group)
        test_scope = ",".join(sorted(tests)) or group.get("scope", "run")
        if classification == "data_mapping":
            key = f"data_mapping|{test_scope}"
            data_mapping_by_test[test_scope] = key
        elif classification == "formatting":
            key = (
                f"formatting|{test_scope}|{','.join(sorted(fields))}|"
                f"{group.get('difference_type')}"
            )
        elif classification == "connection":
            family = family or group.get("fingerprint")
            key = f"connection|{family}"
        elif matched_rule:
            key = f"{classification}|{test_scope}|{family}"
        else:
            key = f"{classification}|{test_scope}|{group.get('fingerprint')}"
        bucket = bucket_for(
            key,
            classification=classification,
            confidence=rule_confidence or _confidence_for(classification),
            symptom=group.get("message", ""),
            title_override=title_override,
            family=family,
            rule_id=rule_id,
        )
        bucket["fields"].update(fields)
        bucket["test_ids"].update(tests)
        bucket["phases"].update(group.get("phases", []))
        bucket["occurrence_count"] += group.get("occurrence_count", 0)
        first_sequence = min(
            (
                _node_sequence(context, item.get("node_id"))
                for item in group.get("occurrences", [])
            ),
            default=10**12,
        )
        bucket["first_sequence"] = min(bucket["first_sequence"], first_sequence)
        bucket["symptoms"].append(
            {
                "kind": "failure_group",
                "id": group.get("group_id"),
                "count": group.get("occurrence_count", 0),
                "fields": sorted(fields),
                "classification": classification,
                "evidence_uri": group.get("evidence_uri"),
            }
        )

    for gap in validation_gaps:
        gap_type = gap["type"]
        field = gap.get("field") or "unknown"
        tests = {
            example["test_id"]
            for example in gap.get("examples", [])
            if example.get("test_id")
        }
        test_scope = ",".join(sorted(tests)) or "run"
        mapping_key = data_mapping_by_test.get(test_scope)
        if (
            mapping_key
            and gap_type == "REQUIRED_OPERAND_EMPTY"
            and field in buckets[mapping_key]["fields"]
        ):
            key = mapping_key
        else:
            key = f"validation|{test_scope}|{gap_type}|{field}"
        bucket = bucket_for(
            key,
            classification=(
                buckets[key]["classification"]
                if key in buckets
                else "validation"
            ),
            confidence=_confidence_for("validation", gap_type),
            symptom=gap.get("reason", ""),
        )
        bucket["confidence"] = max(
            bucket["confidence"],
            _confidence_for("validation", gap_type),
        )
        bucket["fields"].add(field)
        bucket["test_ids"].update(tests)
        bucket["occurrence_count"] += gap.get("occurrence_count", 0)
        first_sequence = min(
            (
                _node_sequence(context, item.get("node_id"))
                for item in gap.get("examples", [])
            ),
            default=10**12,
        )
        bucket["first_sequence"] = min(bucket["first_sequence"], first_sequence)
        gap_id = stable_id("vg", gap_type, field, gap.get("assertion", ""))
        bucket["symptoms"].append(
            {
                "kind": "validation_gap",
                "id": gap_id,
                "type": gap_type,
                "count": gap.get("occurrence_count", 0),
                "field": field,
                "severity": gap.get("severity"),
            }
        )

    incidents: list[dict[str, Any]] = []
    for bucket in buckets.values():
        incident_id = stable_id("inc", bucket["key"])
        classification = bucket["classification"]
        fields = bucket["fields"]
        incident = {
            "incident_id": incident_id,
            "fingerprint": bucket["key"],
            "title": bucket.get("title_override")
            or _incident_title(classification, fields, bucket["symptom_text"]),
            "classification": classification,
            "confidence": round(bucket["confidence"], 2),
            "applicability": (
                "needs_domain_confirmation"
                if bucket["confidence"] < 0.8
                else "confirmed_by_runtime_evidence"
            ),
            "fields": sorted(fields),
            "test_ids": sorted(bucket["test_ids"]),
            "phases": sorted(bucket["phases"]),
            "occurrence_count": bucket["occurrence_count"],
            "first_sequence": (
                None if bucket["first_sequence"] == 10**12 else bucket["first_sequence"]
            ),
            "symptoms": bucket["symptoms"],
            "family": (
                next(iter(bucket["families"]))
                if len(bucket["families"]) == 1
                else None
            ),
            "rule_ids": sorted(bucket["rule_ids"]),
            "why_confidence": [
                {
                    "factor": "deterministic_rule",
                    "rule_id": rule_id,
                    "effect": "supports_classification",
                }
                for rule_id in sorted(bucket["rule_ids"])
            ]
            + [
                {
                    "factor": "runtime_occurrences",
                    "count": bucket["occurrence_count"],
                    "effect": "supports_recurrence",
                }
            ],
            "supported_by": [
                symptom.get("evidence_uri")
                for symptom in bucket["symptoms"]
                if symptom.get("evidence_uri")
            ][:4],
            "missing_evidence": (
                []
                if bucket["rule_ids"]
                else ["No declarative diagnostic rule matched this incident."]
            ),
            "caused_by_incident_id": None,
            "evidence_uri": f"rf://runs/{run.run_id}/incidents/{incident_id}",
            "artifact_paths": [],
            "source_references": [],
        }
        if classification in {"data_mapping", "parsing"}:
            incident["artifact_paths"] = [
                item["path"] for item in artifacts[:4]
            ]
            incident["source_references"] = source_references[:6]
        incidents.append(incident)

    incidents.sort(
        key=lambda item: (
            item["classification"] == "cascade",
            item["first_sequence"] is None,
            item["first_sequence"] or 0,
            -item["confidence"],
            -item["occurrence_count"],
        )
    )
    roots_by_test: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for incident in incidents:
        tests = incident["test_ids"] or ["run"]
        if incident["classification"] != "cascade":
            for test_id in tests:
                roots_by_test[test_id].append(incident)
            continue
        candidates = [
            candidate
            for test_id in tests
            for candidate in roots_by_test.get(test_id, [])
            if candidate["first_sequence"] is not None
            and incident["first_sequence"] is not None
            and candidate["first_sequence"] <= incident["first_sequence"]
        ]
        if candidates:
            cause = max(candidates, key=lambda item: item["first_sequence"])
            incident["caused_by_incident_id"] = cause["incident_id"]
    return incidents


def build_timeline(
    run: NormalizedRun,
    *,
    groups: list[dict[str, Any]],
    validation_gaps: list[dict[str, Any]],
    incidents: list[dict[str, Any]],
    context: AnalysisContext,
    limit: int = 30,
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    incident_by_symptom: dict[str, str] = {}
    for incident in incidents:
        for symptom in incident["symptoms"]:
            if symptom.get("id"):
                incident_by_symptom[symptom["id"]] = incident["incident_id"]
    for group in groups:
        for occurrence in group.get("occurrences", [])[:2]:
            node_id = occurrence.get("node_id")
            node = context.nodes_by_id.get(node_id)
            if node is None:
                continue
            events.append(
                {
                    "sequence": node.sequence,
                    "kind": "failure",
                    "phase": node.phase,
                    "test_id": node.owner_test_id,
                    "node_id": node.id,
                    "summary": group.get("message", "")[:240],
                    "classification": group.get("classification"),
                    "group_id": group.get("group_id"),
                    "incident_id": incident_by_symptom.get(group.get("group_id")),
                    "ref_uri": node.ref_uri,
                }
            )
    for gap in validation_gaps:
        gap_id = stable_id(
            "vg",
            gap["type"],
            gap.get("field", ""),
            gap.get("assertion", ""),
        )
        for example in gap.get("examples", [])[:1]:
            node = context.nodes_by_id.get(example.get("node_id"))
            if node is None:
                continue
            source_events = []
            for variable, value in (example.get("resolved_context") or {}).items():
                if str(value).strip().casefold() not in {"", "none", "-", "null"}:
                    continue
                event = context.latest_assignment(node, variable)
                if event is not None:
                    source_events.append(event)
            source_event = (
                min(source_events, key=lambda item: item.sequence)
                if source_events
                else None
            )
            events.append(
                {
                    "sequence": source_event.sequence if source_event else node.sequence,
                    "kind": "validation_gap",
                    "phase": (
                        context.nodes_by_id[source_event.node_id].phase
                        if source_event
                        else node.phase
                    ),
                    "test_id": node.owner_test_id,
                    "node_id": source_event.node_id if source_event else node.id,
                    "summary": (
                        f"{source_event.producer} produced "
                        f"{source_event.variable}={source_event.value!r}; "
                        f"{gap.get('reason', '')}"
                        if source_event
                        else gap.get("reason", "")
                    ),
                    "classification": gap["type"],
                    "gap_id": gap_id,
                    "incident_id": incident_by_symptom.get(gap_id),
                    "ref_uri": source_event.ref_uri if source_event else node.ref_uri,
                    "guard_node_id": node.id,
                }
            )
    for error in run.errors:
        events.append(
            {
                "sequence": len(run.nodes) + len(events) + 1,
                "kind": "execution_error",
                "phase": "RUN",
                "test_id": None,
                "node_id": error.id,
                "summary": error.message[:240],
                "classification": "execution_error",
                "ref_uri": error.ref_uri,
            }
        )
    events.sort(key=lambda item: (item["sequence"], item["kind"]))
    first_anomaly = next(
        (
            event
            for event in events
            if event["kind"] in {"failure", "validation_gap", "execution_error"}
        ),
        None,
    )
    return {
        "first_anomaly": first_anomaly,
        "event_count": len(events),
        "events": events[:limit],
        "truncated": len(events) > limit,
    }


def build_cascade_chains(incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {incident["incident_id"]: incident for incident in incidents}
    chains: list[dict[str, Any]] = []
    for incident in incidents:
        cause_id = incident.get("caused_by_incident_id")
        if not cause_id:
            continue
        cause = by_id.get(cause_id)
        chains.append(
            {
                "root_incident_id": cause_id,
                "root_title": cause.get("title") if cause else None,
                "cascade_incident_id": incident["incident_id"],
                "cascade_title": incident["title"],
            }
        )
    return chains


def build_causal_graph(incidents: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a conservative causal graph from runtime ordering and semantics."""

    by_id = {incident["incident_id"]: incident for incident in incidents}
    edges: list[dict[str, Any]] = []
    edge_keys: set[tuple[str, str]] = set()

    def add_edge(
        cause: dict[str, Any],
        effect: dict[str, Any],
        *,
        relation: str,
        confidence: float,
        reason: str,
    ) -> None:
        key = (cause["incident_id"], effect["incident_id"])
        if cause is effect or key in edge_keys:
            return
        edge_keys.add(key)
        edges.append(
            {
                "cause_incident_id": cause["incident_id"],
                "effect_incident_id": effect["incident_id"],
                "relation": relation,
                "confidence": confidence,
                "reason": reason,
            }
        )

    for incident in incidents:
        cause_id = incident.get("caused_by_incident_id")
        if cause_id and cause_id in by_id:
            add_edge(
                by_id[cause_id],
                incident,
                relation="explicit_cascade",
                confidence=0.9,
                reason="A later cascade-classified failure occurred in the same test.",
            )

    by_test: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for incident in incidents:
        for test_id in incident.get("test_ids") or ["run"]:
            by_test[test_id].append(incident)
    for test_incidents in by_test.values():
        ordered = sorted(
            test_incidents,
            key=lambda item: (
                item.get("first_sequence") is None,
                item.get("first_sequence") or 10**12,
            ),
        )
        connection_roots = [
            item for item in ordered if item.get("classification") == "connection"
        ]
        if connection_roots:
            root = connection_roots[0]
            for later in connection_roots[1:]:
                add_edge(
                    root,
                    later,
                    relation="shared_connection_failure",
                    confidence=0.82,
                    reason=(
                        "The connection incident occurred earlier in the same test "
                        "and subsequent connection symptoms share the failure domain."
                    ),
                )
        causal_candidates: list[dict[str, Any]] = []
        for item in ordered:
            classification = item.get("classification")
            if classification in {"connection", "parsing", "data_mapping", "service_busy"}:
                causal_candidates.append(item)
                continue
            if classification != "cascade":
                continue
            candidates = [
                candidate
                for candidate in causal_candidates
                if candidate.get("first_sequence") is not None
                and item.get("first_sequence") is not None
                and candidate["first_sequence"] <= item["first_sequence"]
            ]
            if candidates:
                cause = max(
                    candidates,
                    key=lambda candidate: candidate["first_sequence"],
                )
                add_edge(
                    cause,
                    item,
                    relation="runtime_value_cascade",
                    confidence=0.88,
                    reason=(
                        "An upstream connection/parsing/data incident preceded a "
                        "cascade-classified value failure in the same test."
                    ),
                )

    incoming: dict[str, list[dict[str, Any]]] = defaultdict(list)
    outgoing: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for edge in edges:
        incoming[edge["effect_incident_id"]].append(edge)
        outgoing[edge["cause_incident_id"]].append(edge)

    def root_for(incident_id: str) -> str:
        current = incident_id
        visited: set[str] = set()
        while current not in visited and incoming.get(current):
            visited.add(current)
            current = max(
                incoming[current],
                key=lambda edge: edge["confidence"],
            )["cause_incident_id"]
        return current

    descendants_cache: dict[str, set[str]] = {}

    def descendants(incident_id: str) -> set[str]:
        cached = descendants_cache.get(incident_id)
        if cached is not None:
            return cached
        result: set[str] = set()
        stack = [
            edge["effect_incident_id"] for edge in outgoing.get(incident_id, [])
        ]
        while stack:
            current = stack.pop()
            if current in result:
                continue
            result.add(current)
            stack.extend(
                edge["effect_incident_id"] for edge in outgoing.get(current, [])
            )
        descendants_cache[incident_id] = result
        return result

    for incident in incidents:
        incident_id = incident["incident_id"]
        root_id = root_for(incident_id)
        incident["root_incident_id"] = root_id
        direct_edges = incoming.get(incident_id, [])
        incident["direct_cause"] = (
            max(direct_edges, key=lambda edge: edge["confidence"])
            if direct_edges
            else None
        )

    total_occurrences = sum(
        max(1, incident.get("occurrence_count", 0)) for incident in incidents
    )
    root_candidates: list[dict[str, Any]] = []
    for incident in incidents:
        incident_id = incident["incident_id"]
        if incoming.get(incident_id):
            continue
        explained_ids = {incident_id, *descendants(incident_id)}
        explained_occurrences = sum(
            max(1, by_id[item].get("occurrence_count", 0))
            for item in explained_ids
        )
        root_candidates.append(
            {
                "incident_id": incident_id,
                "title": incident["title"],
                "classification": incident["classification"],
                "confidence": incident["confidence"],
                "explained_incident_count": len(explained_ids),
                "explained_occurrence_count": explained_occurrences,
                "coverage": round(
                    explained_occurrences / max(total_occurrences, 1),
                    3,
                ),
                "evidence_uri": incident["evidence_uri"],
            }
        )
    causal_rank = {
        "connection": 0,
        "parsing": 1,
        "data_mapping": 2,
        "service_busy": 3,
        "structural": 4,
        "assertion": 5,
        "validation": 6,
        "formatting": 7,
        "cascade": 8,
    }
    root_candidates.sort(
        key=lambda item: (
            -item["explained_occurrence_count"],
            causal_rank.get(item["classification"], 9),
            -item["confidence"],
        )
    )
    unexplained = [
        incident["incident_id"]
        for incident in incidents
        if not incoming.get(incident["incident_id"])
        and incident["classification"] in {"assertion", "validation", "formatting"}
    ]
    return {
        "nodes": [
            {
                key: incident.get(key)
                for key in (
                    "incident_id",
                    "title",
                    "classification",
                    "family",
                    "confidence",
                    "occurrence_count",
                    "first_sequence",
                    "root_incident_id",
                )
            }
            for incident in incidents
        ],
        "edges": edges,
        "root_candidates": root_candidates,
        "unexplained_incident_ids": unexplained,
        "counts": {
            "nodes": len(incidents),
            "edges": len(edges),
            "root_candidates": len(root_candidates),
            "unexplained": len(unexplained),
        },
    }


def build_validation_matrix(
    run: NormalizedRun,
    *,
    validation_gaps: list[dict[str, Any]],
    context: AnalysisContext,
) -> dict[str, Any]:
    gap_counts_by_field: dict[str, dict[str, int]] = defaultdict(
        lambda: defaultdict(int)
    )
    for gap in validation_gaps:
        gap_counts_by_field[gap.get("field") or "unknown"][gap["type"]] += gap.get(
            "occurrence_count", 0
        )
    parent_assertions: set[str] = set()
    for node in context.ordered_nodes:
        if _assertion_spec(node) is None:
            continue
        parent_id = context.effective_parent_by_id.get(node.id)
        if parent_id and _assertion_spec(context.nodes_by_id[parent_id]) is not None:
            parent_assertions.add(parent_id)
    fields: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "planned": 0,
            "pass": 0,
            "fail": 0,
            "not_run": 0,
            "ineffective_pass": 0,
            "skipped_due_invalid_input": 0,
            "effective_executed": 0,
        }
    )
    oracle_warnings: list[dict[str, Any]] = []
    for node in context.ordered_nodes:
        if node.id in parent_assertions:
            continue
        spec = _assertion_spec(node)
        if spec is None:
            continue
        assertion, args = spec
        field = _business_field(args)
        record = fields[field]
        record["planned"] += 1
        status = (node.status or "NOT RUN").upper()
        if status == "PASS":
            record["pass"] += 1
        elif status == "FAIL":
            record["fail"] += 1
        else:
            record["not_run"] += 1
        if "equal" in assertion.casefold() and len(args) >= 2:
            operands = [base_variable(value) for value in args[:2]]
            if operands[0].casefold() == operands[1].casefold():
                oracle_warnings.append(
                    {
                        "type": "SAME_OPERAND",
                        "field": field,
                        "assertion": assertion,
                        "node_id": node.id,
                        "operands": operands,
                        "ref_uri": node.ref_uri,
                    }
                )
            else:
                left = context.latest_assignment(node, operands[0])
                right = context.latest_assignment(node, operands[1])
                if (
                    left is not None
                    and right is not None
                    and left.expression
                    and left.expression == right.expression
                ):
                    oracle_warnings.append(
                        {
                            "type": "SAME_SOURCE_EXPRESSION",
                            "field": field,
                            "assertion": assertion,
                            "node_id": node.id,
                            "operands": operands,
                            "expression": left.expression[:4],
                            "ref_uri": node.ref_uri,
                        }
                    )
    for field, gap_counts in gap_counts_by_field.items():
        record = fields[field]
        record["ineffective_pass"] += gap_counts.get("EMPTY_EQUALS_EMPTY", 0)
        record["skipped_due_invalid_input"] += (
            gap_counts.get("PARSE_FAILED_THEN_SKIPPED", 0)
            + gap_counts.get("REQUIRED_OPERAND_EMPTY", 0)
        )
    totals = defaultdict(int)
    matrix: list[dict[str, Any]] = []
    for field, record in fields.items():
        record["effective_executed"] = max(
            0,
            record["pass"] + record["fail"] - record["ineffective_pass"],
        )
        item = {"field": field, **record}
        matrix.append(item)
        for key, value in record.items():
            totals[key] += value
    matrix.sort(
        key=lambda item: (
            -(item["ineffective_pass"] + item["skipped_due_invalid_input"]),
            -item["fail"],
            item["field"],
        )
    )
    return {
        "totals": dict(totals),
        "fields": matrix,
        "oracle_warnings": oracle_warnings[:20],
        "oracle_warning_count": len(oracle_warnings),
    }


def build_data_lineage(
    incidents: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    context: AnalysisContext,
    max_incidents: int = 8,
) -> list[dict[str, Any]]:
    groups_by_id = {group.get("group_id"): group for group in groups}
    lineages: list[dict[str, Any]] = []
    for incident in incidents[:max_incidents]:
        incident_traces: list[dict[str, Any]] = []
        for symptom in incident["symptoms"]:
            if symptom.get("kind") != "failure_group":
                continue
            group = groups_by_id.get(symptom.get("id"))
            if not group:
                continue
            for occurrence in group.get("occurrences", [])[:1]:
                node = context.nodes_by_id.get(occurrence.get("node_id"))
                if node is None:
                    continue
                variables = list(
                    (occurrence.get("resolved_context") or {}).keys()
                )[:4]
                for variable in variables:
                    steps = context.trace_variable(node, variable, max_depth=4)
                    if steps:
                        incident_traces.append(
                            {
                                "target_variable": variable,
                                "target_node_id": node.id,
                                "origins": sorted(
                                    {
                                        step.get("source_kind", "runtime")
                                        for step in steps
                                    }
                                ),
                                "steps": steps,
                            }
                        )
        if incident_traces:
            lineages.append(
                {
                    "incident_id": incident["incident_id"],
                    "title": incident["title"],
                    "traces": incident_traces[:8],
                }
            )
    return lineages


def build_three_way_comparison(
    incidents: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    artifacts: list[dict[str, Any]],
    context: AnalysisContext,
) -> list[dict[str, Any]]:
    groups_by_id = {group.get("group_id"): group for group in groups}
    comparisons: list[dict[str, Any]] = []
    for incident in incidents:
        for symptom in incident["symptoms"]:
            group = groups_by_id.get(symptom.get("id"))
            if not group:
                continue
            for occurrence in group.get("occurrences", [])[:2]:
                resolved = occurrence.get("resolved_context") or {}
                node = context.nodes_by_id.get(occurrence.get("node_id"))
                provenance: dict[str, dict[str, Any]] = {}
                for key, value in resolved.items():
                    event = context.latest_assignment(node, key) if node else None
                    provenance[key] = {
                        "value": value,
                        "source_kind": event.source_kind if event else "unknown",
                        "producer": event.producer if event else None,
                        "ref_uri": event.ref_uri if event else None,
                    }
                artifact_values = {
                    key: item["value"]
                    for key, item in provenance.items()
                    if item["source_kind"] == "artifact_parsed"
                    or any(
                        marker in key.casefold()
                        for marker in ("fist", "pdf", "report")
                    )
                }
                system_values = {
                    key: item["value"]
                    for key, item in provenance.items()
                    if item["source_kind"] == "system_api"
                    or any(
                        marker in key.casefold()
                        for marker in ("hdm", "redfish", "api")
                    )
                }
                derived_values = {
                    key: item["value"]
                    for key, item in provenance.items()
                    if item["source_kind"] == "derived"
                    and key not in artifact_values
                    and key not in system_values
                }
                if not artifact_values and not system_values:
                    continue
                comparisons.append(
                    {
                        "incident_id": incident["incident_id"],
                        "group_id": group.get("group_id"),
                        "fields": group.get("fields", []),
                        "artifact_observation": [
                            {
                                "path": artifact["path"],
                                "exists": artifact.get("exists"),
                                "lifecycle_state": artifact.get("lifecycle_state"),
                                "size_bytes": artifact.get("size_bytes"),
                            }
                            for artifact in artifacts[:3]
                        ],
                        "artifact_parsed_values": artifact_values,
                        "system_values": system_values,
                        "derived_values": derived_values,
                        "provenance": provenance,
                        "assertion_outcome": "FAIL",
                        "comparison_status": (
                            "values_differ"
                            if artifact_values and system_values
                            else "one_side_missing"
                        ),
                        "difference_type": group.get("difference_type"),
                        "evidence_ref": occurrence.get("ref_uri"),
                    }
                )
    return comparisons[:20]


def query_context(
    context: AnalysisContext,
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
    offset: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], bool]:
    normalized_levels = {value.upper() for value in levels or []}
    normalized_statuses = {value.upper() for value in statuses or []}
    normalized_phases = {value.upper() for value in phases or []}
    normalized_kinds = {value.upper() for value in kinds or []}
    query = (text or "").casefold()
    variable_query = (variable or "").casefold()
    items: list[dict[str, Any]] = []
    for node in context.ordered_nodes:
        if normalized_levels:
            continue
        if normalized_statuses and (node.status or "").upper() not in normalized_statuses:
            continue
        if normalized_phases and node.phase.upper() not in normalized_phases:
            continue
        if normalized_kinds and node.kind.upper() not in normalized_kinds:
            continue
        if test_id and node.owner_test_id != test_id and node.id != test_id:
            continue
        if sequence_from is not None and node.sequence < sequence_from:
            continue
        if sequence_to is not None and node.sequence > sequence_to:
            continue
        searchable = " ".join(
            [node.name, node.message or "", *node.args, *node.assign]
        )
        if query and query not in searchable.casefold():
            continue
        if keyword and keyword.casefold() not in node.name.casefold():
            continue
        if variable_query and variable_query not in searchable.casefold():
            continue
        items.append(
            {
                "type": "node",
                "sequence": node.sequence,
                "node_id": node.id,
                "test_id": node.owner_test_id,
                "kind": node.kind,
                "name": node.name,
                "status": node.status,
                "phase": node.phase,
                "args": node.args[:6],
                "assign": node.assign[:6],
                "ref_uri": node.ref_uri,
            }
        )
    for message in context.run.messages:
        if normalized_levels and message.level.upper() not in normalized_levels:
            continue
        if normalized_statuses or normalized_phases or normalized_kinds or keyword:
            parent = context.nodes_by_id.get(message.parent_id or "")
            if parent is None:
                continue
            if normalized_statuses and (parent.status or "").upper() not in normalized_statuses:
                continue
            if normalized_phases and parent.phase.upper() not in normalized_phases:
                continue
            if normalized_kinds and parent.kind.upper() not in normalized_kinds:
                continue
            if keyword and keyword.casefold() not in parent.name.casefold():
                continue
        if test_id and message.owner_test_id != test_id:
            continue
        if sequence_from is not None and message.sequence < sequence_from:
            continue
        if sequence_to is not None and message.sequence > sequence_to:
            continue
        if query and query not in message.message.casefold():
            continue
        if variable_query and variable_query not in message.message.casefold():
            continue
        items.append(
            {
                "type": "message",
                "sequence": message.sequence,
                "message_id": message.id,
                "node_id": message.parent_id,
                "test_id": message.owner_test_id,
                "level": message.level,
                "message": message.message[:500],
                "ref_uri": message.ref_uri,
            }
        )
    items.sort(key=lambda item: (item["sequence"], item["type"]))
    page = items[offset : offset + limit]
    return page, offset + len(page) < len(items)


def build_first_divergence(
    baseline: AnalysisContext,
    current: AnalysisContext,
) -> dict[str, Any]:
    """Align semantic node occurrences and report the earliest useful divergence."""

    def stream(context: AnalysisContext) -> dict[tuple[str, int], NodeRecord]:
        tests = {
            node.id: node.longname or node.name
            for node in context.run.test_nodes
        }
        seen: dict[str, int] = defaultdict(int)
        result: dict[tuple[str, int], NodeRecord] = {}
        for node in context.ordered_nodes:
            if node.kind.upper() in {
                "RUN",
                "SUITE",
                "TEST",
                "FOR ITERATION",
                "WHILE ITERATION",
            }:
                continue
            ancestors = [
                ancestor.name
                for ancestor in reversed(context.ancestors(node))
                if ancestor.kind.upper() not in {"RUN", "SUITE", "TEST", "FOR ITERATION"}
            ][-5:]
            signature = "|".join(
                (
                    tests.get(node.owner_test_id or "", node.owner_test_id or "run"),
                    node.kind.upper(),
                    *(_normal_keyword_for_alignment(value) for value in ancestors),
                    _normal_keyword_for_alignment(node.name),
                    *(_normal_argument_for_alignment(value) for value in node.args[:3]),
                )
            )
            ordinal = seen[signature]
            seen[signature] += 1
            result[(signature, ordinal)] = node
        return result

    before = stream(baseline)
    after = stream(current)
    common = before.keys() & after.keys()
    assignment_by_node_before: dict[str, list[Any]] = defaultdict(list)
    assignment_by_node_after: dict[str, list[Any]] = defaultdict(list)
    for event in baseline.assignments:
        assignment_by_node_before[event.node_id].append(event)
    for event in current.assignments:
        assignment_by_node_after[event.node_id].append(event)

    status_candidates: list[dict[str, Any]] = []
    failure_candidates: list[dict[str, Any]] = []
    value_candidates: list[dict[str, Any]] = []
    for key in common:
        old = before[key]
        new = after[key]
        base = {
            "semantic_key": hashlib.sha1(key[0].encode("utf-8")).hexdigest()[:12],
            "ordinal": key[1],
            "keyword": new.name,
            "node_kind": new.kind,
            "test_id": new.owner_test_id,
            "baseline_node_id": old.id,
            "current_node_id": new.id,
            "baseline_ref": old.ref_uri,
            "current_ref": new.ref_uri,
            "current_sequence": new.sequence,
        }
        old_status = (old.status or "").upper()
        new_status = (new.status or "").upper()
        if old_status != new_status:
            status_candidates.append(
                {
                    **base,
                    "kind": "status",
                    "baseline": old_status,
                    "current": new_status,
                }
            )
        old_failures = [
            message.message
            for message in baseline.messages_by_parent.get(old.id, [])
            if message.level.upper() in {"FAIL", "ERROR"}
        ]
        new_failures = [
            message.message
            for message in current.messages_by_parent.get(new.id, [])
            if message.level.upper() in {"FAIL", "ERROR"}
        ]
        if old_failures != new_failures and (old_failures or new_failures):
            failure_candidates.append(
                {
                    **base,
                    "kind": "failure_message",
                    "baseline": old_failures[:2],
                    "current": new_failures[:2],
                }
            )
        old_assignments = assignment_by_node_before.get(old.id, [])
        new_assignments = assignment_by_node_after.get(new.id, [])
        for old_event, new_event in zip(old_assignments, new_assignments, strict=False):
            if old_event.variable.casefold() != new_event.variable.casefold():
                continue
            if old_event.value == new_event.value:
                continue
            value_candidates.append(
                {
                    **base,
                    "kind": "assigned_value",
                    "variable": new_event.variable,
                    "source_kind": new_event.source_kind,
                    "baseline": old_event.value[:240],
                    "current": new_event.value[:240],
                }
            )

    def first(items: list[dict[str, Any]]) -> dict[str, Any] | None:
        return min(items, key=lambda item: item["current_sequence"]) if items else None

    first_status = first(status_candidates)
    first_failure = first(failure_candidates)
    first_value = first(value_candidates)
    first_failing_status = first(
        [
            item
            for item in status_candidates
            if "FAIL" in {item.get("baseline"), item.get("current")}
        ]
    )
    return {
        "first_actionable_divergence": (
            first_failure
            or first_failing_status
            or first_value
        ),
        "first_status_divergence": first_status,
        "first_failure_divergence": first_failure,
        "first_value_divergence": first_value,
        "counts": {
            "aligned_nodes": len(common),
            "baseline_only_nodes": len(before.keys() - after.keys()),
            "current_only_nodes": len(after.keys() - before.keys()),
            "status_divergences": len(status_candidates),
            "failure_divergences": len(failure_candidates),
            "value_divergences": len(value_candidates),
        },
    }


def _normal_keyword_for_alignment(value: str) -> str:
    return re.sub(r"[\s_]+", "", value).casefold()


def _normal_argument_for_alignment(value: str) -> str:
    text = re.sub(r"\$\{[^}]+\}", "${var}", value)
    text = re.sub(r"\s+", " ", text.strip())
    return text.casefold()[:160]

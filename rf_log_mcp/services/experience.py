"""Controlled experience learning, review, search, recommendation, and feedback."""

from __future__ import annotations

import hashlib
from typing import Any

from rf_log_mcp.constants import SCHEMA_VERSION
from rf_log_mcp.errors import InvalidQueryError
from rf_log_mcp.services.base import ServiceBase
from rf_log_mcp.utils import estimate_tokens


class ExperienceServiceMixin(ServiceBase):
    """Advisory experience library workflows."""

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
            incidents = self._cached_incidents(run_id)
            resolved_scope = scope or self._experience_scope(summary["source_path"])
            for incident in incidents:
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
                    "evidence_uri": (f"rf://runs/{run_id}/incidents/{incident['incident_id']}"),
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
        payload["target_exceeded"] = payload["estimated_tokens"] > payload["target_tokens"]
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
            (item for item in components["incidents"] if item.get("incident_id") == incident_id),
            None,
        )
        if incident is None:
            raise InvalidQueryError(
                f"Incident '{incident_id}' does not exist in run '{resolved_run_id}'."
            )
        current_scope = self._experience_scope(components["run"].metadata.source_path)
        statuses = ["confirmed", "candidate"] if include_candidates else ["confirmed"]
        experiences = self.store.search_experiences(
            statuses=statuses,
            scopes=[current_scope, "global"],
            limit=100,
        )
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
            history_score = successes / (successes + failures) if successes + failures else 0.5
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

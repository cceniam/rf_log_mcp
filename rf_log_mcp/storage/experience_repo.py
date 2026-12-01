"""Audited experience library persistence and full-text search."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from rf_log_mcp.errors import ExperienceNotFoundError, InvalidQueryError
from rf_log_mcp.storage.connection import SqliteStorageBase, json_dumps, utc_now


class ExperienceRepositoryMixin(SqliteStorageBase):
    """Persistence helpers for experiences, evidence, feedback, and FTS."""

    @staticmethod
    def _experience_from_row(row: sqlite3.Row) -> dict[str, Any]:
        payload = dict(row)
        payload["fields"] = json.loads(payload.pop("fields_json") or "[]")
        payload["applicability"] = json.loads(payload.pop("applicability_json") or "{}")
        return payload

    def _sync_experience_fts(
        self,
        connection: sqlite3.Connection,
        experience_id: str,
    ) -> None:
        if not self._experience_fts_available:
            return
        row = connection.execute(
            """
            SELECT experience_id, title, root_cause, resolution, verification
            FROM experiences WHERE experience_id = ?
            """,
            (experience_id,),
        ).fetchone()
        if row is None:
            return
        connection.execute(
            "DELETE FROM experiences_fts WHERE experience_id = ?",
            (experience_id,),
        )
        connection.execute(
            """
            INSERT INTO experiences_fts(
                experience_id, title, root_cause, resolution, verification
            ) VALUES (?, ?, ?, ?, ?)
            """,
            tuple(row),
        )

    def get_experience(self, experience_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM experiences WHERE experience_id = ?",
                (experience_id,),
            ).fetchone()
            if row is None:
                raise ExperienceNotFoundError(experience_id)
            payload = self._experience_from_row(row)
            evidence = connection.execute(
                """
                SELECT run_id, incident_id, evidence_uri, source_path,
                       occurrence_count, observed_utc
                FROM experience_evidence
                WHERE experience_id = ?
                ORDER BY run_id DESC, incident_id
                """,
                (experience_id,),
            ).fetchall()
        payload["evidence"] = [dict(item) for item in evidence]
        payload["resource_uri"] = f"rf://experiences/{experience_id}"
        return payload

    def upsert_experience_candidate(
        self,
        *,
        experience_id: str,
        scope: str,
        fingerprint: str,
        title: str,
        classification: str,
        family: str | None,
        fields: list[str],
        evidence: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        now = utc_now()
        with self._lock, self._connection() as connection:
            existing = connection.execute(
                """
                SELECT experience_id, status FROM experiences
                WHERE scope = ? AND fingerprint = ?
                """,
                (scope, fingerprint),
            ).fetchone()
            created = existing is None
            resolved_id = experience_id if existing is None else str(existing["experience_id"])
            connection.execute(
                """
                INSERT OR IGNORE INTO experiences(
                    experience_id, scope, fingerprint, title, classification,
                    family, fields_json, status, created_utc, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'candidate', ?, ?)
                """,
                (
                    resolved_id,
                    scope,
                    fingerprint,
                    title,
                    classification,
                    family,
                    json_dumps(sorted(set(fields))),
                    now,
                    now,
                ),
            )
            current_status = "candidate" if existing is None else str(existing["status"])
            if current_status == "candidate":
                connection.execute(
                    """
                    UPDATE experiences
                    SET title = ?, classification = ?, family = ?,
                        fields_json = ?, updated_utc = ?
                    WHERE experience_id = ?
                    """,
                    (
                        title,
                        classification,
                        family,
                        json_dumps(sorted(set(fields))),
                        now,
                        resolved_id,
                    ),
                )
            for item in evidence:
                connection.execute(
                    """
                    INSERT INTO experience_evidence(
                        experience_id, run_id, incident_id, evidence_uri,
                        source_path, occurrence_count, observed_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(experience_id, run_id, incident_id) DO UPDATE SET
                        evidence_uri = excluded.evidence_uri,
                        source_path = excluded.source_path,
                        occurrence_count = excluded.occurrence_count,
                        observed_utc = excluded.observed_utc
                    """,
                    (
                        resolved_id,
                        int(item["run_id"]),
                        str(item["incident_id"]),
                        str(item["evidence_uri"]),
                        item.get("source_path"),
                        int(item.get("occurrence_count", 0)),
                        now,
                    ),
                )
            totals = connection.execute(
                """
                SELECT count(DISTINCT run_id) AS distinct_runs,
                       coalesce(sum(occurrence_count), 0) AS occurrences,
                       min(run_id) AS first_run, max(run_id) AS last_run
                FROM experience_evidence WHERE experience_id = ?
                """,
                (resolved_id,),
            ).fetchone()
            connection.execute(
                """
                UPDATE experiences
                SET distinct_runs = ?, occurrence_count = ?,
                    first_seen_run_id = ?, last_seen_run_id = ?, updated_utc = ?
                WHERE experience_id = ?
                """,
                (
                    int(totals["distinct_runs"]),
                    int(totals["occurrences"]),
                    totals["first_run"],
                    totals["last_run"],
                    now,
                    resolved_id,
                ),
            )
            self._sync_experience_fts(connection, resolved_id)
        return self.get_experience(resolved_id), created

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
        allowed = {
            "candidate": {"confirmed", "rejected"},
            "confirmed": {"needs_review", "deprecated"},
            "needs_review": {"confirmed", "rejected", "deprecated"},
            "rejected": set(),
            "deprecated": set(),
        }
        now = utc_now()
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM experiences WHERE experience_id = ?",
                (experience_id,),
            ).fetchone()
            if row is None:
                raise ExperienceNotFoundError(experience_id)
            current = str(row["status"])
            if decision not in allowed.get(current, set()):
                raise InvalidQueryError(
                    f"Experience transition '{current}' -> '{decision}' is not allowed."
                )
            resolved_root = root_cause or row["root_cause"]
            resolved_resolution = resolution or row["resolution"]
            resolved_verification = verification or row["verification"]
            if decision == "confirmed" and not all(
                (
                    str(resolved_root or "").strip(),
                    str(resolved_resolution or "").strip(),
                    str(resolved_verification or "").strip(),
                )
            ):
                raise InvalidQueryError(
                    "Confirming an experience requires root_cause, resolution, and verification."
                )
            connection.execute(
                """
                UPDATE experiences
                SET status = ?, root_cause = ?, resolution = ?, verification = ?,
                    applicability_json = ?, updated_utc = ?
                WHERE experience_id = ?
                """,
                (
                    decision,
                    resolved_root,
                    resolved_resolution,
                    resolved_verification,
                    json_dumps(applicability or json.loads(row["applicability_json"])),
                    now,
                    experience_id,
                ),
            )
            review_key = f"review:{current}:{decision}:{now}:{uuid.uuid4().hex[:8]}"
            connection.execute(
                """
                INSERT INTO experience_feedback(
                    experience_id, feedback_key, outcome, note, created_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (experience_id, review_key, f"review:{decision}", note, now),
            )
            self._sync_experience_fts(connection, experience_id)
        return self.get_experience(experience_id)

    def record_experience_feedback(
        self,
        experience_id: str,
        *,
        outcome: str,
        feedback_key: str,
        run_id: int | None = None,
        note: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if outcome not in {"success", "failure"}:
            raise InvalidQueryError("outcome must be success or failure.")
        if not feedback_key.strip():
            raise InvalidQueryError("feedback_key must not be empty.")
        now = utc_now()
        with self._lock, self._connection() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM experiences WHERE experience_id = ?",
                    (experience_id,),
                ).fetchone()
                is None
            ):
                raise ExperienceNotFoundError(experience_id)
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO experience_feedback(
                    experience_id, feedback_key, outcome, run_id, note, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (experience_id, feedback_key, outcome, run_id, note, now),
            )
            created = cursor.rowcount > 0
            counts = connection.execute(
                """
                SELECT sum(outcome = 'success') AS successes,
                       sum(outcome = 'failure') AS failures
                FROM experience_feedback WHERE experience_id = ?
                """,
                (experience_id,),
            ).fetchone()
            successes = int(counts["successes"] or 0)
            failures = int(counts["failures"] or 0)
            connection.execute(
                """
                UPDATE experiences
                SET success_count = ?, failure_count = ?, updated_utc = ?,
                    status = CASE
                        WHEN status = 'confirmed' AND ? >= 2 AND ? > ?
                        THEN 'needs_review' ELSE status END
                WHERE experience_id = ?
                """,
                (
                    successes,
                    failures,
                    now,
                    failures,
                    failures,
                    successes,
                    experience_id,
                ),
            )
        return self.get_experience(experience_id), created

    def search_experiences(
        self,
        *,
        query: str | None = None,
        statuses: list[str] | None = None,
        scope: str | None = None,
        scopes: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        bounded_limit = min(max(limit, 1), 100)
        allowed_statuses = {
            "candidate",
            "confirmed",
            "needs_review",
            "rejected",
            "deprecated",
        }
        resolved_statuses = statuses or ["confirmed"]
        if not set(resolved_statuses).issubset(allowed_statuses):
            raise InvalidQueryError("One or more experience statuses are invalid.")
        placeholders = ",".join("?" for _ in resolved_statuses)
        params: list[Any] = list(resolved_statuses)
        joins = ""
        where = [f"e.status IN ({placeholders})"]
        normalized_query = query.strip() if query else ""
        if normalized_query and self._experience_fts_available and len(normalized_query) >= 3:
            joins = "JOIN experiences_fts ON experiences_fts.experience_id = e.experience_id"
            where.append("experiences_fts MATCH ?")
            params.append(f'"{normalized_query.replace(chr(34), chr(34) * 2)}"')
        elif normalized_query:
            escaped = self._escape_like(normalized_query)
            where.append(
                "(e.title LIKE ? ESCAPE '\\' OR e.root_cause LIKE ? ESCAPE '\\' "
                "OR e.resolution LIKE ? ESCAPE '\\' OR e.verification LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%{escaped}%"] * 4)
        resolved_scopes = list(dict.fromkeys(scopes)) if scopes else ([scope] if scope else [])
        if len(resolved_scopes) == 1:
            where.append("e.scope = ?")
            params.append(resolved_scopes[0])
        elif resolved_scopes:
            scope_placeholders = ",".join("?" for _ in resolved_scopes)
            where.append(f"e.scope IN ({scope_placeholders})")
            params.extend(resolved_scopes)
        params.append(bounded_limit)
        sql = f"""
            SELECT e.* FROM experiences AS e {joins}
            WHERE {" AND ".join(where)}
            ORDER BY e.success_count DESC, e.failure_count ASC,
                     e.distinct_runs DESC, e.updated_utc DESC
            LIMIT ?
        """
        try:
            with self._connection() as connection:
                rows = connection.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            if joins:
                escaped = self._escape_like(normalized_query)
                fallback_where = [f"e.status IN ({placeholders})"]
                fallback_where.append(
                    "(e.title LIKE ? ESCAPE '\\' OR "
                    "e.root_cause LIKE ? ESCAPE '\\' OR "
                    "e.resolution LIKE ? ESCAPE '\\' OR "
                    "e.verification LIKE ? ESCAPE '\\')"
                )
                fallback_params: list[Any] = list(resolved_statuses)
                fallback_params.extend([f"%{escaped}%"] * 4)
                if len(resolved_scopes) == 1:
                    fallback_where.append("e.scope = ?")
                    fallback_params.append(resolved_scopes[0])
                elif resolved_scopes:
                    scope_placeholders = ",".join("?" for _ in resolved_scopes)
                    fallback_where.append(f"e.scope IN ({scope_placeholders})")
                    fallback_params.extend(resolved_scopes)
                fallback_params.append(bounded_limit)
                fallback_sql = f"""
                    SELECT e.* FROM experiences AS e
                    WHERE {" AND ".join(fallback_where)}
                    ORDER BY e.success_count DESC, e.failure_count ASC,
                             e.distinct_runs DESC, e.updated_utc DESC
                    LIMIT ?
                """
                with self._connection() as connection:
                    rows = connection.execute(fallback_sql, fallback_params).fetchall()
                return [self._experience_from_row(row) for row in rows]
            raise
        return [self._experience_from_row(row) for row in rows]

    def get_learning_status(self) -> dict[str, Any]:
        with self._connection() as connection:
            status_rows = connection.execute(
                "SELECT status, count(*) AS count FROM experiences GROUP BY status"
            ).fetchall()
            evidence = connection.execute(
                "SELECT count(*) AS count FROM experience_evidence"
            ).fetchone()["count"]
            feedback = connection.execute(
                "SELECT count(*) AS count FROM experience_feedback"
            ).fetchone()["count"]
        return {
            "statuses": {row["status"]: int(row["count"]) for row in status_rows},
            "evidence_records": int(evidence),
            "feedback_records": int(feedback),
            "fts_available": self._experience_fts_available,
        }

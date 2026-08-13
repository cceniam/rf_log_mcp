"""SQLite-backed storage with a small in-memory LRU cache."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, TypeVar

from rf_log_mcp.constants import DEFAULT_CACHE_SIZE
from rf_log_mcp.domain.models import (
    ErrorRecord,
    MessageRecord,
    NodeRecord,
    NormalizedRun,
    RunMetadata,
)
from rf_log_mcp.errors import (
    ExperienceNotFoundError,
    IncompatibleDatabaseError,
    InvalidQueryError,
    RunNotFoundError,
)
from rf_log_mcp.parsers.gating import sha256_file

_T = TypeVar("_T")
_WRITE_BATCH_SIZE = 1000


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _batched(values: Iterable[_T], size: int = _WRITE_BATCH_SIZE) -> Iterator[list[_T]]:
    batch: list[_T] = []
    for value in values:
        batch.append(value)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _node_details(node: NodeRecord) -> dict[str, Any]:
    values = {
        "args": node.args,
        "assign": node.assign,
        "flavor": node.flavor,
        "variables": node.variables,
        "values": node.values,
        "condition": node.condition,
        "patterns": node.patterns,
        "pattern_type": node.pattern_type,
        "variable_name": node.variable_name,
        "variable_value": node.variable_value,
        "scope": node.scope,
        "separator": node.separator,
    }
    return {key: value for key, value in values.items() if value not in (None, [], "")}


def _node_diagnostics(node: NodeRecord) -> dict[str, Any]:
    values = {
        "phase": node.phase if node.phase != "SUITE" else None,
        "handled_failure": True if node.handled_failure else None,
        "source": node.source,
        "line": node.line,
    }
    return {key: value for key, value in values.items() if value is not None}


class RunStore:
    def __init__(self, db_path: Path, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self.db_path = db_path
        self.cache_size = cache_size
        self._cache: OrderedDict[int, NormalizedRun] = OrderedDict()
        self._lock = RLock()
        self._fts_available = False
        self._experience_fts_available = False
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def close(self) -> None:
        with self._lock:
            self._cache.clear()

    def _initialize(self) -> None:
        with self._connection() as connection:
            existing_tables = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "runs" in existing_tables:
                self._validate_schema(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content_hash TEXT NOT NULL UNIQUE,
                    input_profile TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    source_format TEXT NOT NULL,
                    generator TEXT NOT NULL,
                    generated TEXT,
                    generation_time TEXT,
                    rpa INTEGER,
                    schemaversion INTEGER,
                    statistics_json TEXT NOT NULL DEFAULT '{}',
                    node_count INTEGER NOT NULL DEFAULT 0,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    complete INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS messages (
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    message_id TEXT NOT NULL,
                    owner_test_id TEXT,
                    node_id TEXT,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    timestamp TEXT,
                    html INTEGER NOT NULL DEFAULT 0,
                    sequence INTEGER NOT NULL,
                    ref_uri TEXT NOT NULL,
                    PRIMARY KEY (run_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS nodes (
                    run_id INTEGER NOT NULL,
                    node_id TEXT NOT NULL,
                    parent_id TEXT,
                    owner_test_id TEXT,
                    kind TEXT NOT NULL,
                    name TEXT NOT NULL,
                    longname TEXT,
                    status TEXT,
                    message TEXT,
                    keyword_type TEXT,
                    libname TEXT,
                    start_time TEXT,
                    end_time TEXT,
                    elapsed_ms REAL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    sequence INTEGER NOT NULL,
                    details_json TEXT NOT NULL,
                    diagnostics_json TEXT NOT NULL DEFAULT '{}',
                    ref_uri TEXT NOT NULL,
                    PRIMARY KEY (run_id, node_id),
                    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS errors (
                    run_id INTEGER NOT NULL,
                    error_id TEXT NOT NULL,
                    parent_id TEXT,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    timestamp TEXT,
                    sequence INTEGER NOT NULL,
                    ref_uri TEXT NOT NULL,
                    PRIMARY KEY (run_id, error_id),
                    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS view_cache (
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    view_name TEXT NOT NULL,
                    selector TEXT NOT NULL,
                    budget INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, view_name, selector, budget)
                );

                CREATE TABLE IF NOT EXISTS artifact_snapshots (
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    path TEXT NOT NULL,
                    captured_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, path)
                );

                CREATE TABLE IF NOT EXISTS analysis_cache (
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    cache_key TEXT NOT NULL,
                    analyzer_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, cache_key, analyzer_version)
                );

                CREATE TABLE IF NOT EXISTS experiences (
                    experience_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    classification TEXT NOT NULL,
                    family TEXT,
                    fields_json TEXT NOT NULL DEFAULT '[]',
                    root_cause TEXT,
                    resolution TEXT,
                    verification TEXT,
                    applicability_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL,
                    distinct_runs INTEGER NOT NULL DEFAULT 0,
                    occurrence_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    first_seen_run_id INTEGER,
                    last_seen_run_id INTEGER,
                    created_utc TEXT NOT NULL,
                    updated_utc TEXT NOT NULL,
                    UNIQUE(scope, fingerprint)
                );

                CREATE TABLE IF NOT EXISTS experience_evidence (
                    experience_id TEXT NOT NULL,
                    run_id INTEGER NOT NULL,
                    incident_id TEXT NOT NULL,
                    evidence_uri TEXT NOT NULL,
                    source_path TEXT,
                    occurrence_count INTEGER NOT NULL DEFAULT 0,
                    observed_utc TEXT NOT NULL,
                    PRIMARY KEY (experience_id, run_id, incident_id),
                    FOREIGN KEY (experience_id) REFERENCES experiences(experience_id)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS experience_feedback (
                    feedback_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    experience_id TEXT NOT NULL,
                    feedback_key TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    run_id INTEGER,
                    note TEXT,
                    created_utc TEXT NOT NULL,
                    UNIQUE(experience_id, feedback_key),
                    FOREIGN KEY (experience_id) REFERENCES experiences(experience_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_experiences_status_scope
                ON experiences(status, scope, updated_utc);

                CREATE INDEX IF NOT EXISTS idx_experience_evidence_run
                ON experience_evidence(run_id, experience_id);

                CREATE INDEX IF NOT EXISTS idx_messages_run_level_sequence
                ON messages(run_id, level, sequence);

                CREATE INDEX IF NOT EXISTS idx_nodes_run_parent_sequence
                ON nodes(run_id, parent_id, sequence);

                CREATE INDEX IF NOT EXISTS idx_nodes_run_test_sequence
                ON nodes(run_id, owner_test_id, sequence);

                CREATE INDEX IF NOT EXISTS idx_messages_parent
                ON messages(run_id, node_id, sequence);

                CREATE INDEX IF NOT EXISTS idx_messages_test
                ON messages(run_id, owner_test_id, sequence);
                """
            )
            try:
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts
                    USING fts5(
                        run_id UNINDEXED,
                        message_id UNINDEXED,
                        message,
                        tokenize='trigram'
                    )
                    """
                )
                self._fts_available = True
                fts_count = connection.execute(
                    "SELECT count(*) AS count FROM messages_fts"
                ).fetchone()["count"]
                if not fts_count:
                    connection.execute(
                        """
                        INSERT INTO messages_fts(run_id, message_id, message)
                        SELECT run_id, message_id, message FROM messages
                        """
                    )
            except sqlite3.OperationalError:
                self._fts_available = False
            try:
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS experiences_fts
                    USING fts5(
                        experience_id UNINDEXED,
                        title,
                        root_cause,
                        resolution,
                        verification,
                        tokenize='trigram'
                    )
                    """
                )
                self._experience_fts_available = True
                indexed_ids = {
                    row["experience_id"]
                    for row in connection.execute(
                        "SELECT experience_id FROM experiences_fts"
                    ).fetchall()
                }
                missing = connection.execute(
                    """
                    SELECT experience_id, title, root_cause, resolution, verification
                    FROM experiences
                    """
                ).fetchall()
                connection.executemany(
                    """
                    INSERT INTO experiences_fts(
                        experience_id, title, root_cause, resolution, verification
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        tuple(row)
                        for row in missing
                        if row["experience_id"] not in indexed_ids
                    ],
                )
            except sqlite3.OperationalError:
                self._experience_fts_available = False

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        required_tables = {"runs", "nodes", "messages", "errors"}
        required_run_columns = {
            "id",
            "content_hash",
            "statistics_json",
            "node_count",
            "message_count",
            "error_count",
            "complete",
        }
        run_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(runs)").fetchall()
        }
        if not required_tables.issubset(tables) or not required_run_columns.issubset(
            run_columns
        ):
            raise IncompatibleDatabaseError()

    def get_run_id_by_hash(self, content_hash: str) -> int | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT id FROM runs WHERE content_hash = ? AND complete = 1 LIMIT 1",
                (content_hash,),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def list_run_summaries(self, *, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """List indexed runs without materializing their normalized event models."""

        bounded_limit = min(max(limit, 1), 500)
        bounded_offset = max(offset, 0)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, content_hash, input_profile, source_path, source_name,
                       source_format, generator, generated, generation_time,
                       schemaversion, node_count, message_count, error_count
                FROM runs
                WHERE complete = 1
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                (bounded_limit, bounded_offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_status(self, *, check_integrity: bool = False) -> dict[str, Any]:
        """Return bounded operational metadata without loading any run payload."""

        with self._connection() as connection:
            totals = connection.execute(
                """
                SELECT count(*) AS runs,
                       coalesce(sum(node_count), 0) AS nodes,
                       coalesce(sum(message_count), 0) AS messages,
                       coalesce(sum(error_count), 0) AS errors
                FROM runs
                WHERE complete = 1
                """
            ).fetchone()
            incomplete_runs = connection.execute(
                "SELECT count(*) AS count FROM runs WHERE complete != 1"
            ).fetchone()["count"]
            view_cache_entries = connection.execute(
                "SELECT count(*) AS count FROM view_cache"
            ).fetchone()["count"]
            analysis_cache_entries = connection.execute(
                "SELECT count(*) AS count FROM analysis_cache"
            ).fetchone()["count"]
            artifact_snapshots = connection.execute(
                "SELECT count(*) AS count FROM artifact_snapshots"
            ).fetchone()["count"]
            integrity = (
                connection.execute("PRAGMA quick_check").fetchone()[0]
                if check_integrity
                else None
            )
        return {
            "path": str(self.db_path),
            "bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            "fts_available": self._fts_available,
            "runs": int(totals["runs"]),
            "nodes": int(totals["nodes"]),
            "messages": int(totals["messages"]),
            "errors": int(totals["errors"]),
            "incomplete_runs": int(incomplete_runs),
            "view_cache_entries": int(view_cache_entries),
            "analysis_cache_entries": int(analysis_cache_entries),
            "artifact_snapshots": int(artifact_snapshots),
            "integrity": integrity,
        }

    @staticmethod
    def _experience_from_row(row: sqlite3.Row) -> dict[str, Any]:
        payload = dict(row)
        payload["fields"] = json.loads(payload.pop("fields_json") or "[]")
        payload["applicability"] = json.loads(
            payload.pop("applicability_json") or "{}"
        )
        return payload

    def _sync_experience_fts(
        self, connection: sqlite3.Connection, experience_id: str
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
        now = _utc_now()
        with self._lock, self._connection() as connection:
            existing = connection.execute(
                """
                SELECT experience_id, status FROM experiences
                WHERE scope = ? AND fingerprint = ?
                """,
                (scope, fingerprint),
            ).fetchone()
            created = existing is None
            resolved_id = (
                experience_id if existing is None else str(existing["experience_id"])
            )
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
                    _json_dumps(sorted(set(fields))),
                    now,
                    now,
                ),
            )
            current_status = (
                "candidate" if existing is None else str(existing["status"])
            )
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
                        _json_dumps(sorted(set(fields))),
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
        now = _utc_now()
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
                    _json_dumps(applicability or json.loads(row["applicability_json"])),
                    now,
                    experience_id,
                ),
            )
            review_key = f"review:{current}:{decision}:{now}"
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
        now = _utc_now()
        with self._lock, self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM experiences WHERE experience_id = ?",
                (experience_id,),
            ).fetchone() is None:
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
        if (
            normalized_query
            and self._experience_fts_available
            and len(normalized_query) >= 3
        ):
            joins = (
                "JOIN experiences_fts "
                "ON experiences_fts.experience_id = e.experience_id"
            )
            where.append("experiences_fts MATCH ?")
            params.append(f'"{normalized_query.replace(chr(34), chr(34) * 2)}"')
        elif normalized_query:
            escaped = self._escape_like(normalized_query)
            where.append(
                "(e.title LIKE ? ESCAPE '\\' OR e.root_cause LIKE ? ESCAPE '\\' "
                "OR e.resolution LIKE ? ESCAPE '\\' OR e.verification LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%{escaped}%"] * 4)
        if scope:
            where.append("e.scope = ?")
            params.append(scope)
        params.append(bounded_limit)
        sql = f"""
            SELECT e.* FROM experiences AS e {joins}
            WHERE {' AND '.join(where)}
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
                if scope:
                    fallback_where.append("e.scope = ?")
                    fallback_params.append(scope)
                fallback_params.append(bounded_limit)
                fallback_sql = f"""
                    SELECT e.* FROM experiences AS e
                    WHERE {' AND '.join(fallback_where)}
                    ORDER BY e.success_count DESC, e.failure_count ASC,
                             e.distinct_runs DESC, e.updated_utc DESC
                    LIMIT ?
                """
                with self._connection() as connection:
                    rows = connection.execute(
                        fallback_sql, fallback_params
                    ).fetchall()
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

    def resolve_run_ref(self, run_ref: int | str) -> int:
        if isinstance(run_ref, int):
            return run_ref
        if run_ref.isdigit():
            return int(run_ref)

        candidate = Path(run_ref).expanduser()
        if candidate.exists():
            content_hash = sha256_file(candidate.resolve())
            run_id = self.get_run_id_by_hash(content_hash)
            if run_id is not None:
                return run_id

        with self._connection() as connection:
            matches = connection.execute(
                "SELECT id FROM runs WHERE source_name = ? AND complete = 1 ORDER BY id DESC",
                (run_ref,),
            ).fetchall()
        if len(matches) == 1:
            return int(matches[0]["id"])
        raise RunNotFoundError(str(run_ref))

    def put_run(self, run: NormalizedRun, *, replace_existing: bool = False) -> int:
        self._ensure_tree_root(run)
        existing_id = self.get_run_id_by_hash(run.content_hash)
        if existing_id is not None and not replace_existing:
            existing_run = self.get_run(existing_id)
            run.run_id = existing_run.run_id
            return existing_id

        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if existing_id is not None:
                run_id = existing_id
                connection.execute(
                    """
                    UPDATE runs
                    SET input_profile = ?,
                        source_path = ?,
                        source_name = ?,
                        source_format = ?,
                        generator = ?,
                        generated = ?,
                        generation_time = ?,
                        rpa = ?,
                        schemaversion = ?,
                        statistics_json = ?,
                        node_count = ?,
                        message_count = ?,
                        error_count = ?,
                        complete = 0
                    WHERE id = ?
                    """,
                    (
                        run.metadata.input_profile,
                        run.metadata.source_path,
                        run.metadata.source_name,
                        run.metadata.source_format,
                        run.metadata.generator,
                        run.metadata.generated,
                        run.metadata.generation_time,
                        None if run.metadata.rpa is None else int(run.metadata.rpa),
                        run.metadata.schemaversion,
                        _json_dumps(run.statistics),
                        len(run.nodes),
                        len(run.messages),
                        len(run.errors),
                        run_id,
                    ),
                )
                connection.execute("DELETE FROM messages WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM nodes WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM errors WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM view_cache WHERE run_id = ?", (run_id,))
                connection.execute("DELETE FROM analysis_cache WHERE run_id = ?", (run_id,))
                if self._fts_available:
                    connection.execute(
                        "DELETE FROM messages_fts WHERE run_id = ?",
                        (run_id,),
                    )
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO runs (
                        content_hash,
                        input_profile,
                        source_path,
                        source_name,
                        source_format,
                        generator,
                        generated,
                        generation_time,
                        rpa,
                        schemaversion,
                        statistics_json,
                        node_count,
                        message_count,
                        error_count,
                        complete
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        run.content_hash,
                        run.metadata.input_profile,
                        run.metadata.source_path,
                        run.metadata.source_name,
                        run.metadata.source_format,
                        run.metadata.generator,
                        run.metadata.generated,
                        run.metadata.generation_time,
                        None if run.metadata.rpa is None else int(run.metadata.rpa),
                        run.metadata.schemaversion,
                        _json_dumps(run.statistics),
                        len(run.nodes),
                        len(run.messages),
                        len(run.errors),
                    ),
                )
                run_id = int(cursor.lastrowid)
            self._assign_run_identity(run, run_id)
            node_rows = [
                (
                    run_id,
                    node.id,
                    node.parent_id,
                    node.owner_test_id,
                    node.kind,
                    node.name,
                    node.longname,
                    node.status,
                    node.message,
                    node.keyword_type,
                    node.libname,
                    node.start_time,
                    node.end_time,
                    node.elapsed_ms,
                    _json_dumps(node.tags),
                    node.sequence,
                    _json_dumps(_node_details(node)),
                    _json_dumps(_node_diagnostics(node)),
                    node.ref_uri,
                )
                for node in run.nodes
            ]
            for batch in _batched(node_rows):
                connection.executemany(
                    """
                    INSERT INTO nodes (
                        run_id, node_id, parent_id, owner_test_id, kind, name,
                        longname, status, message, keyword_type, libname,
                        start_time, end_time, elapsed_ms, tags_json,
                        sequence, details_json, diagnostics_json, ref_uri
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
            if self._fts_available:
                fts_rows = [
                        (run_id, message.id, message.message)
                        for message in run.messages
                    ]
                for batch in _batched(fts_rows):
                    connection.executemany(
                        """
                        INSERT INTO messages_fts(run_id, message_id, message)
                        VALUES (?, ?, ?)
                        """,
                        batch,
                    )
            message_rows = [
                    (
                        run_id,
                        message.id,
                        message.owner_test_id,
                        message.parent_id,
                        message.level,
                        message.message,
                        message.timestamp,
                        int(message.html),
                        message.sequence,
                        message.ref_uri,
                    )
                    for message in run.messages
                ]
            for batch in _batched(message_rows):
                connection.executemany(
                    """
                    INSERT INTO messages (
                        run_id,
                        message_id,
                        owner_test_id,
                        node_id,
                        level,
                        message,
                        timestamp,
                        html,
                        sequence,
                        ref_uri
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
            error_rows = [
                (
                    run_id,
                    error.id,
                    error.parent_id,
                    error.level,
                    error.message,
                    error.timestamp,
                    error.sequence,
                    error.ref_uri,
                )
                for error in run.errors
            ]
            for batch in _batched(error_rows):
                connection.executemany(
                    """
                    INSERT INTO errors (
                        run_id, error_id, parent_id, level, message,
                        timestamp, sequence, ref_uri
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
            connection.execute("UPDATE runs SET complete = 1 WHERE id = ?", (run_id,))
        self._remember(run)
        return run_id

    def get_run(self, run_id: int) -> NormalizedRun:
        with self._lock:
            cached = self._cache.get(run_id)
            if cached is not None:
                self._cache.move_to_end(run_id)
                return cached
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE id = ? AND complete = 1",
                (run_id,),
            ).fetchone()
            if row is None:
                raise RunNotFoundError(str(run_id))
            run = self._load_normalized_run(connection, row, run_id)
        run.content_hash = row["content_hash"]
        if not run.metadata.source_name:
            run.metadata.source_name = Path(run.metadata.source_path).name
        self._ensure_tree_root(run)
        self._assign_run_identity(run, run_id)
        self._remember(run)
        return run

    @staticmethod
    def _load_normalized_run(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        run_id: int,
    ) -> NormalizedRun:
        node_rows = connection.execute(
            "SELECT * FROM nodes WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
        message_rows = connection.execute(
            "SELECT * FROM messages WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
        error_rows = connection.execute(
            "SELECT * FROM errors WHERE run_id = ? ORDER BY sequence", (run_id,)
        ).fetchall()
        nodes: list[NodeRecord] = []
        for item in node_rows:
            details = json.loads(item["details_json"] or "{}")
            details.pop("tags", None)
            if "diagnostics_json" in item.keys():
                details.update(json.loads(item["diagnostics_json"] or "{}"))
            nodes.append(
                NodeRecord(
                    id=item["node_id"],
                    parent_id=item["parent_id"],
                    owner_test_id=item["owner_test_id"],
                    kind=item["kind"],
                    name=item["name"],
                    longname=item["longname"],
                    status=item["status"],
                    message=item["message"],
                    keyword_type=item["keyword_type"],
                    libname=item["libname"],
                    start_time=item["start_time"],
                    end_time=item["end_time"],
                    elapsed_ms=item["elapsed_ms"],
                    tags=json.loads(item["tags_json"] or "[]"),
                    sequence=item["sequence"],
                    ref_uri=item["ref_uri"],
                    **details,
                )
            )
        return NormalizedRun(
            run_id=run_id,
            content_hash=row["content_hash"],
            metadata=RunMetadata(
                source_path=row["source_path"],
                source_name=row["source_name"],
                source_format=row["source_format"],
                generator=row["generator"],
                generated=row["generated"],
                generation_time=row["generation_time"],
                rpa=None if row["rpa"] is None else bool(row["rpa"]),
                schemaversion=row["schemaversion"],
                input_profile=row["input_profile"],
            ),
            statistics=json.loads(row["statistics_json"] or "{}"),
            nodes=nodes,
            messages=[
                MessageRecord(
                    id=item["message_id"],
                    parent_id=item["node_id"],
                    owner_test_id=item["owner_test_id"],
                    level=item["level"],
                    message=item["message"],
                    timestamp=item["timestamp"],
                    html=bool(item["html"]),
                    sequence=item["sequence"],
                    ref_uri=item["ref_uri"],
                )
                for item in message_rows
            ],
            errors=[
                ErrorRecord(
                    id=item["error_id"],
                    parent_id=item["parent_id"],
                    level=item["level"],
                    message=item["message"],
                    timestamp=item["timestamp"],
                    sequence=item["sequence"],
                    ref_uri=item["ref_uri"],
                )
                for item in error_rows
            ],
        )

    def get_cached_view(
        self,
        run_id: int,
        view_name: str,
        selector: str | None,
        budget: int,
    ) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM view_cache
                WHERE run_id = ? AND view_name = ? AND selector = ? AND budget = ?
                """,
                (run_id, view_name, selector or "", budget),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        if not isinstance(payload.get("run_id"), int):
            return None
        return payload

    def set_cached_view(
        self,
        run_id: int,
        view_name: str,
        selector: str | None,
        budget: int,
        payload: dict[str, Any],
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO view_cache (
                    run_id, view_name, selector, budget, payload_json
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    view_name,
                    selector or "",
                    budget,
                    _json_dumps(payload),
                ),
            )

    def put_artifact_snapshot(
        self,
        run_id: int,
        path: str,
        captured_utc: str,
        payload: dict[str, Any],
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO artifact_snapshots (
                    run_id, path, captured_utc, payload_json
                ) VALUES (?, ?, ?, ?)
                """,
                (run_id, path, captured_utc, _json_dumps(payload)),
            )

    def get_artifact_snapshots(self, run_id: int) -> dict[str, dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT path, captured_utc, payload_json
                FROM artifact_snapshots
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchall()
        snapshots: dict[str, dict[str, Any]] = {}
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload.setdefault("captured_utc", row["captured_utc"])
            snapshots[row["path"]] = payload
        return snapshots

    def get_analysis_cache(
        self,
        run_id: int,
        cache_key: str,
        analyzer_version: str,
    ) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM analysis_cache
                WHERE run_id = ? AND cache_key = ? AND analyzer_version = ?
                """,
                (run_id, cache_key, analyzer_version),
            ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    def set_analysis_cache(
        self,
        run_id: int,
        cache_key: str,
        analyzer_version: str,
        payload: dict[str, Any],
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO analysis_cache (
                    run_id, cache_key, analyzer_version, payload_json
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    cache_key,
                    analyzer_version,
                    _json_dumps(payload),
                ),
            )

    def search_messages(
        self,
        run_id: int,
        query: str,
        *,
        level: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        if self._fts_available and len(query) >= 3:
            sql = """
                SELECT m.message_id, m.owner_test_id, m.node_id, m.level,
                       m.message, m.timestamp, m.sequence, m.ref_uri
                FROM messages_fts AS f
                JOIN messages AS m
                  ON m.run_id = f.run_id AND m.message_id = f.message_id
                WHERE f.run_id = ? AND f.message MATCH ?
            """
            params: list[Any] = [run_id, f'"{query.replace(chr(34), chr(34) * 2)}"']
            if level:
                sql += " AND m.level = ?"
                params.append(level.upper())
            sql += " ORDER BY m.sequence ASC LIMIT ? OFFSET ?"
            params.extend([limit + 1, offset])
            try:
                with self._connection() as connection:
                    rows = connection.execute(sql, params).fetchall()
                has_more = len(rows) > limit
                return [dict(row) for row in rows[:limit]], has_more
            except sqlite3.OperationalError:
                pass
        sql = """
            SELECT message_id, owner_test_id, node_id, level, message, timestamp, sequence, ref_uri
            FROM messages
            WHERE run_id = ? AND message LIKE ? ESCAPE '\\'
        """
        params: list[Any] = [run_id, f"%{self._escape_like(query)}%"]
        if level:
            sql += " AND level = ?"
            params.append(level.upper())
        sql += " ORDER BY sequence ASC LIMIT ? OFFSET ?"
        params.extend([limit + 1, offset])
        with self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        has_more = len(rows) > limit
        items = [dict(row) for row in rows[:limit]]
        return items, has_more

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _assign_run_identity(self, run: NormalizedRun, run_id: int) -> None:
        run.run_id = run_id
        for node in run.nodes:
            node.ref_uri = self._ref_uri(run_id, node.id)
        for message in run.messages:
            message.ref_uri = self._ref_uri(run_id, message.id)
        for error in run.errors:
            error.ref_uri = self._ref_uri(run_id, error.id)

    @staticmethod
    def _ensure_tree_root(run: NormalizedRun) -> None:
        if any(node.id == "run" for node in run.nodes):
            return
        for node in run.nodes:
            if node.parent_id is None:
                node.parent_id = "run"
        run.nodes.insert(
            0,
            NodeRecord(
                id="run",
                parent_id=None,
                owner_test_id=None,
                kind="RUN",
                name=run.metadata.source_name,
                longname=run.metadata.source_name,
                status=None,
                message=None,
                keyword_type=None,
                libname=None,
                start_time=None,
                end_time=None,
                elapsed_ms=None,
                sequence=0,
            ),
        )

    def _remember(self, run: NormalizedRun) -> None:
        if run.run_id is None:
            return
        with self._lock:
            self._cache[run.run_id] = run
            self._cache.move_to_end(run.run_id)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    @staticmethod
    def _ref_uri(run_id: int, node_id: str) -> str:
        return f"rf://runs/{run_id}/nodes/{node_id}"

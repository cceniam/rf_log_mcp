"""SQLite connection management, schema initialization, and shared helpers."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, TypeVar

from rf_log_mcp.errors import IncompatibleDatabaseError

_T = TypeVar("_T")
WRITE_BATCH_SIZE = 1000


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def batched(values: Iterable[_T], size: int = WRITE_BATCH_SIZE) -> Iterator[list[_T]]:
    batch: list[_T] = []
    for value in values:
        batch.append(value)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class SqliteStorageBase:
    """Base SQLite store owning connections, locks, and schema initialization."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = RLock()
        self._fts_available = False
        self._experience_fts_available = False
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            connection.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.OperationalError:
            pass
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.OperationalError:
                pass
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

                CREATE INDEX IF NOT EXISTS idx_nodes_run_sequence
                ON nodes(run_id, sequence);

                CREATE INDEX IF NOT EXISTS idx_messages_run_sequence
                ON messages(run_id, sequence);
                """
            )
            self._ensure_optional_index(
                connection,
                table="errors",
                required_columns={"run_id", "sequence"},
                sql=(
                    "CREATE INDEX IF NOT EXISTS idx_errors_run_sequence ON errors(run_id, sequence)"
                ),
            )
            self._ensure_optional_index(
                connection,
                table="runs",
                required_columns={"source_name"},
                sql="CREATE INDEX IF NOT EXISTS idx_runs_source_name ON runs(source_name)",
            )
            self._initialize_fts(connection)

    def _initialize_fts(self, connection: sqlite3.Connection) -> None:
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
            fts_count = connection.execute("SELECT count(*) AS count FROM messages_fts").fetchone()[
                "count"
            ]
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
            # Keep the indexed IDs and the backfill in the same write transaction.
            if not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            indexed_ids = {
                row[0] for row in connection.execute("SELECT experience_id FROM experiences_fts")
            }
            if all(
                row[0] in indexed_ids
                for row in connection.execute("SELECT experience_id FROM experiences")
            ):
                return
            rows = connection.execute(
                "SELECT experience_id, title, root_cause, resolution, verification FROM experiences"
            )
            connection.executemany(
                """
                INSERT INTO experiences_fts(
                    experience_id, title, root_cause, resolution, verification
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (row for row in rows if row["experience_id"] not in indexed_ids),
            )
        except sqlite3.OperationalError:
            self._experience_fts_available = False

    @staticmethod
    def _ensure_optional_index(
        connection: sqlite3.Connection,
        *,
        table: str,
        required_columns: set[str],
        sql: str,
    ) -> None:
        columns = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if required_columns.issubset(columns):
            connection.execute(sql)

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
        if not required_tables.issubset(tables) or not required_run_columns.issubset(run_columns):
            raise IncompatibleDatabaseError()

    @staticmethod
    def _escape_like(value: str) -> str:
        return escape_like(value)

"""SQLite-backed storage with normalized, chunk-written run records."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from collections.abc import Iterable, Iterator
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
from rf_log_mcp.errors import RunNotFoundError
from rf_log_mcp.parsers.gating import sha256_file

_T = TypeVar("_T")
_WRITE_BATCH_SIZE = 1000


def _batched(values: Iterable[_T], size: int = _WRITE_BATCH_SIZE) -> Iterator[list[_T]]:
    batch: list[_T] = []
    for value in values:
        batch.append(value)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


class RunStore:
    def __init__(self, db_path: Path, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self.db_path = db_path
        self.cache_size = cache_size
        self._cache: OrderedDict[int, NormalizedRun] = OrderedDict()
        self._lock = RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._migrate_legacy_schema(connection)
            self._migrate_payload_schema(connection)
            self._create_schema(connection)
            self._migrate_normalized_schema(connection)

    @staticmethod
    def _create_schema(connection: sqlite3.Connection) -> None:
        statements = (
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
                statistics_json TEXT NOT NULL,
                node_count INTEGER NOT NULL,
                message_count INTEGER NOT NULL,
                error_count INTEGER NOT NULL,
                complete INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS nodes (
                run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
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
                tags_json TEXT NOT NULL,
                details_json TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, node_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS messages (
                run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                message_id TEXT NOT NULL,
                owner_test_id TEXT,
                node_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT,
                html INTEGER NOT NULL,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, message_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS errors (
                run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                error_id TEXT NOT NULL,
                parent_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                timestamp TEXT,
                sequence INTEGER NOT NULL,
                ref_uri TEXT NOT NULL,
                PRIMARY KEY (run_id, error_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS view_cache (
                run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                view_name TEXT NOT NULL,
                selector TEXT NOT NULL,
                budget INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (run_id, view_name, selector, budget)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_nodes_parent
                ON nodes(run_id, parent_id, sequence)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_nodes_test
                ON nodes(run_id, owner_test_id, sequence)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_messages_parent
                ON messages(run_id, node_id, sequence)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_messages_test
                ON messages(run_id, owner_test_id, sequence)
            """,
        )
        for statement in statements:
            connection.execute(statement)

    def _migrate_legacy_schema(self, connection: sqlite3.Connection) -> None:
        """Upgrade the pre-integer-run-id schema before the v0.2 migration."""
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "runs" not in tables:
            return
        column_names = {column["name"] for column in connection.execute("PRAGMA table_info(runs)")}
        if "id" in column_names and "content_hash" in column_names:
            return

        connection.execute("ALTER TABLE runs RENAME TO runs_pre_integer")
        connection.execute(
            """
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content_hash TEXT NOT NULL UNIQUE,
                input_profile TEXT NOT NULL,
                source_path TEXT NOT NULL,
                source_name TEXT NOT NULL,
                source_format TEXT NOT NULL,
                generator TEXT NOT NULL,
                generated TEXT,
                schemaversion INTEGER,
                payload_json TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO runs (
                content_hash, input_profile, source_path, source_name, source_format,
                generator, generated, schemaversion, payload_json
            )
            SELECT
                run_id, input_profile, source_path, source_path,
                CASE WHEN lower(source_path) LIKE '%.json' OR lower(input_profile) LIKE '%json%'
                     THEN 'json' ELSE 'xml' END,
                generator, generated, schemaversion, payload_json
            FROM runs_pre_integer;
            """
        )
        connection.execute("DROP TABLE runs_pre_integer")
        for table in ("tests", "messages", "view_cache"):
            connection.execute(f"DROP TABLE IF EXISTS {table}")

    def _migrate_payload_schema(self, connection: sqlite3.Connection) -> None:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "runs_payload_v1" in tables:
            # An older migration committed its schema rename before row conversion.
            # Restore the preserved payload table and discard partial normalized rows.
            for table in ("view_cache", "errors", "messages", "nodes", "runs"):
                connection.execute(f"DROP TABLE IF EXISTS {table}")
            connection.execute("ALTER TABLE runs_payload_v1 RENAME TO runs")
            tables = {"runs"}
        if "runs" not in tables:
            return
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(runs)")}
        if "payload_json" not in columns:
            return

        connection.execute("ALTER TABLE runs RENAME TO runs_payload_v1")
        for table in ("tests", "messages", "view_cache"):
            connection.execute(f"DROP TABLE IF EXISTS {table}")
        self._create_schema(connection)
        legacy_rows = connection.execute(
            "SELECT id, content_hash, payload_json FROM runs_payload_v1 ORDER BY id"
        )
        for row in legacy_rows:
            run = NormalizedRun.from_dict(json.loads(row["payload_json"]))
            run.content_hash = row["content_hash"]
            self._insert_run(connection, run, int(row["id"]))
        connection.execute("DROP TABLE runs_payload_v1")

    @staticmethod
    def _migrate_normalized_schema(connection: sqlite3.Connection) -> None:
        """Add columns introduced after the normalized schema was first created."""
        message_columns = {row["name"] for row in connection.execute("PRAGMA table_info(messages)")}
        if "html" not in message_columns:
            connection.execute("ALTER TABLE messages ADD COLUMN html INTEGER NOT NULL DEFAULT 0")

    def get_run_id_by_hash(self, content_hash: str) -> int | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT id FROM runs WHERE content_hash = ? AND complete = 1 LIMIT 1",
                (content_hash,),
            ).fetchone()
        return int(row["id"]) if row is not None else None

    def resolve_run_ref(self, run_ref: int | str) -> int:
        if isinstance(run_ref, int):
            return run_ref
        if run_ref.isdigit():
            return int(run_ref)
        candidate = Path(run_ref).expanduser()
        if candidate.exists():
            run_id = self.get_run_id_by_hash(sha256_file(candidate.resolve()))
            if run_id is not None:
                return run_id
        with self._connect() as connection:
            matches = connection.execute(
                "SELECT id FROM runs WHERE source_name = ? AND complete = 1 ORDER BY id DESC",
                (run_ref,),
            ).fetchall()
        if len(matches) == 1:
            return int(matches[0]["id"])
        raise RunNotFoundError(str(run_ref))

    def put_run(self, run: NormalizedRun, *, replace_existing: bool = False) -> int:
        existing_id = self.get_run_id_by_hash(run.content_hash)
        if existing_id is not None and not replace_existing:
            run.run_id = existing_id
            return existing_id
        with self._lock, self._connect() as connection:
            if existing_id is not None:
                run_id = existing_id
                connection.execute("DELETE FROM runs WHERE id = ?", (run_id,))
            else:
                row = connection.execute(
                    "SELECT COALESCE(MAX(id), 0) + 1 AS id FROM runs"
                ).fetchone()
                run_id = int(row["id"])
            self._insert_run(connection, run, run_id)
        self._remember(run)
        return run_id

    def _insert_run(self, connection: sqlite3.Connection, run: NormalizedRun, run_id: int) -> None:
        self._ensure_tree_root(run)
        self._assign_run_identity(run, run_id)
        connection.execute(
            """
            INSERT INTO runs (
                id, content_hash, input_profile, source_path, source_name, source_format,
                generator, generated, generation_time, rpa, schemaversion, statistics_json,
                node_count, message_count, error_count, complete
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                run_id,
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
                json.dumps(run.statistics, ensure_ascii=False),
                len(run.nodes),
                len(run.messages),
                len(run.errors),
            ),
        )
        node_rows = (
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
                json.dumps(node.tags, ensure_ascii=False),
                json.dumps(self._node_details(node), ensure_ascii=False),
                node.sequence,
                node.ref_uri,
            )
            for node in run.nodes
        )
        for batch in _batched(node_rows):
            connection.executemany(
                """
                INSERT INTO nodes (
                    run_id, node_id, parent_id, owner_test_id, kind, name, longname,
                    status, message, keyword_type, libname, start_time, end_time, elapsed_ms,
                    tags_json, details_json, sequence, ref_uri
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
        message_rows = (
            (
                run_id,
                item.id,
                item.owner_test_id,
                item.parent_id,
                item.level,
                item.message,
                item.timestamp,
                int(item.html),
                item.sequence,
                item.ref_uri,
            )
            for item in run.messages
        )
        for batch in _batched(message_rows):
            connection.executemany(
                """
                INSERT INTO messages (
                    run_id, message_id, owner_test_id, node_id, level, message,
                    timestamp, html, sequence, ref_uri
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
        error_rows = (
            (
                run_id,
                item.id,
                item.parent_id,
                item.level,
                item.message,
                item.timestamp,
                item.sequence,
                item.ref_uri,
            )
            for item in run.errors
        )
        for batch in _batched(error_rows):
            connection.executemany(
                """
                INSERT INTO errors (
                    run_id, error_id, parent_id, level, message, timestamp, sequence, ref_uri
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )

    def get_run(self, run_id: int) -> NormalizedRun:
        with self._lock:
            cached = self._cache.get(run_id)
            if cached is not None:
                self._cache.move_to_end(run_id)
                return cached
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM runs WHERE id = ? AND complete = 1", (run_id,)
            ).fetchone()
            if row is None:
                raise RunNotFoundError(str(run_id))
            node_rows = connection.execute(
                "SELECT * FROM nodes WHERE run_id = ? ORDER BY sequence", (run_id,)
            ).fetchall()
            message_rows = connection.execute(
                "SELECT * FROM messages WHERE run_id = ? ORDER BY sequence", (run_id,)
            ).fetchall()
            error_rows = connection.execute(
                "SELECT * FROM errors WHERE run_id = ? ORDER BY sequence", (run_id,)
            ).fetchall()
        nodes = []
        for item in node_rows:
            details = json.loads(item["details_json"])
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
                    tags=json.loads(item["tags_json"]),
                    sequence=item["sequence"],
                    ref_uri=item["ref_uri"],
                    **details,
                )
            )
        run = NormalizedRun(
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
            statistics=json.loads(row["statistics_json"]),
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
        self._remember(run)
        return run

    def get_cached_view(
        self, run_id: int, view_name: str, selector: str | None, budget: int
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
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
        return payload if isinstance(payload.get("run_id"), int) else None

    def set_cached_view(
        self,
        run_id: int,
        view_name: str,
        selector: str | None,
        budget: int,
        payload: dict[str, Any],
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO view_cache (
                    run_id, view_name, selector, budget, payload_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    view_name,
                    selector or "",
                    budget,
                    json.dumps(payload, ensure_ascii=False),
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
        with self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [dict(row) for row in rows[:limit]], len(rows) > limit

    @staticmethod
    def _node_details(node: NodeRecord) -> dict[str, Any]:
        return {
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

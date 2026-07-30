"""SQLite-backed storage with a small in-memory LRU cache."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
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
from rf_log_mcp.errors import IncompatibleDatabaseError, RunNotFoundError
from rf_log_mcp.parsers.gating import sha256_file

_T = TypeVar("_T")
_WRITE_BATCH_SIZE = 1000


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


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
                    run_id INTEGER NOT NULL,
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
                    run_id INTEGER NOT NULL,
                    view_name TEXT NOT NULL,
                    selector TEXT NOT NULL,
                    budget INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, view_name, selector, budget)
                );

                CREATE TABLE IF NOT EXISTS artifact_snapshots (
                    run_id INTEGER NOT NULL,
                    path TEXT NOT NULL,
                    captured_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, path)
                );

                CREATE TABLE IF NOT EXISTS analysis_cache (
                    run_id INTEGER NOT NULL,
                    cache_key TEXT NOT NULL,
                    analyzer_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, cache_key, analyzer_version)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_run_level_sequence
                ON messages(run_id, level, sequence);

                CREATE INDEX IF NOT EXISTS idx_nodes_run_parent_sequence
                ON nodes(run_id, parent_id, sequence);

                CREATE INDEX IF NOT EXISTS idx_nodes_run_test_sequence
                ON nodes(run_id, owner_test_id, sequence);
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

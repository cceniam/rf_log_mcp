"""SQLite-backed storage with a small in-memory LRU cache."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from pathlib import Path
from typing import Any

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
from rf_log_mcp.storage.cache_repo import CacheRepositoryMixin
from rf_log_mcp.storage.connection import batched, json_dumps
from rf_log_mcp.storage.experience_repo import ExperienceRepositoryMixin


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


class RunStore(CacheRepositoryMixin, ExperienceRepositoryMixin):
    """Normalized Robot run repository composed with cache and experience repos."""

    def __init__(self, db_path: Path, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self.cache_size = cache_size
        self._cache: OrderedDict[int, NormalizedRun] = OrderedDict()
        super().__init__(db_path)

    def close(self) -> None:
        with self._lock:
            self._cache.clear()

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
                connection.execute("PRAGMA quick_check").fetchone()[0] if check_integrity else None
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
        existing_complete_id: int | None = None
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing_row = connection.execute(
                "SELECT id, complete FROM runs WHERE content_hash = ? LIMIT 1",
                (run.content_hash,),
            ).fetchone()
            if (
                existing_row is not None
                and int(existing_row["complete"]) == 1
                and not replace_existing
            ):
                existing_complete_id = int(existing_row["id"])
            else:
                if existing_row is not None:
                    run_id = int(existing_row["id"])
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
                            json_dumps(run.statistics),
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
                            json_dumps(run.statistics),
                            len(run.nodes),
                            len(run.messages),
                            len(run.errors),
                        ),
                    )
                    run_id = int(cursor.lastrowid)
                self._assign_run_identity(run, run_id)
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
                        json_dumps(node.tags),
                        node.sequence,
                        json_dumps(_node_details(node)),
                        json_dumps(_node_diagnostics(node)),
                        node.ref_uri,
                    )
                    for node in run.nodes
                )
                for batch in batched(node_rows):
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
                    fts_rows = ((run_id, message.id, message.message) for message in run.messages)
                    for batch in batched(fts_rows):
                        connection.executemany(
                            """
                            INSERT INTO messages_fts(run_id, message_id, message)
                            VALUES (?, ?, ?)
                            """,
                            batch,
                        )
                message_rows = (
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
                )
                for batch in batched(message_rows):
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
                error_rows = (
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
                )
                for batch in batched(error_rows):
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
        if existing_complete_id is not None:
            existing_run = self.get_run(existing_complete_id)
            run.run_id = existing_run.run_id
            return existing_complete_id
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
        params = [run_id, f"%{self._escape_like(query)}%"]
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

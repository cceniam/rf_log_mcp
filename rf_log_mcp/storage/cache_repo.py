"""View cache, derived analysis cache, and artifact snapshot persistence."""

from __future__ import annotations

import json
from typing import Any

from rf_log_mcp.storage.connection import SqliteStorageBase, json_dumps


class CacheRepositoryMixin(SqliteStorageBase):
    """Persistence helpers for view_cache, analysis_cache, and artifact_snapshots."""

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
                    json_dumps(payload),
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
                (run_id, path, captured_utc, json_dumps(payload)),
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
                    json_dumps(payload),
                ),
            )

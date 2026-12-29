"""Emby library snapshot and gap-tracking repositories."""

from __future__ import annotations

import threading
from typing import Any

from app.db.connection import Database, row_to_dict, rows_to_dicts, utc_now_iso


class EmbyRepo:
    """Store and query synchronized Emby series and episodes."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._cache_lock = threading.Lock()
        self._episodes_cache: (
            tuple[dict[str, dict[tuple[int, int], dict[str, Any]]], dict[int, dict[tuple[int, int], dict[str, Any]]]]
            | None
        ) = None

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._episodes_cache = None

    def _sync_series_rows(
        self,
        conn: Any,
        series_rows: list[dict[str, Any]],
        new_sids: set[str],
        now: str,
    ) -> None:
        existing_sids = {str(r["emby_series_id"]) for r in conn.execute("SELECT emby_series_id FROM emby_library").fetchall()}
        removed_sids = list(existing_sids - new_sids)
        for idx in range(0, len(removed_sids), 400):
            chunk = removed_sids[idx : idx + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM emby_library WHERE emby_series_id IN ({ph})", chunk)
        if not series_rows:
            return
        conn.executemany(
            """
            INSERT INTO emby_library(
                emby_series_id, tmdb_id, title, original_title, year,
                library_name, library_code, category, status, path,
                episode_count, last_synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(emby_series_id) DO UPDATE SET
                tmdb_id = excluded.tmdb_id,
                title = excluded.title,
                original_title = excluded.original_title,
                year = excluded.year,
                library_name = excluded.library_name,
                library_code = excluded.library_code,
                category = excluded.category,
                status = excluded.status,
                path = excluded.path,
                episode_count = excluded.episode_count,
                last_synced_at = excluded.last_synced_at
            """,
            [
                (
                    str(s["emby_series_id"]),
                    s.get("tmdb_id"),
                    s.get("title", ""),
                    s.get("original_title", ""),
                    s.get("year"),
                    s.get("library_name", ""),
                    s.get("library_code", ""),
                    s.get("category", "tv"),
                    s.get("status", ""),
                    s.get("path", ""),
                    int(s.get("episode_count", 0) or 0),
                    now,
                )
                for s in series_rows
            ],
        )

    def _sync_episode_rows(
        self,
        conn: Any,
        ep_by_sid: dict[str, list[tuple[str, int, int, str, int, int, str]]],
        new_sids: set[str],
    ) -> None:
        existing_ep_by_sid: dict[str, set[tuple[str, int, int, str, int, int, str]]] = {}
        for r in conn.execute(
            "SELECT emby_series_id, season, episode, resolution, is_hdr, is_hfr, path FROM emby_episodes"
        ).fetchall():
            sid = str(r["emby_series_id"])
            existing_ep_by_sid.setdefault(sid, set()).add(
                (sid, int(r["season"]), int(r["episode"]), str(r["resolution"]), int(r["is_hdr"]), int(r["is_hfr"]), str(r["path"]))
            )

        changed_sids: list[str] = []
        to_insert: list[tuple[str, int, int, str, int, int, str]] = []
        for sid in new_sids:
            dedup_new = list({(t[1], t[2]): t for t in ep_by_sid.get(sid, [])}.values())
            if set(dedup_new) != existing_ep_by_sid.get(sid, set()):
                changed_sids.append(sid)
                to_insert.extend(dedup_new)

        for idx in range(0, len(changed_sids), 400):
            chunk = changed_sids[idx : idx + 400]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"DELETE FROM emby_episodes WHERE emby_series_id IN ({ph})", chunk)
        if to_insert:
            conn.executemany(
                """
                INSERT OR REPLACE INTO emby_episodes(
                    emby_series_id, season, episode, resolution, is_hdr, is_hfr, path
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )

    def replace_snapshot(self, series_rows: list[dict[str, Any]], episode_rows: list[dict[str, Any]]) -> dict[str, int]:
        now = utc_now_iso()
        ep_by_sid: dict[str, list[tuple[str, int, int, str, int, int, str]]] = {}
        for ep in episode_rows:
            sid = str(ep["emby_series_id"])
            ep_by_sid.setdefault(sid, []).append(
                (
                    sid,
                    int(ep["season"]),
                    int(ep["episode"]),
                    ep.get("resolution", ""),
                    int(bool(ep.get("is_hdr", False))),
                    int(bool(ep.get("is_hfr", False))),
                    ep.get("path", ""),
                )
            )
        new_sids = {str(s["emby_series_id"]) for s in series_rows}

        with self.db.transaction() as conn:
            self._sync_series_rows(conn, series_rows, new_sids, now)
            self._sync_episode_rows(conn, ep_by_sid, new_sids)
        self._invalidate_cache()
        return {"series_count": len(series_rows), "episode_count": len(episode_rows)}

    def list_series(self, *, library_codes: list[str] | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if library_codes:
            ph = ",".join("?" for _ in library_codes)
            clauses.append(f"library_code IN ({ph})")
            params.extend(library_codes)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.transaction() as conn:
            return rows_to_dicts(conn.execute(f"SELECT * FROM emby_library {where} ORDER BY title ASC", params).fetchall())

    def get_series_by_tmdb(self, tmdb_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(
                conn.execute(
                    "SELECT * FROM emby_library WHERE tmdb_id = ? LIMIT 1",
                    (int(tmdb_id),),
                ).fetchone()
            )

    def get_all_episodes_map(
        self,
    ) -> tuple[dict[str, dict[tuple[int, int], dict[str, Any]]], dict[int, dict[tuple[int, int], dict[str, Any]]]]:
        with self._cache_lock:
            cached = self._episodes_cache
        if cached is None:
            with self.db.transaction() as conn:
                rows = conn.execute(
                    """
                    SELECT e.emby_series_id, e.season, e.episode, e.resolution, e.is_hdr, e.is_hfr, e.path, l.tmdb_id
                    FROM emby_episodes e
                    JOIN emby_library l ON l.emby_series_id = e.emby_series_id
                    """
                ).fetchall()
            by_sid: dict[str, dict[tuple[int, int], dict[str, Any]]] = {}
            by_tmdb: dict[int, dict[tuple[int, int], dict[str, Any]]] = {}
            for r in rows:
                key = (int(r[1]), int(r[2]))
                sid = str(r[0])
                ep_info = {
                    "season": key[0],
                    "episode": key[1],
                    "resolution": r[3] or "",
                    "is_hdr": bool(r[4]),
                    "is_hfr": bool(r[5]),
                    "path": r[6] or "",
                }
                by_sid.setdefault(sid, {})[key] = ep_info
                tid = r[7]
                if tid is not None:
                    cur = by_tmdb.setdefault(int(tid), {}).get(key)
                    if cur is None or _ep_rank(ep_info) > _ep_rank(cur):
                        by_tmdb[int(tid)][key] = ep_info
            cached = (by_sid, by_tmdb)
            with self._cache_lock:
                self._episodes_cache = cached
        c_sid, c_tmdb = cached
        return (
            {k: dict(v) for k, v in c_sid.items()},
            {k: dict(v) for k, v in c_tmdb.items()},
        )

    def delete_series(self, emby_series_id: str) -> bool:
        sid = str(emby_series_id or "").strip()
        if not sid:
            return False
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM emby_episodes WHERE emby_series_id = ?", (sid,))
            cur = conn.execute("DELETE FROM emby_library WHERE emby_series_id = ?", (sid,))
            deleted = cur.rowcount > 0
        if deleted:
            self._invalidate_cache()
        return deleted

    def library_counts(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return rows_to_dicts(
                conn.execute(
                    """
                    SELECT library_code, library_name, category,
                           COUNT(*) AS series_count,
                           SUM(CASE WHEN status = 'Continuing' THEN 1 ELSE 0 END) AS continuing_count
                    FROM emby_library
                    GROUP BY library_code, library_name, category
                    ORDER BY series_count DESC
                    """
                ).fetchall()
            )


def _ep_rank(ep: dict[str, Any]) -> tuple[int, int, int]:
    res = {"2160p": 3, "1080p": 2, "720p": 1}.get(ep.get("resolution", ""), 0)
    return (res, 1 if ep.get("is_hdr") else 0, 1 if ep.get("is_hfr") else 0)


class GapIgnoresRepo:
    """Persist ignored gap shows or episodes."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return rows_to_dicts(conn.execute("SELECT * FROM gap_ignores ORDER BY id DESC").fetchall())

    def ignore(
        self,
        *,
        show_key: str,
        tmdb_id: int | None = None,
        emby_series_id: str = "",
        title: str = "",
        season: int = 0,
        episode: int = 0,
        reason: str = "",
    ) -> dict[str, Any]:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO gap_ignores(show_key, tmdb_id, emby_series_id, title, season, episode, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(show_key, season, episode) DO UPDATE SET
                    tmdb_id = COALESCE(excluded.tmdb_id, gap_ignores.tmdb_id),
                    emby_series_id = COALESCE(NULLIF(excluded.emby_series_id, ''), gap_ignores.emby_series_id),
                    title = COALESCE(NULLIF(excluded.title, ''), gap_ignores.title),
                    reason = excluded.reason
                """,
                (show_key, tmdb_id, emby_series_id, title, int(season), int(episode), reason, utc_now_iso()),
            )
            row = row_to_dict(
                conn.execute(
                    "SELECT * FROM gap_ignores WHERE show_key = ? AND season = ? AND episode = ?",
                    (show_key, int(season), int(episode)),
                ).fetchone()
            )
        return row or {}

    def unignore(self, ignore_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM gap_ignores WHERE id = ?", (ignore_id,))
            return cur.rowcount > 0


class GapScanRecordsRepo:
    """Persist per-TMDB gap scan states so ended complete shows are skipped."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get_all_map(self) -> dict[int, dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = rows_to_dicts(conn.execute("SELECT * FROM gap_scan_records").fetchall())
        return {int(r["tmdb_id"]): r for r in rows if r.get("tmdb_id") is not None}

    def upsert(self, record: dict[str, Any]) -> None:
        self.upsert_many([record])

    def upsert_many(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        now = utc_now_iso()
        params = [
            (
                int(r["tmdb_id"]),
                str(r.get("title") or ""),
                str(r.get("state") or "ongoing"),
                1 if r.get("is_ended") else 0,
                int(r.get("aired_count") or 0),
                int(r.get("emby_count") or 0),
                int(r.get("emby_max_season") or 0),
                int(r.get("missing_count") or 0),
                str(r.get("scanned_at") or now),
                str(r.get("completed_at") or ""),
            )
            for r in records
        ]
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO gap_scan_records(
                    tmdb_id, title, state, is_ended, aired_count, emby_count,
                    emby_max_season, missing_count, scanned_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tmdb_id) DO UPDATE SET
                    title = COALESCE(NULLIF(excluded.title, ''), gap_scan_records.title),
                    state = excluded.state,
                    is_ended = excluded.is_ended,
                    aired_count = excluded.aired_count,
                    emby_count = excluded.emby_count,
                    emby_max_season = excluded.emby_max_season,
                    missing_count = excluded.missing_count,
                    scanned_at = excluded.scanned_at,
                    completed_at = CASE
                        WHEN excluded.state = 'completed' THEN COALESCE(NULLIF(gap_scan_records.completed_at, ''), excluded.completed_at)
                        ELSE ''
                    END
                """,
                params,
            )

    def delete(self, tmdb_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM gap_scan_records WHERE tmdb_id = ?", (int(tmdb_id),))
            return cur.rowcount > 0

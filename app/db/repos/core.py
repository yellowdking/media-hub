"""Core application settings, TMDB catalog/mappings, identification, and alert repositories."""

from __future__ import annotations

import json
import threading
from typing import Any

from app.db.connection import Database, row_to_dict, rows_to_dicts, utc_now_iso


class SettingsRepo:
    """Read and write JSON configuration blobs in app_settings."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.Lock()
        self._json_cache: dict[str, str | None] = {}

    def get(self, key: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            hit = key in self._json_cache
            raw = self._json_cache.get(key)
        if not hit:
            with self.db.transaction() as conn:
                row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
            raw = str(row["value_json"]) if row is not None else None
            with self._lock:
                self._json_cache[key] = raw
        if raw is None:
            return dict(default or {})
        return json.loads(raw)

    def set(self, key: str, value: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        serialized = json.dumps(value, ensure_ascii=False)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, serialized, now),
            )
        with self._lock:
            self._json_cache[key] = serialized
        return value

    def patch(self, key: str, updates: dict[str, Any]) -> dict[str, Any]:
        cur = self.get(key)
        cur.update(updates)
        return self.set(key, cur)


class TmdbCatalogRepo:
    """Cache TMDB show/movie metadata, posters, genres, and aired episodes."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["aliases"] = json.loads(r.get("aliases_json") or "[]")
        r["genres"] = json.loads(r.get("genres_json") or "[]")
        r["seasons_meta"] = json.loads(r.get("seasons_json") or "{}")
        r["aired_episodes"] = json.loads(r.get("aired_episodes_json") or "[]")
        r["is_ended"] = bool(r.get("is_ended"))
        return r

    def get(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(
                conn.execute(
                    "SELECT * FROM tmdb_catalog WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (int(tmdb_id), tmdb_kind),
                ).fetchone()
            )
        return self._hydrate(row) if row else None

    def upsert(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        tid = int(data["tmdb_id"])
        tkind = str(data.get("tmdb_kind") or "tv")
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tmdb_catalog(
                    tmdb_id, tmdb_kind, category, title, original_title, aliases_json, year,
                    poster_path, overview, status, is_ended, genres_json, number_of_seasons,
                    seasons_json, aired_episodes_json, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tmdb_id, tmdb_kind) DO UPDATE SET
                    category = excluded.category,
                    title = COALESCE(NULLIF(excluded.title, ''), tmdb_catalog.title),
                    original_title = COALESCE(NULLIF(excluded.original_title, ''), tmdb_catalog.original_title),
                    aliases_json = excluded.aliases_json,
                    year = COALESCE(excluded.year, tmdb_catalog.year),
                    poster_path = COALESCE(NULLIF(excluded.poster_path, ''), tmdb_catalog.poster_path),
                    overview = COALESCE(NULLIF(excluded.overview, ''), tmdb_catalog.overview),
                    status = COALESCE(NULLIF(excluded.status, ''), tmdb_catalog.status),
                    is_ended = excluded.is_ended,
                    genres_json = excluded.genres_json,
                    number_of_seasons = CASE WHEN excluded.number_of_seasons > 0 THEN excluded.number_of_seasons ELSE tmdb_catalog.number_of_seasons END,
                    seasons_json = CASE WHEN excluded.seasons_json != '{}' THEN excluded.seasons_json ELSE tmdb_catalog.seasons_json END,
                    aired_episodes_json = CASE WHEN excluded.aired_episodes_json != '[]' THEN excluded.aired_episodes_json ELSE tmdb_catalog.aired_episodes_json END,
                    fetched_at = excluded.fetched_at
                """,
                (
                    tid,
                    tkind,
                    data.get("category", "tv"),
                    data.get("title", ""),
                    data.get("original_title", ""),
                    json.dumps(data.get("aliases") or [], ensure_ascii=False),
                    data.get("year"),
                    data.get("poster_path", ""),
                    data.get("overview", ""),
                    data.get("status", ""),
                    int(bool(data.get("is_ended", False))),
                    json.dumps(data.get("genres") or [], ensure_ascii=False),
                    int(data.get("number_of_seasons", 0) or 0),
                    json.dumps(data.get("seasons_meta") or {}, ensure_ascii=False),
                    json.dumps(data.get("aired_episodes") or [], ensure_ascii=False),
                    now,
                ),
            )
        return self.get(tid, tkind)  # type: ignore[return-value]

    def list_all(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = rows_to_dicts(conn.execute("SELECT * FROM tmdb_catalog").fetchall())
        return [self._hydrate(r) for r in rows]


class TmdbMappingsRepo:
    """Persist manual and auto-learned normalized-title -> TMDB ID mappings."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return rows_to_dicts(conn.execute("SELECT * FROM tmdb_mappings ORDER BY updated_at DESC, id DESC").fetchall())

    def list_map(self) -> dict[str, dict[str, Any]]:
        return {r["norm_key"]: r for r in self.list() if r.get("norm_key")}

    def upsert(
        self,
        *,
        norm_key: str,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        category: str = "tv",
        tmdb_name: str = "",
        title_cn: str = "",
        title_en: str = "",
        source: str = "manual",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tmdb_mappings(
                    norm_key, title_cn, title_en, tmdb_id, tmdb_kind, category, tmdb_name,
                    source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(norm_key) DO UPDATE SET
                    title_cn = COALESCE(NULLIF(excluded.title_cn, ''), tmdb_mappings.title_cn),
                    title_en = COALESCE(NULLIF(excluded.title_en, ''), tmdb_mappings.title_en),
                    tmdb_id = excluded.tmdb_id,
                    tmdb_kind = excluded.tmdb_kind,
                    category = excluded.category,
                    tmdb_name = COALESCE(NULLIF(excluded.tmdb_name, ''), tmdb_mappings.tmdb_name),
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (norm_key, title_cn, title_en, int(tmdb_id), tmdb_kind, category, tmdb_name, source, now, now),
            )
            row = row_to_dict(conn.execute("SELECT * FROM tmdb_mappings WHERE norm_key = ?", (norm_key,)).fetchone())
        return row or {}

    def delete(self, mapping_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM tmdb_mappings WHERE id = ?", (mapping_id,))
            return cur.rowcount > 0

    def delete_by_norm_keys(self, norm_keys: list[str]) -> int:
        keys = [k.strip() for k in norm_keys if k and k.strip()]
        if not keys:
            return 0
        placeholders = ",".join("?" for _ in keys)
        with self.db.transaction() as conn:
            cur = conn.execute(f"DELETE FROM tmdb_mappings WHERE norm_key IN ({placeholders})", keys)
            return cur.rowcount


class PendingIdentRepo:
    """Queue of torrents/items held paused awaiting one-time manual TMDB binding."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["candidates"] = json.loads(r.get("candidates_json") or "[]")
        return r

    def list(self, status: str = "pending") -> list[dict[str, Any]]:
        sql = "SELECT * FROM pending_identifications"
        params: list[Any] = []
        if status and status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC, id DESC"
        with self.db.transaction() as conn:
            rows = rows_to_dicts(conn.execute(sql, params).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, ident_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(conn.execute("SELECT * FROM pending_identifications WHERE id = ?", (ident_id,)).fetchone())
        return self._hydrate(row) if row else None

    def upsert_pending(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        norm_key = data["norm_key"]
        t_hash = (data.get("torrent_hash") or "").strip()
        cands_json = json.dumps(data.get("candidates") or [], ensure_ascii=False)
        with self.db.transaction() as conn:
            existing = None
            if t_hash:
                existing = conn.execute(
                    "SELECT * FROM pending_identifications WHERE LOWER(torrent_hash) = LOWER(?) AND status = 'pending' LIMIT 1",
                    (t_hash,),
                ).fetchone()
            if existing is None and norm_key:
                existing = conn.execute(
                    "SELECT * FROM pending_identifications WHERE norm_key = ? AND status = 'pending' LIMIT 1",
                    (norm_key,),
                ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE pending_identifications
                    SET torrent_hash = COALESCE(NULLIF(?, ''), torrent_hash),
                        qb_client = COALESCE(NULLIF(?, ''), qb_client),
                        download_id = COALESCE(?, download_id),
                        raw_title = ?,
                        title_guess = COALESCE(NULLIF(?, ''), title_guess),
                        title_en = COALESCE(NULLIF(?, ''), title_en),
                        year = COALESCE(?, year),
                        category = ?,
                        candidates_json = ?,
                        reason = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        t_hash,
                        data.get("qb_client", ""),
                        data.get("download_id"),
                        data["raw_title"],
                        data.get("title_guess", ""),
                        data.get("title_en", ""),
                        data.get("year"),
                        data.get("category", existing["category"]),
                        cands_json,
                        data.get("reason", ""),
                        now,
                        existing["id"],
                    ),
                )
                ident_id = int(existing["id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO pending_identifications(
                        norm_key, torrent_hash, qb_client, download_id, raw_title,
                        title_guess, title_en, year, category, candidates_json,
                        reason, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        norm_key,
                        t_hash,
                        data.get("qb_client", ""),
                        data.get("download_id"),
                        data["raw_title"],
                        data.get("title_guess", ""),
                        data.get("title_en", ""),
                        data.get("year"),
                        data.get("category", "tv"),
                        cands_json,
                        data.get("reason", ""),
                        now,
                        now,
                    ),
                )
                ident_id = int(cur.lastrowid)
        return self.get(ident_id)  # type: ignore[return-value]

    def resolve(self, ident_id: int | None, norm_key: str, tmdb_id: int) -> list[dict[str, Any]]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if ident_id is not None:
                rows = rows_to_dicts(
                    conn.execute(
                        "SELECT * FROM pending_identifications WHERE (id = ? OR norm_key = ?) AND status = 'pending'",
                        (ident_id, norm_key),
                    ).fetchall()
                )
                conn.execute(
                    """
                    UPDATE pending_identifications
                    SET status = 'resolved', resolved_tmdb_id = ?, updated_at = ?
                    WHERE (id = ? OR norm_key = ?) AND status = 'pending'
                    """,
                    (int(tmdb_id), now, ident_id, norm_key),
                )
            else:
                rows = rows_to_dicts(
                    conn.execute(
                        "SELECT * FROM pending_identifications WHERE norm_key = ? AND status = 'pending'",
                        (norm_key,),
                    ).fetchall()
                )
                conn.execute(
                    """
                    UPDATE pending_identifications
                    SET status = 'resolved', resolved_tmdb_id = ?, updated_at = ?
                    WHERE norm_key = ? AND status = 'pending'
                    """,
                    (int(tmdb_id), now, norm_key),
                )
        return [self._hydrate(r) for r in rows]

    def dismiss(self, ident_id: int) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE pending_identifications SET status = 'dismissed', updated_at = ? WHERE id = ?",
                (utc_now_iso(), ident_id),
            )

    def dismiss_by_hash(self, torrent_hash: str) -> int:
        if not torrent_hash:
            return 0
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE pending_identifications SET status = 'dismissed', updated_at = ? WHERE LOWER(torrent_hash) = LOWER(?) AND status = 'pending'",
                (utc_now_iso(), torrent_hash),
            )
            return cur.rowcount

    def dismiss_by_category(self, category: str) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE pending_identifications SET status = 'dismissed', updated_at = ? WHERE category = ? AND status = 'pending'",
                (utc_now_iso(), category),
            )
            return cur.rowcount

    def dismiss_by_client(self, qb_client: str) -> int:
        if not qb_client:
            return 0
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE pending_identifications SET status = 'dismissed', updated_at = ? WHERE qb_client = ? AND status = 'pending'",
                (utc_now_iso(), qb_client),
            )
            return cur.rowcount

    def is_hash_held(self, torrent_hash: str) -> bool:
        if not torrent_hash:
            return False
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM pending_identifications WHERE LOWER(torrent_hash) = LOWER(?) AND status = 'pending' LIMIT 1",
                (torrent_hash,),
            ).fetchone()
        return row is not None

    def is_hash_dismissed(self, torrent_hash: str) -> bool:
        if not torrent_hash:
            return False
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM pending_identifications WHERE LOWER(torrent_hash) = LOWER(?) AND status = 'dismissed' LIMIT 1",
                (torrent_hash,),
            ).fetchone()
        return row is not None


class LowRatingAlertsRepo:
    """Repository for low-rating show alerts awaiting user drop/keep confirmation."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self, status: str = "pending") -> list[dict[str, Any]]:
        sql = "SELECT * FROM low_rating_alerts"
        params: list[Any] = []
        if status and status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC, id DESC"
        with self.db.transaction() as conn:
            return rows_to_dicts(conn.execute(sql, params).fetchall())

    def get(self, alert_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(
                conn.execute("SELECT * FROM low_rating_alerts WHERE id = ?", (int(alert_id),)).fetchone()
            )

    def get_by_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(
                conn.execute(
                    "SELECT * FROM low_rating_alerts WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (int(tmdb_id), tmdb_kind),
                ).fetchone()
            )

    def upsert_pending(self, data: dict[str, Any]) -> dict[str, Any] | None:
        now = utc_now_iso()
        tid = int(data["tmdb_id"])
        tkind = str(data.get("tmdb_kind") or "tv")
        with self.db.transaction() as conn:
            existing = row_to_dict(
                conn.execute(
                    "SELECT * FROM low_rating_alerts WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (tid, tkind),
                ).fetchone()
            )
            if existing is not None:
                if existing["status"] in ("kept", "dropped"):
                    return existing
                conn.execute(
                    """
                    UPDATE low_rating_alerts
                    SET title = ?,
                        douban_id = COALESCE(NULLIF(?, ''), douban_id),
                        douban_rating = ?,
                        douban_rating_count = ?,
                        min_rating = ?,
                        emby_path = COALESCE(NULLIF(?, ''), emby_path),
                        cloud_path = COALESCE(NULLIF(?, ''), cloud_path),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        str(data.get("title") or existing["title"]),
                        str(data.get("douban_id") or ""),
                        round(float(data.get("douban_rating") or 0.0), 1),
                        int(data.get("douban_rating_count") or 0),
                        round(float(data.get("min_rating") or 6.5), 1),
                        str(data.get("emby_path") or ""),
                        str(data.get("cloud_path") or ""),
                        now,
                        int(existing["id"]),
                    ),
                )
                aid = int(existing["id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO low_rating_alerts(
                        tmdb_id, tmdb_kind, title, douban_id, douban_rating,
                        douban_rating_count, min_rating, emby_path, cloud_path,
                        status, last_error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?)
                    """,
                    (
                        tid,
                        tkind,
                        str(data.get("title") or f"TMDB {tid}"),
                        str(data.get("douban_id") or ""),
                        round(float(data.get("douban_rating") or 0.0), 1),
                        int(data.get("douban_rating_count") or 0),
                        round(float(data.get("min_rating") or 6.5), 1),
                        str(data.get("emby_path") or ""),
                        str(data.get("cloud_path") or ""),
                        now,
                        now,
                    ),
                )
                aid = int(cur.lastrowid)
        return self.get(aid)

    def mark_status(
        self,
        alert_id: int,
        status: str,
        *,
        cloud_path: str | None = None,
        last_error: str = "",
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if cloud_path is not None:
                conn.execute(
                    "UPDATE low_rating_alerts SET status = ?, cloud_path = ?, last_error = ?, updated_at = ? WHERE id = ?",
                    (status, cloud_path, last_error[:300], now, int(alert_id)),
                )
            else:
                conn.execute(
                    "UPDATE low_rating_alerts SET status = ?, last_error = ?, updated_at = ? WHERE id = ?",
                    (status, last_error[:300], now, int(alert_id)),
                )
        return self.get(alert_id)

    def delete_pending_by_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM low_rating_alerts WHERE tmdb_id = ? AND tmdb_kind = ? AND status = 'pending'",
                (int(tmdb_id), tmdb_kind),
            )

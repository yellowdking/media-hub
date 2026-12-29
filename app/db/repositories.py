"""Clean SQLite repositories for media-hub."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.db.connection import Database, utc_now_iso


def _rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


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

    def set_many(self, values: dict[str, dict[str, Any]]) -> None:
        if not values:
            return
        now = utc_now_iso()
        serialized_map = {k: json.dumps(v, ensure_ascii=False) for k, v in values.items()}
        with self.db.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                [(k, s, now) for k, s in serialized_map.items()],
            )
        with self._lock:
            for k, s in serialized_map.items():
                self._json_cache[k] = s

    def patch(self, key: str, updates: dict[str, Any]) -> dict[str, Any]:
        cur = self.get(key)
        cur.update(updates)
        return self.set(key, cur)


class FeedsRepo:
    """Manage PT RSS feeds and cached site favicon paths."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["enabled"] = bool(r.get("enabled", 1))
        r["use_proxy"] = bool(r.get("use_proxy", 0))
        r["for_chase"] = bool(r.get("for_chase", 1))
        r["for_backfill"] = bool(r.get("for_backfill", r.get("for_chase", 1)))
        return r

    def list(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rss_feeds"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(conn.execute(sql).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, feed_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(conn.execute("SELECT * FROM rss_feeds WHERE id = ?", (feed_id,)).fetchone())
        return self._hydrate(row) if row else None

    def create(
        self,
        *,
        name: str,
        url: str,
        site_origin: str = "",
        icon_path: str = "",
        enabled: bool = True,
        interval_seconds: int = 600,
        use_proxy: bool = False,
        for_chase: bool = True,
        for_backfill: bool | None = None,
        site_cookie: str = "",
    ) -> dict[str, Any]:
        if interval_seconds < 300:
            raise ValueError("RSS 刷新间隔不能低于 300 秒")
        eff_backfill = for_chase if for_backfill is None else bool(for_backfill)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO rss_feeds(
                    name, url, site_origin, icon_path, enabled, interval_seconds, use_proxy, for_chase, for_backfill, site_cookie, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    url,
                    site_origin,
                    icon_path,
                    int(enabled),
                    interval_seconds,
                    int(use_proxy),
                    int(for_chase),
                    int(eff_backfill),
                    (site_cookie or "").strip().removeprefix("Cookie:").removeprefix("cookie:").replace("\r", "").replace("\n", "").strip(),
                    now,
                ),
            )
            fid = int(cur.lastrowid)
        return self.get(fid)  # type: ignore[return-value]

    def update(self, feed_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        if "interval_seconds" in fields and int(fields["interval_seconds"]) < 300:
            raise ValueError("RSS 刷新间隔不能低于 300 秒")
        allowed = {
            "name",
            "url",
            "site_origin",
            "icon_path",
            "enabled",
            "interval_seconds",
            "use_proxy",
            "for_chase",
            "for_backfill",
            "site_cookie",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "url" in updates and not str(updates["url"]).strip():
            updates.pop("url")
        if "site_cookie" in updates:
            sc = str(updates["site_cookie"] or "").strip()
            if sc.lower().startswith("cookie:"):
                sc = sc[7:].strip()
            updates["site_cookie"] = sc.replace("\r", "").replace("\n", "").strip()
        if not updates:
            return self.get(feed_id)
        for bk in ("enabled", "use_proxy", "for_chase", "for_backfill"):
            if bk in updates:
                updates[bk] = int(bool(updates[bk]))
        sets = ", ".join(f"{k} = ?" for k in updates)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE rss_feeds SET {sets} WHERE id = ?", [*updates.values(), feed_id])
        return self.get(feed_id)

    def delete(self, feed_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM rss_feeds WHERE id = ?", (feed_id,))
            if cur.rowcount > 0:
                rules = _rows_to_dicts(conn.execute("SELECT id, feed_ids_json, baseline_feeds_json FROM rss_rules").fetchall())
                for rule in rules:
                    fids = [int(x) for x in json.loads(rule.get("feed_ids_json") or "[]") if int(x) != int(feed_id)]
                    bfids = [int(x) for x in json.loads(rule.get("baseline_feeds_json") or "[]") if int(x) != int(feed_id)]
                    conn.execute(
                        "UPDATE rss_rules SET feed_ids_json = ?, baseline_feeds_json = ? WHERE id = ?",
                        (json.dumps(fids), json.dumps(bfids), int(rule["id"])),
                    )
            return cur.rowcount > 0

    def record_fetch(self, feed_id: int, status: str, error: str = "", item_count: int = 0) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE rss_feeds
                SET last_fetched_at = ?, last_status = ?, last_error = ?, last_item_count = ?
                WHERE id = ?
                """,
                (utc_now_iso(), status, error, item_count, feed_id),
            )


class RssRulesRepo:
    """Manage qBittorrent-compatible RSS auto-download rules and deduplicated push ledger."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _clean_ids(raw: Any) -> list[int]:
        out: list[int] = []
        for x in raw or []:
            try:
                val = int(x)
                if val > 0 and val not in out:
                    out.append(val)
            except (TypeError, ValueError):
                continue
        return out

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["feed_ids"] = self._clean_ids(json.loads(r.get("feed_ids_json") or "[]"))
        r["baseline_feeds"] = self._clean_ids(json.loads(r.get("baseline_feeds_json") or "[]"))
        r["enabled"] = bool(r.get("enabled", 1))
        r["use_regex"] = bool(r.get("use_regex", 0))
        r["add_paused"] = bool(r.get("add_paused", 0))
        r["skip_existing"] = bool(r.get("skip_existing", 1))
        r["min_size_gb"] = float(r.get("min_size_gb") or 0.0)
        r["max_size_gb"] = float(r.get("max_size_gb") or 0.0)
        r["pushed_count"] = int(r.get("pushed_count") or 0)
        r["dry_run_count"] = int(r.get("dry_run_count") or 0)
        return r

    def list(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        where = " WHERE r.enabled = 1" if enabled_only else ""
        sql = f"""
            SELECT r.*,
                   COALESCE(SUM(CASE WHEN h.status = 'pushed' THEN 1 ELSE 0 END), 0) AS pushed_count,
                   COALESCE(SUM(CASE WHEN h.status = 'dry_run' THEN 1 ELSE 0 END), 0) AS dry_run_count
            FROM rss_rules r
            LEFT JOIN rss_rule_history h ON h.rule_id = r.id
            {where}
            GROUP BY r.id
            ORDER BY r.id ASC
        """
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(conn.execute(sql).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(
                conn.execute(
                    """
                    SELECT r.*,
                           COALESCE(SUM(CASE WHEN h.status = 'pushed' THEN 1 ELSE 0 END), 0) AS pushed_count,
                           COALESCE(SUM(CASE WHEN h.status = 'dry_run' THEN 1 ELSE 0 END), 0) AS dry_run_count
                    FROM rss_rules r
                    LEFT JOIN rss_rule_history h ON h.rule_id = r.id
                    WHERE r.id = ?
                    GROUP BY r.id
                    """,
                    (int(rule_id),),
                ).fetchone()
            )
        return self._hydrate(row) if row else None

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        feed_ids = self._clean_ids(data.get("feed_ids"))
        baseline_feeds = self._clean_ids(data.get("baseline_feeds"))
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO rss_rules(
                    name, enabled, feed_ids_json, must_contain, must_not_contain, use_regex,
                    min_size_gb, max_size_gb, qb_client, category, save_path, add_paused,
                    skip_existing, baseline_feeds_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data["name"]).strip(),
                    int(bool(data.get("enabled", True))),
                    json.dumps(feed_ids),
                    str(data.get("must_contain") or ""),
                    str(data.get("must_not_contain") or ""),
                    int(bool(data.get("use_regex", False))),
                    float(data.get("min_size_gb") or 0.0),
                    float(data.get("max_size_gb") or 0.0),
                    str(data.get("qb_client") or "").strip(),
                    str(data.get("category") or "").strip(),
                    str(data.get("save_path") or "").strip(),
                    int(bool(data.get("add_paused", False))),
                    int(bool(data.get("skip_existing", True))),
                    json.dumps(baseline_feeds),
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        return self.get(rid)  # type: ignore[return-value]

    def update(self, rule_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed_map = {
            "name": lambda v: str(v).strip(),
            "enabled": lambda v: int(bool(v)),
            "feed_ids": lambda v: json.dumps(self._clean_ids(v)),
            "must_contain": lambda v: str(v or ""),
            "must_not_contain": lambda v: str(v or ""),
            "use_regex": lambda v: int(bool(v)),
            "min_size_gb": lambda v: float(v or 0.0),
            "max_size_gb": lambda v: float(v or 0.0),
            "qb_client": lambda v: str(v or "").strip(),
            "category": lambda v: str(v or "").strip(),
            "save_path": lambda v: str(v or "").strip(),
            "add_paused": lambda v: int(bool(v)),
            "skip_existing": lambda v: int(bool(v)),
            "baseline_feeds": lambda v: json.dumps(self._clean_ids(v)),
            "last_matched_at": lambda v: str(v or ""),
        }
        col_alias = {"feed_ids": "feed_ids_json", "baseline_feeds": "baseline_feeds_json"}
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k in allowed_map and v is not None:
                updates[col_alias.get(k, k)] = allowed_map[k](v)
        if not updates:
            return self.get(rule_id)
        updates["updated_at"] = utc_now_iso()
        sets = ", ".join(f"{k} = ?" for k in updates)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE rss_rules SET {sets} WHERE id = ?", [*updates.values(), int(rule_id)])
        return self.get(rule_id)

    def delete(self, rule_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM rss_rules WHERE id = ?", (int(rule_id),))
            return cur.rowcount > 0

    def get_history_by_guids(self, rule_id: int, guid_keys: list[str]) -> dict[str, dict[str, Any]]:
        keys = [k for k in guid_keys if k]
        if not keys:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self.db.transaction() as conn:
            for idx in range(0, len(keys), 400):
                chunk = keys[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                rows = _rows_to_dicts(
                    conn.execute(
                        f"SELECT * FROM rss_rule_history WHERE rule_id = ? AND guid_key IN ({ph})",
                        (int(rule_id), *chunk),
                    ).fetchall()
                )
                for r in rows:
                    out[str(r["guid_key"])] = r
        return out

    def mark_baseline(self, rule_id: int, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = utc_now_iso()
        added = 0
        with self.db.transaction() as conn:
            for it in items:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO rss_rule_history(
                        rule_id, feed_id, guid_key, torrent_hash, raw_title, enclosure_bytes,
                        qb_client, category, save_path, status, retry_count, error_msg, created_at, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, '', '', '', 'baseline', 0, '', ?, ?)
                    """,
                    (
                        int(rule_id),
                        int(it["feed_id"]),
                        it["guid_key"],
                        it["raw_title"],
                        int(it.get("enclosure_bytes") or 0),
                        now,
                        now,
                    ),
                )
                added += max(cur.rowcount, 0)
        return added

    def upsert_history(
        self,
        *,
        rule_id: int,
        feed_id: int,
        guid_key: str,
        torrent_hash: str = "",
        raw_title: str,
        enclosure_bytes: int = 0,
        qb_client: str = "",
        category: str = "",
        save_path: str = "",
        status: str,
        error_msg: str = "",
        retry_delta: int | None = None,
    ) -> None:
        now = utc_now_iso()
        inc_retry = int(retry_delta) if retry_delta is not None else (1 if status == "failed" else 0)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO rss_rule_history(
                    rule_id, feed_id, guid_key, torrent_hash, raw_title, enclosure_bytes,
                    qb_client, category, save_path, status, retry_count, error_msg, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_id, guid_key) DO UPDATE SET
                    torrent_hash = COALESCE(NULLIF(excluded.torrent_hash, ''), rss_rule_history.torrent_hash),
                    qb_client = excluded.qb_client,
                    category = excluded.category,
                    save_path = excluded.save_path,
                    status = excluded.status,
                    retry_count = rss_rule_history.retry_count + ?,
                    error_msg = excluded.error_msg,
                    updated_at = excluded.updated_at
                """,
                (
                    int(rule_id),
                    int(feed_id),
                    guid_key,
                    torrent_hash,
                    raw_title,
                    int(enclosure_bytes or 0),
                    qb_client,
                    category,
                    save_path,
                    status,
                    inc_retry,
                    error_msg,
                    now,
                    now,
                    inc_retry,
                ),
            )

    def has_pushed(self, *, guid_key: str = "", raw_title: str = "", include_dry_run: bool = False) -> bool:
        gk = (guid_key or "").strip()
        rt = (raw_title or "").strip()
        clauses: list[str] = []
        params: list[Any] = []
        if gk:
            clauses.append("guid_key = ?")
            params.append(gk)
        if rt:
            clauses.append("raw_title = ?")
            params.append(rt)
        if not clauses:
            return False
        statuses = ("pushed", "dry_run") if include_dry_run else ("pushed",)
        st_ph = ",".join("?" for _ in statuses)
        where_match = " OR ".join(clauses)
        with self.db.transaction() as conn:
            row = conn.execute(
                f"SELECT 1 FROM rss_rule_history WHERE status IN ({st_ph}) AND ({where_match}) LIMIT 1",
                (*statuses, *params),
            ).fetchone()
            return row is not None

    def has_client_hash(self, qb_client: str, torrent_hash: str) -> bool:
        th = (torrent_hash or "").strip().lower()
        cn = (qb_client or "").strip()
        if not th or not cn:
            return False
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM rss_rule_history
                WHERE qb_client = ? AND LOWER(torrent_hash) = ? AND status IN ('pushed', 'skipped_dup')
                LIMIT 1
                """,
                (cn, th),
            ).fetchone()
            return row is not None

    def list_pushed_hashes(self, qb_client: str | None = None) -> set[str]:
        clauses = ["torrent_hash != ''", "status IN ('pushed', 'skipped_dup')"]
        params: list[Any] = []
        if qb_client:
            clauses.append("qb_client = ?")
            params.append(qb_client.strip())
        where = " WHERE " + " AND ".join(clauses)
        with self.db.transaction() as conn:
            rows = conn.execute(f"SELECT DISTINCT LOWER(torrent_hash) AS th FROM rss_rule_history {where}", params).fetchall()
        return {str(r["th"]) for r in rows if r["th"]}

    def find_history_by_hash(self, torrent_hash: str) -> dict[str, Any] | None:
        h = (torrent_hash or "").strip().lower()
        if not h:
            return None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM rss_rule_history WHERE LOWER(torrent_hash) = ? ORDER BY id DESC LIMIT 1",
                (h,),
            ).fetchone()
        return _row_to_dict(row)

    def list_history(
        self,
        *,
        rule_id: int | None = None,
        status: str | None = None,
        exhausted_only: bool = False,
        max_retries: int = 3,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = ["h.status != 'baseline'"]
        params: list[Any] = []
        if rule_id is not None:
            clauses.append("h.rule_id = ?")
            params.append(int(rule_id))
        if status and status != "all":
            if status == "exhausted":
                clauses.append("h.status = 'failed' AND h.retry_count >= ?")
                params.append(int(max_retries))
            else:
                clauses.append("h.status = ?")
                params.append(str(status))
        if exhausted_only:
            clauses.append("h.status = 'failed' AND h.retry_count >= ?")
            params.append(int(max_retries))
        where = " WHERE " + " AND ".join(clauses)
        params.extend([int(limit), max(0, int(offset))])
        with self.db.transaction() as conn:
            return _rows_to_dicts(
                conn.execute(
                    f"""
                    SELECT h.*, r.name AS rule_name, f.name AS feed_name
                    FROM rss_rule_history h
                    LEFT JOIN rss_rules r ON r.id = h.rule_id
                    LEFT JOIN rss_feeds f ON f.id = h.feed_id
                    {where}
                    ORDER BY h.updated_at DESC, h.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    params,
                ).fetchall()
            )

    def count_history(
        self,
        *,
        rule_id: int | None = None,
        status: str | None = None,
        exhausted_only: bool = False,
        max_retries: int = 3,
    ) -> int:
        clauses = ["h.status != 'baseline'"]
        params: list[Any] = []
        if rule_id is not None:
            clauses.append("h.rule_id = ?")
            params.append(int(rule_id))
        if status and status != "all":
            if status == "exhausted":
                clauses.append("h.status = 'failed' AND h.retry_count >= ?")
                params.append(int(max_retries))
            else:
                clauses.append("h.status = ?")
                params.append(str(status))
        if exhausted_only:
            clauses.append("h.status = 'failed' AND h.retry_count >= ?")
            params.append(int(max_retries))
        where = " WHERE " + " AND ".join(clauses)
        with self.db.transaction() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM rss_rule_history h {where}", params).fetchone()
        return int(row["cnt"]) if row else 0

    def reset_failed_history(self, history_id: int) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE rss_rule_history
                SET retry_count = 0, error_msg = '', updated_at = ?
                WHERE id = ? AND status = 'failed'
                """,
                (now, int(history_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM rss_rule_history WHERE id = ?", (int(history_id),)).fetchone()
        return _row_to_dict(row)

    def prune_history(self, *, days: int = 90, keep_per_rule: int = 2000) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
        keep_n = max(1, int(keep_per_rule))
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                DELETE FROM rss_rule_history
                WHERE updated_at < ?
                  AND guid_key NOT IN (SELECT guid_key FROM rss_items)
                  AND id NOT IN (
                      SELECT id FROM (
                          SELECT id, ROW_NUMBER() OVER (PARTITION BY rule_id ORDER BY updated_at DESC, id DESC) AS rn
                          FROM rss_rule_history
                      ) WHERE rn <= ?
                  )
                """,
                (cutoff, keep_n),
            )
            return cur.rowcount


class RssItemsRepo:
    """Cache latest RSS items and their bound TMDB IDs."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def upsert_items(
        self,
        feed_id: int,
        feed_name: str,
        entries: list[dict[str, Any]],
        *,
        keep_per_feed: int = 300,
    ) -> int:
        if not entries:
            return 0
        now = utc_now_iso()
        with self.db.transaction() as conn:
            for e in entries:
                raw_seeders = e.get("seeders", -1)
                seeders_val = int(raw_seeders) if raw_seeders is not None else -1
                conn.execute(
                    """
                    INSERT INTO rss_items(
                        guid_key, feed_id, feed_name, raw_title, rss_category, pub_date,
                        download_url, enclosure_bytes, seeders, parsed_json, tmdb_id, tmdb_kind, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guid_key) DO UPDATE SET
                        feed_name = excluded.feed_name,
                        raw_title = excluded.raw_title,
                        rss_category = excluded.rss_category,
                        pub_date = excluded.pub_date,
                        download_url = excluded.download_url,
                        enclosure_bytes = excluded.enclosure_bytes,
                        seeders = CASE WHEN excluded.seeders >= 0 THEN excluded.seeders ELSE rss_items.seeders END,
                        parsed_json = excluded.parsed_json,
                        tmdb_id = COALESCE(excluded.tmdb_id, rss_items.tmdb_id),
                        tmdb_kind = COALESCE(NULLIF(excluded.tmdb_kind, ''), rss_items.tmdb_kind),
                        fetched_at = excluded.fetched_at
                    """,
                    (
                        e["guid_key"],
                        feed_id,
                        feed_name,
                        e["raw_title"],
                        e.get("rss_category", ""),
                        e.get("pub_date", ""),
                        e.get("download_url", ""),
                        int(e.get("enclosure_bytes", 0) or 0),
                        seeders_val,
                        json.dumps(e.get("parsed") or {}, ensure_ascii=False),
                        e.get("tmdb_id"),
                        e.get("tmdb_kind", ""),
                        now,
                    ),
                )
            conn.execute(
                """
                DELETE FROM rss_items
                WHERE feed_id = ?
                  AND guid_key NOT IN (
                      SELECT guid_key FROM rss_items
                      WHERE feed_id = ?
                      ORDER BY fetched_at DESC, rowid DESC
                      LIMIT ?
                  )
                """,
                (feed_id, feed_id, keep_per_feed),
            )
        return len(entries)

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["parsed"] = json.loads(r.get("parsed_json") or "{}")
        return r

    def list(self, *, feed_ids: list[int] | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if feed_ids:
            placeholders = ",".join("?" for _ in feed_ids)
            clauses.append(f"feed_id IN ({placeholders})")
            params.extend(feed_ids)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    f"SELECT * FROM rss_items {where} ORDER BY fetched_at DESC, rowid DESC LIMIT ?",
                    params,
                ).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def list_unresolved(self, *, feed_ids: list[int] | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        clauses = ["tmdb_id IS NULL"]
        params: list[Any] = []
        if feed_ids:
            placeholders = ",".join("?" for _ in feed_ids)
            clauses.append(f"feed_id IN ({placeholders})")
            params.extend(feed_ids)
        where = " WHERE " + " AND ".join(clauses)
        params.append(limit)
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    f"SELECT * FROM rss_items {where} ORDER BY fetched_at DESC, rowid DESC LIMIT ?",
                    params,
                ).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def get(self, guid_key: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(conn.execute("SELECT * FROM rss_items WHERE guid_key = ?", (guid_key,)).fetchone())
        return self._hydrate(row) if row else None

    def get_tmdb_by_guid_keys(self, guid_keys: list[str]) -> dict[str, tuple[int, str]]:
        keys = [k for k in guid_keys if k]
        if not keys:
            return {}
        out: dict[str, tuple[int, str]] = {}
        with self.db.transaction() as conn:
            for idx in range(0, len(keys), 400):
                chunk = keys[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT guid_key, tmdb_id, tmdb_kind FROM rss_items WHERE tmdb_id IS NOT NULL AND guid_key IN ({ph})",
                    chunk,
                ).fetchall()
                for r in rows:
                    out[str(r["guid_key"])] = (int(r["tmdb_id"]), str(r["tmdb_kind"] or "tv"))
        return out

    def list_titles_for_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> list[str]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT raw_title FROM rss_items WHERE tmdb_id = ? AND tmdb_kind = ?",
                (int(tmdb_id), tmdb_kind),
            ).fetchall()
        return [str(r["raw_title"]) for r in rows if r["raw_title"]]

    def list_for_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    "SELECT * FROM rss_items WHERE tmdb_id = ? AND tmdb_kind = ? ORDER BY fetched_at DESC, rowid DESC",
                    (int(tmdb_id), tmdb_kind),
                ).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def bind_tmdb_for_guid_keys(self, guid_keys: list[str], tmdb_id: int, tmdb_kind: str) -> int:
        if not guid_keys:
            return 0
        placeholders = ",".join("?" for _ in guid_keys)
        with self.db.transaction() as conn:
            cur = conn.execute(
                f"UPDATE rss_items SET tmdb_id = ?, tmdb_kind = ? WHERE guid_key IN ({placeholders})",
                (int(tmdb_id), tmdb_kind, *guid_keys),
            )
            return cur.rowcount

    def rebind_tmdb(self, old_tmdb_id: int, old_kind: str, new_tmdb_id: int, new_kind: str) -> int:
        with self.db.transaction() as conn:
            cur = conn.execute(
                "UPDATE rss_items SET tmdb_id = ?, tmdb_kind = ? WHERE tmdb_id = ? AND tmdb_kind = ?",
                (int(new_tmdb_id), new_kind, int(old_tmdb_id), old_kind),
            )
            return cur.rowcount

    def delete_by_guid_keys(self, guid_keys: list[str]) -> int:
        if not guid_keys:
            return 0
        placeholders = ",".join("?" for _ in guid_keys)
        with self.db.transaction() as conn:
            cur = conn.execute(f"DELETE FROM rss_items WHERE guid_key IN ({placeholders})", tuple(guid_keys))
            return cur.rowcount

    def prune_old(self, *, days: int = 30, keep_per_feed: int = 200) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat(timespec="seconds")
        keep_n = max(1, int(keep_per_feed))
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                DELETE FROM rss_items
                WHERE fetched_at < ?
                  AND guid_key NOT IN (
                      SELECT guid_key FROM (
                          SELECT guid_key, ROW_NUMBER() OVER (PARTITION BY feed_id ORDER BY fetched_at DESC, rowid DESC) AS rn
                          FROM rss_items
                      ) WHERE rn <= ?
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM subscriptions s
                      WHERE s.status = 'active'
                        AND s.tmdb_id = rss_items.tmdb_id
                        AND s.tmdb_kind = rss_items.tmdb_kind
                  )
                """,
                (cutoff, keep_n),
            )
            return cur.rowcount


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
            row = _row_to_dict(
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
            rows = _rows_to_dicts(conn.execute("SELECT * FROM tmdb_catalog").fetchall())
        return [self._hydrate(r) for r in rows]


class TmdbMappingsRepo:
    """Persist manual and auto-learned normalized-title -> TMDB ID mappings."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute("SELECT * FROM tmdb_mappings ORDER BY updated_at DESC, id DESC").fetchall())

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
            row = _row_to_dict(conn.execute("SELECT * FROM tmdb_mappings WHERE norm_key = ?", (norm_key,)).fetchone())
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


class SubscriptionsRepo:
    """Manage poster-wall subscriptions pinned to chosen specs."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["target_hfr"] = bool(r.get("target_hfr"))
        r["sdr_fallback"] = bool(r.get("sdr_fallback"))
        r["allow_dv"] = bool(r.get("allow_dv"))
        r["only_new"] = bool(r.get("only_new"))
        r["anchor_season"] = int(r.get("anchor_season") or 0)
        r["anchor_episode"] = int(r.get("anchor_episode") or 0)
        raw_excl = r.get("exclude_tags_json")
        if isinstance(raw_excl, str) and raw_excl.strip():
            try:
                parsed = json.loads(raw_excl)
                r["exclude_tags"] = (
                    [str(x).upper() for x in parsed if str(x).strip()]
                    if isinstance(parsed, list)
                    else ([] if r["allow_dv"] else ["DV"])
                )
            except Exception:
                r["exclude_tags"] = [] if r["allow_dv"] else ["DV"]
        elif isinstance(r.get("exclude_tags"), list):
            r["exclude_tags"] = [str(x).upper() for x in r["exclude_tags"] if str(x).strip()]
        else:
            r["exclude_tags"] = [] if r["allow_dv"] else ["DV"]
        return r

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM subscriptions"
        params: list[Any] = []
        if status and status != "all":
            sql += " WHERE status = ?"
            params.append(status)
        sql += " ORDER BY updated_at DESC, id DESC"
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(conn.execute(sql, params).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(
                conn.execute(
                    "SELECT * FROM subscriptions WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (int(tmdb_id), tmdb_kind),
                ).fetchone()
            )
        return self._hydrate(row) if row else None

    def upsert(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        tid = int(data["tmdb_id"])
        tkind = str(data.get("tmdb_kind") or "tv")
        existing = self.get(tid, tkind)
        only_new_val = (
            int(bool(data["only_new"]))
            if "only_new" in data and data["only_new"] is not None
            else (int(bool(existing["only_new"])) if existing else 0)
        )
        anchor_s = (
            int(data["anchor_season"] or 0)
            if "anchor_season" in data and data["anchor_season"] is not None
            else (int(existing.get("anchor_season") or 0) if existing else 0)
        )
        anchor_e = (
            int(data["anchor_episode"] or 0)
            if "anchor_episode" in data and data["anchor_episode"] is not None
            else (int(existing.get("anchor_episode") or 0) if existing else 0)
        )
        if "exclude_tags" in data and data["exclude_tags"] is not None:
            excl_list = []
            for tag in data["exclude_tags"]:
                norm_tag = str(tag or "").strip().upper()
                if norm_tag and norm_tag not in excl_list:
                    excl_list.append(norm_tag)
            allow_dv_val = int("DV" not in excl_list)
            excl_json = json.dumps(excl_list, ensure_ascii=False)
        elif "allow_dv" in data:
            allow_dv_val = int(bool(data["allow_dv"]))
            excl_json = json.dumps([] if allow_dv_val else ["DV"], ensure_ascii=False)
        elif existing:
            allow_dv_val = int(bool(existing.get("allow_dv", False)))
            excl_json = json.dumps(existing.get("exclude_tags", ([] if allow_dv_val else ["DV"])), ensure_ascii=False)
        else:
            allow_dv_val = 0
            excl_json = json.dumps(["DV"], ensure_ascii=False)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions(
                    tmdb_id, tmdb_kind, category, title, poster_path, target_spec_key,
                    target_resolution, target_dr, target_hfr, target_platform,
                    sdr_fallback, allow_dv, exclude_tags_json, only_new, anchor_season, anchor_episode,
                    status, source, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tmdb_id, tmdb_kind) DO UPDATE SET
                    category = excluded.category,
                    title = COALESCE(NULLIF(excluded.title, ''), subscriptions.title),
                    poster_path = COALESCE(NULLIF(excluded.poster_path, ''), subscriptions.poster_path),
                    target_spec_key = excluded.target_spec_key,
                    target_resolution = excluded.target_resolution,
                    target_dr = excluded.target_dr,
                    target_hfr = excluded.target_hfr,
                    target_platform = excluded.target_platform,
                    sdr_fallback = excluded.sdr_fallback,
                    allow_dv = excluded.allow_dv,
                    exclude_tags_json = excluded.exclude_tags_json,
                    only_new = excluded.only_new,
                    anchor_season = excluded.anchor_season,
                    anchor_episode = excluded.anchor_episode,
                    status = excluded.status,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    tid,
                    tkind,
                    data.get("category", "tv"),
                    data.get("title", ""),
                    data.get("poster_path", ""),
                    data.get("target_spec_key", ""),
                    data.get("target_resolution", "2160p"),
                    data.get("target_dr", "HDR"),
                    int(bool(data.get("target_hfr", False))),
                    data.get("target_platform", ""),
                    int(bool(data.get("sdr_fallback", True))),
                    allow_dv_val,
                    excl_json,
                    only_new_val,
                    anchor_s,
                    anchor_e,
                    data.get("status", "active"),
                    data.get("source", "manual"),
                    now,
                    now,
                ),
            )
        return self.get(tid, tkind)  # type: ignore[return-value]

    def set_status(self, tmdb_id: int, tmdb_kind: str, status: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE subscriptions SET status = ?, updated_at = ? WHERE tmdb_id = ? AND tmdb_kind = ?",
                (status, utc_now_iso(), int(tmdb_id), tmdb_kind),
            )

    def delete(self, tmdb_id: int, tmdb_kind: str = "tv") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM subscriptions WHERE tmdb_id = ? AND tmdb_kind = ?",
                (int(tmdb_id), tmdb_kind),
            )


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
            rows = _rows_to_dicts(conn.execute(sql, params).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, ident_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(conn.execute("SELECT * FROM pending_identifications WHERE id = ?", (ident_id,)).fetchone())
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
                rows = _rows_to_dicts(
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
                rows = _rows_to_dicts(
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
            return _rows_to_dicts(conn.execute(sql, params).fetchall())

    def get(self, alert_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(
                conn.execute("SELECT * FROM low_rating_alerts WHERE id = ?", (int(alert_id),)).fetchone()
            )

    def get_by_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(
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
            existing = _row_to_dict(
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
        qb_cleanup_status: str | None = None,
        cloud_cleanup_status: str | None = None,
        drop_requested: bool | None = None,
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        sets = ["status = ?", "last_error = ?", "updated_at = ?"]
        params: list[Any] = [status, last_error[:300], now]
        if cloud_path is not None:
            sets.append("cloud_path = ?")
            params.append(cloud_path)
        if qb_cleanup_status is not None:
            sets.append("qb_cleanup_status = ?")
            params.append(str(qb_cleanup_status))
        if cloud_cleanup_status is not None:
            sets.append("cloud_cleanup_status = ?")
            params.append(str(cloud_cleanup_status))
        if drop_requested is not None:
            sets.append("drop_requested = ?")
            params.append(1 if drop_requested else 0)
        params.append(int(alert_id))
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE low_rating_alerts SET {', '.join(sets)} WHERE id = ?",
                params,
            )
        return self.get(alert_id)

    def delete_pending_by_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM low_rating_alerts WHERE tmdb_id = ? AND tmdb_kind = ? AND status = 'pending'",
                (int(tmdb_id), tmdb_kind),
            )


class DownloadsRepo:
    """Persist download pushes, upgrades, and cleanup tracking."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def _hydrate(self, r: dict[str, Any]) -> dict[str, Any]:
        r["episodes"] = json.loads(r.get("episodes_json") or "[]")
        r["is_hdr"] = bool(r.get("is_hdr"))
        r["is_hfr"] = bool(r.get("is_hfr"))
        r["is_upgrade"] = bool(r.get("is_upgrade"))
        return r

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO download_records(
                    tmdb_id, tmdb_kind, title, season, episodes_json, spec_key, match_level,
                    torrent_hash, qb_client, category, save_path, raw_title, site_name,
                    download_url, resolution, is_hdr, is_hfr, platform, per_episode_gb,
                    quality_tier, quality_score, is_upgrade, supersedes_id, status,
                    cleanup_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("tmdb_id"),
                    data.get("tmdb_kind", "tv"),
                    data.get("title", ""),
                    int(data.get("season", 1) or 1),
                    json.dumps(data.get("episodes") or []),
                    data.get("spec_key", ""),
                    int(data.get("match_level", 2) or 2),
                    data.get("torrent_hash", ""),
                    data.get("qb_client", ""),
                    data.get("category", ""),
                    data.get("save_path", ""),
                    data["raw_title"],
                    data.get("site_name", ""),
                    data.get("download_url", ""),
                    data.get("resolution", ""),
                    int(bool(data.get("is_hdr", False))),
                    int(bool(data.get("is_hfr", False))),
                    data.get("platform", ""),
                    float(data.get("per_episode_gb", 0.0) or 0.0),
                    int(data.get("quality_tier", 0) or 0),
                    int(data.get("quality_score", 0) or 0),
                    int(bool(data.get("is_upgrade", False))),
                    data.get("supersedes_id"),
                    data.get("status", "dry_run"),
                    data.get("cleanup_status", "none"),
                    now,
                    now,
                ),
            )
            did = int(cur.lastrowid)
        return self.get(did)  # type: ignore[return-value]

    def get(self, download_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(conn.execute("SELECT * FROM download_records WHERE id = ?", (download_id,)).fetchone())
        return self._hydrate(row) if row else None

    def find_by_hash(self, torrent_hash: str) -> dict[str, Any] | None:
        if not torrent_hash:
            return None
        with self.db.transaction() as conn:
            row = _row_to_dict(
                conn.execute(
                    "SELECT * FROM download_records WHERE LOWER(torrent_hash) = LOWER(?) ORDER BY id DESC LIMIT 1",
                    (torrent_hash,),
                ).fetchone()
            )
        return self._hydrate(row) if row else None

    def list_with_tmdb(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute("SELECT * FROM download_records WHERE tmdb_id IS NOT NULL ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def list_best_by_episode(
        self,
        *,
        include_dry_run: bool = False,
        tmdb_id: int | None = None,
        tmdb_kind: str | None = None,
        exclude_ids: set[int] | None = None,
    ) -> dict[tuple[int, str, int, int], dict[str, Any]]:
        statuses = ("pushed", "completed", "dry_run") if include_dry_run else ("pushed", "completed")
        ph = ",".join("?" for _ in statuses)
        clauses = [f"status IN ({ph})"]
        params: list[Any] = [*statuses]
        if tmdb_id is not None:
            clauses.append("tmdb_id = ?")
            params.append(int(tmdb_id))
            if tmdb_kind:
                clauses.append("tmdb_kind = ?")
                params.append(tmdb_kind)
        else:
            clauses.append("tmdb_id IS NOT NULL")
        if exclude_ids:
            excl_list = sorted(int(x) for x in exclude_ids)
            excl_ph = ",".join("?" for _ in excl_list)
            clauses.append(f"id NOT IN ({excl_ph})")
            params.extend(excl_list)
        where = " AND ".join(clauses)
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    f"SELECT * FROM download_records WHERE {where} ORDER BY id DESC",
                    params,
                ).fetchall()
            )
        best: dict[tuple[int, str, int, int], dict[str, Any]] = {}
        for r in rows:
            self._hydrate(r)
            tid = int(r["tmdb_id"])
            tk = r["tmdb_kind"] or "tv"
            s = int(r.get("season") or 1)
            rank = (
                int(r.get("match_level") or 0),
                int(r.get("quality_tier") or 0),
                int(bool(r.get("is_hfr"))),
                int(r.get("quality_score") or 0),
                float(r.get("per_episode_gb") or 0.0),
            )
            eps = r["episodes"] if r["episodes"] else ([0] if tk == "movie" else [-1])
            for ep in eps:
                k = (tid, tk, s, int(ep))
                cur = best.get(k)
                if cur is None:
                    best[k] = r
                else:
                    cr = (
                        int(cur.get("match_level") or 0),
                        int(cur.get("quality_tier") or 0),
                        int(bool(cur.get("is_hfr"))),
                        int(cur.get("quality_score") or 0),
                        float(cur.get("per_episode_gb") or 0.0),
                    )
                    if rank > cr:
                        best[k] = r
        return best

    def has_title_pushed(self, raw_title: str, *, include_dry_run: bool = False) -> bool:
        statuses = ("pushed", "completed", "cleaned", "dry_run") if include_dry_run else ("pushed", "completed", "cleaned")
        ph = ",".join("?" for _ in statuses)
        with self.db.transaction() as conn:
            row = conn.execute(
                f"SELECT 1 FROM download_records WHERE raw_title = ? AND status IN ({ph}) LIMIT 1",
                (raw_title, *statuses),
            ).fetchone()
        return row is not None

    def has_recent_failed_title(self, raw_title: str, *, within_seconds: float = 86400.0) -> bool:
        """Return True if the latest download record for raw_title failed within within_seconds."""
        clean = (raw_title or "").strip()
        if not clean:
            return False
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT status, updated_at, created_at FROM download_records WHERE raw_title = ? ORDER BY id DESC LIMIT 1",
                (clean,),
            ).fetchone()
        if not row or row["status"] != "failed":
            return False
        raw_ts = str(row["updated_at"] or row["created_at"] or "").strip()
        if not raw_ts:
            return False
        try:
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
        return age < max(60.0, float(within_seconds))

    def count_upgrades_by_tmdb(self) -> dict[tuple[int, str], int]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT tmdb_id, tmdb_kind, COUNT(*) AS cnt
                FROM download_records
                WHERE tmdb_id IS NOT NULL AND is_upgrade = 1 AND status != 'failed'
                GROUP BY tmdb_id, tmdb_kind
                """
            ).fetchall()
        return {(int(r["tmdb_id"]), str(r["tmdb_kind"] or "tv")): int(r["cnt"]) for r in rows}

    def has_download_for_tmdb(self, tmdb_id: int, tmdb_kind: str = "movie") -> bool:
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM download_records WHERE tmdb_id = ? AND tmdb_kind = ? AND status IN ('completed', 'cleaned') LIMIT 1",
                (int(tmdb_id), tmdb_kind),
            ).fetchone()
        return row is not None

    def list_waiting_cleanup(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute("SELECT * FROM download_records WHERE cleanup_status = 'waiting_new_complete' ORDER BY id ASC").fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def find_replacements(self, old_id: int) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute("SELECT * FROM download_records WHERE supersedes_id = ? ORDER BY id DESC", (old_id,)).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def update(self, download_id: int, fields: dict[str, Any]) -> None:
        allowed = {"torrent_hash", "status", "cleanup_status", "save_path", "tmdb_id", "tmdb_kind", "title", "season", "episodes"}
        filtered: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "season":
                filtered["season"] = int(v)
            elif k == "episodes":
                filtered["episodes_json"] = json.dumps([int(x) for x in (v or [])])
            else:
                filtered[k] = v
        if not filtered:
            return
        filtered["updated_at"] = utc_now_iso()
        sets = ", ".join(f"{k} = ?" for k in filtered)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE download_records SET {sets} WHERE id = ?", [*filtered.values(), download_id])

    def mark_completed_by_hashes(self, torrent_hashes: list[str]) -> int:
        keys = list(dict.fromkeys(str(h or "").strip().lower() for h in torrent_hashes if str(h or "").strip()))
        if not keys:
            return 0
        now = utc_now_iso()
        updated = 0
        with self.db.transaction() as conn:
            for idx in range(0, len(keys), 400):
                chunk = keys[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE download_records SET status = 'completed', updated_at = ? "
                    f"WHERE status = 'pushed' AND LOWER(torrent_hash) IN ({ph})",
                    (now, *chunk),
                )
                updated += max(cur.rowcount, 0)
        return updated

    def reconcile_missing_pushed_for_client(
        self,
        qb_client: str,
        live_hashes: set[str],
        *,
        min_age_seconds: float = 600.0,
        emby_eps_by_tmdb: dict[int, dict[tuple[int, int], Any]] | None = None,
    ) -> int:
        cname = (qb_client or "").strip()
        if not cname:
            return 0
        now_dt = datetime.now(timezone.utc)
        now_iso = utc_now_iso()
        norm_live = {str(h or "").strip().lower() for h in live_hashes if str(h or "").strip()}
        updated = 0
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    "SELECT * FROM download_records WHERE status = 'pushed' AND qb_client = ?",
                    (cname,),
                ).fetchall()
            )
            for row in rows:
                t_hash = str(row.get("torrent_hash") or "").strip().lower()
                if t_hash and t_hash in norm_live:
                    continue
                ref_ts = str(row.get("updated_at") or row.get("created_at") or "").strip()
                if ref_ts:
                    try:
                        ref_dt = datetime.fromisoformat(ref_ts.replace("Z", "+00:00"))
                        if ref_dt.tzinfo is None:
                            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
                        if (now_dt - ref_dt).total_seconds() < min_age_seconds:
                            continue
                    except ValueError:
                        pass
                self._hydrate(row)
                tid = row.get("tmdb_id")
                tkind = str(row.get("tmdb_kind") or "tv")
                season = int(row.get("season") or 1)
                pos_eps = [int(e) for e in (row.get("episodes") or []) if int(e) > 0]
                in_emby_all = bool(
                    emby_eps_by_tmdb is not None
                    and tid is not None
                    and tkind == "tv"
                    and pos_eps
                    and all((season, ep) in emby_eps_by_tmdb.get(int(tid), {}) for ep in pos_eps)
                )
                new_status = "completed" if in_emby_all else "cleaned"
                conn.execute(
                    "UPDATE download_records SET status = ?, cleanup_status = 'cleaned', updated_at = ? WHERE id = ?",
                    (new_status, now_iso, int(row["id"])),
                )
                updated += 1
        return updated

    def list_by_tmdb(self, tmdb_id: int, tmdb_kind: str = "tv") -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(
                conn.execute(
                    "SELECT * FROM download_records WHERE tmdb_id = ? AND tmdb_kind = ? ORDER BY id DESC",
                    (int(tmdb_id), tmdb_kind),
                ).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def rebind_tmdb(self, old_tmdb_id: int, old_kind: str, new_tmdb_id: int, new_kind: str, new_title: str = "") -> list[str]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            hashes = [
                str(r["torrent_hash"])
                for r in conn.execute(
                    "SELECT DISTINCT torrent_hash FROM download_records WHERE tmdb_id = ? AND tmdb_kind = ? AND torrent_hash != ''",
                    (int(old_tmdb_id), old_kind),
                ).fetchall()
            ]
            if new_title:
                conn.execute(
                    "UPDATE download_records SET tmdb_id = ?, tmdb_kind = ?, title = ?, updated_at = ? WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (int(new_tmdb_id), new_kind, new_title, now, int(old_tmdb_id), old_kind),
                )
            else:
                conn.execute(
                    "UPDATE download_records SET tmdb_id = ?, tmdb_kind = ?, updated_at = ? WHERE tmdb_id = ? AND tmdb_kind = ?",
                    (int(new_tmdb_id), new_kind, now, int(old_tmdb_id), old_kind),
                )
        return hashes


class QbRepo:
    """Manage qBittorrent clients, category rules, and seeding timers."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list_clients(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM qb_clients"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute(sql).fetchall())

    def get_client(self, name: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(conn.execute("SELECT * FROM qb_clients WHERE name = ?", (name,)).fetchone())

    def upsert_client(
        self,
        name: str,
        host: str,
        username: str = "",
        password: str = "",
        enabled: bool = True,
        original_name: str = "",
    ) -> dict[str, Any]:
        new_name = name.strip()
        old_name = original_name.strip()
        clean_host = host.strip().rstrip("/")
        if not new_name:
            raise ValueError("客户端名称不能为空")
        if not clean_host:
            raise ValueError("客户端地址不能为空")

        if old_name and old_name != new_name:
            with self.db.transaction() as conn:
                old_row = conn.execute("SELECT password FROM qb_clients WHERE name = ?", (old_name,)).fetchone()
                if old_row is None:
                    raise ValueError("原客户端不存在")
                if conn.execute("SELECT 1 FROM qb_clients WHERE name = ?", (new_name,)).fetchone() is not None:
                    raise ValueError("客户端名称已存在")
                pw = password if password else str(old_row["password"])
                conn.execute(
                    "UPDATE qb_clients SET name = ?, host = ?, username = ?, password = ?, enabled = ? WHERE name = ?",
                    (new_name, clean_host, username, pw, int(enabled), old_name),
                )
                # Guard against stale orphan rows under new_name before cascading
                conn.execute(
                    "DELETE FROM qb_rules WHERE client_name = ? AND category IN (SELECT category FROM qb_rules WHERE client_name = ?)",
                    (new_name, old_name),
                )
                conn.execute("UPDATE qb_rules SET client_name = ? WHERE client_name = ?", (new_name, old_name))
                conn.execute(
                    "DELETE FROM qb_seeding_state WHERE state_key IN (SELECT ? || ':' || torrent_hash FROM qb_seeding_state WHERE client_name = ?)",
                    (new_name, old_name),
                )
                conn.execute(
                    "UPDATE qb_seeding_state SET state_key = ? || ':' || torrent_hash, client_name = ? WHERE client_name = ?",
                    (new_name, new_name, old_name),
                )
                conn.execute("UPDATE download_records SET qb_client = ? WHERE qb_client = ?", (new_name, old_name))
                conn.execute("UPDATE pending_identifications SET qb_client = ? WHERE qb_client = ?", (new_name, old_name))
                conn.execute("UPDATE rss_rules SET qb_client = ? WHERE qb_client = ?", (new_name, old_name))
                conn.execute("UPDATE rss_rule_history SET qb_client = ? WHERE qb_client = ?", (new_name, old_name))
                conn.execute("UPDATE qb_delete_rules SET client_name = ? WHERE client_name = ?", (new_name, old_name))
            return self.get_client(new_name)  # type: ignore[return-value]

        with self.db.transaction() as conn:
            existing = conn.execute("SELECT password FROM qb_clients WHERE name = ?", (new_name,)).fetchone()
            pw = password if (password or existing is None) else str(existing["password"])
            conn.execute(
                """
                INSERT INTO qb_clients(name, host, username, password, enabled) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    host = excluded.host,
                    username = excluded.username,
                    password = excluded.password,
                    enabled = excluded.enabled
                """,
                (new_name, clean_host, username, pw, int(enabled)),
            )
        return self.get_client(new_name)  # type: ignore[return-value]

    def update_client_status(self, name: str, status: str, error: str = "") -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE qb_clients SET last_status = ?, last_error = ?, last_checked_at = ? WHERE name = ?",
                (status, error, utc_now_iso(), name),
            )

    def delete_client(self, name: str) -> bool:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM qb_rules WHERE client_name = ?", (name,))
            conn.execute("DELETE FROM qb_delete_rules WHERE client_name = ?", (name,))
            conn.execute("DELETE FROM qb_seeding_state WHERE client_name = ?", (name,))
            cur = conn.execute("DELETE FROM qb_clients WHERE name = ?", (name,))
            return cur.rowcount > 0

    def list_rules(self, client_name: str | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_name:
            clauses.append("client_name = ?")
            params.append(client_name)
        if enabled_only:
            clauses.append("enabled = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute(f"SELECT * FROM qb_rules {where} ORDER BY client_name, category", params).fetchall())

    def upsert_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO qb_rules(
                    client_name, category, delay_start_hours, seed_mode, seed_fixed_minutes,
                    seed_random_min, seed_random_max, move_after_hours, move_target_dir, enabled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_name, category) DO UPDATE SET
                    delay_start_hours = excluded.delay_start_hours,
                    seed_mode = excluded.seed_mode,
                    seed_fixed_minutes = excluded.seed_fixed_minutes,
                    seed_random_min = excluded.seed_random_min,
                    seed_random_max = excluded.seed_random_max,
                    move_after_hours = excluded.move_after_hours,
                    move_target_dir = excluded.move_target_dir,
                    enabled = excluded.enabled
                """,
                (
                    data["client_name"],
                    data["category"],
                    float(data.get("delay_start_hours", 0) or 0),
                    data.get("seed_mode", "none"),
                    int(data.get("seed_fixed_minutes", 0) or 0),
                    int(data.get("seed_random_min", 1) or 1),
                    int(data.get("seed_random_max", 30) or 30),
                    float(data.get("move_after_hours", 0) or 0),
                    data.get("move_target_dir", ""),
                    int(bool(data.get("enabled", True))),
                ),
            )
            row = _row_to_dict(
                conn.execute(
                    "SELECT * FROM qb_rules WHERE client_name = ? AND category = ?",
                    (data["client_name"], data["category"]),
                ).fetchone()
            )
        return row or {}

    def update_rule(self, rule_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "client_name",
            "category",
            "delay_start_hours",
            "seed_mode",
            "seed_fixed_minutes",
            "seed_random_min",
            "seed_random_max",
            "move_after_hours",
            "move_target_dir",
            "enabled",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            with self.db.transaction() as conn:
                return _row_to_dict(conn.execute("SELECT * FROM qb_rules WHERE id = ?", (rule_id,)).fetchone())
        if "enabled" in filtered:
            filtered["enabled"] = int(bool(filtered["enabled"]))
        sets = ", ".join(f"{k} = ?" for k in filtered)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE qb_rules SET {sets} WHERE id = ?", [*filtered.values(), rule_id])
            return _row_to_dict(conn.execute("SELECT * FROM qb_rules WHERE id = ?", (rule_id,)).fetchone())

    def delete_rule(self, rule_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM qb_rules WHERE id = ?", (rule_id,))
            return cur.rowcount > 0

    def _hydrate_delete_rule(self, r: dict[str, Any]) -> dict[str, Any]:
        r["delete_files"] = bool(r.get("delete_files", 1))
        r["enabled"] = bool(r.get("enabled", 1))
        r["duration_seconds"] = int(r.get("duration_seconds") or 0)
        r["max_delete_count"] = int(r.get("max_delete_count") or 0)
        try:
            r["conditions"] = json.loads(r.get("conditions_json") or "[]")
            if not isinstance(r["conditions"], list):
                r["conditions"] = []
        except Exception:
            r["conditions"] = []
        return r

    def list_delete_rules(self, *, client_name: str | None = None, enabled_only: bool = False) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_name is not None:
            clauses.append("(client_name = ? OR client_name = '')")
            params.append(client_name)
        if enabled_only:
            clauses.append("enabled = 1")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.transaction() as conn:
            rows = _rows_to_dicts(conn.execute(f"SELECT * FROM qb_delete_rules {where} ORDER BY id ASC", params).fetchall())
        return [self._hydrate_delete_rule(r) for r in rows]

    def get_delete_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = _row_to_dict(conn.execute("SELECT * FROM qb_delete_rules WHERE id = ?", (int(rule_id),)).fetchone())
        return self._hydrate_delete_rule(row) if row else None

    def create_delete_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO qb_delete_rules(
                    name, client_name, categories, duration_seconds, delete_files,
                    max_delete_count, sort_by, conditions_json, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["name"],
                    data.get("client_name", ""),
                    data.get("categories", ""),
                    int(data.get("duration_seconds", 0) or 0),
                    int(bool(data.get("delete_files", True))),
                    int(data.get("max_delete_count", 0) or 0),
                    data.get("sort_by", "added_asc"),
                    json.dumps(data.get("conditions") or [], ensure_ascii=False),
                    int(bool(data.get("enabled", True))),
                    now,
                    now,
                ),
            )
            rid = int(cur.lastrowid)
        return self.get_delete_rule(rid) or {}

    def update_delete_rule(self, rule_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        existing = self.get_delete_rule(rule_id)
        if not existing:
            return None
        merged = {**existing, **data}
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE qb_delete_rules SET
                    name = ?, client_name = ?, categories = ?, duration_seconds = ?,
                    delete_files = ?, max_delete_count = ?, sort_by = ?, conditions_json = ?,
                    enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    merged["name"],
                    merged.get("client_name", ""),
                    merged.get("categories", ""),
                    int(merged.get("duration_seconds", 0) or 0),
                    int(bool(merged.get("delete_files", True))),
                    int(merged.get("max_delete_count", 0) or 0),
                    merged.get("sort_by", "added_asc"),
                    json.dumps(merged.get("conditions") or [], ensure_ascii=False),
                    int(bool(merged.get("enabled", True))),
                    now,
                    int(rule_id),
                ),
            )
        return self.get_delete_rule(rule_id)

    def delete_delete_rule(self, rule_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM qb_delete_rules WHERE id = ?", (int(rule_id),))
            return cur.rowcount > 0

    def list_seeding_states(self) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute("SELECT * FROM qb_seeding_state ORDER BY updated_at DESC").fetchall())

    def get_seeding_state(self, state_key: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(
                conn.execute("SELECT * FROM qb_seeding_state WHERE state_key = ?", (state_key,)).fetchone()
            )

    def upsert_seeding_state(
        self,
        state_key: str,
        client_name: str,
        torrent_hash: str,
        elapsed_minutes: float,
        target_minutes: int | None,
        last_active_ts: float | None,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO qb_seeding_state(
                    state_key, client_name, torrent_hash, elapsed_minutes, target_minutes, last_active_ts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    elapsed_minutes = excluded.elapsed_minutes,
                    target_minutes = COALESCE(excluded.target_minutes, qb_seeding_state.target_minutes),
                    last_active_ts = excluded.last_active_ts,
                    updated_at = excluded.updated_at
                """,
                (state_key, client_name, torrent_hash, elapsed_minutes, target_minutes, last_active_ts, utc_now_iso()),
            )

    def delete_seeding_state(self, state_key: str) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM qb_seeding_state WHERE state_key = ?", (state_key,))

    def prune_orphan_seeding_states(self, active_keys: set[str]) -> int:
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT state_key FROM qb_seeding_state").fetchall()
            stale = [str(r["state_key"]) for r in rows if str(r["state_key"]) not in active_keys]
            if not stale:
                return 0
            for idx in range(0, len(stale), 400):
                chunk = stale[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM qb_seeding_state WHERE state_key IN ({ph})", chunk)
            return len(stale)


class RenamerRepo:
    """Manage season/episode offset & replace rules and rename history."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def list_rules(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM rename_rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute(sql).fetchall())

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(conn.execute("SELECT * FROM rename_rules WHERE id = ?", (rule_id,)).fetchone())

    def create_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        raw_tid = data.get("tmdb_id")
        tmdb_id = int(raw_tid) if raw_tid is not None and str(raw_tid).strip() != "" else None
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO rename_rules(
                    name, enabled, scan_dir, match_pattern, mode,
                    source_season, target_season, episode_offset, episode_pad_width,
                    source_year, target_year, replace_find, replace_with, use_regex,
                    apply_scope, rename_folder, use_qb_api_first, tmdb_id, max_source_ep, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["name"],
                    int(bool(data.get("enabled", True))),
                    data.get("scan_dir", ""),
                    data.get("match_pattern", ""),
                    data.get("mode", "offset"),
                    int(data.get("source_season", 1)),
                    int(data.get("target_season", 1)),
                    int(data.get("episode_offset", 0)),
                    int(data.get("episode_pad_width", 0) or 0),
                    data.get("source_year", ""),
                    data.get("target_year", ""),
                    data.get("replace_find", ""),
                    data.get("replace_with", ""),
                    int(bool(data.get("use_regex", False))),
                    data.get("apply_scope", "both"),
                    int(bool(data.get("rename_folder", True))),
                    int(bool(data.get("use_qb_api_first", True))),
                    tmdb_id,
                    int(data.get("max_source_ep", 0) or 0),
                    utc_now_iso(),
                ),
            )
            rid = int(cur.lastrowid)
        return self.get_rule(rid)  # type: ignore[return-value]

    def update_rule(self, rule_id: int, fields: dict[str, Any]) -> dict[str, Any] | None:
        allowed = {
            "name",
            "enabled",
            "scan_dir",
            "match_pattern",
            "mode",
            "source_season",
            "target_season",
            "episode_offset",
            "episode_pad_width",
            "source_year",
            "target_year",
            "replace_find",
            "replace_with",
            "use_regex",
            "apply_scope",
            "rename_folder",
            "use_qb_api_first",
            "tmdb_id",
            "max_source_ep",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        if not filtered:
            return self.get_rule(rule_id)
        for bk in ("enabled", "use_regex", "rename_folder", "use_qb_api_first"):
            if bk in filtered:
                filtered[bk] = int(bool(filtered[bk]))
        sets = ", ".join(f"{k} = ?" for k in filtered)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE rename_rules SET {sets} WHERE id = ?", [*filtered.values(), rule_id])
        return self.get_rule(rule_id)

    def delete_rule(self, rule_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM rename_rules WHERE id = ?", (rule_id,))
            return cur.rowcount > 0

    def mark_applied(self, rule_id: int, target_path: str, file_inode: str = "") -> None:
        norm_p = target_path if target_path.startswith("qb:") else Path(target_path).as_posix()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO rename_applied(rule_id, target_path, file_inode, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(rule_id), norm_p, str(file_inode or ""), utc_now_iso()),
            )

    def get_applied_markers(self, rule_id: int) -> tuple[set[str], set[str]]:
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT target_path, file_inode FROM rename_applied WHERE rule_id = ?",
                (int(rule_id),),
            ).fetchall()
        paths = {str(r["target_path"]) for r in rows if r["target_path"]}
        inodes = {str(r["file_inode"]) for r in rows if r["file_inode"]}
        return paths, inodes

    def is_qb_applied(self, rule_id: int, torrent_hash: str) -> bool:
        if not torrent_hash:
            return False
        key = f"qb:{torrent_hash.lower()}"
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT 1 FROM rename_applied WHERE rule_id = ? AND target_path = ?",
                (int(rule_id), key),
            ).fetchone()
        return row is not None

    def add_history(self, rule_id: int | None, old_path: str, new_path: str, status: str, error_msg: str = "") -> None:
        if status == "dry_run":
            return
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO rename_history(rule_id, old_path, new_path, status, error_msg, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (rule_id, old_path, new_path, status, error_msg, utc_now_iso()),
            )
            conn.execute(
                """
                DELETE FROM rename_history
                WHERE id NOT IN (SELECT id FROM rename_history ORDER BY id DESC LIMIT 1000)
                """
            )

    def list_history(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            return _rows_to_dicts(conn.execute("SELECT * FROM rename_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall())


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
            existing_sids = {str(r["emby_series_id"]) for r in conn.execute("SELECT emby_series_id FROM emby_library").fetchall()}
            removed_sids = list(existing_sids - new_sids)
            if removed_sids:
                for idx in range(0, len(removed_sids), 400):
                    chunk = removed_sids[idx : idx + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM emby_library WHERE emby_series_id IN ({ph})", chunk)

            if series_rows:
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
                new_set = set(dedup_new)
                if new_set != existing_ep_by_sid.get(sid, set()):
                    changed_sids.append(sid)
                    to_insert.extend(dedup_new)

            if changed_sids:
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
            return _rows_to_dicts(conn.execute(f"SELECT * FROM emby_library {where} ORDER BY title ASC", params).fetchall())

    def get_series_by_tmdb(self, tmdb_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return _row_to_dict(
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
            return _rows_to_dicts(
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
            return _rows_to_dicts(conn.execute("SELECT * FROM gap_ignores ORDER BY id DESC").fetchall())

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
            row = _row_to_dict(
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
            rows = _rows_to_dicts(conn.execute("SELECT * FROM gap_scan_records").fetchall())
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

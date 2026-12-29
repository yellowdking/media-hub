"""RSS feed, download rule, and RSS item repositories."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db.connection import Database, row_to_dict, rows_to_dicts, utc_now_iso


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
            rows = rows_to_dicts(conn.execute(sql).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, feed_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(conn.execute("SELECT * FROM rss_feeds WHERE id = ?", (feed_id,)).fetchone())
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
                rules = rows_to_dicts(conn.execute("SELECT id, feed_ids_json, baseline_feeds_json FROM rss_rules").fetchall())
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
            rows = rows_to_dicts(conn.execute(sql).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(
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
                rows = rows_to_dicts(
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
        return row_to_dict(row)

    def list_history(
        self,
        *,
        rule_id: int | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["h.status != 'baseline'"]
        params: list[Any] = []
        if rule_id is not None:
            clauses.append("h.rule_id = ?")
            params.append(int(rule_id))
        if status and status != "all":
            clauses.append("h.status = ?")
            params.append(str(status))
        where = " WHERE " + " AND ".join(clauses)
        params.append(int(limit))
        with self.db.transaction() as conn:
            return rows_to_dicts(
                conn.execute(
                    f"""
                    SELECT h.*, r.name AS rule_name, f.name AS feed_name
                    FROM rss_rule_history h
                    LEFT JOIN rss_rules r ON r.id = h.rule_id
                    LEFT JOIN rss_feeds f ON f.id = h.feed_id
                    {where}
                    ORDER BY h.updated_at DESC, h.id DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
            )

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
            rows = rows_to_dicts(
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
            rows = rows_to_dicts(
                conn.execute(
                    f"SELECT * FROM rss_items {where} ORDER BY fetched_at DESC, rowid DESC LIMIT ?",
                    params,
                ).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def get(self, guid_key: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(conn.execute("SELECT * FROM rss_items WHERE guid_key = ?", (guid_key,)).fetchone())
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
            rows = rows_to_dicts(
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

"""qBittorrent client/rule and renamer rule repositories."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.db.connection import Database, row_to_dict, rows_to_dicts, utc_now_iso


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
            return rows_to_dicts(conn.execute(sql).fetchall())

    def get_client(self, name: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(conn.execute("SELECT * FROM qb_clients WHERE name = ?", (name,)).fetchone())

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
            return rows_to_dicts(conn.execute(f"SELECT * FROM qb_rules {where} ORDER BY client_name, category", params).fetchall())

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
            row = row_to_dict(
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
                return row_to_dict(conn.execute("SELECT * FROM qb_rules WHERE id = ?", (rule_id,)).fetchone())
        if "enabled" in filtered:
            filtered["enabled"] = int(bool(filtered["enabled"]))
        sets = ", ".join(f"{k} = ?" for k in filtered)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE qb_rules SET {sets} WHERE id = ?", [*filtered.values(), rule_id])
            return row_to_dict(conn.execute("SELECT * FROM qb_rules WHERE id = ?", (rule_id,)).fetchone())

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
            rows = rows_to_dicts(conn.execute(f"SELECT * FROM qb_delete_rules {where} ORDER BY id ASC", params).fetchall())
        return [self._hydrate_delete_rule(r) for r in rows]

    def get_delete_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(conn.execute("SELECT * FROM qb_delete_rules WHERE id = ?", (int(rule_id),)).fetchone())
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
            return rows_to_dicts(conn.execute("SELECT * FROM qb_seeding_state ORDER BY updated_at DESC").fetchall())

    def get_seeding_state(self, state_key: str) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(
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
            return rows_to_dicts(conn.execute(sql).fetchall())

    def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            return row_to_dict(conn.execute("SELECT * FROM rename_rules WHERE id = ?", (rule_id,)).fetchone())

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
            return rows_to_dicts(conn.execute("SELECT * FROM rename_history ORDER BY id DESC LIMIT ?", (limit,)).fetchall())

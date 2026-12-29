"""SQLite WAL connection manager and schema initializer."""

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    """Convert a list of SQLite Row objects into plain dicts."""
    return [dict(r) for r in rows]


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """Convert an optional SQLite Row into a plain dict."""
    return dict(row) if row is not None else None


class Database:
    """Lightweight SQLite connection factory with WAL mode and schema setup."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        cols = {str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _init_schema(self) -> None:
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        with self.transaction() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(schema_sql)
            self._ensure_column(conn, "rss_feeds", "for_chase", "INTEGER NOT NULL DEFAULT 1")
            feed_cols_before = {str(r["name"]) for r in conn.execute("PRAGMA table_info(rss_feeds)").fetchall()}
            if "for_backfill" not in feed_cols_before:
                conn.execute("ALTER TABLE rss_feeds ADD COLUMN for_backfill INTEGER NOT NULL DEFAULT 1")
                conn.execute("UPDATE rss_feeds SET for_backfill = for_chase")
            self._ensure_column(conn, "rss_feeds", "site_cookie", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "rss_items", "seeders", "INTEGER NOT NULL DEFAULT -1")
            self._ensure_column(conn, "subscriptions", "only_new", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "subscriptions", "exclude_tags_json", "TEXT DEFAULT NULL")
            self._ensure_column(conn, "subscriptions", "anchor_season", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "subscriptions", "anchor_episode", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "rename_rules", "tmdb_id", "INTEGER")
            self._ensure_column(conn, "rename_rules", "max_source_ep", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "tmdb_catalog", "seasons_json", "TEXT NOT NULL DEFAULT '{}'")
            self._seed_defaults(conn)

    def _seed_defaults(self, conn: sqlite3.Connection) -> None:
        now = utc_now_iso()
        defaults = {
            "mode": {
                "auto_download_dry_run": True,
                "qb_manager_dry_run": True,
                "renamer_dry_run": True,
                "cd2_cleanup_dry_run": True,
            },
            "proxy": {
                "url": "",
            },
            "tmdb": {
                "api_key": "",
                "language": "zh-CN",
            },
            "emby": {
                "url": "",
                "api_key": "",
                "sync_interval_minutes": 15,
            },
            "clouddrive2": {
                "enabled": False,
                "url": "",
                "api_token": "",
                "path_mappings": [],
                "cleanup_targets": [],
                "require_seeding_stopped": True,
                "min_completed_minutes": 1,
                "delete_files": True,
            },
            "download_target": {
                "qb_client": "",
                "category": "",
                "save_path": "",
                "add_paused": True,
                "min_free_disk_gb": 50,
                "balance_mode": "load_balance",
                "large_torrent_gb": 15,
            },
            "tmdb_rename": {
                "enabled": True,
                "scan_dirs": [],
                "tag_style": "replace_group",
                "rename_folder": True,
                "rename_files": True,
                "use_qb_api_first": True,
                "block_unidentified_start": True,
            },
            "gap_check": {
                "libraries": [],
                "cache_hours_continuing": 12,
                "cache_hours_ended": 720,
            },
            "chase_policy": {
                "min_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": ["DV"],
                "sdr_fallback": True,
                "anime_min_resolution": "1080p",
                "anime_min_tag": "SDR",
                "anime_exclude_tags": ["DV"],
                "anime_require_cr": True,
                "auto_ep1_tv_donghua": False,
                "auto_anime": True,
            },
            "hotlist": {
                "enabled": True,
                "platforms": ["tencent", "iqiyi", "youku"],
                "lists": [
                    "tv_domestic",
                    "tv_chinese_best_weekly",
                    "tv_korean",
                    "tv_global_best_weekly",
                    "tv_japanese",
                    "tv_american",
                    "tv_animation",
                ],
                "top_n": 20,
                "min_rating": 6.5,
                "unrated_top_n": 5,
                "interval_hours": 6,
                "search_rss_on_subscribe": True,
            },
        }
        for key, value in defaults.items():
            row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                    (key, json.dumps(value, ensure_ascii=False), now),
                )
            else:
                existing = json.loads(row["value_json"])
                changed = False
                for dk, dv in value.items():
                    if dk not in existing:
                        existing[dk] = dv
                        changed = True
                if changed:
                    conn.execute(
                        "UPDATE app_settings SET value_json = ?, updated_at = ? WHERE key = ?",
                        (json.dumps(existing, ensure_ascii=False), now, key),
                    )

        if conn.execute("SELECT 1 FROM app_settings WHERE key = 'download_targets'").fetchone() is None:
            dt_row = conn.execute("SELECT value_json FROM app_settings WHERE key = 'download_target'").fetchone()
            dt = json.loads(dt_row["value_json"]) if dt_row else {}
            qb_client = str(dt.get("qb_client") or "").strip() if isinstance(dt, dict) else ""
            if qb_client:
                migrated = {
                    "next_id": 2,
                    "items": [
                        {
                            "id": 1,
                            "qb_client": qb_client,
                            "category": str(dt.get("category") or "").strip(),
                            "save_path": str(dt.get("save_path") or "").strip(),
                            "media_types": [],
                            "add_paused": bool(dt.get("add_paused", True)),
                        }
                    ],
                }
            else:
                migrated = {"next_id": 1, "items": []}
            conn.execute(
                "INSERT INTO app_settings(key, value_json, updated_at) VALUES ('download_targets', ?, ?)",
                (json.dumps(migrated, ensure_ascii=False), now),
            )

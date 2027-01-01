"""Media subscription and download record repositories."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from app.db.connection import Database, row_to_dict, rows_to_dicts, utc_now_iso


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
            rows = rows_to_dicts(conn.execute(sql, params).fetchall())
        return [self._hydrate(r) for r in rows]

    def get(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any] | None:
        with self.db.transaction() as conn:
            row = row_to_dict(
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
            row = row_to_dict(conn.execute("SELECT * FROM download_records WHERE id = ?", (download_id,)).fetchone())
        return self._hydrate(row) if row else None

    def find_by_hash(self, torrent_hash: str) -> dict[str, Any] | None:
        if not torrent_hash:
            return None
        with self.db.transaction() as conn:
            row = row_to_dict(
                conn.execute(
                    "SELECT * FROM download_records WHERE LOWER(torrent_hash) = LOWER(?) ORDER BY id DESC LIMIT 1",
                    (torrent_hash,),
                ).fetchone()
            )
        return self._hydrate(row) if row else None

    def list_with_tmdb(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = rows_to_dicts(
                conn.execute("SELECT * FROM download_records WHERE tmdb_id IS NOT NULL ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def list_best_by_episode_and_part(
        self,
        *,
        include_dry_run: bool = False,
        tmdb_id: int | None = None,
        tmdb_kind: str | None = None,
        exclude_ids: set[int] | None = None,
        part_extractor: Callable[[str], str] | None = None,
    ) -> tuple[
        dict[tuple[int, str, int, int], dict[str, Any]],
        dict[tuple[int, str, int, int, str], dict[str, Any]],
    ]:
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
            rows = rows_to_dicts(
                conn.execute(
                    f"SELECT * FROM download_records WHERE {where} ORDER BY id DESC",
                    params,
                ).fetchall()
            )

        def _rec_rank(rec: dict[str, Any]) -> tuple[int, int, int, int, float]:
            return (
                int(rec.get("match_level") or 0),
                int(rec.get("quality_tier") or 0),
                int(bool(rec.get("is_hfr"))),
                int(rec.get("quality_score") or 0),
                float(rec.get("per_episode_gb") or 0.0),
            )

        best: dict[tuple[int, str, int, int], dict[str, Any]] = {}
        part_best: dict[tuple[int, str, int, int, str], dict[str, Any]] = {}
        for r in rows:
            self._hydrate(r)
            tid = int(r["tmdb_id"])
            tk = r["tmdb_kind"] or "tv"
            s = int(r.get("season") or 1)
            rank = _rec_rank(r)
            ep_part = (part_extractor(str(r.get("raw_title") or "")) or "") if part_extractor is not None else ""
            eps = r["episodes"] if r["episodes"] else ([0] if tk == "movie" else [-1])
            for ep in eps:
                ep_i = int(ep)
                k = (tid, tk, s, ep_i)
                cur = best.get(k)
                if cur is None or rank > _rec_rank(cur):
                    best[k] = r
                if part_extractor is not None:
                    pk = (tid, tk, s, ep_i, ep_part)
                    cur_p = part_best.get(pk)
                    if cur_p is None or rank > _rec_rank(cur_p):
                        part_best[pk] = r
        return best, part_best

    def list_best_by_episode(
        self,
        *,
        include_dry_run: bool = False,
        tmdb_id: int | None = None,
        tmdb_kind: str | None = None,
        exclude_ids: set[int] | None = None,
    ) -> dict[tuple[int, str, int, int], dict[str, Any]]:
        best, _ = self.list_best_by_episode_and_part(
            include_dry_run=include_dry_run,
            tmdb_id=tmdb_id,
            tmdb_kind=tmdb_kind,
            exclude_ids=exclude_ids,
        )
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
            rows = rows_to_dicts(
                conn.execute("SELECT * FROM download_records WHERE cleanup_status = 'waiting_new_complete' ORDER BY id ASC").fetchall()
            )
        return [self._hydrate(r) for r in rows]

    def find_replacements(self, old_id: int) -> list[dict[str, Any]]:
        with self.db.transaction() as conn:
            rows = rows_to_dicts(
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
            rows = rows_to_dicts(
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
            rows = rows_to_dicts(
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

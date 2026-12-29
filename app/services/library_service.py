"""Emby .strm library synchronization and delegation to TMDB missing-episode gap scanner."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from app.clients.emby import EmbyClient
from app.db.repos import EmbyRepo, GapIgnoresRepo, GapScanRecordsRepo, SettingsRepo, TmdbCatalogRepo
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.target_scope import is_client_in_chase_scope, is_torrent_in_chase_scope, list_chase_targets
from app.services.gap_scanner import LIB_CODE_MAP, get_gap_report, scan_missing_episodes
from app.services.qb_inventory import resolve_torrent_tmdb
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)

_LIB_CODE_MAP = LIB_CODE_MAP


class LibraryService:
    """Synchronize Emby series/episodes, scan TMDB aired episodes, and compute gap report."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        emby_repo: EmbyRepo,
        catalog_repo: TmdbCatalogRepo,
        gap_ignores_repo: GapIgnoresRepo,
        tmdb_resolver: TmdbResolver,
        renamer_repo: Any = None,
        subs_repo: Any = None,
        wall_service: Any = None,
        gap_records_repo: GapScanRecordsRepo | None = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.emby_repo = emby_repo
        self.catalog_repo = catalog_repo
        self.gap_ignores_repo = gap_ignores_repo
        self.gap_records_repo = gap_records_repo
        self.tmdb_resolver = tmdb_resolver
        self.renamer_repo = renamer_repo
        self.subs_repo = subs_repo
        self.wall_service = wall_service

        self._sync_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self.scan_progress: dict[str, Any] = {
            "running": False,
            "status": "idle",
            "error": "",
            "total": 0,
            "candidates_total": 0,
            "done": 0,
            "synced": 0,
            "skipped_completed": 0,
            "skipped_cache": 0,
            "newly_completed": 0,
            "current": "",
            "errors": 0,
            "last_completed_at": "",
        }

    def prime_scan(self) -> bool:
        if self._scan_lock.locked() or self.scan_progress.get("running"):
            return False
        self.scan_progress = {
            "running": True,
            "status": "running",
            "error": "",
            "total": 0,
            "candidates_total": 0,
            "done": 0,
            "synced": 0,
            "skipped_completed": 0,
            "skipped_cache": 0,
            "newly_completed": 0,
            "current": "准备中",
            "errors": 0,
            "last_completed_at": self.scan_progress.get("last_completed_at", ""),
        }
        return True

    def _load_ignore_sets(
        self,
    ) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, set[int]], dict[str, set[tuple[int, int]]]]:
        ignore_rows = self.gap_ignores_repo.list()
        ignored_show_ids: dict[str, int] = {}
        ignored_seasons: dict[str, set[int]] = {}
        ignored_eps: dict[str, set[tuple[int, int]]] = {}
        for ig in ignore_rows:
            sk = ig["show_key"]
            s_num = int(ig.get("season") or 0)
            e_num = int(ig.get("episode") or 0)
            if s_num == 0 and e_num == 0:
                ignored_show_ids[sk] = int(ig["id"])
            elif e_num == 0:
                ignored_seasons.setdefault(sk, set()).add(s_num)
            else:
                ignored_eps.setdefault(sk, set()).add((s_num, e_num))
        return ignore_rows, ignored_show_ids, ignored_seasons, ignored_eps

    def get_emby_client(self) -> EmbyClient | None:
        cfg = self.settings_repo.get("emby")
        url = (cfg.get("url") or "").strip()
        key = (cfg.get("api_key") or "").strip()
        if not url or not key:
            return None
        return EmbyClient(url=url, api_key=key)

    def sync_emby_library(self, *, force: bool = False) -> dict[str, Any]:
        with self._sync_lock:
            emby = self.get_emby_client()
            if emby is None:
                return {"status": "skipped", "reason": "未配置 Emby"}

            loc_to_lib: dict[str, tuple[str, str, str]] = {}
            try:
                for vf in emby.get_libraries():
                    vname = vf.get("Name") or ""
                    for loc in vf.get("Locations") or []:
                        norm_loc = loc.replace("\\", "/").rstrip("/")
                        code = os.path.basename(norm_loc)
                        mapped = LIB_CODE_MAP.get(code)
                        kind = mapped[1] if mapped else ("movie" if vf.get("CollectionType") == "movies" else "tv")
                        loc_to_lib[norm_loc] = (code, vname or (mapped[0] if mapped else code), kind)
            except Exception as exc:
                logger.warning("读取 Emby 媒体库列表失败: %s", exc)

            raw_series = emby.list_series()
            prev_series = self.emby_repo.list_series()
            prev_series_count = len(prev_series)
            prev_episode_count = sum(int(r.get("episode_count") or 0) for r in prev_series)
            if not force and prev_series_count >= 10 and len(raw_series) < max(1, int(prev_series_count * 0.2)):
                raise RuntimeError(
                    f"Emby 返回剧集数异常骤降 ({prev_series_count} -> {len(raw_series)})，已熔断保护本地快照"
                )

            raw_episodes = emby.list_all_episodes_paginated()
            if not force and prev_episode_count >= 50 and len(raw_episodes) < max(1, int(prev_episode_count * 0.2)):
                raise RuntimeError(
                    f"Emby 返回分集数异常骤降 ({prev_episode_count} -> {len(raw_episodes)})，已熔断保护本地快照"
                )
            ep_counts: dict[str, int] = {}
            for ep in raw_episodes:
                sid = ep["emby_series_id"]
                ep_counts[sid] = ep_counts.get(sid, 0) + 1

            series_rows: list[dict[str, Any]] = []
            valid_sids: set[str] = set()
            for item in raw_series:
                sid = str(item.get("Id") or "").strip()
                if not sid:
                    continue
                valid_sids.add(sid)
                path = (item.get("Path") or "").replace("\\", "/")
                lib_code = ""
                lib_name = ""
                category = "tv"

                for loc_prefix, info in loc_to_lib.items():
                    if path.startswith(loc_prefix + "/") or path == loc_prefix:
                        lib_code, lib_name, category = info
                        break
                if not lib_code:
                    parts = [p for p in path.split("/") if p]
                    for code, (cn_name, cat) in LIB_CODE_MAP.items():
                        if code in parts:
                            lib_code, lib_name, category = code, cn_name, cat
                            break

                pid = (item.get("ProviderIds") or {}).get("Tmdb")
                tmdb_id = int(pid) if pid and str(pid).isdigit() else None
                yr = item.get("ProductionYear")
                series_rows.append(
                    {
                        "emby_series_id": sid,
                        "tmdb_id": tmdb_id,
                        "title": item.get("Name") or "",
                        "original_title": item.get("OriginalTitle") or "",
                        "year": int(yr) if yr else None,
                        "library_name": lib_name or lib_code,
                        "library_code": lib_code,
                        "category": category,
                        "status": item.get("Status") or "",
                        "path": path,
                        "episode_count": ep_counts.get(sid, 0),
                    }
                )

            filtered_eps = [ep for ep in raw_episodes if ep["emby_series_id"] in valid_sids]
            summary = self.emby_repo.replace_snapshot(series_rows, filtered_eps)
            self.tmdb_resolver.refresh_indexes()
            auto_unsubscribed = self._reconcile_removed_emby_subscriptions(prev_series, series_rows)
            logger.info("Emby 媒体库同步完成: %s", summary)
            return {"status": "ok", **summary, "auto_unsubscribed": auto_unsubscribed}

    def _live_qb_tv_tmdb_ids(self) -> set[int] | None:
        """Return TMDB IDs of TV torrents currently present in chase-scope qBittorrent; None on qB error."""
        wall = self.wall_service
        if wall is None or getattr(wall, "qb_repo", None) is None or getattr(wall, "qb_pool", None) is None:
            return set()
        chase_targets = list_chase_targets(self.settings_repo)
        clients = [
            cfg
            for cfg in wall.qb_repo.list_clients(enabled_only=True)
            if is_client_in_chase_scope(chase_targets, cfg["name"])
        ]
        if not clients:
            return set()
        live_tids: set[int] = set()
        planner = getattr(wall, "planner", None)
        for cfg in clients:
            cname = cfg["name"]
            try:
                torrents = wall.qb_pool.list_torrents(cfg)
            except Exception as exc:
                logger.warning("同步 Emby 后查询 %s 种子失败，跳过自动取消追更: %s", cname, exc)
                return None
            for t in torrents:
                if not is_torrent_in_chase_scope(chase_targets, cname, t):
                    continue
                t_name = str(getattr(t, "name", "") or "")
                t_hash = str(getattr(t, "hash", "") or "")
                if not t_name and not t_hash:
                    continue
                parsed = parse_torrent_title(t_name)
                if planner is not None:
                    resolved = resolve_torrent_tmdb(planner, parsed, t_name, t_hash)
                else:
                    resolved = self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
                if resolved.get("tmdb_id") and str(resolved.get("tmdb_kind") or "tv") == "tv":
                    live_tids.add(int(resolved["tmdb_id"]))
        return live_tids

    def _reconcile_removed_emby_subscriptions(
        self,
        prev_series: list[dict[str, Any]],
        new_series: list[dict[str, Any]],
    ) -> int:
        """Auto-ignore active/completed TV subscriptions whose show was removed from Emby and qB."""
        if self.subs_repo is None or not prev_series or not new_series:
            return 0

        prev_by_tid: dict[int, list[dict[str, Any]]] = {}
        prev_lib_counts: dict[str, int] = {}
        for row in prev_series:
            lib = str(row.get("library_code") or "").strip()
            if lib:
                prev_lib_counts[lib] = prev_lib_counts.get(lib, 0) + 1
            if row.get("tmdb_id") is not None:
                prev_by_tid.setdefault(int(row["tmdb_id"]), []).append(row)

        new_tids: set[int] = set()
        new_lib_counts: dict[str, int] = {}
        new_title_norms: set[str] = set()
        for row in new_series:
            lib = str(row.get("library_code") or "").strip()
            if lib:
                new_lib_counts[lib] = new_lib_counts.get(lib, 0) + 1
            if row.get("tmdb_id") is not None:
                new_tids.add(int(row["tmdb_id"]))
            for raw_t in (row.get("title"), row.get("original_title")):
                nt = norm_title(str(raw_t or ""))
                if nt:
                    new_title_norms.add(nt)

        suspicious_libs = {
            lib
            for lib, prev_cnt in prev_lib_counts.items()
            if prev_cnt >= 5 and new_lib_counts.get(lib, 0) <= int(prev_cnt * 0.5)
        }
        if suspicious_libs:
            logger.warning("Emby 媒体库数量异常骤降 (%s)，跳过对应库自动取消追更", ",".join(sorted(suspicious_libs)))

        removed_tids = {
            tid
            for tid in (set(prev_by_tid) - new_tids)
            if not any(str(r.get("library_code") or "").strip() in suspicious_libs for r in prev_by_tid[tid])
        }
        if len(removed_tids) > 20:
            logger.warning("Emby 本次移除剧集数异常偏多 (%d 部)，跳过自动取消追更", len(removed_tids))
            return 0

        def _title_still_in_emby(tid: int, sub_title: str) -> bool:
            titles: list[str] = [sub_title]
            for r in prev_by_tid.get(tid, []):
                titles.append(str(r.get("title") or ""))
                titles.append(str(r.get("original_title") or ""))
            cat_row = self.catalog_repo.get(tid, "tv")
            if cat_row is not None:
                titles.append(str(cat_row.get("title") or ""))
                titles.append(str(cat_row.get("original_title") or ""))
            return any((nt := norm_title(t)) and nt in new_title_norms for t in titles)

        active_tv_subs = [
            s
            for s in self.subs_repo.list()
            if s.get("status") in ("active", "completed") and str(s.get("tmdb_kind") or "tv") == "tv"
        ]
        transition_cands = [s for s in active_tv_subs if int(s["tmdb_id"]) in removed_tids]
        orphan_cands = (
            [
                s
                for s in active_tv_subs
                if s.get("source") == "auto_emby"
                and int(s["tmdb_id"]) not in new_tids
                and int(s["tmdb_id"]) not in removed_tids
            ]
            if not suspicious_libs
            else []
        )
        if len(orphan_cands) > 20:
            logger.warning("缺失的 auto_emby 订阅数量异常偏多 (%d 部)，跳过兜底清理", len(orphan_cands))
            orphan_cands = []

        candidates = [
            s
            for s in (*transition_cands, *orphan_cands)
            if not _title_still_in_emby(int(s["tmdb_id"]), str(s.get("title") or ""))
        ]
        if not candidates:
            return 0

        live_qb_tids = self._live_qb_tv_tmdb_ids()
        if live_qb_tids is None:
            return 0

        alerts_repo = getattr(self.wall_service, "low_rating_alerts_repo", None) if self.wall_service is not None else None
        canceled = 0
        for sub in candidates:
            tid = int(sub["tmdb_id"])
            if tid in live_qb_tids:
                continue
            self.subs_repo.set_status(tid, "tv", "ignored")
            if alerts_repo is not None:
                alerts_repo.delete_pending_by_tmdb(tid, "tv")
            canceled += 1
            logger.info("Emby 剧集已移除，自动取消追更: %s (tmdb=%s, source=%s)", sub.get("title") or tid, tid, sub.get("source"))
        return canceled

    def scan_missing_episodes(
        self,
        *,
        library_codes: list[str] | None = None,
        status_filter: str = "all",
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        return scan_missing_episodes(
            self,
            library_codes=library_codes,
            status_filter=status_filter,
            force_refresh=force_refresh,
        )

    def scan_missing_episodes_continuing(self) -> dict[str, Any]:
        return self.scan_missing_episodes(status_filter="Continuing", force_refresh=False)

    def get_gap_report(
        self,
        *,
        library_codes: list[str] | None = None,
        status_filter: str = "all",
        only_missing: bool = True,
        only_in_rss: bool = False,
        include_ignored: bool = False,
        search: str = "",
        rss_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return get_gap_report(
            self,
            library_codes=library_codes,
            status_filter=status_filter,
            only_missing=only_missing,
            only_in_rss=only_in_rss,
            include_ignored=include_ignored,
            search=search,
            rss_items=rss_items,
        )

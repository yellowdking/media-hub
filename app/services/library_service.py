"""Emby .strm library synchronization and delegation to TMDB missing-episode gap scanner."""

from __future__ import annotations

import logging
import os
import threading
from typing import Any

from app.clients.emby import EmbyClient
from app.db.repos import EmbyRepo, GapIgnoresRepo, GapScanRecordsRepo, SettingsRepo, TmdbCatalogRepo
from app.services.gap_scanner import LIB_CODE_MAP, get_gap_report, scan_missing_episodes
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
            logger.info("Emby 媒体库同步完成: %s", summary)
            return {"status": "ok", **summary}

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

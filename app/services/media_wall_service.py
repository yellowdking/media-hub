"""Media wall orchestration facade: subscriptions, completion sync, alerts, and delegation."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.clients.qbittorrent import QbClientPool
from app.clients.rss import RssClient
from app.db.repos import (
    DownloadsRepo,
    EmbyRepo,
    FeedsRepo,
    GapIgnoresRepo,
    LowRatingAlertsRepo,
    PendingIdentRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
)
from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.parser import parse_torrent_title
from app.domain.spec import (
    build_emby_auto_subscription_spec,
    check_auto_subscribe_eligibility,
    normalize_exclude_tags,
    normalize_resolution,
    tag_to_sub_fields,
)
from app.services import media_wall_views
from app.services.auto_download_planner import AutoDownloadPlanner
from app.services.identification_service import IdentificationService
from app.services.rss_ingest_service import RssIngestService
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)


class MediaWallService:
    """Coordinate poster-wall views and subscriptions, delegating RSS, downloads, and identification."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        feeds_repo: FeedsRepo,
        rss_items_repo: RssItemsRepo,
        catalog_repo: TmdbCatalogRepo,
        subs_repo: SubscriptionsRepo,
        pending_ident_repo: PendingIdentRepo,
        downloads_repo: DownloadsRepo,
        qb_repo: QbRepo,
        renamer_repo: RenamerRepo,
        emby_repo: EmbyRepo,
        qb_pool: QbClientPool,
        rss_client: RssClient,
        tmdb_resolver: TmdbResolver,
        icons_dir: Path,
        gap_ignores_repo: GapIgnoresRepo | None = None,
        low_rating_alerts_repo: LowRatingAlertsRepo | None = None,
        cd2_cleanup_service: Any = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.feeds_repo = feeds_repo
        self.rss_items_repo = rss_items_repo
        self.catalog_repo = catalog_repo
        self.subs_repo = subs_repo
        self.pending_ident_repo = pending_ident_repo
        self.downloads_repo = downloads_repo
        self.qb_repo = qb_repo
        self.renamer_repo = renamer_repo
        self.emby_repo = emby_repo
        self.qb_pool = qb_pool
        self.rss_client = rss_client
        self.tmdb_resolver = tmdb_resolver
        self.icons_dir = icons_dir
        self.gap_ignores_repo = gap_ignores_repo or GapIgnoresRepo(settings_repo.db)
        self.low_rating_alerts_repo = low_rating_alerts_repo or LowRatingAlertsRepo(settings_repo.db)
        self.cd2_cleanup_service = cd2_cleanup_service

        self.planner = AutoDownloadPlanner(
            settings_repo=settings_repo,
            feeds_repo=feeds_repo,
            rss_items_repo=rss_items_repo,
            catalog_repo=catalog_repo,
            subs_repo=subs_repo,
            pending_ident_repo=pending_ident_repo,
            downloads_repo=downloads_repo,
            qb_repo=qb_repo,
            renamer_repo=renamer_repo,
            emby_repo=emby_repo,
            qb_pool=qb_pool,
            tmdb_resolver=tmdb_resolver,
        )
        self.rss_ingest = RssIngestService(
            settings_repo=settings_repo,
            feeds_repo=feeds_repo,
            rss_items_repo=rss_items_repo,
            catalog_repo=catalog_repo,
            subs_repo=subs_repo,
            rss_client=rss_client,
            tmdb_resolver=tmdb_resolver,
            icons_dir=icons_dir,
            run_auto_download_cb=self.run_auto_download,
        )
        self.ident_service = IdentificationService(
            settings_repo=settings_repo,
            rss_items_repo=rss_items_repo,
            catalog_repo=catalog_repo,
            pending_ident_repo=pending_ident_repo,
            downloads_repo=downloads_repo,
            qb_repo=qb_repo,
            qb_pool=qb_pool,
            tmdb_resolver=tmdb_resolver,
            subs_repo=subs_repo,
            renamer_repo=renamer_repo,
        )

    @property
    def qb_manager_service(self) -> Any:
        return self.ident_service.qb_manager_service

    @qb_manager_service.setter
    def qb_manager_service(self, value: Any) -> None:
        self.ident_service.qb_manager_service = value

    @property
    def renamer_service(self) -> Any:
        return self.planner.renamer_service

    @renamer_service.setter
    def renamer_service(self, value: Any) -> None:
        self.planner.renamer_service = value
        self.ident_service.renamer_service = value

    def ensure_feed_icon(self, feed: dict[str, Any]) -> str:
        return self.rss_ingest.ensure_feed_icon(feed)

    def poll_feed(self, feed_id: int, *, force: bool = False, run_after: bool = True) -> dict[str, Any]:
        return self.rss_ingest.poll_feed(feed_id, force=force, run_after=run_after)

    def poll_all_feeds(self, *, force: bool = False) -> dict[str, Any]:
        return self.rss_ingest.poll_all_feeds(force=force)

    def backfill_unresolved_rss_tmdb(self, *, max_api_queries: int = 50) -> dict[str, int]:
        return self.rss_ingest.backfill_unresolved_tmdb(max_api_queries=max_api_queries)

    def search_missing_via_rss(
        self,
        tmdb_id: int,
        title: str = "",
        *,
        original_title: str = "",
        force: bool = False,
        tmdb_kind: str = "tv",
        exclude_feeds: set[str] | None = None,
        run_auto_download: bool = True,
    ) -> dict[str, Any]:
        return self.rss_ingest.search_missing_via_rss(
            tmdb_id,
            title,
            original_title=original_title,
            force=force,
            tmdb_kind=tmdb_kind,
            exclude_feeds=exclude_feeds,
            run_auto_download=run_auto_download,
        )

    def get_qb_inventory(self, *, force_refresh: bool = False) -> dict[tuple[int, str, int, int], dict[str, Any]]:
        return self.planner.get_qb_inventory(force_refresh=force_refresh)

    def push_single_release(self, guid_key: str) -> dict[str, Any]:
        return self.planner.push_single_release(guid_key)

    def cleanup_superseded(self) -> dict[str, Any]:
        return self.planner.cleanup_superseded()

    def inspect_filename(self, raw_text: str) -> dict[str, Any]:
        return self.ident_service.inspect_filename(raw_text)

    def resolve_identification(self, **kwargs: Any) -> dict[str, Any]:
        return self.ident_service.resolve_identification(**kwargs)

    def clear_identification_mapping(self, *, raw_text: str = "", norm_keys: list[str] | None = None) -> dict[str, Any]:
        return self.ident_service.clear_identification_mapping(raw_text=raw_text, norm_keys=norm_keys)

    def _collect_media_groups(
        self,
        *,
        cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        chase_policy: dict[str, Any] | None = None,
        persist_bindings: bool = True,
    ) -> tuple[dict[tuple[int, str], dict[str, Any]], list[dict[str, Any]]]:
        return media_wall_views.collect_media_groups(
            self,
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            chase_policy=chase_policy,
            persist_bindings=persist_bindings,
        )

    def build_wall(
        self,
        *,
        category: str = "all",
        filter_mode: str = "all",
        search: str = "",
        refresh_qb: bool = False,
    ) -> dict[str, Any]:
        return media_wall_views.build_wall(
            self, category=category, filter_mode=filter_mode, search=search, refresh_qb=refresh_qb
        )

    def build_following_wall(
        self,
        *,
        state: str = "active",
        category: str = "all",
        search: str = "",
        refresh_qb: bool = False,
    ) -> dict[str, Any]:
        return media_wall_views.build_following_wall(
            self, state=state, category=category, search=search, refresh_qb=refresh_qb
        )

    def get_media_detail(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any]:
        return media_wall_views.get_media_detail(self, tmdb_id, tmdb_kind)

    def _has_unseen_new_season_or_ep(
        self,
        tid: int,
        grp: dict[str, Any] | None,
        emby_eps_map: dict[tuple[int, int], Any],
        offset_rules: list[dict[str, Any]],
        *,
        cat_row: dict[str, Any] | None = None,
    ) -> bool:
        """Detect if RSS carries a newer season/episode beyond what Emby currently holds."""
        if not grp or not emby_eps_map:
            return False
        max_emby_s = max(s for s, _ in emby_eps_map)
        max_emby_se = max(emby_eps_map)
        if cat_row is None:
            cat_row = self.catalog_repo.get(tid, "tv")
        known_max_s = int((cat_row or {}).get("number_of_seasons") or 0)
        cat_status = str((cat_row or {}).get("status") or "")
        is_ended_cat = bool((cat_row or {}).get("is_ended")) or cat_status in ("Ended", "Canceled")
        for row, parsed, _ in grp.get("items", []):
            raw_s = int(parsed.season or 1)
            cand_eps = list(parsed.episodes) or (
                list(range(1, int(parsed.pack_episode_count) + 1))
                if (parsed.is_complete_pack and parsed.pack_episode_count > 0)
                else []
            )
            if cand_eps:
                for raw_ep in cand_eps:
                    ms, me = map_and_normalize_episode(
                        [parsed.main_title, row["raw_title"]],
                        raw_s,
                        int(raw_ep),
                        offset_rules,
                        tmdb_id=tid,
                        cat_row=cat_row,
                    )
                    if is_ended_cat and known_max_s >= 1 and ms > known_max_s:
                        continue
                    if (ms, me) not in emby_eps_map and (ms > max_emby_s or (ms, me) > max_emby_se):
                        return True
            elif parsed.is_complete_pack:
                ms, _ = map_and_normalize_episode(
                    [parsed.main_title, row["raw_title"]], raw_s, 1, offset_rules, tmdb_id=tid, cat_row=cat_row
                )
                if is_ended_cat and known_max_s >= 1 and ms > known_max_s:
                    continue
                if ms > max_emby_s:
                    return True
        return False

    def sync_subscription_completion_states(
        self,
        *,
        refresh_tmdb: bool = False,
        grouped: dict[tuple[int, str], dict[str, Any]] | None = None,
        cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        emby_eps_by_tmdb: dict[int, dict[tuple[int, int], dict[str, Any]]] | None = None,
        offset_rules: list[dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        """Transition active <-> completed; auto-revive completed shows when a new season/episode appears."""
        subs = [s for s in self.subs_repo.list() if s["status"] in ("active", "completed")]
        if not subs:
            return {"to_completed": 0, "to_active": 0}
        if cat_map is None:
            cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        if emby_by_tmdb is None:
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        if emby_eps_by_tmdb is None:
            _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        if offset_rules is None:
            offset_rules = self.renamer_repo.list_rules(enabled_only=True)

        if refresh_tmdb:
            tmdb = self.tmdb_resolver.get_tmdb_client()
            if tmdb is not None:
                cutoff = datetime.now(timezone.utc) - timedelta(hours=12)
                stale_targets: list[tuple[str, dict[str, Any]]] = []
                for s in subs:
                    tid, tk = int(s["tmdb_id"]), str(s["tmdb_kind"])
                    cr = cat_map.get((tid, tk))
                    stale = cr is None
                    fetched_s = str((cr or {}).get("fetched_at") or "")
                    if cr and fetched_s:
                        try:
                            stale = datetime.fromisoformat(fetched_s) < cutoff
                        except Exception:
                            stale = True
                    if stale:
                        stale_targets.append((fetched_s, s))
                stale_targets.sort(key=lambda x: x[0])
                for _, s in stale_targets[:15]:
                    tid, tk = int(s["tmdb_id"]), str(s["tmdb_kind"])
                    try:
                        cat_map[(tid, tk)] = self.tmdb_resolver._fetch_and_store_catalog(
                            tmdb=tmdb, tmdb_id=tid, tmdb_kind=tk, parsed_media_type=s.get("category") or ""
                        )
                    except Exception:
                        pass

        to_completed = 0
        to_active = 0
        for s in subs:
            tid, tk = int(s["tmdb_id"]), str(s["tmdb_kind"])
            cr = cat_map.get((tid, tk))
            er = emby_by_tmdb.get(tid)
            if tk == "movie":
                ended = bool(er and str(er.get("category") or "") == "movie") or self.downloads_repo.has_download_for_tmdb(
                    tid, "movie"
                )
            elif grouped is not None and self._has_unseen_new_season_or_ep(
                tid, grouped.get((tid, tk)), emby_eps_by_tmdb.get(tid, {}), offset_rules, cat_row=cr
            ):
                ended = False
            else:
                tmdb_st = str((cr or {}).get("status") or "").lower()
                emby_st = str((er or {}).get("status") or "").lower()
                ended = bool((cr or {}).get("is_ended")) or tmdb_st in ("ended", "canceled") or emby_st == "ended"

            if ended and s["status"] == "active":
                self.subs_repo.set_status(tid, tk, "completed")
                to_completed += 1
            elif not ended and s["status"] == "completed":
                self.subs_repo.set_status(tid, tk, "active")
                to_active += 1
        return {"to_completed": to_completed, "to_active": to_active}

    def sync_auto_subscriptions(
        self,
        grouped: dict[tuple[int, str], dict[str, Any]] | None = None,
        *,
        cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        emby_eps_by_tmdb: dict[int, dict[tuple[int, int], dict[str, Any]]] | None = None,
        offset_rules: list[dict[str, Any]] | None = None,
        chase_policy: dict[str, Any] | None = None,
    ) -> int:
        """Auto-enroll in-Emby shows, Ep1 2160p HDR TV/donghua, and CR anime into Following."""
        if cat_map is None:
            cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        if emby_by_tmdb is None:
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        if chase_policy is None:
            chase_policy = self.settings_repo.get("chase_policy")
        hotlist_enabled = bool((self.settings_repo.get("hotlist") or {}).get("enabled", False))
        if grouped is None:
            grouped, _ = self._collect_media_groups(cat_map=cat_map, emby_by_tmdb=emby_by_tmdb, chase_policy=chase_policy)
        subs = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in self.subs_repo.list()}
        if emby_eps_by_tmdb is None:
            _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        if offset_rules is None:
            offset_rules = self.renamer_repo.list_rules(enabled_only=True)

        added = 0
        for key, grp in grouped.items():
            if key in subs:
                continue
            tid, tkind = key
            items = [(p, sp) for _, p, sp in grp["items"]]
            in_emby = bool(grp.get("emby_series_id"))
            auto_spec = (
                build_emby_auto_subscription_spec(grp["category"], items, chase_policy=chase_policy)
                if in_emby
                else check_auto_subscribe_eligibility(
                    grp["category"], items, chase_policy=chase_policy, hotlist_enabled=hotlist_enabled
                )
            )
            if auto_spec is None:
                continue

            cat_row = cat_map.get(key)
            emby_row = emby_by_tmdb.get(tid)
            if tkind == "movie":
                ended = bool(emby_row and str(emby_row.get("category") or "") == "movie") or self.downloads_repo.has_download_for_tmdb(
                    tid, "movie"
                )
            elif self._has_unseen_new_season_or_ep(tid, grp, emby_eps_by_tmdb.get(tid, {}), offset_rules, cat_row=cat_row):
                ended = False
            else:
                tmdb_st = str((cat_row or {}).get("status") or "").lower()
                emby_st = str((emby_row or {}).get("status") or "").lower()
                ended = bool((cat_row or {}).get("is_ended")) or tmdb_st in ("ended", "canceled") or emby_st == "ended"

            self.subs_repo.upsert(
                {
                    "tmdb_id": tid,
                    "tmdb_kind": tkind,
                    "category": grp["category"],
                    "title": grp["title"],
                    "poster_path": grp.get("poster_path") or "",
                    **auto_spec,
                    "status": "completed" if ended else "active",
                }
            )
            added += 1
        return added

    def sync_wall_state(self, *, refresh_tmdb: bool = False) -> dict[str, Any]:
        """Explicit write-path sync: backfill RSS bindings, auto-enroll eligible shows, and update completion states."""
        cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        offset_rules = self.renamer_repo.list_rules(enabled_only=True)
        chase_policy = self.settings_repo.get("chase_policy")
        grouped, _ = self._collect_media_groups(
            cat_map=cat_map, emby_by_tmdb=emby_by_tmdb, chase_policy=chase_policy, persist_bindings=True
        )
        added = self.sync_auto_subscriptions(
            grouped,
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            emby_eps_by_tmdb=emby_eps_by_tmdb,
            offset_rules=offset_rules,
            chase_policy=chase_policy,
        )
        comp = self.sync_subscription_completion_states(
            refresh_tmdb=refresh_tmdb,
            grouped=grouped,
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            emby_eps_by_tmdb=emby_eps_by_tmdb,
            offset_rules=offset_rules,
        )
        return {"ok": True, "auto_subscribed": added, **comp}

    def list_low_rating_alerts(
        self,
        *,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
        subs_by_key: dict[tuple[int, str], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return pending low-rating alerts enriched with Emby/CD2 paths using batch DB lookups."""
        rows = self.low_rating_alerts_repo.list(status="pending")
        if not rows:
            return []
        cd2_cfg = self.settings_repo.get("clouddrive2")
        media_library_dir = str(cd2_cfg.get("media_library_dir") or "").strip()
        delete_qb_default = bool(cd2_cfg.get("low_rating_delete_qb", True))
        if emby_by_tmdb is None:
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        if cat_map is None:
            cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        if subs_by_key is None:
            subs_by_key = {(int(s["tmdb_id"]), str(s["tmdb_kind"])): s for s in self.subs_repo.list()}

        out: list[dict[str, Any]] = []
        for row in rows:
            tid = int(row["tmdb_id"])
            tkind = str(row.get("tmdb_kind") or "tv")
            sub = subs_by_key.get((tid, tkind))
            last_error = str(row.get("last_error") or "")
            if sub is not None and sub.get("status") == "ignored" and not last_error:
                continue
            emby_row = emby_by_tmdb.get(tid)
            cat_row = cat_map.get((tid, tkind))
            emby_path = str((emby_row or {}).get("path") or row.get("emby_path") or "")
            emby_sid = str((emby_row or {}).get("emby_series_id") or "")
            cloud_path = str(row.get("cloud_path") or "")
            if self.cd2_cleanup_service is not None:
                _, live_emby, live_cloud = self.cd2_cleanup_service.resolve_media_cloud_path(
                    tid,
                    tmdb_kind=tkind,
                    emby_path=emby_path,
                    emby_series_id=emby_sid,
                    media_library_dir=media_library_dir,
                    emby_by_tmdb=emby_by_tmdb,
                    cfg=cd2_cfg,
                )
                if live_emby:
                    emby_path = live_emby
                if live_cloud:
                    cloud_path = live_cloud
            poster_path = (cat_row or {}).get("poster_path") or (sub or {}).get("poster_path") or ""
            out.append(
                {
                    "id": int(row["id"]),
                    "tmdb_id": tid,
                    "tmdb_kind": tkind,
                    "title": str(row.get("title") or (cat_row or {}).get("title") or f"TMDB {tid}"),
                    "douban_id": str(row.get("douban_id") or ""),
                    "douban_rating": float(row.get("douban_rating") or 0.0),
                    "douban_rating_count": int(row.get("douban_rating_count") or 0),
                    "min_rating": float(row.get("min_rating") or 6.5),
                    "emby_path": emby_path,
                    "cloud_path": cloud_path,
                    "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
                    "media_library_dir": media_library_dir,
                    "delete_qb_default": delete_qb_default,
                    "poster_url": media_wall_views.poster_url(poster_path=poster_path, emby_series_id=emby_sid),
                    "last_error": last_error,
                    "updated_at": str(row.get("updated_at") or ""),
                }
            )
        return out

    def drop_low_rating_alert(
        self,
        alert_id: int,
        *,
        delete_cloud: bool = True,
        delete_qb: bool | None = None,
    ) -> dict[str, Any]:
        """Confirm dropping a low-rating show: cancel chase, optionally delete qB tasks and CD2 dir."""
        alert = self.low_rating_alerts_repo.get(alert_id)
        if alert is None:
            raise ValueError("低分预警记录不存在")
        tid = int(alert["tmdb_id"])
        tkind = str(alert.get("tmdb_kind") or "tv")

        if self.cd2_cleanup_service is not None:
            res = self.cd2_cleanup_service.delete_low_rating_media(
                tid,
                tkind,
                delete_cloud=delete_cloud,
                delete_qb=delete_qb,
                subs_repo=self.subs_repo,
                pending_ident_repo=self.pending_ident_repo,
                catalog_repo=self.catalog_repo,
                cloud_path_override=str(alert.get("cloud_path") or ""),
                emby_path_override=str(alert.get("emby_path") or ""),
            )
        else:
            self.unsubscribe_media(tid, tkind, ignore=True)
            res = {
                "ok": True,
                "tmdb_id": tid,
                "tmdb_kind": tkind,
                "subscription_ignored": True,
                "qb_deleted": 0,
                "qb_errors": [],
                "cloud_status": "skipped",
                "cloud_path": str(alert.get("cloud_path") or ""),
                "cloud_error": "",
                "errors": [],
            }

        final_cloud = str(res.get("cloud_path") or alert.get("cloud_path") or "")
        if res.get("ok"):
            updated = self.low_rating_alerts_repo.mark_status(alert_id, "dropped", cloud_path=final_cloud, last_error="")
        else:
            updated = self.low_rating_alerts_repo.mark_status(
                alert_id, "pending", cloud_path=final_cloud, last_error="; ".join(res.get("errors") or [])
            )
        return {"alert": updated, **res}

    def keep_low_rating_alert(self, alert_id: int) -> dict[str, Any]:
        """Mark a low-rating alert as kept so the user is never prompted for it again."""
        alert = self.low_rating_alerts_repo.get(alert_id)
        if alert is None:
            raise ValueError("低分预警记录不存在")
        updated = self.low_rating_alerts_repo.mark_status(alert_id, "kept", last_error="")
        return {"ok": True, "alert": updated}

    def _ensure_subscribe_catalog(self, tid: int, tkind: str, payload: dict[str, Any]) -> dict[str, Any]:
        cat_row = self.catalog_repo.get(tid, tkind)
        if cat_row is not None:
            return cat_row
        tmdb = self.tmdb_resolver.get_tmdb_client()
        if tmdb is not None:
            try:
                details = tmdb.get_movie_details(tid) if tkind == "movie" else tmdb.get_tv_details(tid)
            except Exception as exc:
                raise LookupError(f"TMDB 条目不存在: {tkind}/{tid}") from exc
            if not details or not details.get("id"):
                raise LookupError(f"TMDB 条目不存在: {tkind}/{tid}")
            return self.tmdb_resolver._fetch_and_store_catalog(
                tmdb=None, tmdb_id=tid, tmdb_kind=tkind, parsed_media_type=payload.get("category") or "", fallback_raw=details
            )
        emby_match = any(r.get("tmdb_id") is not None and int(r["tmdb_id"]) == tid for r in self.emby_repo.list_series())
        if not (payload.get("title") or "").strip() and not emby_match:
            raise ValueError("未配置 TMDB API Key，无法验证该 TMDB ID")
        return self.tmdb_resolver._fetch_and_store_catalog(
            tmdb=None,
            tmdb_id=tid,
            tmdb_kind=tkind,
            parsed_media_type=payload.get("category") or "",
            fallback_raw={"name": payload.get("title") or "", "title": payload.get("title") or ""},
        )

    def _compute_only_new_fields(
        self, tid: int, tkind: str, cat_row: dict[str, Any], existing_sub: dict[str, Any] | None, only_new_arg: Any
    ) -> dict[str, Any]:
        if only_new_arg is False:
            return {"only_new": False, "anchor_season": 0, "anchor_episode": 0}
        if only_new_arg is not True:
            return {}
        should_set_anchor = (
            not existing_sub
            or not existing_sub.get("only_new")
            or (int(existing_sub.get("anchor_season") or 0) == 0 and int(existing_sub.get("anchor_episode") or 0) == 0)
        )
        if not should_set_anchor:
            return {"only_new": True}
        _, ep_by_tmdb = self.emby_repo.get_all_episodes_map()
        emby_eps_tid = ep_by_tmdb.get(tid, {})
        if emby_eps_tid:
            anc_s, anc_e = max(emby_eps_tid.keys())
        else:
            cand_pairs = set(media_wall_views.parse_aired_set(cat_row.get("aired_episodes") or []))
            for r in self.rss_items_repo.list(limit=1000):
                if int(r.get("tmdb_id") or 0) == tid and r.get("tmdb_kind") == tkind:
                    pr = parse_torrent_title(r["raw_title"])
                    for ep_n in pr.episodes or []:
                        if ep_n > 0:
                            cand_pairs.add((int(pr.season or 1), int(ep_n)))
            if cand_pairs:
                ms_max, me_max = max(cand_pairs)
                anc_s, anc_e = ms_max, max(0, me_max - 1)
            else:
                anc_s, anc_e = 0, 0
        return {"only_new": True, "anchor_season": anc_s, "anchor_episode": anc_e}

    def subscribe_media(self, payload: dict[str, Any]) -> dict[str, Any]:
        tid = int(payload["tmdb_id"])
        if tid <= 0:
            raise ValueError("无效的 TMDB ID")
        tkind = str(payload.get("tmdb_kind") or "tv")
        if tkind not in ("tv", "movie"):
            raise ValueError("tmdb_kind 仅支持 tv 或 movie")
        cat_row = self._ensure_subscribe_catalog(tid, tkind, payload)
        init_ended = tkind == "tv" and (
            bool(cat_row.get("is_ended")) or str(cat_row.get("status") or "").lower() in ("ended", "canceled")
        )
        self.tmdb_resolver.refresh_indexes()

        unlinked_gks: list[str] = []
        for r in self.rss_items_repo.list(limit=1000):
            if r.get("tmdb_id") is not None:
                continue
            p = parse_torrent_title(r["raw_title"], site_name=r.get("feed_name", ""), rss_category=r.get("rss_category", ""))
            res_chk = self.tmdb_resolver.resolve_parsed(p, allow_api=False)
            if res_chk.get("confident") and int(res_chk.get("tmdb_id") or 0) == tid and res_chk.get("tmdb_kind") == tkind:
                unlinked_gks.append(r["guid_key"])
        if unlinked_gks:
            self.rss_items_repo.bind_tmdb_for_guid_keys(unlinked_gks, tid, tkind)

        existing_sub = self.subs_repo.get(tid, tkind)
        sub_extra = self._compute_only_new_fields(tid, tkind, cat_row, existing_sub, payload.get("only_new"))

        t_res = normalize_resolution(payload.get("target_resolution") or "2160p") or "2160p"
        raw_excl = payload.get("exclude_tags")
        if raw_excl is not None:
            excl_tags = normalize_exclude_tags(raw_excl)
            allow_dv_val = "DV" not in excl_tags
        else:
            allow_dv_val = bool(payload.get("allow_dv", False))
            excl_tags = [] if allow_dv_val else ["DV"]

        if payload.get("min_tag"):
            tag_f = tag_to_sub_fields(str(payload["min_tag"]), excl_tags)
            t_dr, t_hfr, excl_tags, allow_dv_val = tag_f["target_dr"], tag_f["target_hfr"], tag_f["exclude_tags"], tag_f["allow_dv"]
        else:
            t_dr = str(payload.get("target_dr") or "HDR").upper()
            t_hfr = bool(payload.get("target_hfr", False))

        t_plat = str(payload.get("target_platform") or "").strip()
        default_key = f"{(t_plat + ':') if t_plat else ''}{t_res}:{'HDR:60FPS' if t_hfr else t_dr}"

        sub = self.subs_repo.upsert(
            {
                "tmdb_id": tid,
                "tmdb_kind": tkind,
                "category": payload.get("category") or cat_row.get("category") or "tv",
                "title": payload.get("title") or cat_row.get("title") or f"TMDB {tid}",
                "poster_path": cat_row.get("poster_path") or "",
                "target_spec_key": payload.get("target_spec_key") or default_key,
                "target_resolution": t_res,
                "target_dr": t_dr,
                "target_hfr": t_hfr,
                "target_platform": t_plat,
                "sdr_fallback": bool(payload.get("sdr_fallback", True)),
                "allow_dv": allow_dv_val,
                "exclude_tags": excl_tags,
                **sub_extra,
                "status": "completed" if init_ended else "active",
                "source": "manual",
            }
        )
        search_res = None
        if payload.get("run_now", True) and tkind == "tv":
            has_local_rss = any(
                int(r.get("tmdb_id") or 0) == tid and r.get("tmdb_kind") == tkind for r in self.rss_items_repo.list(limit=1000)
            )
            if not has_local_rss:
                try:
                    search_res = self.search_missing_via_rss(
                        tid, sub["title"], original_title=cat_row.get("original_title") or "", force=False, tmdb_kind=tkind
                    )
                except Exception as exc:
                    logger.debug("订阅后自动补搜失败 (%s): %s", sub["title"], exc)
        run_res = self.run_auto_download(only_tmdb=(tid, tkind)) if payload.get("run_now", True) else None
        return {"subscription": sub, "auto_download": run_res, "search_rss": search_res}

    def unsubscribe_media(self, tmdb_id: int, tmdb_kind: str = "tv", *, ignore: bool = False) -> dict[str, Any]:
        if ignore:
            cat_row = self.catalog_repo.get(int(tmdb_id), tmdb_kind)
            self.subs_repo.upsert(
                {
                    "tmdb_id": int(tmdb_id),
                    "tmdb_kind": tmdb_kind,
                    "category": (cat_row or {}).get("category", "tv"),
                    "title": (cat_row or {}).get("title", f"TMDB {tmdb_id}"),
                    "poster_path": (cat_row or {}).get("poster_path", ""),
                    "status": "ignored",
                    "source": "manual",
                }
            )
        else:
            existing = self.subs_repo.get(int(tmdb_id), tmdb_kind)
            if existing:
                self.subs_repo.set_status(int(tmdb_id), tmdb_kind, "paused")
        return {"ok": True}

    def run_auto_download(
        self,
        *,
        only_tmdb: tuple[int, str] | None = None,
        immediate_start: bool = False,
        exclude_hashes: set[str] | None = None,
        exclude_download_ids: set[int] | None = None,
        require_disk_ok: bool = False,
    ) -> dict[str, Any]:
        grouped, _ = self._collect_media_groups(persist_bindings=True)
        auto_subscribed = self.sync_auto_subscriptions(grouped)
        self.sync_subscription_completion_states(refresh_tmdb=(only_tmdb is None), grouped=grouped)
        res = self.planner.run_auto_download(
            grouped=grouped,
            only_tmdb=only_tmdb,
            immediate_start=immediate_start,
            exclude_hashes=exclude_hashes,
            exclude_download_ids=exclude_download_ids,
            require_disk_ok=require_disk_ok,
        )
        res["auto_subscribed"] = auto_subscribed
        return res

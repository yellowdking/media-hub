"""Poster-wall aggregation, spec subscriptions, and orchestration facade over RSS/Planner/Identification."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.clients.qbittorrent import QbClientPool
from app.clients.rss import RssClient
from app.db.repositories import (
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
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.spec import (
    SpecProfile,
    build_emby_auto_subscription_spec,
    build_spec_profile,
    check_auto_subscribe_eligibility,
    is_item_eligible_untracked,
    map_and_normalize_episode,
    normalize_exclude_tags,
    normalize_resolution,
    tag_to_sub_fields,
)
from app.domain.target_scope import is_client_in_chase_scope, list_chase_targets
from app.services.auto_download_planner import AutoDownloadPlanner
from app.services.identification_service import IdentificationService
from app.services.rss_ingest_service import RssIngestService
from app.services.tmdb_resolver import TmdbResolver, classify_tmdb_category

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

    @staticmethod
    def _parse_aired_set(aired_list: list[Any]) -> set[tuple[int, int]]:
        out: set[tuple[int, int]] = set()
        for item in aired_list or []:
            if isinstance(item, dict):
                s_num = int(item.get("season") or 1)
                e_num = int(item.get("episode") or 0)
                if e_num > 0:
                    out.add((s_num, e_num))
            elif isinstance(item, int) and item > 0:
                out.add((1, int(item)))
            elif isinstance(item, str):
                txt = item.strip()
                m = re.search(r"S(\d+)E(\d+)", txt, re.IGNORECASE)
                if m:
                    out.add((int(m.group(1)), int(m.group(2))))
                elif txt.isdigit() and int(txt) > 0:
                    out.add((1, int(txt)))
        return out

    def _build_ignores_index(
        self,
    ) -> tuple[dict[int, int], dict[int, dict[int, int]], dict[int, dict[tuple[int, int], int]]]:
        show_ig: dict[int, int] = {}
        season_ig: dict[int, dict[int, int]] = {}
        ep_ig: dict[int, dict[tuple[int, int], int]] = {}
        for ig in self.gap_ignores_repo.list():
            sk = str(ig.get("show_key") or "")
            tid = ig.get("tmdb_id")
            if tid is None and sk.startswith("tmdb:") and sk[5:].isdigit():
                tid = int(sk[5:])
            if tid is None:
                continue
            tid_i = int(tid)
            s_num = int(ig.get("season") or 0)
            e_num = int(ig.get("episode") or 0)
            iid = int(ig["id"])
            if s_num == 0 and e_num == 0:
                show_ig[tid_i] = iid
            elif e_num == 0:
                season_ig.setdefault(tid_i, {})[s_num] = iid
            else:
                ep_ig.setdefault(tid_i, {})[(s_num, e_num)] = iid
        return show_ig, season_ig, ep_ig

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

    def _poster_url(self, *, poster_path: str, emby_series_id: str) -> str:
        if poster_path:
            return f"/api/wall/poster/tmdb?path={quote(poster_path, safe='/')}"
        if emby_series_id:
            return f"/api/wall/poster/emby/{quote(emby_series_id)}"
        return ""

    def _collect_media_groups(
        self,
        *,
        cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        chase_policy: dict[str, Any] | None = None,
        persist_bindings: bool = True,
    ) -> tuple[dict[tuple[int, str], dict[str, Any]], list[dict[str, Any]]]:
        """Group cached RSS items by resolved (tmdb_id, tmdb_kind), returning unrecognized groups separately."""
        self.tmdb_resolver.ensure_loaded()
        all_enabled = self.feeds_repo.list(enabled_only=True)
        chase_ids = {int(f["id"]) for f in all_enabled if bool(f.get("for_chase", True))}
        backfill_only_ids = {
            int(f["id"])
            for f in all_enabled
            if not bool(f.get("for_chase", True)) and bool(f.get("for_backfill", False))
        }
        enabled_ids = sorted(chase_ids | backfill_only_ids)
        raw_items = self.rss_items_repo.list(feed_ids=enabled_ids or None, limit=3000) if enabled_ids else []
        tracked_sub_keys = (
            {
                (int(s["tmdb_id"]), str(s.get("tmdb_kind") or "tv"))
                for s in self.subs_repo.list()
                if s.get("status") in ("active", "completed")
            }
            if backfill_only_ids
            else set()
        )
        if cat_map is None:
            cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        if emby_by_tmdb is None:
            emby_rows = self.emby_repo.list_series()
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in emby_rows if r.get("tmdb_id") is not None}
        if chase_policy is None:
            chase_policy = self.settings_repo.get("chase_policy")

        grouped: dict[tuple[int, str], dict[str, Any]] = {}
        unrecognized: dict[str, dict[str, Any]] = {}
        pending_binds: dict[tuple[int, str], list[str]] = {}

        for row in raw_items:
            row_fid = int(row.get("feed_id") or 0)
            is_backfill_only = row_fid in backfill_only_ids
            if is_backfill_only:
                if row.get("tmdb_id") is None:
                    continue
                if (int(row["tmdb_id"]), str(row.get("tmdb_kind") or "tv")) not in tracked_sub_keys:
                    continue
            parsed = parse_torrent_title(
                row["raw_title"],
                site_name=row.get("feed_name", ""),
                rss_category=row.get("rss_category", ""),
                enclosure_bytes=int(row.get("enclosure_bytes", 0) or 0),
            )
            if parsed.media_type == "short_drama":
                continue

            tid = row.get("tmdb_id")
            tkind = (row.get("tmdb_kind") or "").strip()

            if tid is None:
                res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
                if res.get("confident") and res.get("tmdb_id"):
                    tid = int(res["tmdb_id"])
                    tkind = str(res["tmdb_kind"])
                    pending_binds.setdefault((tid, tkind), []).append(row["guid_key"])

            if tid is None:
                est_cat = parsed.media_type if parsed.media_type != "unknown" else "tv"
                sp_unrec = build_spec_profile(parsed, est_cat)
                if not is_item_eligible_untracked(est_cat, parsed, sp_unrec, chase_policy=chase_policy):
                    continue
                title_guess = parsed.title_cn or parsed.title_en or parsed.main_title or row["raw_title"]
                nk = norm_title(title_guess) or row["guid_key"]
                ug = unrecognized.get(nk)
                if ug is None:
                    unrecognized[nk] = {
                        "norm_key": nk,
                        "title_guess": title_guess,
                        "title_en": parsed.title_en,
                        "year": parsed.year,
                        "category": est_cat,
                        "sample_raw_title": row["raw_title"],
                        "feed_name": row.get("feed_name", ""),
                        "guid_keys": [row["guid_key"]],
                        "count": 1,
                    }
                else:
                    ug["guid_keys"].append(row["guid_key"])
                    ug["count"] += 1
                continue

            tid_int = int(tid)
            tk = tkind or ("movie" if parsed.media_type == "movie" else "tv")
            key = (tid_int, tk)
            cat_row = cat_map.get(key)
            emby_row = emby_by_tmdb.get(tid_int)

            if (emby_row or {}).get("category") == "donghua":
                category = "donghua"
            else:
                category = (
                    (cat_row or {}).get("category")
                    or (emby_row or {}).get("category")
                    or classify_tmdb_category(tk, [], parsed.media_type)
                )

            sp = build_spec_profile(parsed, category)
            grp = grouped.get(key)
            if grp is None:
                poster_path = (cat_row or {}).get("poster_path") or ""
                emby_sid = (emby_row or {}).get("emby_series_id") or ""
                grp = {
                    "tmdb_id": tid_int,
                    "tmdb_kind": tk,
                    "category": category,
                    "title": (cat_row or {}).get("title")
                    or (emby_row or {}).get("title")
                    or parsed.title_cn
                    or parsed.title_en
                    or parsed.main_title,
                    "original_title": (cat_row or {}).get("original_title")
                    or (emby_row or {}).get("original_title")
                    or parsed.title_en,
                    "year": (cat_row or {}).get("year") or (emby_row or {}).get("year") or parsed.year,
                    "poster_path": poster_path,
                    "overview": (cat_row or {}).get("overview") or "",
                    "status": (cat_row or {}).get("status") or (emby_row or {}).get("status") or "",
                    "emby_series_id": emby_sid,
                    "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
                    "poster_url": self._poster_url(poster_path=poster_path, emby_series_id=emby_sid),
                    "items": [],
                }
                grouped[key] = grp

            grp["items"].append((row, parsed, sp))

        if persist_bindings:
            for (b_tid, b_tk), gks in pending_binds.items():
                self.rss_items_repo.bind_tmdb_for_guid_keys(gks, b_tid, b_tk)

        return grouped, list(unrecognized.values())

    def purge_short_drama_cache(self) -> dict[str, int]:
        """Remove legacy short-drama entries from rss_items and pending_identifications."""
        gks: list[str] = []
        for row in self.rss_items_repo.list(limit=5000):
            p = parse_torrent_title(
                row["raw_title"],
                site_name=row.get("feed_name", ""),
                rss_category=row.get("rss_category", ""),
            )
            if p.media_type == "short_drama":
                gks.append(row["guid_key"])
        deleted_rss = self.rss_items_repo.delete_by_guid_keys(gks)
        dismissed_pending = self.pending_ident_repo.dismiss_by_category("short_drama")
        for pend in self.pending_ident_repo.list(status="pending"):
            p = parse_torrent_title(pend.get("raw_title") or "")
            if p.media_type == "short_drama":
                self.pending_ident_repo.dismiss(int(pend["id"]))
                dismissed_pending += 1
        return {"deleted_rss": deleted_rss, "dismissed_pending": dismissed_pending}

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
                            tmdb=tmdb,
                            tmdb_id=tid,
                            tmdb_kind=tk,
                            parsed_media_type=s.get("category") or "",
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
                in_emby_movie = bool(er and str(er.get("category") or "") == "movie")
                ended = in_emby_movie or self.downloads_repo.has_download_for_tmdb(tid, "movie")
            elif grouped is not None and self._has_unseen_new_season_or_ep(
                tid,
                grouped.get((tid, tk)),
                emby_eps_by_tmdb.get(tid, {}),
                offset_rules,
                cat_row=cr,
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
            grouped, _ = self._collect_media_groups(
                cat_map=cat_map,
                emby_by_tmdb=emby_by_tmdb,
                chase_policy=chase_policy,
            )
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
                    grp["category"],
                    items,
                    chase_policy=chase_policy,
                    hotlist_enabled=hotlist_enabled,
                )
            )
            if auto_spec is None:
                continue

            cat_row = cat_map.get(key)
            emby_row = emby_by_tmdb.get(tid)
            if tkind == "movie":
                in_emby_movie = bool(emby_row and str(emby_row.get("category") or "") == "movie")
                ended = in_emby_movie or self.downloads_repo.has_download_for_tmdb(tid, "movie")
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

    def _qb_badge_text(self, qb_info: dict[str, Any] | None) -> str:
        if not qb_info:
            return ""
        prog = float(qb_info.get("progress") or 0.0)
        if prog >= 1.0:
            return "做种中"
        if qb_info.get("state") in ("stoppedDL", "pausedDL"):
            return "待启动"
        return f"下载中 {int(prog * 100)}%"

    def sync_wall_state(self, *, refresh_tmdb: bool = False) -> dict[str, Any]:
        """Explicit write-path sync: backfill RSS bindings, auto-enroll eligible shows, and update completion states."""
        cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        offset_rules = self.renamer_repo.list_rules(enabled_only=True)
        chase_policy = self.settings_repo.get("chase_policy")
        grouped, _ = self._collect_media_groups(
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            chase_policy=chase_policy,
            persist_bindings=True,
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

    def build_wall(
        self,
        *,
        category: str = "all",
        filter_mode: str = "all",
        search: str = "",
        refresh_qb: bool = False,
        limit: int = 240,
        offset: int = 0,
        pending_rss_limit: int = 50,
        pending_rss_offset: int = 0,
    ) -> dict[str, Any]:
        """Home poster wall: strictly read-only view of unsubscribed, non-Emby candidates."""
        self.get_qb_inventory(force_refresh=refresh_qb)
        cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        chase_policy = self.settings_repo.get("chase_policy")
        grouped, unrec_groups = self._collect_media_groups(
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            chase_policy=chase_policy,
            persist_bindings=False,
        )
        subs = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in self.subs_repo.list()}
        chase_targets = list_chase_targets(self.settings_repo)

        cat_counts = {"all": 0, "tv": 0, "anime": 0, "donghua": 0, "variety": 0, "doc": 0, "movie": 0}
        cards: list[dict[str, Any]] = []
        search_low = search.strip().lower()

        for key, grp in grouped.items():
            sub = subs.get(key)
            if sub and sub["status"] in ("active", "completed", "ignored"):
                continue
            if grp.get("emby_series_id"):
                continue

            cat = grp["category"] if grp["category"] in cat_counts else "tv"
            qb_info = self.planner._qb_show_status.get(key)

            if not qb_info and not search_low:
                if not any(is_item_eligible_untracked(cat, p, sp, chase_policy=chase_policy) for _, p, sp in grp["items"]):
                    continue

            specs_map: dict[str, SpecProfile] = {}
            max_s, max_ep = 1, 0
            best_sp: SpecProfile | None = None
            for _, p, sp in grp["items"]:
                specs_map[sp.spec_key] = sp
                if best_sp is None or (sp.tier, sp.score) > (best_sp.tier, best_sp.score):
                    best_sp = sp
                s_num = int(p.season or 1)
                e_num = max(p.episodes) if p.episodes else 0
                if (s_num, e_num) > (max_s, max_ep):
                    max_s, max_ep = s_num, e_num

            latest_ep = f"S{max_s:02d}E{max_ep:02d}" if max_ep > 0 else (f"S{max_s:02d}" if grp["items"] and cat != "movie" else "")

            if filter_mode == "subscribed":
                continue
            if search_low:
                hay = f"{grp['title']} {grp['original_title']} {grp['tmdb_id']}".lower()
                if search_low not in hay:
                    continue

            cat_counts["all"] += 1
            cat_counts[cat] += 1

            if category != "all" and cat != category:
                continue

            cards.append(
                {
                    "tmdb_id": grp["tmdb_id"],
                    "tmdb_kind": grp["tmdb_kind"],
                    "category": cat,
                    "title": grp["title"],
                    "original_title": grp["original_title"],
                    "year": grp["year"],
                    "poster_url": grp["poster_url"],
                    "subscribed": False,
                    "sub_status": "",
                    "sub_spec_label": "",
                    "sub_platform": "",
                    "qb_status": self._qb_badge_text(qb_info),
                    "in_emby": False,
                    "emby_ep_count": 0,
                    "latest_ep_code": latest_ep,
                    "best_spec_badge": best_sp.label if best_sp else "",
                    "spec_count": len(specs_map),
                    "rss_item_count": len(grp["items"]),
                }
            )

        cards.sort(
            key=lambda c: (bool(c["qb_status"]), c["rss_item_count"], c["year"] or 0, int(c["tmdb_id"])),
            reverse=True,
        )

        qb_pending = self.pending_ident_repo.list(status="pending")
        filtered_qb = [
            p
            for p in qb_pending
            if p.get("category") != "short_drama"
            and (category == "all" or (p.get("category") or "tv") == category)
            and (not p.get("qb_client") or is_client_in_chase_scope(chase_targets, str(p["qb_client"])))
        ]
        filtered_rss = [
            r
            for r in unrec_groups
            if r.get("category") != "short_drama" and (category == "all" or (r.get("category") or "tv") == category)
        ]
        mode_cfg = self.settings_repo.get("mode")
        low_rating_alerts = self.list_low_rating_alerts(
            emby_by_tmdb=emby_by_tmdb,
            cat_map=cat_map,
            subs_by_key=subs,
        )
        eff_limit = max(1, min(int(limit), 500))
        eff_offset = max(0, int(offset))
        eff_pr_limit = max(1, min(int(pending_rss_limit), 200))
        eff_pr_offset = max(0, int(pending_rss_offset))
        paged_cards = cards[eff_offset : eff_offset + eff_limit]
        paged_pr = filtered_rss[eff_pr_offset : eff_pr_offset + eff_pr_limit]
        return {
            "mode": mode_cfg,
            "has_tmdb_key": self.tmdb_resolver.get_tmdb_client() is not None,
            "counts": cat_counts,
            "total_cards": len(cards),
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": (eff_offset + len(paged_cards)) < len(cards),
            "pending_ident_count": len(filtered_qb) + len(filtered_rss),
            "pending_qb": filtered_qb,
            "pending_rss_total": len(filtered_rss),
            "pending_rss": paged_pr,
            "low_rating_count": len(low_rating_alerts),
            "low_rating_alerts": low_rating_alerts,
            "cards": paged_cards,
        }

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
            emby_by_tmdb = {
                int(r["tmdb_id"]): r
                for r in self.emby_repo.list_series()
                if r.get("tmdb_id") is not None
            }
        if cat_map is None:
            cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        if subs_by_key is None:
            subs_by_key = {(int(s["tmdb_id"]), str(s["tmdb_kind"])): s for s in self.subs_repo.list()}

        out: list[dict[str, Any]] = []
        for row in rows:
            tid = int(row["tmdb_id"])
            tkind = str(row.get("tmdb_kind") or "tv")
            sub = subs_by_key.get((tid, tkind))
            drop_requested = bool(row.get("drop_requested"))
            last_error = str(row.get("last_error") or "")
            if sub is not None and sub.get("status") == "ignored" and not drop_requested and not last_error:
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
                    "poster_url": self._poster_url(poster_path=poster_path, emby_series_id=emby_sid),
                    "last_error": last_error,
                    "qb_cleanup_status": str(row.get("qb_cleanup_status") or "pending"),
                    "cloud_cleanup_status": str(row.get("cloud_cleanup_status") or "pending"),
                    "drop_requested": drop_requested,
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
        delete_qb_files: bool = True,
    ) -> dict[str, Any]:
        """Confirm dropping a low-rating show: cancel chase, optionally delete qB tasks and CD2 dir."""
        alert = self.low_rating_alerts_repo.get(alert_id)
        if alert is None:
            raise ValueError("低分预警记录不存在")
        tid = int(alert["tmdb_id"])
        tkind = str(alert.get("tmdb_kind") or "tv")
        prev_qb_status = str(alert.get("qb_cleanup_status") or "pending")
        prev_cloud_status = str(alert.get("cloud_cleanup_status") or "pending")
        skip_qb = bool(alert.get("drop_requested")) and prev_qb_status == "done"
        skip_cloud = bool(alert.get("drop_requested")) and prev_cloud_status == "done"

        if self.cd2_cleanup_service is not None:
            res = self.cd2_cleanup_service.delete_low_rating_media(
                tid,
                tkind,
                delete_cloud=delete_cloud,
                delete_qb=delete_qb,
                delete_qb_files=delete_qb_files,
                skip_qb=skip_qb,
                skip_cloud=skip_cloud,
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
                "qb_status": "skipped",
                "qb_deleted": 0,
                "qb_skipped": 0,
                "qb_errors": [],
                "cloud_status": "skipped",
                "cloud_path": str(alert.get("cloud_path") or ""),
                "cloud_error": "",
                "errors": [],
            }

        qb_step = "done" if skip_qb else str(res.get("qb_status") or "skipped")
        raw_cloud_st = str(res.get("cloud_status") or "skipped")
        if skip_cloud:
            cloud_step = "done"
        elif raw_cloud_st in ("deleted", "already_absent", "skipped_not_found"):
            cloud_step = "done"
        elif raw_cloud_st == "skipped":
            cloud_step = "skipped"
        else:
            cloud_step = "failed"

        final_cloud = str(res.get("cloud_path") or alert.get("cloud_path") or "")
        if res.get("ok"):
            updated = self.low_rating_alerts_repo.mark_status(
                alert_id,
                "dropped",
                cloud_path=final_cloud,
                last_error="",
                qb_cleanup_status=qb_step,
                cloud_cleanup_status=cloud_step,
                drop_requested=True,
            )
        else:
            updated = self.low_rating_alerts_repo.mark_status(
                alert_id,
                "pending",
                cloud_path=final_cloud,
                last_error="; ".join(res.get("errors") or []),
                qb_cleanup_status=qb_step,
                cloud_cleanup_status=cloud_step,
                drop_requested=True,
            )
        return {"alert": updated, **res}

    def keep_low_rating_alert(self, alert_id: int) -> dict[str, Any]:
        """Mark a low-rating alert as kept so the user is never prompted for it again."""
        alert = self.low_rating_alerts_repo.get(alert_id)
        if alert is None:
            raise ValueError("低分预警记录不存在")
        updated = self.low_rating_alerts_repo.mark_status(alert_id, "kept", last_error="")
        return {"ok": True, "alert": updated}

    def build_following_wall(
        self,
        *,
        state: str = "active",
        category: str = "all",
        search: str = "",
        refresh_qb: bool = False,
        limit: int = 240,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Dedicated following wall (strictly read-only), separated by active vs completed."""
        self.get_qb_inventory(force_refresh=refresh_qb)
        cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in self.catalog_repo.list_all()}
        emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
        _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        chase_policy = self.settings_repo.get("chase_policy")
        grouped, _ = self._collect_media_groups(
            cat_map=cat_map,
            emby_by_tmdb=emby_by_tmdb,
            chase_policy=chase_policy,
            persist_bindings=False,
        )
        subs = [s for s in self.subs_repo.list() if s["status"] in ("active", "completed")]
        show_ig, season_ig, ep_ig = self._build_ignores_index()
        upg_counts = self.downloads_repo.count_upgrades_by_tmdb()

        state_counts = {"active": 0, "completed": 0, "all": len(subs)}
        cat_counts = {"all": 0, "tv": 0, "anime": 0, "donghua": 0, "variety": 0, "doc": 0, "movie": 0}
        cards: list[dict[str, Any]] = []
        search_low = search.strip().lower()

        for sub in subs:
            st = str(sub["status"])
            if st in state_counts:
                state_counts[st] += 1
            if state != "all" and st != state:
                continue

            tid = int(sub["tmdb_id"])
            tkind = str(sub["tmdb_kind"])
            key = (tid, tkind)
            grp = grouped.get(key)
            cat_row = cat_map.get(key)
            emby_row = emby_by_tmdb.get(tid)

            raw_cat = (emby_row or {}).get("category") if (emby_row or {}).get("category") == "donghua" else (
                (grp or {}).get("category") or sub.get("category") or (cat_row or {}).get("category") or "tv"
            )
            cat = raw_cat if raw_cat in cat_counts else "tv"
            title = (cat_row or {}).get("title") or sub.get("title") or (grp or {}).get("title") or f"TMDB {tid}"
            orig = (cat_row or {}).get("original_title") or (grp or {}).get("original_title") or ""
            year = (cat_row or {}).get("year") or (emby_row or {}).get("year") or (grp or {}).get("year")
            if search_low and search_low not in f"{title} {orig} {tid}".lower():
                continue

            cat_counts["all"] += 1
            cat_counts[cat] += 1

            if category != "all" and cat != category:
                continue

            specs_map: dict[str, SpecProfile] = {}
            max_s, max_ep = 1, 0
            best_sp: SpecProfile | None = None
            for _, p, sp in (grp or {}).get("items", []):
                specs_map[sp.spec_key] = sp
                if best_sp is None or (sp.tier, sp.score) > (best_sp.tier, best_sp.score):
                    best_sp = sp
                s_num = int(p.season or 1)
                e_num = max(p.episodes) if p.episodes else 0
                if (s_num, e_num) > (max_s, max_ep):
                    max_s, max_ep = s_num, e_num

            latest_ep = f"S{max_s:02d}E{max_ep:02d}" if max_ep > 0 else (f"S{max_s:02d}" if grp and cat != "movie" else "")
            qb_info = self.planner._qb_show_status.get(key)
            poster_path = (cat_row or {}).get("poster_path") or sub.get("poster_path") or (grp or {}).get("poster_path") or ""
            emby_sid = (emby_row or {}).get("emby_series_id") or ""
            emby_cnt = int((emby_row or {}).get("episode_count") or 0)
            aired_set = self._parse_aired_set((cat_row or {}).get("aired_episodes") or [])
            anchor_s = int(sub.get("anchor_season") or 0)
            anchor_e = int(sub.get("anchor_episode") or 0)
            use_anchor = bool(sub.get("only_new")) and (anchor_s > 0 or anchor_e > 0)
            if use_anchor:
                aired_set = {(s_i, e_i) for (s_i, e_i) in aired_set if (s_i, e_i) > (anchor_s, anchor_e)}
            if tid in show_ig:
                eff_aired = set()
            else:
                s_igs = season_ig.get(tid, {})
                e_igs = ep_ig.get(tid, {})
                eff_aired = {
                    (s_i, e_i)
                    for (s_i, e_i) in aired_set
                    if s_i not in s_igs and (s_i, e_i) not in e_igs
                }
            aired_cnt = len(eff_aired)
            emby_eps_tid = emby_eps_by_tmdb.get(tid, {})
            if qb_info and 0.0 < float(qb_info.get("progress") or 0.0) < 1.0:
                prog_pct = max(1, min(99, round(float(qb_info["progress"]) * 100)))
            elif aired_cnt > 0:
                prog_pct = min(100, round(emby_cnt * 100 / aired_cnt))
            elif qb_info and float(qb_info.get("progress") or 0.0) >= 1.0:
                prog_pct = 100
            else:
                prog_pct = 0
            if aired_cnt > 0 and emby_cnt > 0:
                if emby_eps_tid:
                    missing_cnt = len([pair for pair in eff_aired if pair not in emby_eps_tid])
                else:
                    missing_cnt = max(0, aired_cnt - emby_cnt)
            else:
                missing_cnt = 0

            cards.append(
                {
                    "tmdb_id": tid,
                    "tmdb_kind": tkind,
                    "category": cat,
                    "title": title,
                    "original_title": orig,
                    "year": year,
                    "poster_url": self._poster_url(poster_path=poster_path, emby_series_id=emby_sid),
                    "subscribed": True,
                    "sub_status": st,
                    "sub_spec_label": sub["target_spec_key"],
                    "sub_platform": sub.get("target_platform", ""),
                    "qb_status": self._qb_badge_text(qb_info),
                    "in_emby": bool(emby_sid),
                    "emby_ep_count": emby_cnt,
                    "aired_ep_count": aired_cnt,
                    "progress_pct": prog_pct,
                    "missing_ep_count": missing_cnt,
                    "latest_ep_code": latest_ep,
                    "best_spec_badge": best_sp.label if best_sp else sub["target_spec_key"],
                    "spec_count": len(specs_map),
                    "rss_item_count": len((grp or {}).get("items", [])),
                    "upgrade_count": upg_counts.get(key, 0),
                }
            )

        cards.sort(
            key=lambda c: (bool(c["qb_status"]), c["rss_item_count"], c["emby_ep_count"], c["year"] or 0, int(c["tmdb_id"])),
            reverse=True,
        )
        eff_limit = max(1, min(int(limit), 500))
        eff_offset = max(0, int(offset))
        paged_cards = cards[eff_offset : eff_offset + eff_limit]
        return {
            "mode": self.settings_repo.get("mode"),
            "state": state,
            "state_counts": state_counts,
            "counts": cat_counts,
            "total_cards": len(cards),
            "limit": eff_limit,
            "offset": eff_offset,
            "has_more": (eff_offset + len(paged_cards)) < len(cards),
            "cards": paged_cards,
        }

    def _collect_single_media_group(
        self,
        tmdb_id: int,
        tmdb_kind: str,
        *,
        cat_row: dict[str, Any] | None,
        emby_row: dict[str, Any] | None,
        sub: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Collect RSS items for a single (tmdb_id, tmdb_kind) without scanning the entire RSS table."""
        tid_int = int(tmdb_id)
        all_enabled = self.feeds_repo.list(enabled_only=True)
        chase_ids = {int(f["id"]) for f in all_enabled if bool(f.get("for_chase", True))}
        backfill_only_ids = {
            int(f["id"])
            for f in all_enabled
            if not bool(f.get("for_chase", True)) and bool(f.get("for_backfill", False))
        }
        is_tracked_sub = bool(sub and sub.get("status") in ("active", "completed"))
        allowed_ids = chase_ids | (backfill_only_ids if is_tracked_sub else set())
        if not allowed_ids:
            return None

        raw_items = self.rss_items_repo.list_for_tmdb(tid_int, tmdb_kind)
        if not raw_items:
            return None

        grp: dict[str, Any] | None = None
        for row in raw_items:
            if int(row.get("feed_id") or 0) not in allowed_ids:
                continue
            parsed = parse_torrent_title(
                row["raw_title"],
                site_name=row.get("feed_name", ""),
                rss_category=row.get("rss_category", ""),
                enclosure_bytes=int(row.get("enclosure_bytes", 0) or 0),
            )
            if parsed.media_type == "short_drama":
                continue

            if (emby_row or {}).get("category") == "donghua":
                category = "donghua"
            else:
                category = (
                    (cat_row or {}).get("category")
                    or (emby_row or {}).get("category")
                    or classify_tmdb_category(tmdb_kind, [], parsed.media_type)
                )
            sp = build_spec_profile(parsed, category)
            if grp is None:
                poster_path = (cat_row or {}).get("poster_path") or ""
                emby_sid = (emby_row or {}).get("emby_series_id") or ""
                grp = {
                    "tmdb_id": tid_int,
                    "tmdb_kind": tmdb_kind,
                    "category": category,
                    "title": (cat_row or {}).get("title")
                    or (emby_row or {}).get("title")
                    or parsed.title_cn
                    or parsed.title_en
                    or parsed.main_title,
                    "original_title": (cat_row or {}).get("original_title")
                    or (emby_row or {}).get("original_title")
                    or parsed.title_en,
                    "year": (cat_row or {}).get("year") or (emby_row or {}).get("year") or parsed.year,
                    "poster_path": poster_path,
                    "overview": (cat_row or {}).get("overview") or "",
                    "status": (cat_row or {}).get("status") or (emby_row or {}).get("status") or "",
                    "emby_series_id": emby_sid,
                    "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
                    "poster_url": self._poster_url(poster_path=poster_path, emby_series_id=emby_sid),
                    "items": [],
                }
            grp["items"].append((row, parsed, sp))
        return grp

    def get_media_detail(self, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any]:
        self.get_qb_inventory(force_refresh=False)
        tid_int = int(tmdb_id)
        cat_row = self.catalog_repo.get(tid_int, tmdb_kind)
        sub = self.subs_repo.get(tid_int, tmdb_kind)
        emby_row = self.emby_repo.get_series_by_tmdb(tid_int)
        grp = self._collect_single_media_group(tid_int, tmdb_kind, cat_row=cat_row, emby_row=emby_row, sub=sub)
        if tmdb_kind == "tv" and any(
            p_chk.episodes and (int(p_chk.season or 1) >= 2 or max(p_chk.episodes) > 12)
            for _, p_chk, _ in (grp or {}).get("items", [])
        ):
            cat_row = self.tmdb_resolver.ensure_seasons_meta(tid_int, tmdb_kind) or cat_row
        _, ep_by_tmdb = self.emby_repo.get_all_episodes_map()
        emby_eps = ep_by_tmdb.get(tid_int, {})
        offset_rules = self.renamer_repo.list_rules(enabled_only=True)

        if grp is None and cat_row is None and sub is None and emby_row is None:
            raise ValueError("未找到该影视条目")

        category = (
            (grp or {}).get("category")
            or (sub or {}).get("category")
            or (cat_row or {}).get("category")
            or (emby_row or {}).get("category")
            or ("movie" if tmdb_kind == "movie" else "tv")
        )
        poster_path = (grp or {}).get("poster_path") or (cat_row or {}).get("poster_path") or (sub or {}).get("poster_path") or ""
        emby_sid = (emby_row or {}).get("emby_series_id") or ""

        specs_agg: dict[str, dict[str, Any]] = {}
        ep_map: dict[tuple[int, int], dict[str, Any]] = {}

        for row, parsed, sp in (grp or {}).get("items", []):
            sa = specs_agg.get(sp.spec_key)
            if sa is None:
                sa = {
                    "spec_key": sp.spec_key,
                    "label": sp.label,
                    "resolution": sp.resolution,
                    "dynamic_range": sp.dynamic_range,
                    "is_hfr": sp.is_hfr,
                    "platform": sp.platform,
                    "source": sp.source,
                    "is_dv": sp.is_dv,
                    "tier": sp.tier,
                    "score": sp.score,
                    "sizes": [],
                    "sites": set(),
                    "sample_guid_key": row["guid_key"],
                    "ep_count": 0,
                    "max_se": (0, 0),
                    "is_subscribed": bool(sub and sub["status"] in ("active", "completed") and sub["target_spec_key"] == sp.spec_key),
                }
                specs_agg[sp.spec_key] = sa
            if parsed.per_episode_gb > 0:
                sa["sizes"].append(parsed.per_episode_gb)
            if row.get("feed_name"):
                sa["sites"].add(row["feed_name"])
            sa["ep_count"] += 1
            raw_s_chk = int(parsed.season or 1)
            raw_e_chk = max(parsed.episodes) if parsed.episodes else 0
            if (raw_s_chk, raw_e_chk) > sa["max_se"]:
                sa["max_se"] = (raw_s_chk, raw_e_chk)

            raw_s = int(parsed.season or 1)
            if tmdb_kind == "movie":
                eps = [0]
            elif parsed.is_complete_pack:
                eps = [-1]
            elif parsed.episodes:
                eps = parsed.episodes
            else:
                eps = [-1]
            for raw_ep in eps:
                ms, me = (
                    map_and_normalize_episode(
                        [parsed.main_title, row["raw_title"]],
                        raw_s,
                        int(raw_ep),
                        offset_rules,
                        tmdb_id=int(tmdb_id),
                        cat_row=cat_row,
                    )
                    if raw_ep > 0
                    else (raw_s, raw_ep)
                )
                ek = (ms, me)
                eb = ep_map.get(ek)
                if eb is None:
                    qb_e = self.planner._qb_inv_map.get((int(tmdb_id), tmdb_kind, ms, me))
                    in_emby = ek in emby_eps
                    if me < 0:
                        ep_code = f"S{ms:02d} 合集"
                    elif tmdb_kind == "movie":
                        ep_code = "电影"
                    else:
                        ep_code = f"S{ms:02d}E{me:02d}"
                    eb = {
                        "season": ms,
                        "episode": me,
                        "code": ep_code,
                        "in_emby": in_emby,
                        "emby_resolution": (emby_eps.get(ek) or {}).get("resolution", ""),
                        "qb_state": qb_e["state"] if qb_e else "",
                        "qb_progress": qb_e["progress"] if qb_e else None,
                        "releases": [],
                    }
                    ep_map[ek] = eb
                eb["releases"].append(
                    {
                        "guid_key": row["guid_key"],
                        "feed_name": row.get("feed_name", ""),
                        "raw_title": row["raw_title"],
                        "spec_key": sp.spec_key,
                        "label": sp.label,
                        "size_gb": parsed.size_gb,
                        "per_episode_gb": parsed.per_episode_gb,
                        "tier": sp.tier,
                        "score": sp.score,
                        "is_dv": sp.is_dv,
                    }
                )

        specs_out: list[dict[str, Any]] = []
        for sa in specs_agg.values():
            avg_gb = round(sum(sa["sizes"]) / len(sa["sizes"]), 2) if sa["sizes"] else 0.0
            ms, me = sa["max_se"]
            latest_code = f"S{ms:02d}E{me:02d}" if me > 0 else (f"S{ms:02d}" if ms > 0 and tmdb_kind != "movie" else "")
            specs_out.append(
                {
                    "spec_key": sa["spec_key"],
                    "label": sa["label"],
                    "resolution": sa["resolution"],
                    "dynamic_range": sa["dynamic_range"],
                    "is_hfr": sa["is_hfr"],
                    "platform": sa["platform"],
                    "source": sa["source"],
                    "is_dv": sa["is_dv"],
                    "tier": sa["tier"],
                    "score": sa["score"],
                    "avg_gb": avg_gb,
                    "sites": sorted(sa["sites"]),
                    "sample_guid_key": sa["sample_guid_key"],
                    "ep_count": sa["ep_count"],
                    "latest_ep_code": latest_code,
                    "is_subscribed": sa["is_subscribed"],
                }
            )
        specs_out.sort(key=lambda x: (x["is_subscribed"], not x["is_dv"], x["tier"], x["score"]), reverse=True)

        show_ig, season_ig, ep_ig = self._build_ignores_index()
        tid_int = int(tmdb_id)
        is_show_ignored = tid_int in show_ig
        s_igs = season_ig.get(tid_int, {})
        e_igs = ep_ig.get(tid_int, {})

        dl_best = self.downloads_repo.list_best_by_episode(
            include_dry_run=False,
            tmdb_id=tid_int,
            tmdb_kind=tmdb_kind,
        )
        known_pairs: set[tuple[int, int]] = set()
        if tmdb_kind != "movie":
            known_pairs |= self._parse_aired_set((cat_row or {}).get("aired_episodes") or [])
            known_pairs |= set(emby_eps.keys())
            for (d_tid, d_tk, d_s, d_e) in dl_best:
                if d_tid == tid_int and d_tk == tmdb_kind and d_e > 0:
                    known_pairs.add((d_s, d_e))

        anchor_s = int((sub or {}).get("anchor_season") or 0)
        anchor_e = int((sub or {}).get("anchor_episode") or 0)
        use_anchor = bool((sub or {}).get("only_new")) and (anchor_s > 0 or anchor_e > 0)

        for ms, me in sorted(known_pairs):
            if me <= 0 or (ms, me) in ep_map:
                continue
            qb_e = self.planner._qb_inv_map.get((tid_int, tmdb_kind, ms, me))
            dl_rec = dl_best.get((tid_int, tmdb_kind, ms, me))
            in_emby = (ms, me) in emby_eps
            ep_map[(ms, me)] = {
                "season": ms,
                "episode": me,
                "code": f"S{ms:02d}E{me:02d}",
                "in_emby": in_emby,
                "emby_resolution": (emby_eps.get((ms, me)) or {}).get("resolution", ""),
                "qb_state": qb_e["state"] if qb_e else "",
                "qb_progress": qb_e["progress"] if qb_e else None,
                "pushed_history": dl_rec is not None,
                "releases": [],
            }

        episodes_out = list(ep_map.values())
        for eb in episodes_out:
            s_i, e_i = int(eb["season"]), int(eb["episode"])
            eb.setdefault("pushed_history", dl_best.get((tid_int, tmdb_kind, s_i, e_i)) is not None)
            ig_id = show_ig.get(tid_int) if is_show_ignored else (s_igs.get(s_i) or e_igs.get((s_i, e_i)))
            eb["ignored"] = bool(ig_id) or (use_anchor and e_i > 0 and (s_i, e_i) <= (anchor_s, anchor_e))
            eb["ignore_id"] = ig_id
            eb["releases"].sort(key=lambda r: (not r["is_dv"], r["tier"], r["score"]), reverse=True)
        episodes_out.sort(key=lambda x: (x["season"], x["episode"]), reverse=True)

        return {
            "tmdb_id": int(tmdb_id),
            "tmdb_kind": tmdb_kind,
            "category": category,
            "title": (grp or {}).get("title") or (cat_row or {}).get("title") or (sub or {}).get("title") or f"TMDB {tmdb_id}",
            "original_title": (grp or {}).get("original_title") or (cat_row or {}).get("original_title") or "",
            "year": (grp or {}).get("year") or (cat_row or {}).get("year") or (emby_row or {}).get("year"),
            "overview": (cat_row or {}).get("overview") or "",
            "status": (cat_row or {}).get("status") or (emby_row or {}).get("status") or "",
            "poster_url": self._poster_url(poster_path=poster_path, emby_series_id=emby_sid),
            "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
            "subscription": sub,
            "specs": specs_out,
            "episodes": episodes_out,
        }

    def subscribe_media(self, payload: dict[str, Any]) -> dict[str, Any]:
        tid = int(payload["tmdb_id"])
        if tid <= 0:
            raise ValueError("无效的 TMDB ID")
        tkind = str(payload.get("tmdb_kind") or "tv")
        if tkind not in ("tv", "movie"):
            raise ValueError("tmdb_kind 仅支持 tv 或 movie")
        cat_row = self.catalog_repo.get(tid, tkind)
        if cat_row is None:
            tmdb = self.tmdb_resolver.get_tmdb_client()
            if tmdb is not None:
                try:
                    details = tmdb.get_movie_details(tid) if tkind == "movie" else tmdb.get_tv_details(tid)
                except Exception as exc:
                    raise LookupError(f"TMDB 条目不存在: {tkind}/{tid}") from exc
                if not details or not details.get("id"):
                    raise LookupError(f"TMDB 条目不存在: {tkind}/{tid}")
                cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                    tmdb=None,
                    tmdb_id=tid,
                    tmdb_kind=tkind,
                    parsed_media_type=payload.get("category") or "",
                    fallback_raw=details,
                )
            else:
                emby_match = any(
                    r.get("tmdb_id") is not None and int(r["tmdb_id"]) == tid
                    for r in self.emby_repo.list_series()
                )
                if not (payload.get("title") or "").strip() and not emby_match:
                    raise ValueError("未配置 TMDB API Key，无法验证该 TMDB ID")
                cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                    tmdb=None,
                    tmdb_id=tid,
                    tmdb_kind=tkind,
                    parsed_media_type=payload.get("category") or "",
                    fallback_raw={"name": payload.get("title") or "", "title": payload.get("title") or ""},
                )

        init_ended = tkind == "tv" and (
            bool((cat_row or {}).get("is_ended"))
            or str((cat_row or {}).get("status") or "").lower() in ("ended", "canceled")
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
        only_new_arg = payload.get("only_new")
        sub_extra: dict[str, Any] = {}
        if only_new_arg is False:
            sub_extra = {"only_new": False, "anchor_season": 0, "anchor_episode": 0}
        elif only_new_arg is True:
            should_set_anchor = (
                not existing_sub
                or not existing_sub.get("only_new")
                or (int(existing_sub.get("anchor_season") or 0) == 0 and int(existing_sub.get("anchor_episode") or 0) == 0)
            )
            if should_set_anchor:
                _, ep_by_tmdb = self.emby_repo.get_all_episodes_map()
                emby_eps_tid = ep_by_tmdb.get(tid, {})
                if emby_eps_tid:
                    anc_s, anc_e = max(emby_eps_tid.keys())
                else:
                    cand_pairs = set(self._parse_aired_set((cat_row or {}).get("aired_episodes") or []))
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
                sub_extra = {"only_new": True, "anchor_season": anc_s, "anchor_episode": anc_e}
            else:
                sub_extra = {"only_new": True}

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
            t_dr = tag_f["target_dr"]
            t_hfr = tag_f["target_hfr"]
            excl_tags = tag_f["exclude_tags"]
            allow_dv_val = tag_f["allow_dv"]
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
                int(r.get("tmdb_id") or 0) == tid and r.get("tmdb_kind") == tkind
                for r in self.rss_items_repo.list(limit=1000)
            )
            if not has_local_rss:
                try:
                    search_res = self.search_missing_via_rss(
                        tid,
                        sub["title"],
                        original_title=(cat_row or {}).get("original_title") or "",
                        force=False,
                        tmdb_kind=tkind,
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

"""Multi-platform hotlist sync orchestration (Douban + Tencent/iQIYI/Youku) and low-rating monitoring."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.clients.cn_platforms import CN_PLATFORMS, PLATFORM_LABELS, CnPlatformsClient
from app.clients.douban import (
    COLLECTION_LABELS,
    DOUBAN_COLLECTIONS,
    VARIETY_COLLECTIONS,
    DoubanClient,
)
from app.clients.tmdb import TmdbClient
from app.db.connection import utc_now_iso
from app.db.repos import (
    DownloadsRepo,
    EmbyRepo,
    LowRatingAlertsRepo,
    RssItemsRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.domain.parser import parse_torrent_title
from app.domain.spec import build_hotlist_subscription_spec
from app.services import hotlist_matcher, low_rating_monitor
from app.services.hotlist_rules import (
    check_post_tmdb_gates,
    evaluate_fused_candidate,
    evaluate_hotlist_item,
    find_same_title_emby_duplicate,
    fusion_key_for_title,
    is_long_running_catalog_show,
    latest_aired_anchor,
    normalize_hotlist_config,
    parse_iso_dt,
)
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)

MAX_RSS_BACKFILL_PER_SYNC = 4
MAX_DOUBAN_DETAIL_PER_SYNC = 25
MAX_RESOLVED_CACHE_ENTRIES = 500
MAX_STATE_ITEMS = 40


def _get_or_create_fused(
    fused_by_key: dict[tuple[Any, ...], dict[str, Any]],
    did_to_key: dict[str, tuple[Any, ...]],
    *,
    title: str,
    is_animation: bool,
    douban_id: str = "",
    list_label: str = "",
    rank: int = 999,
) -> dict[str, Any]:
    key: tuple[Any, ...] | None = did_to_key.get(douban_id) if douban_id else None
    if key is None:
        base_key: tuple[Any, ...] = fusion_key_for_title(title, is_animation=is_animation)
        existing_at_base = fused_by_key.get(base_key)
        if (
            douban_id
            and existing_at_base is not None
            and existing_at_base.get("douban_id")
            and existing_at_base["douban_id"] != douban_id
        ):
            key = (*base_key, douban_id)
        else:
            key = base_key
    cand = fused_by_key.get(key)
    if cand is None:
        cand = {
            "douban_id": douban_id,
            "title": title,
            "raw_titles": [title],
            "original_title": "",
            "year": None,
            "rating": 0.0,
            "iqiyi_score": 0.0,
            "rank": rank,
            "list_label": list_label,
            "list_labels": [list_label] if list_label else [],
            "source_badges": [],
            "platforms_in_pool": set(),
            "single_admitted": False,
            "is_animation": bool(is_animation),
            "is_variety": False,
            "is_doc": False,
            "is_short": False,
            "is_nianfan": False,
            "is_updating": False,
            "countries_iso": [],
        }
        fused_by_key[key] = cand
    if douban_id and douban_id not in did_to_key:
        did_to_key[douban_id] = key
    return cand


class HotlistService:
    """Sync multi-platform hotlists (Douban + Tencent/iQIYI/Youku) into spec-based auto-subscriptions."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        catalog_repo: TmdbCatalogRepo,
        mappings_repo: TmdbMappingsRepo,
        subs_repo: SubscriptionsRepo,
        emby_repo: EmbyRepo,
        rss_items_repo: RssItemsRepo,
        downloads_repo: DownloadsRepo,
        tmdb_resolver: TmdbResolver,
        wall_service: Any,
        low_rating_alerts_repo: LowRatingAlertsRepo | None = None,
        cd2_cleanup_service: Any = None,
        douban_client: DoubanClient | None = None,
        cn_platforms_client: CnPlatformsClient | None = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.catalog_repo = catalog_repo
        self.mappings_repo = mappings_repo
        self.subs_repo = subs_repo
        self.emby_repo = emby_repo
        self.rss_items_repo = rss_items_repo
        self.downloads_repo = downloads_repo
        self.tmdb_resolver = tmdb_resolver
        self.wall_service = wall_service
        self.low_rating_alerts_repo = low_rating_alerts_repo or LowRatingAlertsRepo(settings_repo.db)
        self.cd2_cleanup_service = cd2_cleanup_service
        self._injected_douban = douban_client
        self._injected_cn_platforms = cn_platforms_client
        self._lock = threading.Lock()
        self.last_error: str = ""
        self.force_next_run: bool = False
        self.request_delay: float = 0.4
        self.backfill_delay: float = 1.5

    def get_douban_client(self) -> DoubanClient:
        if self._injected_douban is not None:
            return self._injected_douban
        proxy = (self.settings_repo.get("proxy").get("url") or "").strip()
        return DoubanClient(proxy=proxy)

    def get_cn_platforms_client(self) -> CnPlatformsClient | None:
        if self._injected_cn_platforms is not None:
            return self._injected_cn_platforms
        if self._injected_douban is not None:
            return None
        proxy = (self.settings_repo.get("proxy").get("url") or "").strip()
        return CnPlatformsClient(proxy=proxy)

    def get_config(self) -> dict[str, Any]:
        return normalize_hotlist_config(self.settings_repo.get("hotlist"))

    def update_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        cfg = normalize_hotlist_config(raw)
        self.settings_repo.set("hotlist", cfg)
        if cfg["enabled"]:
            cur_pol = self.settings_repo.get("chase_policy") or {}
            if cur_pol.get("auto_ep1_tv_donghua"):
                self.settings_repo.patch("chase_policy", {"auto_ep1_tv_donghua": False})
        return self.get_status_view()

    def get_status_view(self) -> dict[str, Any]:
        cfg = self.get_config()
        st = self.settings_repo.get("hotlist_state") or {}
        return {
            "config": cfg,
            "available_platforms": [{"id": pid, "label": lbl} for pid, lbl, _ in CN_PLATFORMS],
            "available_lists": [{"id": cid, "label": lbl} for cid, lbl, _ in DOUBAN_COLLECTIONS],
            "state": {
                "last_synced_at": str(st.get("last_synced_at") or ""),
                "last_error": str(st.get("last_error") or self.last_error or ""),
                "fetched_count": int(st.get("fetched_count") or 0),
                "qualified_count": int(st.get("qualified_count") or 0),
                "subscribed_count": int(st.get("subscribed_count") or 0),
                "items": list(st.get("items") or []),
            },
        }

    def run_scheduled_sync(self) -> dict[str, Any]:
        forced = self.force_next_run
        self.force_next_run = False
        return self.sync_now(force=forced)

    def _score_tmdb_candidates(self, tmdb: TmdbClient, **kwargs: Any) -> tuple[bool, dict[str, Any] | None]:
        return hotlist_matcher.score_tmdb_candidates(tmdb, **kwargs)

    def _resolve_item_to_tmdb(self, item: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
        return hotlist_matcher.resolve_item_to_tmdb(self, item, **kwargs)

    def _bind_local_rss_for_tmdb(self, tid: int) -> int:
        unlinked: list[str] = []
        for r in self.rss_items_repo.list(limit=1000):
            if r.get("tmdb_id") is not None:
                continue
            p = parse_torrent_title(
                r["raw_title"],
                site_name=r.get("feed_name", ""),
                rss_category=r.get("rss_category", ""),
            )
            chk = self.tmdb_resolver.resolve_parsed(p, allow_api=False)
            if chk.get("confident") and int(chk.get("tmdb_id") or 0) == tid and chk.get("tmdb_kind") == "tv":
                unlinked.append(r["guid_key"])
        if unlinked:
            self.rss_items_repo.bind_tmdb_for_guid_keys(unlinked, tid, "tv")
        return len(unlinked)

    def _ingest_douban_lists(
        self,
        *,
        cfg: dict[str, Any],
        douban: DoubanClient,
        allow_variety: bool,
        cur_year: int,
        fused_by_key: dict[tuple[Any, ...], dict[str, Any]],
        did_to_key: dict[str, tuple[Any, ...]],
        errors: list[str],
    ) -> tuple[int, list[dict[str, Any]]]:
        fetched = 0
        snapshot: list[dict[str, Any]] = []
        for idx, cid in enumerate(cfg["lists"]):
            if idx > 0 and self.request_delay > 0:
                time.sleep(self.request_delay)
            eff_count = max(int(cfg["top_n"]), 25)
            try:
                items = douban.fetch_collection_items(cid, count=eff_count)
            except Exception as exc:
                logger.warning("拉取豆瓣榜单失败 (%s): %s", cid, exc)
                errors.append(f"{COLLECTION_LABELS.get(cid, cid)}: {exc}")
                continue
            fetched += len(items)
            for it in items:
                snapshot.append(
                    {
                        "douban_id": str(it.get("douban_id") or ""),
                        "title": str(it.get("title") or ""),
                        "rating": float(it.get("rating") or 0.0),
                        "rating_count": int(it.get("rating_count") or 0),
                    }
                )
                ok_single, _ = evaluate_hotlist_item(it, cfg, allow_variety=allow_variety, current_year=cur_year)
                did = str(it["douban_id"])
                cand = _get_or_create_fused(
                    fused_by_key,
                    did_to_key,
                    title=it["title"],
                    is_animation=bool(it.get("is_animation")),
                    douban_id=did,
                    list_label=it["list_label"],
                    rank=int(it["rank"]),
                )
                if not cand["douban_id"]:
                    cand["douban_id"] = did
                    cand["title"] = it["title"]
                if it["title"] not in cand["raw_titles"]:
                    cand["raw_titles"].append(it["title"])
                if it.get("original_title") and not cand["original_title"]:
                    cand["original_title"] = str(it["original_title"])
                if it.get("year") is not None and cand["year"] is None:
                    cand["year"] = it["year"]
                if float(it.get("rating") or 0.0) > cand["rating"]:
                    cand["rating"] = float(it["rating"])
                if int(it["rank"]) < cand["rank"]:
                    cand["rank"] = int(it["rank"])
                if it["list_label"] not in cand["list_labels"]:
                    cand["list_labels"].append(it["list_label"])
                badge = f"{it['list_label']} #{int(it['rank'])}"
                if badge not in cand["source_badges"]:
                    cand["source_badges"].append(badge)
                for iso in it.get("countries_iso") or []:
                    if iso not in cand["countries_iso"]:
                        cand["countries_iso"].append(iso)
                for flag in ("is_variety", "is_doc", "is_short"):
                    if it.get(flag):
                        cand[flag] = True
                if ok_single:
                    cand["single_admitted"] = True
                if (
                    int(it["rank"]) <= max(int(cfg["top_n"]), 15)
                    and not (bool(it.get("is_variety")) and not allow_variety)
                    and not bool(it.get("is_short"))
                ):
                    cand["platforms_in_pool"].add("douban")
        return fetched, snapshot

    def _ingest_cn_platforms(
        self,
        *,
        cfg: dict[str, Any],
        cn_client: CnPlatformsClient | None,
        fused_by_key: dict[tuple[Any, ...], dict[str, Any]],
        did_to_key: dict[str, tuple[Any, ...]],
        errors: list[str],
    ) -> int:
        if cn_client is None or not cfg["platforms"]:
            return 0
        fetched = 0
        for p_idx, pid in enumerate(cfg["platforms"]):
            if (cfg["lists"] or p_idx > 0) and self.request_delay > 0:
                time.sleep(self.request_delay)
            try:
                p_items = cn_client.fetch_platform_items(pid)
            except Exception as exc:
                logger.warning("拉取平台热播榜失败 (%s): %s", pid, exc)
                errors.append(f"{PLATFORM_LABELS.get(pid, pid)}: {exc}")
                continue
            fetched += len(p_items)
            for it in p_items:
                cand = _get_or_create_fused(
                    fused_by_key,
                    did_to_key,
                    title=it["title"],
                    is_animation=bool(it.get("is_animation")),
                    list_label=it["list_label"],
                    rank=int(it["rank"]),
                )
                for rt in (it["title"], it.get("raw_title") or ""):
                    if rt and rt not in cand["raw_titles"]:
                        cand["raw_titles"].append(rt)
                if int(it["rank"]) < cand["rank"]:
                    cand["rank"] = int(it["rank"])
                if it["list_label"] not in cand["list_labels"]:
                    cand["list_labels"].append(it["list_label"])
                badge = f"{it['list_label']} #{int(it['rank'])}"
                if badge not in cand["source_badges"]:
                    cand["source_badges"].append(badge)
                if it["platform"] == "iqiyi" and float(it.get("platform_score") or 0.0) > 0:
                    cand["iqiyi_score"] = max(cand["iqiyi_score"], float(it["platform_score"]))
                if it.get("is_nianfan"):
                    cand["is_nianfan"] = True
                if it.get("is_updating"):
                    cand["is_updating"] = True
                if it.get("admit_single"):
                    cand["single_admitted"] = True
                if it.get("in_resonance_pool"):
                    cand["platforms_in_pool"].add(it["platform"])
        return fetched

    def _subscribe_or_revive_candidate(
        self,
        *,
        item: dict[str, Any],
        res: dict[str, Any],
        cat_row: dict[str, Any],
        in_emby: bool,
        emby_rows: list[dict[str, Any]],
        existing_sub: dict[str, Any] | None,
        chase_policy: dict[str, Any],
        ref_today: date,
        subscribed_ids: list[int],
        revived_ids: list[int],
    ) -> str:
        tid = int(res["tmdb_id"])
        cat = str(res["category"] or "tv")
        inferred_season = int(res.get("season") or 1)
        if existing_sub is not None:
            st_val = str(existing_sub.get("status") or "")
            if st_val in ("ignored", "paused"):
                return st_val
            if st_val == "completed" and inferred_season >= 2:
                is_ended = bool(cat_row.get("is_ended")) or str(cat_row.get("status") or "").strip().lower() in ("ended", "canceled")
                if not is_ended:
                    self.subs_repo.set_status(tid, "tv", "active")
                    revived_ids.append(tid)
                    return "revived"
            return "existing"

        dup_emby = None if in_emby else find_same_title_emby_duplicate(cat_row, emby_rows, fallback_title=item["title"])
        if dup_emby is not None:
            logger.info(
                "热播榜跳过重复订阅 %s (tmdb=%s): Emby 已有同名剧集 %s (tmdb=%s)",
                cat_row.get("title") or res["title"],
                tid,
                dup_emby.get("title") or "",
                dup_emby.get("tmdb_id"),
            )
            return "in_library"

        spec_fields = build_hotlist_subscription_spec(cat, chase_policy=chase_policy)
        self._bind_local_rss_for_tmdb(tid)
        is_ended = bool(cat_row.get("is_ended")) or str(cat_row.get("status") or "").strip().lower() in ("ended", "canceled")
        sub_payload: dict[str, Any] = {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": cat,
            "title": cat_row.get("title") or res["title"],
            "poster_path": cat_row.get("poster_path") or "",
            **spec_fields,
            "status": "completed" if (is_ended and in_emby) else "active",
        }
        if not in_emby and is_long_running_catalog_show(cat_row, today=ref_today):
            anc_s, anc_e = latest_aired_anchor(cat_row)
            if anc_s > 0 or anc_e > 0:
                sub_payload["only_new"] = True
                sub_payload["anchor_season"] = anc_s
                sub_payload["anchor_episode"] = anc_e
                logger.info(
                    "热播榜长篇老剧自动开启仅追新集: %s (tmdb=%s, anchor=S%02dE%02d)",
                    sub_payload["title"],
                    tid,
                    anc_s,
                    anc_e,
                )
        self.subs_repo.upsert(sub_payload)
        subscribed_ids.append(tid)
        return "subscribed"

    def _apply_qualified_candidates(
        self,
        *,
        qualified_candidates: list[dict[str, Any]],
        tmdb: TmdbClient,
        douban: DoubanClient,
        resolved_cache: dict[str, dict[str, Any]],
        emby_rows: list[dict[str, Any]],
        emby_by_tmdb: dict[int, dict[str, Any]],
        allow_variety: bool,
        chase_policy: dict[str, Any],
        cur_year: int,
        ref_today: date,
    ) -> tuple[list[int], list[int], list[dict[str, Any]]]:
        detail_budget = [MAX_DOUBAN_DETAIL_PER_SYNC]
        subscribed_ids: list[int] = []
        revived_ids: list[int] = []
        seen_tmdb_ids: set[int] = set()
        summary_items: list[dict[str, Any]] = []

        for item in qualified_candidates:
            res = self._resolve_item_to_tmdb(
                item,
                tmdb=tmdb,
                douban=douban,
                resolved_cache=resolved_cache,
                detail_budget=detail_budget,
                current_year=cur_year,
            )
            list_disp = "/".join(item.get("list_labels") or [item.get("list_label") or ""])
            source_summary = " · ".join((item.get("source_badges") or [])[:2]) or f"{list_disp} #{item['rank']}"
            if res is None:
                summary_items.append(
                    {
                        "douban_id": item.get("douban_id") or "",
                        "title": item["title"],
                        "rating": item["rating"],
                        "rank": item["rank"],
                        "list_label": list_disp,
                        "source_summary": source_summary,
                        "tmdb_id": None,
                        "category": "",
                        "action": "unmatched",
                    }
                )
                continue

            tid = int(res["tmdb_id"])
            if tid in seen_tmdb_ids:
                continue
            seen_tmdb_ids.add(tid)

            cat = str(res["category"] or "tv")
            cat_row = res["cat_row"]
            if cat == "variety" and not allow_variety:
                continue

            in_emby = tid in emby_by_tmdb
            inferred_season = int(res.get("season") or 1)
            existing_sub = self.subs_repo.get(tid, "tv")
            if existing_sub is None or str(existing_sub.get("status") or "") == "completed":
                fetched_dt = parse_iso_dt((cat_row or {}).get("fetched_at"))
                if fetched_dt is None or (datetime.now(timezone.utc) - fetched_dt) > timedelta(hours=12):
                    try:
                        cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                            tmdb=tmdb, tmdb_id=tid, tmdb_kind="tv", parsed_media_type=cat
                        )
                    except Exception:
                        pass
                gate_ok, gate_reason = check_post_tmdb_gates(
                    cat_row or {}, item, inferred_season=inferred_season, in_emby=in_emby, today=ref_today
                )
                if not gate_ok:
                    logger.debug("热播榜跳过 %s (tmdb=%s): %s", item["title"], tid, gate_reason)
                    continue

            action = self._subscribe_or_revive_candidate(
                item=item,
                res=res,
                cat_row=cat_row or {},
                in_emby=in_emby,
                emby_rows=emby_rows,
                existing_sub=existing_sub,
                chase_policy=chase_policy,
                ref_today=ref_today,
                subscribed_ids=subscribed_ids,
                revived_ids=revived_ids,
            )
            summary_items.append(
                {
                    "douban_id": item.get("douban_id") or "",
                    "title": (cat_row or {}).get("title") or item["title"],
                    "rating": item["rating"],
                    "rank": item["rank"],
                    "list_label": list_disp,
                    "source_summary": source_summary,
                    "tmdb_id": tid,
                    "category": cat,
                    "action": action,
                }
            )
        return subscribed_ids, revived_ids, summary_items

    def _run_hotlist_rss_backfill(
        self,
        *,
        subscribed_ids: list[int],
        emby_by_tmdb: dict[int, dict[str, Any]],
    ) -> tuple[int, int]:
        cached_rss_tids = {
            int(r["tmdb_id"])
            for r in self.rss_items_repo.list(limit=2000)
            if r.get("tmdb_id") is not None and r.get("tmdb_kind") == "tv"
        }
        all_active_hl = [
            s
            for s in self.subs_repo.list(status="active")
            if s.get("source") == "auto_hotlist" and s.get("tmdb_kind") == "tv"
        ]
        new_set = set(subscribed_ids)
        candidates = sorted(all_active_hl, key=lambda s: (int(s["tmdb_id"]) not in new_set, -int(s["id"])))
        rss_backfilled = 0
        rss_fetched_total = 0
        for sub in candidates:
            if rss_backfilled >= MAX_RSS_BACKFILL_PER_SYNC:
                break
            if bool(sub.get("only_new")):
                continue
            tid = int(sub["tmdb_id"])
            if tid in cached_rss_tids or tid in emby_by_tmdb or self.downloads_repo.has_download_for_tmdb(tid, "tv"):
                continue
            cat_row = self.catalog_repo.get(tid, "tv")
            if rss_backfilled > 0 and self.backfill_delay > 0:
                time.sleep(self.backfill_delay)
            try:
                sres = self.wall_service.search_missing_via_rss(
                    tid,
                    sub.get("title") or (cat_row or {}).get("title") or "",
                    original_title=(cat_row or {}).get("original_title") or "",
                    force=False,
                    tmdb_kind="tv",
                )
                if not sres.get("skipped_cooldown"):
                    rss_backfilled += 1
                    rss_fetched_total += int(sres.get("fetched") or 0)
            except Exception as exc:
                logger.debug("热播榜补搜失败 (%s): %s", sub.get("title"), exc)
        return rss_backfilled, rss_fetched_total

    def sync_now(self, *, force: bool = False) -> dict[str, Any]:
        """Fetch enabled Douban + CN platform hotlists, fuse, gate, resolve TMDB, and auto-subscribe."""
        with self._lock:
            cfg = self.get_config()
            state_prev = self.settings_repo.get("hotlist_state") or {}
            if not force:
                if not cfg["enabled"]:
                    return {"status": "disabled", "subscribed": 0}
                last_dt = parse_iso_dt(state_prev.get("last_synced_at"))
                if last_dt is not None and (datetime.now(timezone.utc) - last_dt).total_seconds() < int(cfg["interval_hours"]) * 3600:
                    return {"status": "skipped_fresh", "subscribed": 0}

            if not cfg["lists"] and not cfg["platforms"]:
                return {"status": "no_lists", "subscribed": 0}
            tmdb = self.tmdb_resolver.get_tmdb_client()
            if tmdb is None:
                return {"status": "skipped_no_tmdb", "subscribed": 0}

            douban = self.get_douban_client()
            cn_client = self.get_cn_platforms_client()
            allow_variety = any(cid in VARIETY_COLLECTIONS for cid in cfg["lists"])
            now_dt = datetime.now(timezone.utc)
            cur_year, ref_today = now_dt.year, now_dt.date()
            chase_policy = self.settings_repo.get("chase_policy")

            errors: list[str] = []
            fused_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
            did_to_key: dict[str, tuple[Any, ...]] = {}
            db_fetched, douban_snapshot = self._ingest_douban_lists(
                cfg=cfg,
                douban=douban,
                allow_variety=allow_variety,
                cur_year=cur_year,
                fused_by_key=fused_by_key,
                did_to_key=did_to_key,
                errors=errors,
            )
            cn_fetched = self._ingest_cn_platforms(
                cfg=cfg,
                cn_client=cn_client,
                fused_by_key=fused_by_key,
                did_to_key=did_to_key,
                errors=errors,
            )
            fetched_count = db_fetched + cn_fetched

            qualified_candidates = [
                cand
                for cand in fused_by_key.values()
                if evaluate_fused_candidate(cand, cfg, allow_variety=allow_variety, current_year=cur_year)[0]
            ]
            qualified_candidates.sort(
                key=lambda c: (len(c["platforms_in_pool"]), bool(c["douban_id"]), -int(c["rank"])),
                reverse=True,
            )

            resolved_cache: dict[str, dict[str, Any]] = dict(state_prev.get("resolved") or {})
            emby_rows = self.emby_repo.list_series()
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in emby_rows if r.get("tmdb_id") is not None}
            subscribed_ids, revived_ids, summary_items = self._apply_qualified_candidates(
                qualified_candidates=qualified_candidates,
                tmdb=tmdb,
                douban=douban,
                resolved_cache=resolved_cache,
                emby_rows=emby_rows,
                emby_by_tmdb=emby_by_tmdb,
                allow_variety=allow_variety,
                chase_policy=chase_policy,
                cur_year=cur_year,
                ref_today=ref_today,
            )

            if len(resolved_cache) > MAX_RESOLVED_CACHE_ENTRIES:
                ordered_keys = sorted(
                    resolved_cache.keys(),
                    key=lambda k: str((resolved_cache.get(k) or {}).get("updated_at") or ""),
                    reverse=True,
                )[:MAX_RESOLVED_CACHE_ENTRIES]
                resolved_cache = {k: resolved_cache[k] for k in ordered_keys}

            now_iso = utc_now_iso()
            self.last_error = "; ".join(errors)[:240]
            post_gate_qualified = len(summary_items)
            state_to_save = {
                "last_synced_at": now_iso,
                "last_error": self.last_error,
                "fetched_count": fetched_count,
                "qualified_count": post_gate_qualified,
                "subscribed_count": len(subscribed_ids),
                "items": summary_items[:MAX_STATE_ITEMS],
                "resolved": resolved_cache,
                "rating_checks": dict(state_prev.get("rating_checks") or {}),
            }
            self.settings_repo.set("hotlist_state", state_to_save)

            rss_backfilled, rss_fetched_total = (
                self._run_hotlist_rss_backfill(subscribed_ids=subscribed_ids, emby_by_tmdb=emby_by_tmdb)
                if cfg["search_rss_on_subscribe"]
                else (0, 0)
            )
            auto_dl_res = None
            if subscribed_ids or revived_ids or rss_fetched_total > 0:
                try:
                    auto_dl_res = self.wall_service.run_auto_download()
                except Exception as exc:
                    logger.warning("热播榜同步后执行自动下载失败: %s", exc)
                    errors.append(f"自动下载: {exc}")

            low_rating_res: dict[str, Any] = {"flagged": 0}
            try:
                low_rating_res = self._check_low_rating_locked(douban_snapshot=douban_snapshot, force=False)
            except Exception as exc:
                logger.warning("低分剧集检测失败: %s", exc)

            if errors:
                self.last_error = "; ".join(errors)[:240]
                cur_state = self.settings_repo.get("hotlist_state") or state_to_save
                cur_state["last_error"] = self.last_error
                self.settings_repo.set("hotlist_state", cur_state)

            logger.info(
                "多源热播榜同步完成: 抓取 %d 条, 入选 %d 部, 新订 %d 部, 唤醒 %d 部, 补搜 %d 部, 低分预警 %d 部",
                fetched_count,
                post_gate_qualified,
                len(subscribed_ids),
                len(revived_ids),
                rss_backfilled,
                int(low_rating_res.get("flagged") or 0),
            )
            return {
                "status": "ok" if not errors else "warn",
                "errors": errors,
                "fetched_count": fetched_count,
                "qualified_count": post_gate_qualified,
                "subscribed_count": len(subscribed_ids),
                "revived_count": len(revived_ids),
                "rss_backfilled": rss_backfilled,
                "low_rating_flagged": int(low_rating_res.get("flagged") or 0),
                "auto_download": auto_dl_res,
                "state": {
                    "last_synced_at": now_iso,
                    "last_error": self.last_error,
                    "fetched_count": fetched_count,
                    "qualified_count": post_gate_qualified,
                    "subscribed_count": len(subscribed_ids),
                    "items": summary_items[:MAX_STATE_ITEMS],
                },
            }

    def check_low_rating_subscriptions(
        self,
        douban_snapshot: list[dict[str, Any]] | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Scan active TV subscriptions for Douban ratings below threshold and queue pending alerts."""
        with self._lock:
            return self._check_low_rating_locked(douban_snapshot=douban_snapshot, force=force)

    def _check_low_rating_locked(
        self,
        *,
        douban_snapshot: list[dict[str, Any]] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        return low_rating_monitor.check_low_rating_subscriptions(
            self,
            douban_snapshot=douban_snapshot,
            force=force,
        )

"""Douban hotlist tracking, rating/rank filtering, two-stage TMDB resolution, and auto-subscription."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app.clients.douban import (
    COLLECTION_LABELS,
    DEFAULT_HOTLIST_IDS,
    DOUBAN_COLLECTIONS,
    VALID_COLLECTION_IDS,
    VARIETY_COLLECTIONS,
    WEEKLY_BEST_COLLECTIONS,
    DoubanClient,
    clean_douban_alias,
    split_season_from_title,
)
from app.clients.tmdb import TmdbClient
from app.db.connection import utc_now_iso
from app.db.repositories import (
    DownloadsRepo,
    EmbyRepo,
    RssItemsRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.domain.models import norm_title
from app.domain.parser import is_valid_title_alias, parse_torrent_title
from app.domain.spec import build_hotlist_subscription_spec
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)

MAX_RSS_BACKFILL_PER_SYNC = 4
MAX_DOUBAN_DETAIL_PER_SYNC = 25
MAX_RESOLVED_CACHE_ENTRIES = 500
MAX_STATE_ITEMS = 40

DEFAULT_HOTLIST_CONFIG: dict[str, Any] = {
    "enabled": True,
    "lists": list(DEFAULT_HOTLIST_IDS),
    "top_n": 20,
    "min_rating": 6.5,
    "unrated_top_n": 5,
    "interval_hours": 6,
    "search_rss_on_subscribe": True,
}


def normalize_hotlist_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and clamp Douban hotlist settings at boundaries."""
    src = raw if isinstance(raw, dict) else {}
    if "lists" in src and isinstance(src["lists"], list):
        lists = list(dict.fromkeys(str(x).strip() for x in src["lists"] if str(x).strip() in VALID_COLLECTION_IDS))
    else:
        lists = list(DEFAULT_HOTLIST_CONFIG["lists"])

    try:
        top_n = max(1, min(50, int(src.get("top_n", DEFAULT_HOTLIST_CONFIG["top_n"]))))
    except (TypeError, ValueError):
        top_n = int(DEFAULT_HOTLIST_CONFIG["top_n"])

    try:
        min_rating = round(max(0.0, min(9.5, float(src.get("min_rating", DEFAULT_HOTLIST_CONFIG["min_rating"])))), 1)
    except (TypeError, ValueError):
        min_rating = float(DEFAULT_HOTLIST_CONFIG["min_rating"])

    try:
        unrated_top_n = max(0, min(50, int(src.get("unrated_top_n", DEFAULT_HOTLIST_CONFIG["unrated_top_n"]))))
    except (TypeError, ValueError):
        unrated_top_n = int(DEFAULT_HOTLIST_CONFIG["unrated_top_n"])

    try:
        interval_hours = max(1, min(24, int(src.get("interval_hours", DEFAULT_HOTLIST_CONFIG["interval_hours"]))))
    except (TypeError, ValueError):
        interval_hours = int(DEFAULT_HOTLIST_CONFIG["interval_hours"])

    return {
        "enabled": bool(src.get("enabled", DEFAULT_HOTLIST_CONFIG["enabled"])),
        "lists": lists,
        "top_n": top_n,
        "min_rating": min_rating,
        "unrated_top_n": unrated_top_n,
        "interval_hours": interval_hours,
        "search_rss_on_subscribe": bool(src.get("search_rss_on_subscribe", True)),
    }


def evaluate_hotlist_item(
    item: dict[str, Any],
    cfg: dict[str, Any],
    *,
    allow_variety: bool,
    current_year: int | None = None,
) -> tuple[bool, str]:
    """Check whether a Douban hotlist item passes rank, recency, variety, and rating gates."""
    cid = str(item.get("collection_id") or "")
    rank = int(item.get("rank") or 999)
    top_n = int(cfg.get("top_n", 20))
    eff_top_n = max(top_n, 10) if cid in WEEKLY_BEST_COLLECTIONS else top_n
    if rank > eff_top_n:
        return False, "rank_exceeded"

    if bool(item.get("is_variety")) and not allow_variety:
        return False, "variety_disabled"

    cur_yr = int(current_year or datetime.now(timezone.utc).year)
    item_yr = item.get("year")
    if item_yr is not None:
        try:
            if int(item_yr) < cur_yr - 1:
                return False, "old_year"
        except (TypeError, ValueError):
            pass

    rating = float(item.get("rating") or 0.0)
    min_rating = float(cfg.get("min_rating", 6.5))
    unrated_top_n = int(cfg.get("unrated_top_n", 5))
    if rating > 0.0:
        if rating >= min_rating:
            return True, "rated_ok"
        return False, f"low_rating:{rating:.1f}"

    if unrated_top_n > 0 and rank <= unrated_top_n:
        return True, "unrated_top_ok"
    return False, "unrated_beyond_top_n"


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class HotlistService:
    """Sync Douban hotlists into spec-based auto-subscriptions with throttled RSS backfill."""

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
        douban_client: DoubanClient | None = None,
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
        self._injected_douban = douban_client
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

    def get_config(self) -> dict[str, Any]:
        return normalize_hotlist_config(self.settings_repo.get("hotlist"))

    def update_config(self, raw: dict[str, Any]) -> dict[str, Any]:
        cfg = normalize_hotlist_config(raw)
        self.settings_repo.set("hotlist", cfg)
        return self.get_status_view()

    def get_status_view(self) -> dict[str, Any]:
        cfg = self.get_config()
        st = self.settings_repo.get("hotlist_state") or {}
        return {
            "config": cfg,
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

    def _score_tmdb_candidates(
        self,
        tmdb: TmdbClient,
        *,
        queries: list[str],
        season: int,
        douban_year: int | None,
        countries_iso: list[str],
        is_animation: bool,
    ) -> tuple[bool, dict[str, Any] | None]:
        clean_queries = [q.strip() for q in dict.fromkeys(queries) if q and q.strip()]
        if not clean_queries:
            return False, None
        norm_queries = {norm_title(q) for q in clean_queries if norm_title(q)}
        if not norm_queries:
            return False, None

        pool: dict[int, dict[str, Any]] = {}
        search_year = douban_year if season <= 1 else None
        for q in clean_queries[:4]:
            try:
                rows = tmdb.search_tv(q, year=search_year)
            except Exception as exc:
                logger.warning("热播榜 TMDB 搜索失败 (%s): %s", q, exc)
                continue
            for r in rows[:6]:
                rid = int(r.get("id") or 0)
                if rid > 0 and rid not in pool:
                    pool[rid] = r
            if len(pool) == 1:
                only = next(iter(pool.values()))
                n1 = norm_title(str(only.get("name") or ""))
                n2 = norm_title(str(only.get("original_name") or ""))
                if n1 in norm_queries or n2 in norm_queries:
                    break

        if not pool:
            return False, None

        want_countries = {c.upper() for c in countries_iso if c}
        scored: list[tuple[int, int, bool, dict[str, Any]]] = []
        for r in pool.values():
            name = str(r.get("name") or "").strip()
            orig = str(r.get("original_name") or "").strip()
            n_name = norm_title(name)
            n_orig = norm_title(orig)
            air = str(r.get("first_air_date") or "")[:4]
            cand_yr = int(air) if air.isdigit() else None
            gids = {int(g) for g in (r.get("genre_ids") or []) if str(g).isdigit()}
            cand_countries = {str(c).upper() for c in (r.get("origin_country") or []) if c}

            title_pts = 0
            if (n_name and n_name in norm_queries) or (n_orig and n_orig in norm_queries):
                title_pts = 65
            else:
                for nq in norm_queries:
                    for cn in (n_name, n_orig):
                        if (
                            len(nq) >= 3
                            and len(cn) >= 3
                            and (nq in cn or cn in nq)
                            and (min(len(nq), len(cn)) / max(len(nq), len(cn)) >= 0.5)
                        ):
                            title_pts = max(title_pts, 25)

            pts = title_pts
            hard_conflict = False

            if want_countries and cand_countries:
                if want_countries & cand_countries:
                    pts += 25
                else:
                    pts -= 50
                    hard_conflict = True

            cand_is_anim = 16 in gids
            if is_animation:
                if cand_is_anim:
                    pts += 20
                else:
                    pts -= 35
                    hard_conflict = True
            elif cand_is_anim:
                pts -= 25
                hard_conflict = True

            if douban_year and cand_yr:
                if season <= 1:
                    if abs(cand_yr - douban_year) <= 1:
                        pts += 25
                    elif abs(cand_yr - douban_year) >= 3:
                        pts -= 20
                else:
                    if cand_yr <= douban_year:
                        pts += 15
                    else:
                        pts -= 25

            scored.append((pts, title_pts, hard_conflict, r))

        scored.sort(key=lambda x: (not x[2], x[0], float(x[3].get("popularity") or 0.0)), reverse=True)
        top_pts, top_title_pts, top_conflict, top_raw = scored[0]
        second_pts = scored[1][0] if len(scored) > 1 else -999
        confident = (
            not top_conflict
            and top_title_pts >= 60
            and top_pts >= 80
            and (len(scored) == 1 or (top_pts - second_pts) >= 20)
        )
        return confident, (top_raw if confident else None)

    def _resolve_item_to_tmdb(
        self,
        item: dict[str, Any],
        *,
        tmdb: TmdbClient,
        douban: DoubanClient,
        resolved_cache: dict[str, dict[str, Any]],
        detail_budget: list[int],
    ) -> dict[str, Any] | None:
        did = str(item["douban_id"])
        cached = resolved_cache.get(did)
        if isinstance(cached, dict) and cached.get("tmdb_id"):
            cid_int = int(cached["tmdb_id"])
            cat_row = self.catalog_repo.get(cid_int, "tv")
            if cat_row is not None:
                return {
                    "tmdb_id": cid_int,
                    "tmdb_kind": "tv",
                    "category": cat_row.get("category") or cached.get("category") or "tv",
                    "title": cat_row.get("title") or cached.get("title") or item["title"],
                    "season": int(cached.get("season") or 1),
                    "cat_row": cat_row,
                }

        split = split_season_from_title(item["title"])
        base_title = split["base_title"] or item["title"]
        inferred_season = int(split["season"] or 1)
        douban_year = item.get("year")
        countries_iso = list(item.get("countries_iso") or [])
        is_anim = bool(item.get("is_animation"))

        # Stage 1a: direct title / stripped season title
        stage1_queries = [base_title]
        if item.get("original_title"):
            orig_sp = split_season_from_title(item["original_title"])
            if orig_sp["base_title"] and orig_sp["base_title"] not in stage1_queries:
                stage1_queries.append(orig_sp["base_title"])
        confident, matched_raw = self._score_tmdb_candidates(
            tmdb,
            queries=stage1_queries,
            season=inferred_season,
            douban_year=douban_year,
            countries_iso=countries_iso,
            is_animation=is_anim,
        )

        # Stage 1b: CJK trailing-digit sequel fallback (e.g. "喜人奇妙夜3" -> "喜人奇妙夜", season=3)
        if not confident and split["alt_base"]:
            inferred_season = int(split["alt_season"] or 2)
            confident, matched_raw = self._score_tmdb_candidates(
                tmdb,
                queries=[split["alt_base"]],
                season=inferred_season,
                douban_year=douban_year,
                countries_iso=countries_iso,
                is_animation=is_anim,
            )

        extra_aliases: list[str] = [base_title]
        if item["title"] not in extra_aliases:
            extra_aliases.append(item["title"])

        # Stage 2: on-demand Douban /tv/{douban_id} detail fallback for foreign/HK/TW translations
        if not confident and detail_budget[0] > 0:
            detail_budget[0] -= 1
            if self.request_delay > 0:
                time.sleep(self.request_delay)
            try:
                det = douban.fetch_tv_detail(did)
            except Exception as exc:
                logger.debug("豆瓣详情兜底失败 (%s / %s): %s", did, item["title"], exc)
                det = None
            if det:
                s2_queries: list[str] = []
                s2_season = inferred_season
                det_countries = det.get("countries_iso") or countries_iso
                det_year = det.get("year") or douban_year

                orig_raw = det.get("original_title") or ""
                if orig_raw:
                    osp = split_season_from_title(orig_raw)
                    ob = osp["base_title"] or orig_raw
                    if osp["season"] and int(osp["season"]) > s2_season:
                        s2_season = int(osp["season"])
                    if ob:
                        s2_queries.append(ob)
                        extra_aliases.append(ob)

                for alias in det.get("aka") or []:
                    ca = clean_douban_alias(alias)
                    if not ca:
                        continue
                    asp = split_season_from_title(ca)
                    ab = asp["base_title"] or ca
                    if asp["season"] and int(asp["season"]) > s2_season:
                        s2_season = int(asp["season"])
                    elif asp["alt_base"] and asp["alt_season"] and int(asp["alt_season"]) > s2_season:
                        ab = asp["alt_base"]
                        s2_season = int(asp["alt_season"])
                    if ab and ab not in s2_queries:
                        s2_queries.append(ab)
                    if ab and ab not in extra_aliases:
                        extra_aliases.append(ab)

                if base_title not in s2_queries:
                    s2_queries.append(base_title)

                confident, matched_raw = self._score_tmdb_candidates(
                    tmdb,
                    queries=s2_queries,
                    season=s2_season,
                    douban_year=det_year,
                    countries_iso=det_countries,
                    is_animation=is_anim,
                )
                if confident:
                    inferred_season = s2_season

        if not confident or matched_raw is None:
            return None

        tid = int(matched_raw["id"])
        parsed_mt = "anime" if is_anim else ("variety" if item.get("is_variety") else ("doc" if item.get("is_doc") else "tv"))
        safe_aliases = [a for a in dict.fromkeys(extra_aliases) if is_valid_title_alias(a)]
        cat_row = self.tmdb_resolver._fetch_and_store_catalog(
            tmdb=tmdb,
            tmdb_id=tid,
            tmdb_kind="tv",
            parsed_media_type=parsed_mt,
            fallback_raw=matched_raw,
            extra_aliases=safe_aliases,
        )
        for alias in safe_aliases[:6]:
            nk = norm_title(alias)
            if nk:
                self.mappings_repo.upsert(
                    norm_key=nk,
                    tmdb_id=tid,
                    tmdb_kind="tv",
                    category=cat_row["category"],
                    tmdb_name=cat_row["title"],
                    title_cn=base_title,
                    title_en=cat_row.get("original_title") or "",
                    source="auto",
                )
        self.tmdb_resolver.refresh_indexes()

        resolved_cache[did] = {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": cat_row["category"],
            "title": cat_row["title"],
            "season": inferred_season,
            "updated_at": utc_now_iso(),
        }
        return {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": cat_row["category"],
            "title": cat_row["title"],
            "season": inferred_season,
            "cat_row": cat_row,
        }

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

    def sync_now(self, *, force: bool = False) -> dict[str, Any]:
        """Fetch enabled Douban hotlists, filter by rank/rating, resolve TMDB, and auto-subscribe."""
        with self._lock:
            cfg = self.get_config()
            state_prev = self.settings_repo.get("hotlist_state") or {}

            if not force:
                if not cfg["enabled"]:
                    return {"status": "disabled", "subscribed": 0}
                last_dt = _parse_iso_dt(state_prev.get("last_synced_at"))
                if last_dt is not None:
                    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if elapsed < int(cfg["interval_hours"]) * 3600:
                        return {"status": "skipped_fresh", "subscribed": 0}

            if not cfg["lists"]:
                return {"status": "no_lists", "subscribed": 0}

            tmdb = self.tmdb_resolver.get_tmdb_client()
            if tmdb is None:
                return {"status": "skipped_no_tmdb", "subscribed": 0}

            douban = self.get_douban_client()
            allow_variety = any(cid in VARIETY_COLLECTIONS for cid in cfg["lists"])
            cur_year = datetime.now(timezone.utc).year
            chase_policy = self.settings_repo.get("chase_policy")

            fetched_count = 0
            errors: list[str] = []
            qualified_by_did: dict[str, dict[str, Any]] = {}

            for idx, cid in enumerate(cfg["lists"]):
                if idx > 0 and self.request_delay > 0:
                    time.sleep(self.request_delay)
                eff_count = max(int(cfg["top_n"]), 10) if cid in WEEKLY_BEST_COLLECTIONS else int(cfg["top_n"])
                try:
                    items = douban.fetch_collection_items(cid, count=eff_count)
                except Exception as exc:
                    err_txt = f"{COLLECTION_LABELS.get(cid, cid)}: {exc}"
                    logger.warning("拉取豆瓣榜单失败 (%s): %s", cid, exc)
                    errors.append(err_txt)
                    continue
                fetched_count += len(items)
                for it in items:
                    ok, _ = evaluate_hotlist_item(it, cfg, allow_variety=allow_variety, current_year=cur_year)
                    if not ok:
                        continue
                    did = it["douban_id"]
                    prev = qualified_by_did.get(did)
                    if prev is None:
                        qualified_by_did[did] = {**it, "list_labels": [it["list_label"]]}
                    else:
                        if it["list_label"] not in prev["list_labels"]:
                            prev["list_labels"].append(it["list_label"])
                        if it["rank"] < prev["rank"]:
                            prev["rank"] = it["rank"]
                        if it["rating"] > prev["rating"]:
                            prev["rating"] = it["rating"]

            resolved_cache: dict[str, dict[str, Any]] = dict(state_prev.get("resolved") or {})
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in self.emby_repo.list_series() if r.get("tmdb_id") is not None}
            detail_budget = [MAX_DOUBAN_DETAIL_PER_SYNC]

            subscribed_ids: list[int] = []
            revived_ids: list[int] = []
            summary_items: list[dict[str, Any]] = []

            for item in qualified_by_did.values():
                res = self._resolve_item_to_tmdb(
                    item,
                    tmdb=tmdb,
                    douban=douban,
                    resolved_cache=resolved_cache,
                    detail_budget=detail_budget,
                )
                list_disp = "/".join(item.get("list_labels") or [item["list_label"]])
                if res is None:
                    summary_items.append(
                        {
                            "douban_id": item["douban_id"],
                            "title": item["title"],
                            "rating": item["rating"],
                            "rank": item["rank"],
                            "list_label": list_disp,
                            "tmdb_id": None,
                            "category": "",
                            "action": "unmatched",
                        }
                    )
                    continue

                tid = int(res["tmdb_id"])
                cat = str(res["category"] or "tv")
                cat_row = res["cat_row"]
                if cat == "variety" and not allow_variety:
                    continue

                existing_sub = self.subs_repo.get(tid, "tv")
                action = "existing"
                if existing_sub is not None:
                    st_val = str(existing_sub.get("status") or "")
                    if st_val == "ignored":
                        action = "ignored"
                    elif st_val == "paused":
                        action = "paused"
                    elif st_val == "completed" and int(res.get("season") or 1) >= 2:
                        fetched_dt = _parse_iso_dt((cat_row or {}).get("fetched_at"))
                        if fetched_dt is None or (datetime.now(timezone.utc) - fetched_dt) > timedelta(hours=12):
                            try:
                                cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                                    tmdb=tmdb,
                                    tmdb_id=tid,
                                    tmdb_kind="tv",
                                    parsed_media_type=cat,
                                )
                            except Exception:
                                pass
                        is_ended = bool((cat_row or {}).get("is_ended")) or str(
                            (cat_row or {}).get("status") or ""
                        ).strip().lower() in ("ended", "canceled")
                        if not is_ended:
                            self.subs_repo.set_status(tid, "tv", "active")
                            revived_ids.append(tid)
                            action = "revived"
                else:
                    spec_fields = build_hotlist_subscription_spec(cat, chase_policy=chase_policy)
                    self._bind_local_rss_for_tmdb(tid)
                    is_ended = bool((cat_row or {}).get("is_ended")) or str(
                        (cat_row or {}).get("status") or ""
                    ).strip().lower() in ("ended", "canceled")
                    in_emby = tid in emby_by_tmdb
                    self.subs_repo.upsert(
                        {
                            "tmdb_id": tid,
                            "tmdb_kind": "tv",
                            "category": cat,
                            "title": (cat_row or {}).get("title") or res["title"],
                            "poster_path": (cat_row or {}).get("poster_path") or "",
                            **spec_fields,
                            "status": "completed" if (is_ended and in_emby) else "active",
                        }
                    )
                    subscribed_ids.append(tid)
                    action = "subscribed"

                summary_items.append(
                    {
                        "douban_id": item["douban_id"],
                        "title": (cat_row or {}).get("title") or item["title"],
                        "rating": item["rating"],
                        "rank": item["rank"],
                        "list_label": list_disp,
                        "tmdb_id": tid,
                        "category": cat,
                        "action": action,
                    }
                )

            # Trim resolved cache and persist state before throttled RSS backfill so UI reflects results immediately
            if len(resolved_cache) > MAX_RESOLVED_CACHE_ENTRIES:
                ordered_keys = sorted(
                    resolved_cache.keys(),
                    key=lambda k: str((resolved_cache.get(k) or {}).get("updated_at") or ""),
                    reverse=True,
                )[:MAX_RESOLVED_CACHE_ENTRIES]
                resolved_cache = {k: resolved_cache[k] for k in ordered_keys}

            now_iso = utc_now_iso()
            self.last_error = "; ".join(errors)[:240]
            state_to_save = {
                "last_synced_at": now_iso,
                "last_error": self.last_error,
                "fetched_count": fetched_count,
                "qualified_count": len(qualified_by_did),
                "subscribed_count": len(subscribed_ids),
                "items": summary_items[:MAX_STATE_ITEMS],
                "resolved": resolved_cache,
            }
            self.settings_repo.set("hotlist_state", state_to_save)

            # Throttled PT RSS backfill for new active auto_hotlist shows lacking local RSS/Emby/downloads
            rss_backfilled = 0
            rss_fetched_total = 0
            if cfg["search_rss_on_subscribe"]:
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
                for sub in candidates:
                    if rss_backfilled >= MAX_RSS_BACKFILL_PER_SYNC:
                        break
                    tid = int(sub["tmdb_id"])
                    if tid in cached_rss_tids or tid in emby_by_tmdb:
                        continue
                    if self.downloads_repo.has_download_for_tmdb(tid, "tv"):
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

            auto_dl_res = None
            if subscribed_ids or revived_ids or rss_fetched_total > 0:
                try:
                    auto_dl_res = self.wall_service.run_auto_download()
                except Exception as exc:
                    logger.warning("热播榜同步后执行自动下载失败: %s", exc)
                    errors.append(f"自动下载: {exc}")

            if errors:
                self.last_error = "; ".join(errors)[:240]
                state_to_save["last_error"] = self.last_error
                self.settings_repo.set("hotlist_state", state_to_save)

            logger.info(
                "豆瓣热播榜同步完成: 抓取 %d 条, 入选 %d 部, 新订 %d 部, 唤醒 %d 部, 补搜 %d 部",
                fetched_count,
                len(qualified_by_did),
                len(subscribed_ids),
                len(revived_ids),
                rss_backfilled,
            )
            return {
                "status": "ok" if not errors else "warn",
                "errors": errors,
                "fetched_count": fetched_count,
                "qualified_count": len(qualified_by_did),
                "subscribed_count": len(subscribed_ids),
                "revived_count": len(revived_ids),
                "rss_backfilled": rss_backfilled,
                "auto_download": auto_dl_res,
                "state": {
                    "last_synced_at": now_iso,
                    "last_error": self.last_error,
                    "fetched_count": fetched_count,
                    "qualified_count": len(qualified_by_did),
                    "subscribed_count": len(subscribed_ids),
                    "items": summary_items[:MAX_STATE_ITEMS],
                },
            }

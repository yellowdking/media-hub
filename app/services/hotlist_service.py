"""Multi-platform hotlist tracking (Douban + Tencent/iQIYI/Youku), fusion gating, TMDB resolution, and auto-subscription."""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.clients.cn_platforms import (
    CN_PLATFORMS,
    DEFAULT_PLATFORM_IDS,
    PLATFORM_LABELS,
    VALID_PLATFORM_IDS,
    CnPlatformsClient,
)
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
    LowRatingAlertsRepo,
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

_CJK_INLINE_DIGIT_RE = re.compile(r"([\u4e00-\u9fff])([2-5])([\u4e00-\u9fff])")
_DIGIT_TO_ROMAN: dict[str, str] = {"2": "II", "3": "III", "4": "IV", "5": "V"}
_COLON_PREFIX_RE = re.compile(r"^(.+?)\s*[:：]\s*.+$")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_EDITION_SUFFIX_RE = re.compile(
    r"(?:\s*[（(]\s*(?:中配|国语|普通话|日配|日语|粤语|台配|中文|配音|未删减|重制|重置|修正|蓝光|高码|dub|mandarin|cantonese|chinese\s*dub)(?:版)?\s*[）)]"
    r"|\s*(?:中配版|国语版|普通话版|日配版|粤语版|台配版|配音版))\s*$",
    re.IGNORECASE,
)
_SE_PAIR_RE = re.compile(r"S(\d+)E(\d+)", re.IGNORECASE)

DEFAULT_HOTLIST_CONFIG: dict[str, Any] = {
    "enabled": True,
    "platforms": list(DEFAULT_PLATFORM_IDS),
    "lists": list(DEFAULT_HOTLIST_IDS),
    "top_n": 20,
    "min_rating": 6.5,
    "unrated_top_n": 5,
    "interval_hours": 6,
    "search_rss_on_subscribe": True,
}


def normalize_hotlist_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and clamp multi-platform hotlist settings at boundaries."""
    src = raw if isinstance(raw, dict) else {}
    if "platforms" in src and isinstance(src["platforms"], list):
        platforms = list(
            dict.fromkeys(str(x).strip().lower() for x in src["platforms"] if str(x).strip().lower() in VALID_PLATFORM_IDS)
        )
    else:
        platforms = list(DEFAULT_HOTLIST_CONFIG["platforms"])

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
        "platforms": platforms,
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

    if bool(item.get("is_short")):
        return False, "short_drama_filtered"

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


def evaluate_fused_candidate(
    cand: dict[str, Any],
    cfg: dict[str, Any],
    *,
    allow_variety: bool,
    current_year: int | None = None,
) -> tuple[bool, str]:
    """Evaluate a fused cross-platform candidate (global vetoes -> single-source or resonance admit)."""
    min_rating = float(cfg.get("min_rating", 6.5))
    douban_rating = float(cand.get("rating") or 0.0)
    if douban_rating > 0.0 and douban_rating < min_rating:
        return False, f"low_rating:{douban_rating:.1f}"

    iqiyi_score = float(cand.get("iqiyi_score") or 0.0)
    if douban_rating == 0.0 and 0.0 < iqiyi_score < 6.0:
        return False, f"low_platform_score:{iqiyi_score:.1f}"

    if bool(cand.get("is_variety")) and not allow_variety:
        return False, "variety_disabled"

    if bool(cand.get("is_short")):
        return False, "short_drama_filtered"

    cur_yr = int(current_year or datetime.now(timezone.utc).year)
    item_yr = cand.get("year")
    if item_yr is not None:
        try:
            is_ongoing_anim = bool(cand.get("is_animation")) and (
                bool(cand.get("is_nianfan")) or bool(cand.get("is_updating"))
            )
            if int(item_yr) < cur_yr - 1 and not is_ongoing_anim:
                return False, "old_year"
        except (TypeError, ValueError):
            pass

    if bool(cand.get("single_admitted")):
        return True, "single_admitted"

    platforms_in_pool = cand.get("platforms_in_pool") or set()
    if len(platforms_in_pool) >= 2:
        return True, "multi_platform_resonance"

    return False, "below_threshold"


def check_post_tmdb_gates(
    cat_row: dict[str, Any],
    cand: dict[str, Any],
    *,
    inferred_season: int = 1,
    in_emby: bool = False,
    today: date | None = None,
) -> tuple[bool, str]:
    """Post-TMDB anti-noise gates: kids shorts, micro-drama runtime, unreleased series/sequels, stale reruns."""
    ref_today = today or datetime.now(timezone.utc).date()
    horizon = (ref_today + timedelta(days=2)).isoformat()

    cat = str(cat_row.get("category") or "tv")
    genres = set(cat_row.get("genres") or [])
    seasons_meta = cat_row.get("seasons_meta") if isinstance(cat_row.get("seasons_meta"), dict) else {}

    # Kids genre filter on non-Douban CN platform anime lists (blocks 开心锤锤, 少儿短片)
    if not cand.get("douban_id") and not in_emby:
        if 10762 in genres or "10762" in genres:
            return False, "kids_short"

    origin_countries = {str(c).upper() for c in (seasons_meta.get("origin_country") or []) if c}
    if not origin_countries:
        origin_countries = {str(c).upper() for c in (cand.get("countries_iso") or []) if c}

    # Gate 1: Runtime filter (when positive runtime is known on TMDB)
    try:
        runtime_min = int(seasons_meta.get("runtime_min") or 0)
    except (TypeError, ValueError):
        runtime_min = 0
    if runtime_min > 0:
        if cat in ("anime", "donghua"):
            if runtime_min < 7:
                return False, "short_anime_runtime"
        elif cat == "tv":
            if "CN" in origin_countries:
                if runtime_min < 24:
                    return False, "micro_drama_runtime"
            elif runtime_min < 18:
                return False, "short_tv_runtime"

    # Gate 2: Unreleased / future air-date filter (series-level & sequel-level)
    first_air = str(seasons_meta.get("first_air_date") or "")[:10]
    last_air = str(seasons_meta.get("last_air_date") or "")[:10]
    next_air = str(seasons_meta.get("next_air_date") or "")[:10]
    status_low = str(cat_row.get("status") or "").strip().lower()
    upcoming_floor = (ref_today - timedelta(days=2)).isoformat()

    if first_air and first_air > horizon:
        return False, "unreleased_future"
    if not first_air:
        if status_low in ("planned", "in production", "pilot", "rumored"):
            return False, "unreleased_no_date"
        if "first_air_date" in seasons_meta and not last_air:
            return False, "unreleased_no_date"

    if int(inferred_season or 1) >= 2:
        s_key = str(int(inferred_season))
        s_dates = seasons_meta.get("air_dates") if isinstance(seasons_meta.get("air_dates"), dict) else {}
        s_counts = seasons_meta.get("counts") if isinstance(seasons_meta.get("counts"), dict) else {}
        s_air = str(s_dates.get(s_key) or "")[:10]
        if s_air and s_air > horizon:
            return False, "unreleased_season_future"
        if s_counts and s_key not in s_counts:
            recent_cut = (ref_today - timedelta(days=60)).isoformat()
            soon_cut = (ref_today + timedelta(days=7)).isoformat()
            is_active_cour = (bool(last_air) and last_air >= recent_cut) or (
                bool(next_air) and upcoming_floor <= next_air <= soon_cut
            )
            if not is_active_cour:
                return False, "unreleased_sequel"

    # Gate 3: Stale ended & dormant hiatus catalog filter
    is_ended = bool(cat_row.get("is_ended")) or status_low in ("ended", "canceled")
    if is_ended:
        if last_air:
            if last_air < (ref_today - timedelta(days=90)).isoformat():
                return False, "stale_ended"
        elif first_air:
            if first_air < (ref_today - timedelta(days=180)).isoformat():
                return False, "stale_ended"
        elif cat_row.get("year") is not None:
            try:
                if int(cat_row["year"]) < ref_today.year - 1:
                    return False, "stale_ended"
            except (TypeError, ValueError):
                pass
    elif last_air:
        has_upcoming = bool(next_air) and upcoming_floor <= next_air <= (ref_today + timedelta(days=14)).isoformat()
        if cat not in ("anime", "donghua"):
            if not has_upcoming and last_air < (ref_today - timedelta(days=120)).isoformat():
                return False, "stale_hiatus"
        else:
            is_ongoing = bool(cand.get("is_nianfan")) or bool(cand.get("is_updating"))
            if not is_ongoing and not has_upcoming and last_air < (ref_today - timedelta(days=180)).isoformat():
                return False, "stale_hiatus"

    return True, "ok"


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


def _fusion_key_for_title(title: str, *, is_animation: bool) -> tuple[str, int, bool]:
    sp = split_season_from_title(title)
    eff_base = norm_title(sp["alt_base"] or sp["base_title"] or title)
    eff_season = int(sp["season"] or sp["alt_season"] or 1)
    return eff_base, eff_season, bool(is_animation)


def _roman_query_variant(query: str) -> str:
    m = _CJK_INLINE_DIGIT_RE.search(query or "")
    if not m:
        return ""
    rom = _DIGIT_TO_ROMAN.get(m.group(2))
    if not rom:
        return ""
    return _CJK_INLINE_DIGIT_RE.sub(lambda mm: f"{mm.group(1)}{_DIGIT_TO_ROMAN.get(mm.group(2), mm.group(2))}{mm.group(3)}", query, count=1)


def _extract_colon_prefix(title: str) -> str:
    """Extract base series prefix before a subtitle colon when sufficiently specific."""
    m = _COLON_PREFIX_RE.match((title or "").strip())
    if not m:
        return ""
    prefix = m.group(1).strip()
    n_prefix = norm_title(prefix)
    if not n_prefix:
        return ""
    min_len = 2 if _HAS_CJK_RE.search(prefix) else 4
    return prefix if len(n_prefix) >= min_len else ""


def strip_edition_suffix(title: str) -> str:
    """Strip trailing dub/language/edition qualifiers such as '（中配）' or '普通话版'."""
    cur = (title or "").strip()
    for _ in range(3):
        nxt = _EDITION_SUFFIX_RE.sub("", cur).strip()
        if nxt == cur:
            break
        cur = nxt
    return cur


def _extract_year(cat_row: dict[str, Any]) -> int | None:
    raw_yr = cat_row.get("year")
    if raw_yr is not None:
        try:
            y = int(raw_yr)
            if 1900 <= y <= 2100:
                return y
        except (TypeError, ValueError):
            pass
    meta = cat_row.get("seasons_meta") if isinstance(cat_row.get("seasons_meta"), dict) else {}
    fa = str(meta.get("first_air_date") or "")[:4]
    return int(fa) if fa.isdigit() else None


def find_same_title_emby_duplicate(
    cat_row: dict[str, Any],
    emby_rows: list[dict[str, Any]],
    *,
    fallback_title: str = "",
) -> dict[str, Any] | None:
    """Detect an existing Emby series with the same base title and year under another TMDB ID (e.g. dub split)."""
    if not emby_rows:
        return None
    cat_norms: set[str] = set()
    raw_candidates = [
        cat_row.get("title"),
        cat_row.get("original_title"),
        fallback_title,
        *(cat_row.get("aliases") or []),
    ]
    for raw in raw_candidates:
        s = str(raw or "").strip()
        if not s:
            continue
        for variant in (s, strip_edition_suffix(s)):
            nv = norm_title(variant)
            min_len = 2 if _HAS_CJK_RE.search(variant) else 4
            if len(nv) >= min_len:
                cat_norms.add(nv)
    if not cat_norms:
        return None

    cat_year = _extract_year(cat_row)
    for er in emby_rows:
        er_year: int | None = None
        if er.get("year") is not None:
            try:
                er_year = int(er["year"])
            except (TypeError, ValueError):
                er_year = None
        if cat_year is not None and er_year is not None and abs(cat_year - er_year) > 1:
            continue

        matched = False
        had_suffix = False
        for field in (er.get("title"), er.get("original_title")):
            s = str(field or "").strip()
            if not s:
                continue
            stripped = strip_edition_suffix(s)
            if stripped != s:
                had_suffix = True
            for variant in (s, stripped):
                nv = norm_title(variant)
                min_len = 2 if _HAS_CJK_RE.search(variant) else 4
                if len(nv) >= min_len and nv in cat_norms:
                    matched = True
                    break
            if matched:
                break
        if not matched:
            continue
        if cat_year is None or er_year is None:
            er_exact = norm_title(str(er.get("title") or ""))
            if not had_suffix and er_exact not in cat_norms:
                continue
        return er
    return None


def is_long_running_catalog_show(cat_row: dict[str, Any], *, today: date | None = None) -> bool:
    """Return True for established multi-year catalog shows whose full backfill would pull massive history."""
    ref_today = today or datetime.now(timezone.utc).date()
    first_year = _extract_year(cat_row)
    if first_year is None or first_year > ref_today.year - 2:
        return False
    meta = cat_row.get("seasons_meta") if isinstance(cat_row.get("seasons_meta"), dict) else {}
    counts = meta.get("counts") if isinstance(meta.get("counts"), dict) else {}
    counts_total = 0
    for k, v in counts.items():
        try:
            if int(k) >= 1 and int(v or 0) > 0:
                counts_total += int(v)
        except (TypeError, ValueError):
            continue
    aired_total = len(cat_row.get("aired_episodes") or [])
    total_eps = max(aired_total, counts_total)
    num_seasons = max(int(cat_row.get("number_of_seasons") or 0), len([k for k in counts if str(k).isdigit() and int(k) >= 1]))
    return total_eps >= 80 or num_seasons >= 8


def latest_aired_anchor(cat_row: dict[str, Any]) -> tuple[int, int]:
    """Compute the latest aired (season, episode) anchor for only-new hotlist subscriptions."""
    best: tuple[int, int] = (0, 0)
    meta = cat_row.get("seasons_meta") if isinstance(cat_row.get("seasons_meta"), dict) else {}
    la = meta.get("last_aired")
    if isinstance(la, dict):
        s_i = int(la.get("season") or 0)
        e_i = int(la.get("episode") or 0)
        if s_i >= 1 and e_i >= 1 and (s_i, e_i) > best:
            best = (s_i, e_i)

    for item in cat_row.get("aired_episodes") or []:
        pair = (0, 0)
        if isinstance(item, dict):
            pair = (int(item.get("season") or 1), int(item.get("episode") or 0))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            try:
                pair = (int(item[0]), int(item[1]))
            except (TypeError, ValueError):
                pair = (0, 0)
        elif isinstance(item, int) and item > 0:
            pair = (1, int(item))
        elif isinstance(item, str):
            txt = item.strip()
            m = _SE_PAIR_RE.search(txt)
            if m:
                pair = (int(m.group(1)), int(m.group(2)))
            elif txt.isdigit() and int(txt) > 0:
                pair = (1, int(txt))
        if pair[0] >= 1 and pair[1] >= 1 and pair > best:
            best = pair

    if best > (0, 0):
        return best

    counts = meta.get("counts") if isinstance(meta.get("counts"), dict) else {}
    for k, v in counts.items():
        try:
            s_i, e_i = int(k), int(v or 0)
        except (TypeError, ValueError):
            continue
        if s_i >= 1 and e_i >= 1 and (s_i, e_i) > best:
            best = (s_i, e_i)
    if best > (0, 0):
        return best

    num_seasons = int(cat_row.get("number_of_seasons") or 0)
    return (num_seasons, 1) if num_seasons >= 1 else (0, 0)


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
            # Keep unit tests that inject only a fake Douban client strictly offline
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

    def _score_tmdb_candidates(
        self,
        tmdb: TmdbClient,
        *,
        queries: list[str],
        season: int,
        douban_year: int | None,
        countries_iso: list[str],
        is_animation: bool,
        is_nianfan: bool = False,
        current_year: int | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        clean_queries = [q.strip() for q in dict.fromkeys(queries) if q and q.strip()]
        if not clean_queries:
            return False, None
        norm_queries = {norm_title(q) for q in clean_queries if norm_title(q)}
        if not norm_queries:
            return False, None

        cur_yr = int(current_year or datetime.now(timezone.utc).year)
        pool: dict[int, dict[str, Any]] = {}
        search_year = douban_year if (season <= 1 and not is_nianfan) else None
        for q in clean_queries[:6]:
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
            elif gids:
                pts += 10

            if douban_year and cand_yr:
                if season <= 1 and not is_animation and not is_nianfan:
                    if abs(cand_yr - douban_year) <= 1:
                        pts += 25
                    elif abs(cand_yr - douban_year) >= 3:
                        pts -= 20
                else:
                    if cand_yr <= douban_year:
                        pts += 15
                    else:
                        pts -= 25
            elif douban_year is None and cand_yr is not None:
                if not is_animation and not is_nianfan and season <= 1:
                    if cand_yr >= cur_yr - 1:
                        pts += 15
                    elif cand_yr <= cur_yr - 3:
                        pts -= 15
                else:
                    if cand_yr <= cur_yr + 1:
                        pts += 10

            scored.append((pts, title_pts, hard_conflict, r))

        def _sort_and_check() -> tuple[bool, dict[str, Any] | None]:
            scored.sort(key=lambda x: (not x[2], x[0], float(x[3].get("popularity") or 0.0)), reverse=True)
            top_pts, top_title_pts, top_conflict, top_raw = scored[0]
            second_pts = scored[1][0] if len(scored) > 1 else -999
            ok = (
                not top_conflict
                and top_title_pts >= 60
                and top_pts >= 80
                and (len(scored) == 1 or (top_pts - second_pts) >= 20)
            )
            return ok, (top_raw if ok else None)

        confident, best_raw = _sort_and_check()
        if confident:
            return True, best_raw

        details_cache: dict[int, dict[str, Any] | None] = {}

        def _get_details(rid: int) -> dict[str, Any] | None:
            if rid not in details_cache:
                try:
                    det = tmdb.get_tv_details(rid)
                    details_cache[rid] = det if isinstance(det, dict) else None
                except Exception:
                    details_cache[rid] = None
            return details_cache[rid]

        # On-demand alternative_titles verification when TMDB localized name differs from Douban alias
        alt_updated = False
        alt_checked = 0
        for idx, (pts, title_pts, hard_conflict, raw_cand) in enumerate(scored):
            if alt_checked >= 2:
                break
            if hard_conflict or title_pts >= 60 or (pts - title_pts) < 25:
                continue
            rid = int(raw_cand.get("id") or 0)
            if rid <= 0:
                continue
            alt_checked += 1
            det = _get_details(rid)
            if not det:
                continue
            alt_block = det.get("alternative_titles") or {}
            alt_rows = alt_block.get("results") if isinstance(alt_block, dict) else []
            cand_names = [det.get("name") or "", det.get("original_name") or ""]
            cand_names.extend(
                str(a.get("title") or "")
                for a in (alt_rows or [])
                if isinstance(a, dict) and a.get("title")
            )
            if any(norm_title(cn) in norm_queries for cn in cand_names if cn):
                scored[idx] = (pts + (65 - title_pts), 65, hard_conflict, raw_cand)
                alt_updated = True

        if alt_updated:
            confident, best_raw = _sort_and_check()
            if confident:
                return True, best_raw

        # Sequel tie-breaker: disambiguate canonical multi-season series vs duplicate stub entry
        if (
            season >= 2
            and len(scored) >= 2
            and not scored[0][2]
            and not scored[1][2]
            and scored[0][1] >= 60
            and scored[1][1] >= 60
            and scored[0][0] >= 80
            and (scored[0][0] - scored[1][0]) < 20
        ):
            tie_updated = False
            for idx in (0, 1):
                pts, title_pts, hard_conflict, raw_cand = scored[idx]
                rid = int(raw_cand.get("id") or 0)
                det = _get_details(rid) if rid > 0 else None
                if not det:
                    continue
                delta = 0
                seasons_list = det.get("seasons") if isinstance(det.get("seasons"), list) else []
                target_season = next(
                    (
                        s
                        for s in seasons_list
                        if isinstance(s, dict) and int(s.get("season_number") or 0) == season
                    ),
                    None,
                )
                if target_season is not None and int(target_season.get("episode_count") or 0) >= 1:
                    s_air = str(target_season.get("air_date") or "")[:4]
                    if s_air.isdigit() and (douban_year is None or abs(int(s_air) - douban_year) <= 1):
                        delta += 25
                    else:
                        delta += 15
                else:
                    num_seasons = int(det.get("number_of_seasons") or 0)
                    num_eps = int(det.get("number_of_episodes") or 0)
                    votes = int(det.get("vote_count") or 0)
                    if 0 < num_seasons < season and votes == 0 and num_eps <= 1:
                        delta -= 20
                if delta:
                    scored[idx] = (pts + delta, title_pts, hard_conflict, raw_cand)
                    tie_updated = True

            if tie_updated:
                confident, best_raw = _sort_and_check()
                if confident:
                    return True, best_raw

        return False, None

    def _resolve_item_to_tmdb(
        self,
        item: dict[str, Any],
        *,
        tmdb: TmdbClient,
        douban: DoubanClient,
        resolved_cache: dict[str, dict[str, Any]],
        detail_budget: list[int],
        current_year: int | None = None,
    ) -> dict[str, Any] | None:
        did = str(item.get("douban_id") or "").strip()
        is_anim = bool(item.get("is_animation"))
        is_nianfan = bool(item.get("is_nianfan"))
        eff_base, eff_season, _ = _fusion_key_for_title(item["title"], is_animation=is_anim)
        cache_key = did if did else f"plat:{eff_base}:s{eff_season}:a{int(is_anim)}"

        cached = resolved_cache.get(cache_key)
        if isinstance(cached, dict) and cached.get("tmdb_id"):
            cid_int = int(cached["tmdb_id"])
            cat_row = self.catalog_repo.get(cid_int, "tv")
            if cat_row is not None:
                smeta = cat_row.get("seasons_meta")
                if not isinstance(smeta, dict) or "first_air_date" not in smeta:
                    try:
                        cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                            tmdb=tmdb,
                            tmdb_id=cid_int,
                            tmdb_kind="tv",
                            parsed_media_type=str(cat_row.get("category") or "tv"),
                        )
                    except Exception:
                        pass
                return {
                    "tmdb_id": cid_int,
                    "tmdb_kind": "tv",
                    "category": cat_row.get("category") or cached.get("category") or "tv",
                    "title": cat_row.get("title") or cached.get("title") or item["title"],
                    "season": int(cached.get("season") or eff_season or 1),
                    "cat_row": cat_row,
                }

        split = split_season_from_title(item["title"])
        base_title = split["base_title"] or item["title"]
        inferred_season = int(split["season"] or 1)
        douban_year = item.get("year")
        countries_iso = list(item.get("countries_iso") or [])

        # Stage 1a: direct title / stripped season title + Roman numeral & 年番 variants
        stage1_queries = [base_title]
        rom_var = _roman_query_variant(base_title)
        if rom_var and rom_var not in stage1_queries:
            stage1_queries.append(rom_var)
        if item.get("original_title"):
            orig_sp = split_season_from_title(item["original_title"])
            if orig_sp["base_title"] and orig_sp["base_title"] not in stage1_queries:
                stage1_queries.append(orig_sp["base_title"])
        for rt in item.get("raw_titles") or []:
            if rt and rt not in stage1_queries:
                stage1_queries.append(rt)

        confident, matched_raw = self._score_tmdb_candidates(
            tmdb,
            queries=stage1_queries,
            season=inferred_season,
            douban_year=douban_year,
            countries_iso=countries_iso,
            is_animation=is_anim,
            is_nianfan=is_nianfan,
            current_year=current_year,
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
                is_nianfan=is_nianfan,
                current_year=current_year,
            )

        extra_aliases: list[str] = [base_title]
        for rt in [item["title"], *(item.get("raw_titles") or [])]:
            if rt and rt not in extra_aliases:
                extra_aliases.append(rt)

        # Stage 2: on-demand Douban /tv/{douban_id} detail fallback for foreign/HK/TW translations
        if not confident and did and detail_budget[0] > 0:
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
                colon_prefixes: list[str] = []
                if orig_raw:
                    osp = split_season_from_title(orig_raw)
                    ob = osp["base_title"] or orig_raw
                    if osp["season"] and int(osp["season"]) > s2_season:
                        s2_season = int(osp["season"])
                    if ob:
                        s2_queries.append(ob)
                        extra_aliases.append(ob)
                        cp = _extract_colon_prefix(ob)
                        if cp and cp not in colon_prefixes:
                            colon_prefixes.append(cp)

                for alias in det.get("aka") or []:
                    ca = clean_douban_alias(alias)
                    if not ca:
                        continue
                    asp = split_season_from_title(ca)
                    ab = asp["base_title"] or ca
                    if asp["season"] and int(asp["season"]) > s2_season:
                        s2_season = int(asp["season"])
                    elif asp["alt_base"] and asp["alt_season"]:
                        ab = asp["alt_base"]
                        if int(asp["alt_season"]) > s2_season:
                            s2_season = int(asp["alt_season"])
                    if ab and ab not in s2_queries:
                        s2_queries.append(ab)
                    if ab and ab not in extra_aliases:
                        extra_aliases.append(ab)
                    cp = _extract_colon_prefix(ab)
                    if cp and cp not in colon_prefixes:
                        colon_prefixes.append(cp)

                if base_title not in s2_queries:
                    s2_queries.append(base_title)
                cp_base = _extract_colon_prefix(base_title)
                if cp_base and cp_base not in colon_prefixes:
                    colon_prefixes.append(cp_base)

                # For confirmed sequel seasons with subtitle colons (e.g. "Strike: The Running Grave" / S7),
                # prioritize base series prefixes within the search window so TMDB can locate the parent series.
                if s2_season >= 2 and colon_prefixes:
                    insert_at = 1 if s2_queries else 0
                    for cp in colon_prefixes:
                        if cp not in s2_queries:
                            s2_queries.insert(insert_at, cp)
                            insert_at += 1
                        if cp not in extra_aliases:
                            extra_aliases.append(cp)

                confident, matched_raw = self._score_tmdb_candidates(
                    tmdb,
                    queries=s2_queries,
                    season=s2_season,
                    douban_year=det_year,
                    countries_iso=det_countries,
                    is_animation=is_anim,
                    is_nianfan=is_nianfan,
                    current_year=current_year,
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

        resolved_cache[cache_key] = {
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
        """Fetch enabled Douban + CN platform hotlists, fuse, gate, resolve TMDB, and auto-subscribe."""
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

            if not cfg["lists"] and not cfg["platforms"]:
                return {"status": "no_lists", "subscribed": 0}

            tmdb = self.tmdb_resolver.get_tmdb_client()
            if tmdb is None:
                return {"status": "skipped_no_tmdb", "subscribed": 0}

            douban = self.get_douban_client()
            cn_client = self.get_cn_platforms_client()
            allow_variety = any(cid in VARIETY_COLLECTIONS for cid in cfg["lists"])
            now_dt = datetime.now(timezone.utc)
            cur_year = now_dt.year
            ref_today = now_dt.date()
            chase_policy = self.settings_repo.get("chase_policy")

            fetched_count = 0
            errors: list[str] = []

            # Ingest First -> Fuse -> Gate Second
            fused_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
            did_to_key: dict[str, tuple[Any, ...]] = {}

            def _get_or_create_fused(
                *,
                title: str,
                is_animation: bool,
                douban_id: str = "",
                list_label: str = "",
                rank: int = 999,
            ) -> dict[str, Any]:
                key: tuple[Any, ...] | None = did_to_key.get(douban_id) if douban_id else None
                if key is None:
                    base_key: tuple[Any, ...] = _fusion_key_for_title(title, is_animation=is_animation)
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

            # 1. Fetch Douban collections (count >= 25 for 25-deep rating veto shield)
            douban_snapshot: list[dict[str, Any]] = []
            for idx, cid in enumerate(cfg["lists"]):
                if idx > 0 and self.request_delay > 0:
                    time.sleep(self.request_delay)
                eff_count = max(int(cfg["top_n"]), 25)
                try:
                    items = douban.fetch_collection_items(cid, count=eff_count)
                except Exception as exc:
                    err_txt = f"{COLLECTION_LABELS.get(cid, cid)}: {exc}"
                    logger.warning("拉取豆瓣榜单失败 (%s): %s", cid, exc)
                    errors.append(err_txt)
                    continue
                fetched_count += len(items)
                for it in items:
                    douban_snapshot.append(
                        {
                            "douban_id": str(it.get("douban_id") or ""),
                            "title": str(it.get("title") or ""),
                            "rating": float(it.get("rating") or 0.0),
                            "rating_count": int(it.get("rating_count") or 0),
                        }
                    )
                    ok_single, _ = evaluate_hotlist_item(
                        it, cfg, allow_variety=allow_variety, current_year=cur_year
                    )
                    did = str(it["douban_id"])
                    cand = _get_or_create_fused(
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
                    if it.get("is_variety"):
                        cand["is_variety"] = True
                    if it.get("is_doc"):
                        cand["is_doc"] = True
                    if it.get("is_short"):
                        cand["is_short"] = True
                    if ok_single:
                        cand["single_admitted"] = True
                    if (
                        int(it["rank"]) <= max(int(cfg["top_n"]), 15)
                        and not (bool(it.get("is_variety")) and not allow_variety)
                        and not bool(it.get("is_short"))
                    ):
                        cand["platforms_in_pool"].add("douban")

            # 2. Fetch enabled CN video platforms (Tencent Video, iQIYI, Youku)
            if cn_client is not None and cfg["platforms"]:
                for p_idx, pid in enumerate(cfg["platforms"]):
                    if (cfg["lists"] or p_idx > 0) and self.request_delay > 0:
                        time.sleep(self.request_delay)
                    try:
                        p_items = cn_client.fetch_platform_items(pid)
                    except Exception as exc:
                        err_txt = f"{PLATFORM_LABELS.get(pid, pid)}: {exc}"
                        logger.warning("拉取平台热播榜失败 (%s): %s", pid, exc)
                        errors.append(err_txt)
                        continue
                    fetched_count += len(p_items)
                    for it in p_items:
                        cand = _get_or_create_fused(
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

            # 3. Evaluate fused candidates (pre-TMDB vetoes + single/resonance admission)
            qualified_candidates: list[dict[str, Any]] = []
            for cand in fused_by_key.values():
                ok, _ = evaluate_fused_candidate(
                    cand, cfg, allow_variety=allow_variety, current_year=cur_year
                )
                if ok:
                    qualified_candidates.append(cand)

            # Prioritize multi-platform resonance & higher ranks
            qualified_candidates.sort(
                key=lambda c: (len(c["platforms_in_pool"]), bool(c["douban_id"]), -int(c["rank"])),
                reverse=True,
            )

            resolved_cache: dict[str, dict[str, Any]] = dict(state_prev.get("resolved") or {})
            emby_rows = self.emby_repo.list_series()
            emby_by_tmdb = {int(r["tmdb_id"]): r for r in emby_rows if r.get("tmdb_id") is not None}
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

                # Post-TMDB anti-noise gates (refresh stale catalog metadata if >12h old so previously-unreleased shows can clear once premiered)
                needs_gate = existing_sub is None or str(existing_sub.get("status") or "") == "completed"
                if needs_gate:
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
                    gate_ok, gate_reason = check_post_tmdb_gates(
                        cat_row or {},
                        item,
                        inferred_season=inferred_season,
                        in_emby=in_emby,
                        today=ref_today,
                    )
                    if not gate_ok:
                        logger.debug("热播榜跳过 %s (tmdb=%s): %s", item["title"], tid, gate_reason)
                        continue

                action = "existing"
                if existing_sub is not None:
                    st_val = str(existing_sub.get("status") or "")
                    if st_val == "ignored":
                        action = "ignored"
                    elif st_val == "paused":
                        action = "paused"
                    elif st_val == "completed" and inferred_season >= 2:
                        is_ended = bool((cat_row or {}).get("is_ended")) or str(
                            (cat_row or {}).get("status") or ""
                        ).strip().lower() in ("ended", "canceled")
                        if not is_ended:
                            self.subs_repo.set_status(tid, "tv", "active")
                            revived_ids.append(tid)
                            action = "revived"
                else:
                    dup_emby = (
                        None
                        if in_emby
                        else find_same_title_emby_duplicate(
                            cat_row or {}, emby_rows, fallback_title=item["title"]
                        )
                    )
                    if dup_emby is not None:
                        logger.info(
                            "热播榜跳过重复订阅 %s (tmdb=%s): Emby 已有同名剧集 %s (tmdb=%s)",
                            (cat_row or {}).get("title") or res["title"],
                            tid,
                            dup_emby.get("title") or "",
                            dup_emby.get("tmdb_id"),
                        )
                        action = "in_library"
                    else:
                        spec_fields = build_hotlist_subscription_spec(cat, chase_policy=chase_policy)
                        self._bind_local_rss_for_tmdb(tid)
                        is_ended = bool((cat_row or {}).get("is_ended")) or str(
                            (cat_row or {}).get("status") or ""
                        ).strip().lower() in ("ended", "canceled")
                        sub_payload: dict[str, Any] = {
                            "tmdb_id": tid,
                            "tmdb_kind": "tv",
                            "category": cat,
                            "title": (cat_row or {}).get("title") or res["title"],
                            "poster_path": (cat_row or {}).get("poster_path") or "",
                            **spec_fields,
                            "status": "completed" if (is_ended and in_emby) else "active",
                        }
                        if not in_emby and is_long_running_catalog_show(cat_row or {}, today=ref_today):
                            anc_s, anc_e = latest_aired_anchor(cat_row or {})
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
                        action = "subscribed"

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
                    if bool(sub.get("only_new")):
                        continue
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

            low_rating_res: dict[str, Any] = {"flagged": 0}
            try:
                low_rating_res = self._check_low_rating_locked(
                    douban_snapshot=douban_snapshot,
                    force=False,
                )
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
        cd2_cfg = self.settings_repo.get("clouddrive2")
        hl_cfg = self.get_config()
        if not force and not bool(cd2_cfg.get("low_rating_enabled", True)):
            return {"status": "disabled", "checked": 0, "flagged": 0}

        raw_min = cd2_cfg.get("low_rating_min_score")
        min_score = float(hl_cfg.get("min_rating", 6.5))
        if raw_min is not None and str(raw_min).strip() != "":
            try:
                val = float(raw_min)
                if val > 0:
                    min_score = round(val, 1)
            except (TypeError, ValueError):
                pass
        if min_score <= 0:
            return {"status": "skipped_no_threshold", "checked": 0, "flagged": 0}

        active_subs = [
            s
            for s in self.subs_repo.list(status="active")
            if str(s.get("tmdb_kind") or "tv") == "tv"
        ]
        active_keys = {(int(s["tmdb_id"]), "tv") for s in active_subs}

        existing_all = self.low_rating_alerts_repo.list(status="all")
        existing_map: dict[tuple[int, str], dict[str, Any]] = {}
        for row in existing_all:
            key = (int(row["tmdb_id"]), str(row.get("tmdb_kind") or "tv"))
            existing_map[key] = row
            if row["status"] == "pending" and key not in active_keys:
                sub_chk = self.subs_repo.get(key[0], key[1])
                if sub_chk is None or sub_chk.get("status") == "ignored":
                    self.low_rating_alerts_repo.delete_pending_by_tmdb(key[0], key[1])

        if not active_subs:
            return {"status": "ok", "checked": 0, "flagged": 0, "min_rating": min_score}

        state_cur = self.settings_repo.get("hotlist_state") or {}
        resolved_cache: dict[str, dict[str, Any]] = dict(state_cur.get("resolved") or {})
        rating_checks: dict[str, dict[str, Any]] = dict(state_cur.get("rating_checks") or {})

        tmdb_to_did: dict[int, str] = {}
        for ck, cv in resolved_cache.items():
            if str(ck).isdigit() and isinstance(cv, dict) and cv.get("tmdb_id"):
                tmdb_to_did.setdefault(int(cv["tmdb_id"]), str(ck))

        snap_by_did: dict[str, dict[str, Any]] = {}
        snap_by_norm: dict[str, dict[str, Any]] = {}
        for item in douban_snapshot or []:
            did_s = str(item.get("douban_id") or "").strip()
            r_val = float(item.get("rating") or 0.0)
            if did_s and (did_s not in snap_by_did or r_val > float(snap_by_did[did_s].get("rating") or 0.0)):
                snap_by_did[did_s] = item
            title_s = str(item.get("title") or "").strip()
            if title_s:
                sp = split_season_from_title(title_s)
                for cand_t in (title_s, sp["base_title"], sp["alt_base"]):
                    nk = norm_title(cand_t or "")
                    if nk and (nk not in snap_by_norm or r_val > float(snap_by_norm[nk].get("rating") or 0.0)):
                        snap_by_norm[nk] = item

        douban = self.get_douban_client()
        now_dt = datetime.now(timezone.utc)
        now_iso = utc_now_iso()
        max_http = 20 if force else 8
        http_used = 0
        checked = 0
        flagged = 0

        # Prioritize hotlist auto-subs and newest subscriptions
        ordered_subs = sorted(
            active_subs,
            key=lambda s: (str(s.get("source") or "") == "auto_hotlist", int(s.get("id") or 0)),
            reverse=True,
        )

        for sub in ordered_subs:
            tid = int(sub["tmdb_id"])
            key = (tid, "tv")
            prev_alert = existing_map.get(key)
            if prev_alert is not None and prev_alert["status"] in ("kept", "dropped"):
                continue

            cat_row = self.catalog_repo.get(tid, "tv")
            title = str(sub.get("title") or (cat_row or {}).get("title") or "").strip()
            if not title:
                continue
            year = (cat_row or {}).get("year")
            chk_rec = rating_checks.get(str(tid)) or {}
            did = (
                tmdb_to_did.get(tid)
                or str(chk_rec.get("douban_id") or "").strip()
                or str((prev_alert or {}).get("douban_id") or "").strip()
            )

            rating = 0.0
            rating_count = 0
            found_source = ""

            # Channel 1: zero-HTTP snapshot match from current Douban hotlist fetch
            snap_hit = snap_by_did.get(did) if did else None
            if snap_hit is None:
                for cand_t in (title, (cat_row or {}).get("original_title") or ""):
                    nk = norm_title(cand_t)
                    if nk and nk in snap_by_norm:
                        snap_hit = snap_by_norm[nk]
                        break
            if snap_hit is not None:
                if not did and snap_hit.get("douban_id"):
                    did = str(snap_hit["douban_id"])
                rating = float(snap_hit.get("rating") or 0.0)
                rating_count = int(snap_hit.get("rating_count") or 0)
                found_source = "snapshot"

            # Channel 2: throttled Douban detail / search lookup for unrated-at-sub shows
            if rating <= 0.0 and http_used < max_http:
                last_chk_dt = _parse_iso_dt(chk_rec.get("checked_at"))
                in_cooldown = last_chk_dt is not None and (now_dt - last_chk_dt).total_seconds() < 86400
                created_dt = _parse_iso_dt(sub.get("created_at"))
                is_recent = created_dt is None or (now_dt - created_dt).days <= 180
                eligible_poll = force or (
                    not in_cooldown and (is_recent or str(sub.get("source") or "") == "auto_hotlist" or bool(did))
                )
                if eligible_poll:
                    if http_used > 0 and self.request_delay > 0:
                        time.sleep(self.request_delay)
                    http_used += 1
                    try:
                        if did and hasattr(douban, "fetch_tv_detail"):
                            det = douban.fetch_tv_detail(did)
                            if det:
                                rating = float(det.get("rating") or 0.0)
                                rating_count = int(det.get("rating_count") or 0)
                                found_source = "detail"
                        elif hasattr(douban, "search_tv_rating"):
                            hit = douban.search_tv_rating(title, year=year)
                            if hit:
                                did = str(hit.get("douban_id") or did)
                                rating = float(hit.get("rating") or 0.0)
                                rating_count = int(hit.get("rating_count") or 0)
                                found_source = "search"
                    except Exception as exc:
                        logger.debug("查询豆瓣评分失败 (%s / tmdb=%s): %s", title, tid, exc)
                    rating_checks[str(tid)] = {
                        "checked_at": now_iso,
                        "douban_id": did,
                        "rating": round(rating, 1),
                    }

            if found_source:
                checked += 1

            if rating > 0.0 and rating < min_score:
                emby_path = ""
                cloud_path = ""
                if self.cd2_cleanup_service is not None:
                    _, emby_path, cloud_path = self.cd2_cleanup_service.resolve_media_cloud_path(tid, tmdb_kind="tv")
                self.low_rating_alerts_repo.upsert_pending(
                    {
                        "tmdb_id": tid,
                        "tmdb_kind": "tv",
                        "title": title,
                        "douban_id": did,
                        "douban_rating": rating,
                        "douban_rating_count": rating_count,
                        "min_rating": min_score,
                        "emby_path": emby_path,
                        "cloud_path": cloud_path,
                    }
                )
                flagged += 1
            elif rating >= min_score and prev_alert is not None and prev_alert["status"] == "pending":
                self.low_rating_alerts_repo.delete_pending_by_tmdb(tid, "tv")

        if len(rating_checks) > MAX_RESOLVED_CACHE_ENTRIES:
            ordered_rc = sorted(
                rating_checks.keys(),
                key=lambda k: str((rating_checks.get(k) or {}).get("checked_at") or ""),
                reverse=True,
            )[:MAX_RESOLVED_CACHE_ENTRIES]
            rating_checks = {k: rating_checks[k] for k in ordered_rc}

        state_cur["rating_checks"] = rating_checks
        self.settings_repo.set("hotlist_state", state_cur)

        return {
            "status": "ok",
            "checked": checked,
            "http_queries": http_used,
            "flagged": flagged,
            "min_rating": min_score,
        }

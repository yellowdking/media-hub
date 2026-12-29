"""Pure hotlist configuration, fusion gating, post-TMDB anti-noise rules, and title/anchor helpers."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.clients.cn_platforms import DEFAULT_PLATFORM_IDS, VALID_PLATFORM_IDS
from app.clients.douban import (
    DEFAULT_HOTLIST_IDS,
    VALID_COLLECTION_IDS,
    WEEKLY_BEST_COLLECTIONS,
    split_season_from_title,
)
from app.domain.models import norm_title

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


def _check_runtime_gate(cat: str, origin_countries: set[str], seasons_meta: dict[str, Any]) -> tuple[bool, str]:
    try:
        runtime_min = int(seasons_meta.get("runtime_min") or 0)
    except (TypeError, ValueError):
        runtime_min = 0
    if runtime_min <= 0:
        return True, "ok"
    if cat in ("anime", "donghua"):
        if runtime_min < 7:
            return False, "short_anime_runtime"
    elif cat == "tv":
        if "CN" in origin_countries:
            if runtime_min < 24:
                return False, "micro_drama_runtime"
        elif runtime_min < 18:
            return False, "short_tv_runtime"
    return True, "ok"


def _check_air_date_and_stale_gates(
    cat_row: dict[str, Any],
    cand: dict[str, Any],
    *,
    cat: str,
    seasons_meta: dict[str, Any],
    inferred_season: int,
    ref_today: date,
) -> tuple[bool, str]:
    horizon = (ref_today + timedelta(days=2)).isoformat()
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
    cat = str(cat_row.get("category") or "tv")
    genres = set(cat_row.get("genres") or [])
    seasons_meta = cat_row.get("seasons_meta") if isinstance(cat_row.get("seasons_meta"), dict) else {}

    if not cand.get("douban_id") and not in_emby and (10762 in genres or "10762" in genres):
        return False, "kids_short"

    origin_countries = {str(c).upper() for c in (seasons_meta.get("origin_country") or []) if c}
    if not origin_countries:
        origin_countries = {str(c).upper() for c in (cand.get("countries_iso") or []) if c}

    rt_ok, rt_reason = _check_runtime_gate(cat, origin_countries, seasons_meta)
    if not rt_ok:
        return False, rt_reason

    return _check_air_date_and_stale_gates(
        cat_row,
        cand,
        cat=cat,
        seasons_meta=seasons_meta,
        inferred_season=inferred_season,
        ref_today=ref_today,
    )


def parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def fusion_key_for_title(title: str, *, is_animation: bool) -> tuple[str, int, bool]:
    sp = split_season_from_title(title)
    eff_base = norm_title(sp["alt_base"] or sp["base_title"] or title)
    eff_season = int(sp["season"] or sp["alt_season"] or 1)
    return eff_base, eff_season, bool(is_animation)


def roman_query_variant(query: str) -> str:
    m = _CJK_INLINE_DIGIT_RE.search(query or "")
    if not m:
        return ""
    if m.group(2) not in _DIGIT_TO_ROMAN:
        return ""
    return _CJK_INLINE_DIGIT_RE.sub(
        lambda mm: f"{mm.group(1)}{_DIGIT_TO_ROMAN.get(mm.group(2), mm.group(2))}{mm.group(3)}",
        query,
        count=1,
    )


def extract_colon_prefix(title: str) -> str:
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

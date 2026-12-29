"""TMDB candidate scoring and two-stage resolution for multi-platform hotlist items."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from app.clients.douban import DoubanClient, clean_douban_alias, split_season_from_title
from app.clients.tmdb import TmdbClient
from app.db.connection import utc_now_iso
from app.domain.models import norm_title
from app.domain.parser import is_valid_title_alias
from app.services.hotlist_rules import extract_colon_prefix, fusion_key_for_title, roman_query_variant

logger = logging.getLogger(__name__)


def _score_raw_candidate(
    r: dict[str, Any],
    *,
    norm_queries: set[str],
    want_countries: set[str],
    season: int,
    douban_year: int | None,
    is_animation: bool,
    is_nianfan: bool,
    cur_yr: int,
) -> tuple[int, int, bool, dict[str, Any]]:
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
        elif cand_yr <= douban_year:
            pts += 15
        else:
            pts -= 25
    elif douban_year is None and cand_yr is not None:
        if not is_animation and not is_nianfan and season <= 1:
            if cand_yr >= cur_yr - 1:
                pts += 15
            elif cand_yr <= cur_yr - 3:
                pts -= 15
        elif cand_yr <= cur_yr + 1:
            pts += 10

    return pts, title_pts, hard_conflict, r


def _sort_and_check_scored(scored: list[tuple[int, int, bool, dict[str, Any]]]) -> tuple[bool, dict[str, Any] | None]:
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


def _apply_alt_titles_boost(
    scored: list[tuple[int, int, bool, dict[str, Any]]],
    *,
    norm_queries: set[str],
    get_details: Any,
) -> bool:
    updated = False
    checked = 0
    for idx, (pts, title_pts, hard_conflict, raw_cand) in enumerate(scored):
        if checked >= 2:
            break
        if hard_conflict or title_pts >= 60 or (pts - title_pts) < 25:
            continue
        rid = int(raw_cand.get("id") or 0)
        if rid <= 0:
            continue
        checked += 1
        det = get_details(rid)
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
            updated = True
    return updated


def _apply_sequel_tie_breaker(
    scored: list[tuple[int, int, bool, dict[str, Any]]],
    *,
    season: int,
    douban_year: int | None,
    get_details: Any,
) -> bool:
    if not (
        season >= 2
        and len(scored) >= 2
        and not scored[0][2]
        and not scored[1][2]
        and scored[0][1] >= 60
        and scored[1][1] >= 60
        and scored[0][0] >= 80
        and (scored[0][0] - scored[1][0]) < 20
    ):
        return False
    updated = False
    for idx in (0, 1):
        pts, title_pts, hard_conflict, raw_cand = scored[idx]
        rid = int(raw_cand.get("id") or 0)
        det = get_details(rid) if rid > 0 else None
        if not det:
            continue
        delta = 0
        seasons_list = det.get("seasons") if isinstance(det.get("seasons"), list) else []
        target_season = next(
            (s for s in seasons_list if isinstance(s, dict) and int(s.get("season_number") or 0) == season),
            None,
        )
        if target_season is not None and int(target_season.get("episode_count") or 0) >= 1:
            s_air = str(target_season.get("air_date") or "")[:4]
            delta += 25 if (s_air.isdigit() and (douban_year is None or abs(int(s_air) - douban_year) <= 1)) else 15
        else:
            num_seasons = int(det.get("number_of_seasons") or 0)
            num_eps = int(det.get("number_of_episodes") or 0)
            votes = int(det.get("vote_count") or 0)
            if 0 < num_seasons < season and votes == 0 and num_eps <= 1:
                delta -= 20
        if delta:
            scored[idx] = (pts + delta, title_pts, hard_conflict, raw_cand)
            updated = True
    return updated


def score_tmdb_candidates(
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
    scored = [
        _score_raw_candidate(
            r,
            norm_queries=norm_queries,
            want_countries=want_countries,
            season=season,
            douban_year=douban_year,
            is_animation=is_animation,
            is_nianfan=is_nianfan,
            cur_yr=cur_yr,
        )
        for r in pool.values()
    ]
    confident, best_raw = _sort_and_check_scored(scored)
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

    if _apply_alt_titles_boost(scored, norm_queries=norm_queries, get_details=_get_details):
        confident, best_raw = _sort_and_check_scored(scored)
        if confident:
            return True, best_raw

    if _apply_sequel_tie_breaker(scored, season=season, douban_year=douban_year, get_details=_get_details):
        confident, best_raw = _sort_and_check_scored(scored)
        if confident:
            return True, best_raw

    return False, None


def _build_douban_detail_queries(
    det: dict[str, Any],
    *,
    base_title: str,
    inferred_season: int,
    extra_aliases: list[str],
) -> tuple[list[str], int]:
    s2_queries: list[str] = []
    s2_season = inferred_season
    colon_prefixes: list[str] = []

    orig_raw = det.get("original_title") or ""
    if orig_raw:
        osp = split_season_from_title(orig_raw)
        ob = osp["base_title"] or orig_raw
        if osp["season"] and int(osp["season"]) > s2_season:
            s2_season = int(osp["season"])
        if ob:
            s2_queries.append(ob)
            extra_aliases.append(ob)
            cp = extract_colon_prefix(ob)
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
        cp = extract_colon_prefix(ab)
        if cp and cp not in colon_prefixes:
            colon_prefixes.append(cp)

    if base_title not in s2_queries:
        s2_queries.append(base_title)
    cp_base = extract_colon_prefix(base_title)
    if cp_base and cp_base not in colon_prefixes:
        colon_prefixes.append(cp_base)

    if s2_season >= 2 and colon_prefixes:
        insert_at = 1 if s2_queries else 0
        for cp in colon_prefixes:
            if cp not in s2_queries:
                s2_queries.insert(insert_at, cp)
                insert_at += 1
            if cp not in extra_aliases:
                extra_aliases.append(cp)
    return s2_queries, s2_season


def resolve_item_to_tmdb(
    service: Any,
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
    eff_base, eff_season, _ = fusion_key_for_title(item["title"], is_animation=is_anim)
    cache_key = did if did else f"plat:{eff_base}:s{eff_season}:a{int(is_anim)}"

    cached = resolved_cache.get(cache_key)
    if isinstance(cached, dict) and cached.get("tmdb_id"):
        cid_int = int(cached["tmdb_id"])
        cat_row = service.catalog_repo.get(cid_int, "tv")
        if cat_row is not None:
            smeta = cat_row.get("seasons_meta")
            if not isinstance(smeta, dict) or "first_air_date" not in smeta:
                try:
                    cat_row = service.tmdb_resolver._fetch_and_store_catalog(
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

    stage1_queries = [base_title]
    rom_var = roman_query_variant(base_title)
    if rom_var and rom_var not in stage1_queries:
        stage1_queries.append(rom_var)
    if item.get("original_title"):
        orig_sp = split_season_from_title(item["original_title"])
        if orig_sp["base_title"] and orig_sp["base_title"] not in stage1_queries:
            stage1_queries.append(orig_sp["base_title"])
    for rt in item.get("raw_titles") or []:
        if rt and rt not in stage1_queries:
            stage1_queries.append(rt)

    confident, matched_raw = service._score_tmdb_candidates(
        tmdb,
        queries=stage1_queries,
        season=inferred_season,
        douban_year=douban_year,
        countries_iso=countries_iso,
        is_animation=is_anim,
        is_nianfan=is_nianfan,
        current_year=current_year,
    )

    if not confident and split["alt_base"]:
        inferred_season = int(split["alt_season"] or 2)
        confident, matched_raw = service._score_tmdb_candidates(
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

    if not confident and did and detail_budget[0] > 0:
        detail_budget[0] -= 1
        if service.request_delay > 0:
            time.sleep(service.request_delay)
        try:
            det = douban.fetch_tv_detail(did)
        except Exception as exc:
            logger.debug("豆瓣详情兜底失败 (%s / %s): %s", did, item["title"], exc)
            det = None
        if det:
            s2_queries, s2_season = _build_douban_detail_queries(
                det, base_title=base_title, inferred_season=inferred_season, extra_aliases=extra_aliases
            )
            confident, matched_raw = service._score_tmdb_candidates(
                tmdb,
                queries=s2_queries,
                season=s2_season,
                douban_year=det.get("year") or douban_year,
                countries_iso=det.get("countries_iso") or countries_iso,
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
    cat_row = service.tmdb_resolver._fetch_and_store_catalog(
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
            service.mappings_repo.upsert(
                norm_key=nk,
                tmdb_id=tid,
                tmdb_kind="tv",
                category=cat_row["category"],
                tmdb_name=cat_row["title"],
                title_cn=base_title,
                title_en=cat_row.get("original_title") or "",
                source="auto",
            )
    service.tmdb_resolver.refresh_indexes()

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

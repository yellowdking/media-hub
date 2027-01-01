"""TMDB title normalization, category classification, candidate scoring, and season metadata helpers."""

from __future__ import annotations

import logging
import re
from typing import Any

from app.clients.tmdb import TmdbClient
from app.domain.models import ParsedTorrent, norm_title

logger = logging.getLogger(__name__)

_MOVIE_FILLER_RE = re.compile(r"\b(?:the|a|an|movie|film)\b", re.IGNORECASE)
_LATIN_STOP_WORDS = frozenset(
    {"the", "a", "an", "of", "in", "on", "at", "to", "for", "and", "or", "by", "with", "from", "movie", "film"}
)
_LATIN_WORD_RE = re.compile(r"[a-z0-9]+")
CN_DUB_SUFFIX_RE = re.compile(
    r"(?:\s*[（(]\s*(?:中配|国配|国语|普通话|中文配音)(?:版)?\s*[）)]|\s*(?:中配版|国配版|国语版|普通话版))\s*$",
    re.IGNORECASE,
)
CN_DUB_RELEASE_RE = re.compile(
    r"(?:中配|国配|国语|普通话|中日双语|国日双语|国\s*\|\s*日音轨|日\s*\|\s*国配|bilibili大陆)",
    re.IGNORECASE,
)


def is_same_show_dub_variant(row_a: dict[str, Any] | None, row_b: dict[str, Any] | None) -> bool:
    """Return True if two TMDB TV catalog rows represent the same show differing only by a CN-dub qualifier."""
    if not row_a or not row_b:
        return False
    ya, yb = row_a.get("year"), row_b.get("year")
    if ya and yb and abs(int(ya) - int(yb)) > 1:
        return False
    bases_a = {
        norm_title(CN_DUB_SUFFIX_RE.sub("", str(x or "")).strip())
        for x in (row_a.get("title"), row_a.get("original_title"))
        if x
    }
    bases_b = {
        norm_title(CN_DUB_SUFFIX_RE.sub("", str(x or "")).strip())
        for x in (row_b.get("title"), row_b.get("original_title"))
        if x
    }
    bases_a.discard("")
    bases_b.discard("")
    return bool(bases_a & bases_b)


def norm_movie_no_filler(text: str) -> str:
    """Normalize a movie title after stripping English articles and 'movie'/'film' fillers."""
    if not text:
        return ""
    stripped = _MOVIE_FILLER_RE.sub(" ", text)
    return norm_title(stripped)


def latin_content_tokens(text: str) -> list[str]:
    """Extract lowercase alphanumeric content tokens excluding common English stop words."""
    clean = (text or "").lower().replace("'", "").replace("\u2019", "")
    return [w for w in _LATIN_WORD_RE.findall(clean) if w and w not in _LATIN_STOP_WORDS]


def latin_movie_token_similarity(q_text: str, cand_text: str) -> tuple[int, float, float]:
    """Compute content-token overlap between two Latin movie titles, merging adjacent split compounds."""
    q_list = latin_content_tokens(q_text)
    c_list = latin_content_tokens(cand_text)
    if not q_list or not c_list:
        return 0, 0.0, 0.0

    def _align_compounds(src: list[str], ref_set: set[str]) -> set[str]:
        out: set[str] = set()
        i = 0
        while i < len(src):
            if i + 1 < len(src) and (src[i] + src[i + 1]) in ref_set:
                out.add(src[i] + src[i + 1])
                i += 2
            else:
                out.add(src[i])
                i += 1
        return out

    c_raw = set(c_list)
    q_raw = set(q_list)
    q_set = _align_compounds(q_list, c_raw)
    c_set = _align_compounds(c_list, q_raw)
    inter = len(q_set & c_set)
    union = len(q_set | c_set)
    min_len = min(len(q_set), len(c_set))
    if min_len == 0 or union == 0:
        return 0, 0.0, 0.0
    return inter, inter / min_len, inter / union


def classify_tmdb_category(
    tmdb_kind: str,
    genre_ids: list[int],
    parsed_media_type: str = "",
    *,
    origin_country: list[str] | None = None,
    original_language: str = "",
) -> str:
    """Classify media into one of tv | anime | donghua | variety | doc | movie."""
    if tmdb_kind == "movie" or parsed_media_type == "movie":
        return "movie"
    gset = {int(g) for g in genre_ids if str(g).isdigit()}
    if 16 in gset or parsed_media_type in ("anime", "donghua"):
        countries = {str(c).upper() for c in (origin_country or []) if c}
        lang = (original_language or "").strip().lower()
        if (countries & {"CN", "TW", "HK"}) or lang in ("zh", "cn"):
            return "donghua"
        if "JP" in countries or lang == "ja":
            return "anime"
        if parsed_media_type == "donghua":
            return "donghua"
        return "anime"
    if parsed_media_type == "doc" or 99 in gset:
        return "doc"
    if parsed_media_type == "variety" or (10764 in gset or 10767 in gset):
        return "variety"
    return "tv"


def is_pure_latin_title(text: str) -> bool:
    s = (text or "").strip()
    if not s or not re.search(r"[A-Za-z]", s):
        return False
    return not bool(re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\u0400-\u04ff]", s))


def strip_latin_article(norm_text: str) -> str:
    for pref in ("the", "an", "a"):
        if norm_text.startswith(pref) and len(norm_text) > len(pref) + 3:
            return norm_text[len(pref) :]
    return norm_text


def latin_title_conflicts(norm_en: str, cat_row: dict[str, Any] | None) -> bool:
    """Return True if a Western show's Latin original_title clearly disagrees with parsed English title."""
    if not norm_en or len(norm_en) < 4 or not cat_row:
        return False
    orig = str(cat_row.get("original_title") or "").strip()
    if not is_pure_latin_title(orig):
        return False
    latin_norms: set[str] = set()
    for cand in (orig, cat_row.get("title"), *(cat_row.get("aliases") or [])):
        s = str(cand or "").strip()
        if is_pure_latin_title(s):
            nk = norm_title(s)
            if nk:
                latin_norms.add(nk)
                latin_norms.add(strip_latin_article(nk))
    if not latin_norms:
        return False
    en_variants = {norm_en, strip_latin_article(norm_en)}
    for ev in en_variants:
        for ln in latin_norms:
            if ev == ln or (
                len(ev) >= 4
                and len(ln) >= 4
                and min(len(ev), len(ln)) / max(len(ev), len(ln)) >= 0.7
                and (ev in ln or ln in ev)
            ):
                return False
    return True


def pick_by_year(
    rows: list[dict[str, Any]],
    year: int | None,
    *,
    season: int = 1,
    max_ep: int = 0,
) -> dict[str, Any] | None:
    if len(rows) == 1:
        row = rows[0]
        if year and row.get("year"):
            row_yr = int(row["year"])
            if year <= row_yr - 2:
                return None
            if (year - row_yr) >= 3 and season == 1 and max_ep < 25:
                return None
        return row
    if year:
        exact_yr = [r for r in rows if r.get("year") and abs(int(r["year"]) - year) <= 1]
        if len(exact_yr) == 1:
            return exact_yr[0]
        near_yr = [
            r
            for r in rows
            if r.get("year") and int(r["year"]) <= year + 1 and (year - int(r["year"])) <= 2
        ]
        if len(near_yr) == 1:
            return near_yr[0]
        if season >= 2:
            prior = [r for r in rows if r.get("year") and int(r["year"]) <= year]
            if len(prior) == 1:
                return prior[0]
    return None


def _collect_search_pool(
    tmdb: TmdbClient,
    *,
    target_kind: str,
    cn_list: list[str],
    en_title: str,
    search_year: int | None,
) -> tuple[dict[int, dict[str, Any]], set[int], dict[int, tuple[str, int | None]]]:
    is_movie = target_kind == "movie"
    pool: dict[int, dict[str, Any]] = {}
    en_hit_ids: set[int] = set()
    en_query_by_id: dict[int, tuple[str, int | None]] = {}
    search_queries: list[tuple[str, int | None]] = [(q, search_year) for q in cn_list[:2]]
    if en_title and en_title not in cn_list:
        search_queries.append((en_title, search_year))

    def _run_queries(
        q_list: list[tuple[str, int | None]],
        *,
        strict_year_only: bool = False,
        force_en_hit: bool = False,
    ) -> None:
        for q, yr in q_list:
            try:
                raw_res = tmdb.search_movie(q, year=yr) if is_movie else tmdb.search_tv(q, year=yr)
            except Exception as exc:
                logger.warning("TMDB 搜索失败 (%s/%s): %s", target_kind, q, exc)
                continue
            is_en_q = force_en_hit or (q == en_title and q not in cn_list)
            for r in raw_res[:6]:
                if strict_year_only and yr is not None:
                    air = (r.get("release_date" if is_movie else "first_air_date") or "")[:4]
                    if not air.isdigit() or abs(int(air) - int(yr)) > 1:
                        continue
                rid = int(r["id"])
                if is_en_q:
                    en_hit_ids.add(rid)
                    en_query_by_id.setdefault(rid, (q, yr))
                if rid not in pool:
                    pool[rid] = r
            if len(pool) == 1 and q in cn_list:
                only_r = next(iter(pool.values()))
                only_name = (only_r.get("title" if is_movie else "name") or "").strip()
                if norm_title(only_name) == norm_title(q):
                    break

    _run_queries(search_queries)

    if is_movie and search_year is not None and en_title and is_pure_latin_title(en_title):
        has_year_match = any(
            (r.get("release_date") or "")[:4].isdigit()
            and abs(int((r.get("release_date") or "")[:4]) - int(search_year)) <= 1
            for r in pool.values()
        )
        if not has_year_match:
            en_words = [w for w in re.findall(r"[A-Za-z0-9']+", en_title) if len(w) >= 2]
            if len(en_words) >= 6:
                tail_qs = list(dict.fromkeys([" ".join(en_words[-4:]), " ".join(en_words[-3:])]))
                _run_queries([(tq, search_year) for tq in tail_qs], strict_year_only=True, force_en_hit=True)

    if not pool and is_movie and search_year is not None:
        _run_queries([(q, None) for q, _ in search_queries])

    return pool, en_hit_ids, en_query_by_id


def _fetch_en_localized_titles(
    tmdb: TmdbClient,
    *,
    target_kind: str,
    pool: dict[int, dict[str, Any]],
    en_hit_ids: set[int],
    en_query_by_id: dict[int, tuple[str, int | None]],
    en_title: str,
    norm_en: str,
    search_year: int | None,
) -> dict[int, str]:
    is_movie = target_kind == "movie"
    en_localized_by_id: dict[int, str] = {}
    if not (norm_en and en_hit_ids and is_pure_latin_title(en_title)):
        return en_localized_by_id
    verify_queries: list[tuple[str, int | None]] = []
    for rid in en_hit_ids:
        if rid not in pool:
            continue
        r_obj = pool[rid]
        orig_str = (r_obj.get("original_title" if is_movie else "original_name") or "").strip()
        name_str = (r_obj.get("title" if is_movie else "name") or "").strip()
        if norm_title(orig_str) != norm_en and norm_title(name_str) != norm_en:
            q_pair = en_query_by_id.get(rid) or (en_title, search_year)
            if q_pair not in verify_queries:
                verify_queries.append(q_pair)
    for vq, vyr in verify_queries[:3]:
        try:
            en_res = (
                tmdb.search_movie(vq, year=vyr, language="en-US")
                if is_movie
                else tmdb.search_tv(vq, year=vyr, language="en-US")
            )
            for er in en_res[:8]:
                er_id = int(er["id"])
                er_name = (er.get("title" if is_movie else "name") or "").strip()
                if er_name and er_id not in en_localized_by_id:
                    en_localized_by_id[er_id] = er_name
        except TypeError:
            break
        except Exception as exc:
            logger.debug("TMDB en-US 标题复核失败 (%s/%s): %s", target_kind, vq, exc)
    return en_localized_by_id


def _score_candidate(
    rid: int,
    r: dict[str, Any],
    parsed: ParsedTorrent,
    *,
    target_kind: str,
    en_title: str,
    norm_cn: set[str],
    norm_en: str,
    season: int,
    is_long_donghua: bool,
    en_hit_ids: set[int],
    en_localized_by_id: dict[int, str],
) -> tuple[int, int, dict[str, Any], dict[str, Any]]:
    is_movie = target_kind == "movie"
    name = (r.get("title" if is_movie else "name") or "").strip()
    orig = (r.get("original_title" if is_movie else "original_name") or "").strip()
    air = (r.get("release_date" if is_movie else "first_air_date") or "")[:4]
    cand_yr = int(air) if air.isdigit() else None
    gids = list(r.get("genre_ids") or [])

    n_name = norm_title(name)
    n_orig = norm_title(orig)
    en_loc_raw = en_localized_by_id.get(rid, "")
    n_en_loc = norm_title(en_loc_raw)
    title_pts = 0

    if n_name and n_name in norm_cn:
        title_pts += 65
    elif any(
        len(nq) >= 2
        and len(n_name) >= 2
        and (min(len(nq), len(n_name)) >= 3 or min(len(nq), len(n_name)) / max(len(nq), len(n_name)) >= 0.5)
        and (nq in n_name or n_name in nq)
        for nq in norm_cn
    ):
        title_pts += 30

    if norm_en:
        nf_en = norm_movie_no_filler(en_title) if is_movie else ""
        nf_cands = {norm_movie_no_filler(x) for x in (orig, name, en_loc_raw) if x} if is_movie else set()
        if (
            norm_en == n_orig
            or norm_en == n_name
            or (n_en_loc and norm_en == n_en_loc)
            or (is_movie and nf_en and len(nf_en) >= 6 and nf_en in nf_cands)
        ):
            title_pts += 60
        elif len(norm_en) >= 4 and (
            (
                len(n_orig) >= 4
                and min(len(norm_en), len(n_orig)) / max(len(norm_en), len(n_orig)) >= 0.5
                and (norm_en in n_orig or n_orig in norm_en)
            )
            or (
                len(n_name) >= 4
                and min(len(norm_en), len(n_name)) / max(len(norm_en), len(n_name)) >= 0.5
                and (norm_en in n_name or n_name in norm_en)
            )
            or (
                len(n_en_loc) >= 4
                and min(len(norm_en), len(n_en_loc)) / max(len(norm_en), len(n_en_loc)) >= 0.7
                and (norm_en in n_en_loc or n_en_loc in norm_en)
            )
        ):
            title_pts += 25
        else:
            if (
                is_movie
                and parsed.year
                and cand_yr
                and abs(int(cand_yr) - int(parsed.year)) <= 1
                and is_pure_latin_title(en_title)
            ):
                for cand_en in (en_loc_raw, orig, name):
                    if not cand_en or not is_pure_latin_title(cand_en):
                        continue
                    inter, overlap, jaccard = latin_movie_token_similarity(en_title, cand_en)
                    if inter >= 4 and overlap >= 0.72 and jaccard >= 0.50:
                        title_pts += 55
                        break
            if title_pts == 0 and is_pure_latin_title(en_title):
                en_words = _LATIN_WORD_RE.findall(en_title.lower())
                for cand_en in (en_loc_raw, orig, name):
                    if not cand_en or not is_pure_latin_title(cand_en):
                        continue
                    n_cand = norm_title(cand_en)
                    if min(len(norm_en), len(n_cand)) < 10:
                        continue
                    c_words = _LATIN_WORD_RE.findall(cand_en.lower())
                    short_w, long_w = (en_words, c_words) if len(en_words) <= len(c_words) else (c_words, en_words)
                    if len(short_w) >= 2 and long_w[: len(short_w)] == short_w:
                        title_pts += 25
                        break

    if rid in en_hit_ids and 0 < title_pts < 55:
        title_pts += 30

    pts = title_pts
    if parsed.year and cand_yr:
        if (season == 1 or is_movie) and not is_long_donghua:
            yr_diff = abs(cand_yr - parsed.year)
            if yr_diff <= 1:
                pts += 30
            elif yr_diff == 2:
                pts += 15
            elif yr_diff >= 3:
                pts -= 15
        else:
            pts += 15 if cand_yr <= parsed.year else -25

    est_cat = classify_tmdb_category(
        target_kind,
        gids,
        parsed.media_type,
        origin_country=r.get("origin_country"),
        original_language=r.get("original_language") or "",
    )
    if parsed.media_type != "unknown" and est_cat == parsed.media_type:
        pts += 15

    cand_summary = {
        "tmdb_id": rid,
        "tmdb_kind": target_kind,
        "category": est_cat,
        "name": name,
        "original_name": orig,
        "year": cand_yr,
        "poster_path": r.get("poster_path") or "",
        "overview": (r.get("overview") or "")[:120],
    }
    return pts, title_pts, cand_summary, r


def search_and_score(
    tmdb: TmdbClient,
    parsed: ParsedTorrent,
    *,
    target_kind: str,
    cn_list: list[str],
    en_title: str,
    norm_cn: set[str],
    norm_en: str,
    season: int,
) -> tuple[bool, list[tuple[int, int, dict[str, Any], dict[str, Any]]]]:
    is_movie = target_kind == "movie"
    is_long_donghua = (not is_movie) and season == 1 and max(parsed.episodes or [0]) >= 25
    search_year = parsed.year if (is_movie or (season == 1 and not is_long_donghua)) else None

    pool, en_hit_ids, en_query_by_id = _collect_search_pool(
        tmdb,
        target_kind=target_kind,
        cn_list=cn_list,
        en_title=en_title,
        search_year=search_year,
    )
    if not pool:
        return False, []

    en_localized_by_id = _fetch_en_localized_titles(
        tmdb,
        target_kind=target_kind,
        pool=pool,
        en_hit_ids=en_hit_ids,
        en_query_by_id=en_query_by_id,
        en_title=en_title,
        norm_en=norm_en,
        search_year=search_year,
    )

    scored = [
        _score_candidate(
            rid,
            r,
            parsed,
            target_kind=target_kind,
            en_title=en_title,
            norm_cn=norm_cn,
            norm_en=norm_en,
            season=season,
            is_long_donghua=is_long_donghua,
            en_hit_ids=en_hit_ids,
            en_localized_by_id=en_localized_by_id,
        )
        for rid, r in pool.items()
    ]
    scored.sort(key=lambda x: (x[0], float(x[3].get("popularity") or 0.0)), reverse=True)
    top_score, top_title_pts, top_summary, _ = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else -999
    top_cand_yr = top_summary.get("year")
    movie_year_mismatch = bool(
        is_movie and parsed.year and top_cand_yr and abs(int(top_cand_yr) - int(parsed.year)) > 2
    )
    confident = (
        not movie_year_mismatch
        and top_title_pts >= 55
        and (
            top_score >= 85
            or (top_score >= 60 and (len(scored) == 1 or top_score - second_score >= 25))
        )
    )
    return confident, scored


def build_tv_seasons_meta(
    details: dict[str, Any],
    fb: dict[str, Any],
    origin_country: list[Any],
    existing: dict[str, Any] | None,
) -> dict[str, Any]:
    seasons_meta: dict[str, Any] = {}
    if not details:
        return seasons_meta
    s_counts: dict[str, int] = {}
    s_dates: dict[str, str] = {}
    for s_item in details.get("seasons") or []:
        sn = int(s_item.get("season_number") or 0)
        ec = int(s_item.get("episode_count") or 0)
        if sn >= 1 and ec > 0:
            s_counts[str(sn)] = ec
            if s_item.get("air_date"):
                s_dates[str(sn)] = str(s_item["air_date"])
    if s_counts:
        seasons_meta["counts"] = s_counts
        if s_dates:
            seasons_meta["air_dates"] = s_dates
    last_ep = details.get("last_episode_to_air") or {}
    if int(last_ep.get("season_number") or 0) >= 1 and int(last_ep.get("episode_number") or 0) >= 1:
        seasons_meta["last_aired"] = {
            "season": int(last_ep["season_number"]),
            "episode": int(last_ep["episode_number"]),
        }
    next_ep = details.get("next_episode_to_air") or {}
    if int(next_ep.get("season_number") or 0) >= 1 and int(next_ep.get("episode_number") or 0) >= 1:
        seasons_meta["next_aired"] = {
            "season": int(next_ep["season_number"]),
            "episode": int(next_ep["episode_number"]),
        }
    ep_runtimes = [int(x) for x in (details.get("episode_run_time") or []) if str(x).isdigit() and int(x) > 0]
    runtime_min = max(ep_runtimes) if ep_runtimes else 0
    if runtime_min <= 0:
        for ep_obj in (last_ep, next_ep):
            if isinstance(ep_obj, dict) and str(ep_obj.get("runtime") or "").isdigit():
                rv = int(ep_obj["runtime"])
                if rv > 0:
                    runtime_min = rv
                    break
    seasons_meta["runtime_min"] = runtime_min
    seasons_meta["first_air_date"] = str(details.get("first_air_date") or fb.get("first_air_date") or "")[:10]
    seasons_meta["last_air_date"] = str(
        (last_ep.get("air_date") if isinstance(last_ep, dict) else "") or details.get("last_air_date") or ""
    )[:10]
    seasons_meta["next_air_date"] = str((next_ep.get("air_date") if isinstance(next_ep, dict) else "") or "")[:10]
    seasons_meta["origin_country"] = [str(c).upper() for c in origin_country if c]
    if int(details.get("number_of_seasons") or 0) == 1:
        prev_meta = (existing or {}).get("seasons_meta") or {}
        if isinstance(prev_meta, dict) and prev_meta.get("s1_episodes"):
            seasons_meta["s1_episodes"] = prev_meta["s1_episodes"]
            if prev_meta.get("s1_episodes_fetched_at"):
                seasons_meta["s1_episodes_fetched_at"] = prev_meta["s1_episodes_fetched_at"]
    return seasons_meta


def resolve_local_indexes(
    parsed: ParsedTorrent,
    *,
    mappings: dict[str, dict[str, Any]],
    catalog: dict[tuple[int, str], dict[str, Any]],
    catalog_by_norm: dict[str, list[dict[str, Any]]],
    emby_by_norm: dict[str, list[dict[str, Any]]],
    queries: list[str],
    norm_all: list[str],
    norm_en: str,
    season: int,
    tmdb_kind: str,
    is_movie: bool,
    has_tv_signals: bool,
    has_movie_signal: bool,
) -> dict[str, Any] | None:
    """Resolve a parsed torrent against local learned mappings, TMDB catalog, and Emby snapshot."""

    def _kind_incompatible(mk: str, *, is_manual: bool = False) -> bool:
        if mk == "movie" and has_tv_signals:
            return True
        if mk == "tv" and has_movie_signal and not is_manual:
            return True
        return False

    def _season_count_conflicts(cat_row: dict[str, Any] | None) -> bool:
        if not cat_row or season < 2 or season >= 1900 or parsed.year is not None:
            return False
        if cat_row.get("tmdb_kind") != "tv":
            return False
        if (cat_row.get("category") or "") in ("anime", "donghua", "variety"):
            return False
        n_seasons = int(cat_row.get("number_of_seasons") or 0)
        return n_seasons >= 1 and season > n_seasons

    def _mapping_result(mp: dict[str, Any], tid: int, mk: str, cat_row: dict[str, Any] | None) -> dict[str, Any]:
        is_manual = mp.get("source") == "manual"
        eff_cat = (
            mp["category"]
            if is_manual and mp.get("category")
            else (cat_row or {}).get("category")
            or mp.get("category")
            or (parsed.media_type if parsed.media_type != "unknown" else "tv")
        )
        return {
            "confident": True,
            "tmdb_id": tid,
            "tmdb_kind": mk,
            "category": eff_cat,
            "title": (cat_row or {}).get("title") or mp.get("tmdb_name") or mp.get("title_cn") or queries[0],
            "poster_path": (cat_row or {}).get("poster_path") or "",
            "source": f"mapping:{mp.get('source', 'manual')}",
            "reason": "",
            "candidates": [],
        }

    max_ep = max(parsed.episodes or [0])
    if parsed.year:
        for dy in (0, -1, 1, -2, 2):
            probe_yr = int(parsed.year) + dy
            for nq in norm_all:
                mp = mappings.get(f"{nq}:{probe_yr}")
                if not mp or not mp.get("tmdb_id"):
                    continue
                tid = int(mp["tmdb_id"])
                mk = mp.get("tmdb_kind") or tmdb_kind
                is_manual = mp.get("source") == "manual"
                if _kind_incompatible(mk, is_manual=is_manual):
                    continue
                cat_row = catalog.get((tid, mk))
                if dy != 0 and not is_manual and nq != norm_en and latin_title_conflicts(norm_en, cat_row):
                    continue
                return _mapping_result(mp, tid, mk, cat_row)

    for nq in norm_all:
        mp = mappings.get(nq)
        if not mp or not mp.get("tmdb_id"):
            continue
        tid = int(mp["tmdb_id"])
        mk = mp.get("tmdb_kind") or tmdb_kind
        is_manual = mp.get("source") == "manual"
        if _kind_incompatible(mk, is_manual=is_manual):
            continue
        cat_row = catalog.get((tid, mk))
        cat_year = (cat_row or {}).get("year")
        if not is_manual and nq != norm_en and latin_title_conflicts(norm_en, cat_row):
            continue
        if not is_manual and _season_count_conflicts(cat_row):
            continue
        if (
            parsed.year
            and cat_year
            and abs(int(cat_year) - int(parsed.year)) > 2
            and (
                mk == "movie"
                or is_movie
                or (
                    not (is_manual and int(cat_year) <= int(parsed.year))
                    and not (season >= 2 and int(cat_year) <= int(parsed.year))
                    and not (season == 1 and max_ep >= 25 and int(cat_year) <= int(parsed.year))
                )
            )
        ):
            continue
        return _mapping_result(mp, tid, mk, cat_row)

    for nq in norm_all:
        hits = catalog_by_norm.get(nq) or []
        if not hits:
            continue
        hits = [
            h
            for h in hits
            if not _kind_incompatible(str(h.get("tmdb_kind") or "tv")) and not _season_count_conflicts(h)
        ]
        if nq != norm_en and norm_en:
            hits = [h for h in hits if not latin_title_conflicts(norm_en, h)]
        picked = pick_by_year(hits, parsed.year, season=season, max_ep=max_ep)
        if picked:
            return {
                "confident": True,
                "tmdb_id": int(picked["tmdb_id"]),
                "tmdb_kind": picked["tmdb_kind"],
                "category": picked.get("category") or "tv",
                "title": picked.get("title") or queries[0],
                "poster_path": picked.get("poster_path") or "",
                "source": "catalog",
                "reason": "",
                "candidates": [],
            }

    if not has_movie_signal:
        for nq in norm_all:
            rows = [r for r in (emby_by_norm.get(nq) or []) if r.get("tmdb_id") is not None]
            if not rows:
                continue
            rows = [r for r in rows if not _season_count_conflicts(catalog.get((int(r["tmdb_id"]), "tv")))]
            if nq != norm_en and norm_en:
                rows = [
                    r
                    for r in rows
                    if not latin_title_conflicts(norm_en, catalog.get((int(r["tmdb_id"]), tmdb_kind)) or r)
                ]
            picked = pick_by_year(rows, parsed.year, season=season, max_ep=max_ep)
            if picked:
                tid = int(picked["tmdb_id"])
                cat_row = catalog.get((tid, tmdb_kind))
                return {
                    "confident": True,
                    "tmdb_id": tid,
                    "tmdb_kind": tmdb_kind,
                    "category": (cat_row or {}).get("category")
                    or picked.get("category")
                    or (parsed.media_type if parsed.media_type != "unknown" else "tv"),
                    "title": (cat_row or {}).get("title") or picked["title"],
                    "poster_path": (cat_row or {}).get("poster_path") or "",
                    "source": "emby",
                    "reason": "",
                    "candidates": [],
                }
    return None

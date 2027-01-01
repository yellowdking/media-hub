"""Episode offset rule matching, TMDB season/episode normalization, and hiatus inference."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any

_OFFSET_SOURCE_QUALIFIERS = frozenset(
    {
        "linetv",
        "cr",
        "baha",
        "b-global",
        "bglobal",
        "nf",
        "netflix",
        "tx",
        "iq",
        "yk",
        "bilibili",
        "mgtv",
        "atvp",
        "pmtp",
        "amzn",
        "dsnp",
        "friday",
        "tving",
        "viu",
    }
)
_WEB_GROUP_QUAL_RE = re.compile(r"^[a-z]{2,12}web$")
_OFFSET_SPLIT_RE = re.compile(r"[\s._,|/()\[\]-]+")
_NORM_WS_SEP_RE = re.compile(r"[\s._-]+")
_NORM_CJK_GAP_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


@lru_cache(maxsize=4096)
def _norm_cjk_cached(val: str) -> str:
    collapsed = _NORM_WS_SEP_RE.sub(" ", val.strip().lower())
    return _NORM_CJK_GAP_RE.sub("", collapsed)


@lru_cache(maxsize=256)
def _qualifier_regex(qual: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(qual)}(?![a-z0-9])")


@lru_cache(maxsize=2048)
def _extract_offset_qualifiers_cached(pattern: str) -> tuple[str, ...]:
    low = pattern.lower()
    if not low.strip():
        return ()
    found: list[str] = []
    if "b-global" in low:
        found.append("b-global")
    for tok in _OFFSET_SPLIT_RE.split(low):
        if tok and (tok in _OFFSET_SOURCE_QUALIFIERS or _WEB_GROUP_QUAL_RE.match(tok)) and tok not in found:
            found.append(tok)
    return tuple(found)


@lru_cache(maxsize=2048)
def _parse_offset_branches(raw_pat: str) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    out: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for raw_branch in raw_pat.split("|"):
        branch = raw_branch.strip()
        if not branch:
            continue
        toks = tuple(t for t in _norm_cjk_cached(branch).split() if t)
        if not toks:
            continue
        out.append((toks, _extract_offset_qualifiers_cached(branch)))
    return tuple(out)


def extract_offset_source_qualifiers(pattern: str) -> list[str]:
    """Extract explicit platform or release-group qualifiers from an offset match pattern."""
    return list(_extract_offset_qualifiers_cached(pattern or ""))


def matches_offset_qualifiers(pattern: str, text_candidates: list[str] | str) -> bool:
    """Return True if all explicit platform/group qualifiers in pattern appear as standalone tokens in candidate texts."""
    quals = _extract_offset_qualifiers_cached(pattern or "")
    if not quals:
        return True
    if isinstance(text_candidates, str):
        joined = text_candidates.lower()
    else:
        joined = " ".join(str(t or "") for t in text_candidates).lower()
    if not joined.strip():
        return False
    return all(_qualifier_regex(q).search(joined) is not None for q in quals)


def _matches_offset_branches(
    branches: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...],
    hay: str,
    raw_low: str,
) -> bool:
    for toks, quals in branches:
        if not all(tok in hay for tok in toks):
            continue
        if quals and not all(_qualifier_regex(q).search(raw_low) is not None for q in quals):
            continue
        return True
    return False


def matches_offset_pattern(pattern: str, text: str) -> bool:
    """Match offset pattern with space-AND and '|'-OR support across separators and CJK whitespace."""
    raw_pat = (pattern or "").strip()
    if not raw_pat:
        return True
    branches = _parse_offset_branches(raw_pat)
    if not branches:
        return True
    hay = _norm_cjk_cached(text or "")
    if not hay:
        return False
    return _matches_offset_branches(branches, hay, (text or "").lower())


def map_episode_with_offset_rules(
    text_candidates: list[str],
    season: int,
    episode: int,
    rename_rules: list[dict[str, Any]],
    *,
    tmdb_id: int | None = None,
) -> tuple[int, int]:
    """Translate season/episode using enabled offset rename rules (via TMDB ID or pattern)."""
    if not rename_rules or episode <= 0:
        return season, episode
    cand_texts: list[str] | None = None
    cand_norms: list[tuple[str, str]] | None = None
    joined_low: str | None = None

    for rule in rename_rules:
        if not rule.get("enabled", True) or rule.get("mode", "offset") != "offset":
            continue
        if season != int(rule.get("source_season", 1)):
            continue
        max_ep = int(rule.get("max_source_ep") or 0)
        if max_ep > 0 and episode > max_ep:
            continue
        offset = int(rule.get("episode_offset", 0))
        if episode + offset <= 0:
            continue

        if cand_texts is None:
            cand_texts = [t for t in text_candidates if t]
            if tmdb_id:
                cand_texts.append(f"tmdb={tmdb_id}")

        r_tid = rule.get("tmdb_id")
        pat = (rule.get("match_pattern") or "").strip()

        matched = False
        if r_tid and tmdb_id and int(r_tid) == int(tmdb_id):
            quals = _extract_offset_qualifiers_cached(pat)
            if not quals:
                matched = True
            else:
                if joined_low is None:
                    joined_low = " ".join(cand_texts).lower()
                matched = bool(joined_low.strip()) and all(
                    _qualifier_regex(q).search(joined_low) is not None for q in quals
                )

        if not matched and pat:
            branches = _parse_offset_branches(pat)
            if branches:
                if cand_norms is None:
                    cand_norms = [
                        (hay, txt.lower())
                        for txt in cand_texts
                        if (hay := _norm_cjk_cached(txt))
                    ]
                matched = any(_matches_offset_branches(branches, hay, raw_low) for hay, raw_low in cand_norms)

        if matched:
            return int(rule.get("target_season", season)), episode + offset
    return season, episode


def normalize_tmdb_season_episode(
    season: int,
    episode: int,
    seasons_meta: dict[str, Any] | None,
    *,
    show_status: str = "",
) -> tuple[int, int]:
    """Normalize year-seasons (S2026 -> TMDB season) and cumulative anime numbering via TMDB season metadata."""
    if not isinstance(seasons_meta, dict):
        return season, episode
    if season >= 1900:
        air_dates = seasons_meta.get("air_dates") or {}
        if isinstance(air_dates, dict):
            yr_str = str(season)
            matched_seasons = [
                int(sk)
                for sk, s_air in air_dates.items()
                if str(sk).isdigit() and int(sk) >= 1 and str(s_air or "").startswith(yr_str)
            ]
            if len(matched_seasons) == 1:
                season = matched_seasons[0]
    if episode <= 0:
        return season, episode
    raw_counts = seasons_meta.get("counts") or {}
    if not isinstance(raw_counts, dict):
        return season, episode
    counts = {
        int(k): int(v)
        for k, v in raw_counts.items()
        if str(k).isdigit() and int(k) >= 1 and int(v) > 0
    }
    if not counts:
        return season, episode

    def _frontier(s_num: int) -> int | None:
        vals: list[int] = []
        na = seasons_meta.get("next_aired") or {}
        la = seasons_meta.get("last_aired") or {}
        if isinstance(na, dict) and int(na.get("season") or 0) == s_num and int(na.get("episode") or 0) > 0:
            vals.append(int(na["episode"]))
        if isinstance(la, dict) and int(la.get("season") or 0) == s_num and int(la.get("episode") or 0) > 0:
            bump = 1 if show_status.strip().lower() == "returning series" else 0
            vals.append(int(la["episode"]) + bump)
        return max(vals) if vals else None

    if season >= 2 and all(k in counts for k in range(1, season)):
        prior_sum = sum(counts[k] for k in range(1, season))
        e_rel = episode - prior_sum
        if e_rel >= 1:
            c_s = counts.get(season, 0)
            f_s = _frontier(season)
            eff_total = max(c_s, f_s or 0)
            if c_s > 0 and episode > eff_total and e_rel <= max(eff_total, (f_s or 0) + 2):
                return season, e_rel
            if f_s is not None and (episode - f_s) >= 6 and abs(e_rel - f_s) <= 1:
                return season, e_rel

    if season == 1 and 1 in counts and 2 in counts and episode > counts[1]:
        today_iso = datetime.now(timezone.utc).date().isoformat()
        air_dates = seasons_meta.get("air_dates") or {}
        na_s = int((seasons_meta.get("next_aired") or {}).get("season") or 0)
        la_s = int((seasons_meta.get("last_aired") or {}).get("season") or 0)
        acc = 0
        for sk in sorted(counts):
            if sk != 1 and (sk - 1) not in counts:
                break
            c_sk = counts[sk]
            if sk >= 2:
                s_air = str(air_dates.get(str(sk)) or "")
                is_active = (na_s >= sk) or (la_s >= sk) or (bool(s_air) and s_air <= today_iso)
                if not is_active:
                    break
                f_sk = _frontier(sk)
                ceil_sk = max(c_sk, (f_sk or 0) + 1)
                if 1 <= (episode - acc) <= ceil_sk:
                    return sk, episode - acc
            acc += c_sk

    if season >= 2 and set(counts) == {1}:
        c1 = counts[1]
        f1 = _frontier(1)
        ceil1 = max(c1, (f1 or 0) + 2)
        if episode <= ceil1:
            s1_eps_raw = seasons_meta.get("s1_episodes")
            if isinstance(s1_eps_raw, list) and s1_eps_raw:
                segs = extract_s1_hiatus_segments(s1_eps_raw)
                if len(segs) >= 2:
                    first_end = int(segs[0]["end_ep"])
                    max_sub_cour = max((int(s["count"]) for s in segs[1:]), default=0)
                    if f1 is not None and episode > first_end and abs(episode - f1) <= 2:
                        return 1, episode
                    if episode > max(first_end, max_sub_cour):
                        return 1, episode
            if (
                f1 is not None
                and f1 >= 13
                and episode >= 13
                and (episode - 12 * (season - 1)) >= 1
                and abs(episode - f1) <= 2
            ):
                return 1, episode

    return season, episode


def _parse_iso_date(date_str: str) -> date | None:
    s = str(date_str or "").strip()[:10]
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _parse_pub_date(pub_date: str | float | int | None) -> date | None:
    if pub_date is None or pub_date == "":
        return None
    if isinstance(pub_date, bool):
        return None
    if isinstance(pub_date, (int, float)):
        if pub_date <= 86400:
            return None
        try:
            return datetime.fromtimestamp(float(pub_date), tz=timezone.utc).date()
        except (OSError, OverflowError, ValueError):
            return None
    s = str(pub_date).strip()
    if not s:
        return None
    try:
        if s.isdigit():
            val = float(s)
            if val > 86400:
                return datetime.fromtimestamp(val, tz=timezone.utc).date()
            return None
    except (OSError, OverflowError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except Exception:
        return None


def extract_s1_hiatus_segments(
    s1_episodes: list[dict[str, Any]],
    *,
    min_gap_days: int = 21,
) -> list[dict[str, Any]]:
    """Split TMDB season 1 episode list into broadcast segments separated by hiatus gaps."""
    items: list[tuple[int, date | None, str]] = []
    for e in s1_episodes or []:
        try:
            ep_num = int(e.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if ep_num < 1:
            continue
        raw_d = str(e.get("air_date") or "").strip()[:10]
        d_obj = _parse_iso_date(raw_d)
        items.append((ep_num, d_obj, d_obj.isoformat() if d_obj else ""))
    if not items:
        return []
    items.sort(key=lambda x: x[0])

    segments: list[dict[str, Any]] = []
    cur_start_ep = items[0][0]
    cur_end_ep = items[0][0]
    cur_start_date = items[0][2]
    cur_end_date = items[0][2]
    cur_start_year = items[0][1].year if items[0][1] else None
    cur_end_year = items[0][1].year if items[0][1] else None
    prev_dated_ep: int | None = items[0][0] if items[0][1] else None
    prev_dated_obj: date | None = items[0][1]
    prev_seg_end_ep = 0

    for ep_num, d_obj, d_iso in items[1:]:
        if d_obj is not None and prev_dated_obj is not None and prev_dated_ep is not None:
            gap = (d_obj - prev_dated_obj).days
            if gap >= min_gap_days and ep_num > prev_dated_ep:
                segments.append(
                    {
                        "offset": prev_seg_end_ep,
                        "start_ep": cur_start_ep,
                        "end_ep": cur_end_ep,
                        "count": cur_end_ep - cur_start_ep + 1,
                        "start_date": cur_start_date,
                        "end_date": cur_end_date,
                        "start_year": cur_start_year,
                        "end_year": cur_end_year,
                    }
                )
                prev_seg_end_ep = cur_end_ep
                cur_start_ep = ep_num
                cur_end_ep = ep_num
                cur_start_date = d_iso
                cur_end_date = d_iso
                cur_start_year = d_obj.year
                cur_end_year = d_obj.year
                prev_dated_ep = ep_num
                prev_dated_obj = d_obj
                continue

        cur_end_ep = ep_num
        if d_obj is not None:
            if not cur_start_date:
                cur_start_date = d_iso
                cur_start_year = d_obj.year
            cur_end_date = d_iso
            cur_end_year = d_obj.year
            prev_dated_ep = ep_num
            prev_dated_obj = d_obj

    segments.append(
        {
            "offset": prev_seg_end_ep,
            "start_ep": cur_start_ep,
            "end_ep": cur_end_ep,
            "count": cur_end_ep - cur_start_ep + 1,
            "start_date": cur_start_date,
            "end_date": cur_end_date,
            "start_year": cur_start_year,
            "end_year": cur_end_year,
        }
    )
    return segments


def _segment_year_ok(seg: dict[str, Any], source_year: int | None, show_year: int | None) -> bool:
    if source_year is None:
        return True
    sy = int(source_year)
    if show_year is not None and sy == int(show_year):
        return True
    seg_sy = seg.get("start_year")
    seg_ey = seg.get("end_year")
    return bool(seg_sy is not None and seg_ey is not None and int(seg_sy) <= sy <= int(seg_ey))


def _match_segment_by_frontier(
    cand_segs: list[dict[str, Any]],
    *,
    probe_ep: int,
    frontier_eps: set[int],
    ep_air_dates: dict[int, date],
    ref_date: date | None,
    source_year: int | None,
    show_year: int | None,
    is_complete_pack: bool,
    max_date_diff_days: int,
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for seg in cand_segs:
        if not _segment_year_ok(seg, source_year, show_year):
            continue
        target_ep = int(seg["offset"]) + probe_ep
        if not (int(seg["start_ep"]) <= target_ep <= int(seg["end_ep"]) + 1):
            continue
        if not any(abs(target_ep - f_ep) <= 1 for f_ep in frontier_eps):
            continue
        if is_complete_pack and target_ep not in ep_air_dates:
            continue
        if ref_date is not None and target_ep in ep_air_dates:
            if abs((ep_air_dates[target_ep] - ref_date).days) > max_date_diff_days:
                continue
        matches.append(seg)
    return matches[0] if len(matches) == 1 else None


def _match_segment_by_air_date(
    cand_segs: list[dict[str, Any]],
    *,
    probe_ep: int,
    ep_air_dates: dict[int, date],
    ref_date: date,
    source_year: int | None,
    show_year: int | None,
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for seg in cand_segs:
        if not _segment_year_ok(seg, source_year, show_year):
            continue
        target_ep = int(seg["offset"]) + probe_ep
        if not (int(seg["start_ep"]) <= target_ep <= int(seg["end_ep"])):
            continue
        air_d = ep_air_dates.get(target_ep)
        if air_d is not None and abs((air_d - ref_date).days) <= 7:
            matches.append(seg)
    return matches[0] if len(matches) == 1 else None


def _match_segment_by_pack_count(
    cand_segs: list[dict[str, Any]],
    *,
    clean_eps: list[int],
    pack_episode_count: int,
    source_year: int | None,
    show_year: int | None,
) -> dict[str, Any] | None:
    pack_cnt = int(pack_episode_count or 0) or (len(clean_eps) if len(clean_eps) >= 2 else 0)
    if pack_cnt <= 0:
        return None
    matches: list[dict[str, Any]] = []
    for seg in cand_segs:
        if not _segment_year_ok(seg, source_year, show_year):
            continue
        if int(seg["count"]) != pack_cnt:
            continue
        if clean_eps and not (min(clean_eps) == 1 and max(clean_eps) == pack_cnt):
            continue
        matches.append(seg)
    return matches[0] if len(matches) == 1 else None


def _build_inferred_offset_result(
    *,
    raw_season: int,
    clean_eps: list[int],
    all_segs: list[dict[str, Any]],
    matched_seg: dict[str, Any],
    show_status: str,
    reason: str,
) -> dict[str, Any]:
    offset = int(matched_seg["offset"])
    seg_cnt = int(matched_seg["count"])
    max_s1_ep = max((int(s["end_ep"]) for s in all_segs), default=0)
    is_ended_show = str(show_status or "").strip().lower() in ("ended", "canceled")
    is_closed_seg = is_ended_show or (int(matched_seg["end_ep"]) < max_s1_ep)
    if is_closed_seg:
        max_src_ep = max(seg_cnt, max(clean_eps, default=0))
    elif offset >= max(seg_cnt + 12, 36):
        max_src_ep = offset
    else:
        max_src_ep = 0
    max_mapped = max(int(matched_seg["end_ep"]), offset + max(clean_eps or [1]))
    return {
        "source_season": int(raw_season),
        "target_season": 1,
        "episode_offset": offset,
        "episode_pad_width": 3 if max_mapped >= 100 else 2,
        "max_source_ep": max_src_ep,
        "reason": reason,
        "segment": matched_seg,
    }


def _collect_s1_air_dates_and_frontier(
    meta: dict[str, Any],
    s1_episodes: list[dict[str, Any]],
) -> tuple[dict[int, date], set[int]]:
    ep_air_dates: dict[int, date] = {}
    for e in s1_episodes or []:
        try:
            ep_num = int(e.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if ep_num >= 1:
            d_obj = _parse_iso_date(str(e.get("air_date") or ""))
            if d_obj is not None:
                ep_air_dates[ep_num] = d_obj

    frontier_eps: set[int] = set()
    for fk in ("last_aired", "next_aired"):
        info = meta.get(fk) or {}
        if isinstance(info, dict) and int(info.get("season") or 0) == 1 and int(info.get("episode") or 0) > 0:
            frontier_eps.add(int(info["episode"]))
    return ep_air_dates, frontier_eps


def infer_single_season_offset(
    *,
    raw_season: int,
    raw_episodes: list[int],
    seasons_meta: dict[str, Any] | None,
    s1_episodes: list[dict[str, Any]],
    pub_date: str | float | int | None = None,
    source_year: int | None = None,
    show_year: int | None = None,
    is_complete_pack: bool = False,
    pack_episode_count: int = 0,
    show_status: str = "",
    min_gap_days: int = 21,
    max_date_diff_days: int = 10,
) -> dict[str, Any] | None:
    """Infer reverse S02+ -> S01 offset for single-season TMDB shows via hiatus boundaries + unique anchor."""
    if int(raw_season or 1) < 2:
        return None
    meta = seasons_meta if isinstance(seasons_meta, dict) else {}
    raw_counts = meta.get("counts") or {}
    if not isinstance(raw_counts, dict):
        return None
    count_keys = {
        int(k)
        for k, v in raw_counts.items()
        if str(k).isdigit() and int(k) >= 1 and int(v) > 0
    }
    if not count_keys or any(k >= 2 for k in count_keys):
        return None

    all_segs = extract_s1_hiatus_segments(s1_episodes, min_gap_days=min_gap_days)
    cand_segs = [seg for seg in all_segs if seg["offset"] > 0]
    if not cand_segs:
        return None

    ep_air_dates, frontier_eps = _collect_s1_air_dates_and_frontier(meta, s1_episodes)
    ref_date = _parse_pub_date(pub_date)
    clean_eps = sorted({int(e) for e in (raw_episodes or []) if int(e) > 0})
    matched_seg: dict[str, Any] | None = None
    reason = ""

    # Tier 1: frontier match (+ air_date check when both ref_date and target air_date exist)
    if clean_eps and frontier_eps and (not is_complete_pack or ref_date is not None):
        matched_seg = _match_segment_by_frontier(
            cand_segs,
            probe_ep=max(clean_eps),
            frontier_eps=frontier_eps,
            ep_air_dates=ep_air_dates,
            ref_date=ref_date,
            source_year=source_year,
            show_year=show_year,
            is_complete_pack=is_complete_pack,
            max_date_diff_days=max_date_diff_days,
        )
        if matched_seg is not None:
            reason = "frontier"

    # Tier 2: unique air_date match against pub_date (±7 days)
    if matched_seg is None and clean_eps and ref_date is not None:
        matched_seg = _match_segment_by_air_date(
            cand_segs,
            probe_ep=max(clean_eps),
            ep_air_dates=ep_air_dates,
            ref_date=ref_date,
            source_year=source_year,
            show_year=show_year,
        )
        if matched_seg is not None:
            reason = "air_date"

    # Tier 3: unique complete season pack episode count match
    if matched_seg is None and is_complete_pack:
        matched_seg = _match_segment_by_pack_count(
            cand_segs,
            clean_eps=clean_eps,
            pack_episode_count=pack_episode_count,
            source_year=source_year,
            show_year=show_year,
        )
        if matched_seg is not None:
            reason = "pack_count"

    if matched_seg is None:
        return None
    return _build_inferred_offset_result(
        raw_season=raw_season,
        clean_eps=clean_eps,
        all_segs=all_segs,
        matched_seg=matched_seg,
        show_status=show_status,
        reason=reason,
    )


def map_and_normalize_episode(
    text_candidates: list[str],
    season: int,
    episode: int,
    rename_rules: list[dict[str, Any]],
    *,
    tmdb_id: int | None = None,
    cat_row: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Apply explicit offset rules first; guard against legacy cumulative double-offset; fall back to TMDB normalization."""
    ms, me = map_episode_with_offset_rules(text_candidates, season, episode, rename_rules, tmdb_id=tmdb_id)
    if (ms, me) != (season, episode):
        if season >= 2 and ms == 1 and me > episode and cat_row:
            s_meta = cat_row.get("seasons_meta")
            if isinstance(s_meta, dict):
                ns_raw, ne_raw = normalize_tmdb_season_episode(
                    season,
                    episode,
                    s_meta,
                    show_status=str(cat_row.get("status") or ""),
                )
                raw_counts = s_meta.get("counts") or {}
                c1 = int(raw_counts.get("1") or 0) if isinstance(raw_counts, dict) else 0
                if (ns_raw, ne_raw) == (1, episode) and c1 > 0 and me > c1 + 4:
                    return 1, episode
        return ms, me
    if me <= 0 or not cat_row:
        return ms, me
    return normalize_tmdb_season_episode(
        ms,
        me,
        cat_row.get("seasons_meta"),
        show_status=str(cat_row.get("status") or ""),
    )

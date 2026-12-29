"""Automatic reverse single-season (S02+ -> S01) episode offset rule inference and persistence."""

from __future__ import annotations

import logging
import threading
from typing import Any

from app.db.repos import RenamerRepo
from app.domain.episode_mapping import (
    extract_offset_source_qualifiers,
    infer_single_season_offset,
    map_episode_with_offset_rules,
)
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
_AUTO_OFFSET_LOCK = threading.Lock()


def _pick_clean_match_pattern(title_en: str, title_cn: str, main_title: str) -> str:
    """Pick a clean show title pattern without platform/release-group qualifiers."""
    for raw in (title_en, title_cn, main_title):
        cand = str(raw or "").strip()
        if len(cand) >= 2 and not extract_offset_source_qualifiers(cand):
            return cand
    return ""


def _has_existing_tmdb_season_rule(rules: list[dict[str, Any]], tmdb_id: int, source_season: int) -> dict[str, Any] | None:
    """Return existing offset rule for (tmdb_id, source_season) including disabled rules."""
    for r in rules:
        if str(r.get("mode") or "offset") != "offset":
            continue
        r_tid = r.get("tmdb_id")
        if r_tid is None:
            continue
        try:
            if int(r_tid) == int(tmdb_id) and int(r.get("source_season", 1)) == int(source_season):
                return r
        except (TypeError, ValueError):
            continue
    return None


def ensure_auto_single_season_offset_rule(
    *,
    renamer_repo: RenamerRepo,
    tmdb_resolver: TmdbResolver,
    tmdb_id: int,
    tmdb_kind: str = "tv",
    raw_season: int,
    raw_episodes: list[int],
    text_candidates: list[str] | None = None,
    match_pattern_hint: str = "",
    title_en: str = "",
    title_cn: str = "",
    main_title: str = "",
    pub_date: str | float | int | None = None,
    source_year: int | None = None,
    is_complete_pack: bool = False,
    pack_episode_count: int = 0,
    parsed_media_type: str = "",
    existing_rules: list[dict[str, Any]] | None = None,
    persist: bool = True,
) -> tuple[dict[str, Any] | None, bool]:
    """Infer and optionally persist a single-season S02+ -> S01 offset rule.

    Returns ``(rule_row, created_new)``.
    """
    tid = int(tmdb_id or 0)
    src_s = int(raw_season or 1)
    if tmdb_kind != "tv" or tid <= 0 or src_s < 2:
        return None, False

    all_rules = existing_rules if existing_rules is not None else renamer_repo.list_rules(enabled_only=False)
    if _has_existing_tmdb_season_rule(all_rules, tid, src_s) is not None:
        return None, False

    clean_eps = sorted({int(e) for e in (raw_episodes or []) if int(e) > 0})
    probe_ep = max(clean_eps) if clean_eps else 1
    enabled_rules = [r for r in all_rules if r.get("enabled", True)]
    if enabled_rules:
        ms, me = map_episode_with_offset_rules(
            [str(t) for t in (text_candidates or []) if t],
            src_s,
            probe_ep,
            enabled_rules,
            tmdb_id=tid,
        )
        if (ms, me) != (src_s, probe_ep):
            return None, False

    cat_row = tmdb_resolver.ensure_s1_episodes_meta(tid, "tv", parsed_media_type)
    if not cat_row:
        return None, False
    n_seasons = int(cat_row.get("number_of_seasons") or 0)
    if n_seasons != 1:
        return None, False

    seasons_meta = cat_row.get("seasons_meta") or {}
    if not isinstance(seasons_meta, dict):
        return None, False
    s1_episodes = seasons_meta.get("s1_episodes") or []
    if not s1_episodes:
        return None, False

    show_year = int(cat_row["year"]) if cat_row.get("year") else None
    inferred = infer_single_season_offset(
        raw_season=src_s,
        raw_episodes=clean_eps,
        seasons_meta=seasons_meta,
        s1_episodes=s1_episodes,
        pub_date=pub_date,
        source_year=source_year,
        show_year=show_year,
        is_complete_pack=is_complete_pack,
        pack_episode_count=pack_episode_count,
        show_status=str(cat_row.get("status") or ""),
    )
    if not inferred:
        return None, False

    show_title = str(cat_row.get("title") or "").strip() or f"TMDB {tid}"
    hint = str(match_pattern_hint or "").strip()
    if hint and not extract_offset_source_qualifiers(hint):
        pat = hint
    else:
        pat = _pick_clean_match_pattern(title_en, title_cn, main_title)

    if source_year and show_year and int(source_year) != show_year:
        rule_src_year = str(int(source_year))
        rule_dst_year = str(show_year)
    else:
        rule_src_year = ""
        rule_dst_year = ""

    rule_data: dict[str, Any] = {
        "name": f"{show_title} S{src_s:02d}",
        "enabled": True,
        "scan_dir": "",
        "match_pattern": pat,
        "mode": "offset",
        "source_season": int(inferred["source_season"]),
        "target_season": int(inferred["target_season"]),
        "episode_offset": int(inferred["episode_offset"]),
        "episode_pad_width": int(inferred["episode_pad_width"]),
        "source_year": rule_src_year,
        "target_year": rule_dst_year,
        "replace_find": "",
        "replace_with": "",
        "use_regex": False,
        "apply_scope": "both",
        "rename_folder": True,
        "use_qb_api_first": True,
        "tmdb_id": tid,
        "max_source_ep": int(inferred.get("max_source_ep") or 0),
    }
    if not persist:
        return rule_data, False

    with _AUTO_OFFSET_LOCK:
        latest_rules = renamer_repo.list_rules(enabled_only=False)
        existing = _has_existing_tmdb_season_rule(latest_rules, tid, src_s)
        if existing is not None:
            return (existing if existing.get("enabled", True) else None), False
        created = renamer_repo.create_rule(rule_data)
        logger.info(
            "自动创建单季剧集偏移规则: %s (tmdb=%s, S%02d -> S%02d +%d, pad=%d, max_ep=%d, reason=%s)",
            show_title,
            tid,
            int(inferred["source_season"]),
            int(inferred["target_season"]),
            int(inferred["episode_offset"]),
            int(inferred["episode_pad_width"]),
            int(rule_data["max_source_ep"]),
            inferred["reason"],
        )
        return created, True

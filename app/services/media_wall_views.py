"""Read-only poster wall, following wall, and media detail aggregation helpers."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.spec import SpecProfile, build_spec_profile, is_item_eligible_untracked
from app.domain.target_scope import is_client_in_chase_scope, list_chase_targets
from app.services.tmdb_resolver import classify_tmdb_category


def parse_aired_set(aired_list: list[Any]) -> set[tuple[int, int]]:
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


def build_ignores_index(
    gap_ignores_repo: Any,
) -> tuple[dict[int, int], dict[int, dict[int, int]], dict[int, dict[tuple[int, int], int]]]:
    show_ig: dict[int, int] = {}
    season_ig: dict[int, dict[int, int]] = {}
    ep_ig: dict[int, dict[tuple[int, int], int]] = {}
    for ig in gap_ignores_repo.list():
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


def poster_url(*, poster_path: str, emby_series_id: str) -> str:
    if poster_path:
        return f"/api/wall/poster/tmdb?path={quote(poster_path, safe='/')}"
    if emby_series_id:
        return f"/api/wall/poster/emby/{quote(emby_series_id)}"
    return ""


def qb_badge_text(qb_info: dict[str, Any] | None) -> str:
    if not qb_info:
        return ""
    prog = float(qb_info.get("progress") or 0.0)
    if prog >= 1.0:
        return "做种中"
    if qb_info.get("state") in ("stoppedDL", "pausedDL"):
        return "待启动"
    return f"下载中 {int(prog * 100)}%"


def _make_group_stub(
    *,
    tid: int,
    tk: str,
    category: str,
    cat_row: dict[str, Any] | None,
    emby_row: dict[str, Any] | None,
    parsed: Any,
) -> dict[str, Any]:
    p_path = (cat_row or {}).get("poster_path") or ""
    emby_sid = (emby_row or {}).get("emby_series_id") or ""
    return {
        "tmdb_id": tid,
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
        "poster_path": p_path,
        "overview": (cat_row or {}).get("overview") or "",
        "status": (cat_row or {}).get("status") or (emby_row or {}).get("status") or "",
        "emby_series_id": emby_sid,
        "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
        "poster_url": poster_url(poster_path=p_path, emby_series_id=emby_sid),
        "items": [],
    }


def _summarize_group_specs(items: list[tuple[Any, Any, SpecProfile]], cat: str) -> tuple[int, SpecProfile | None, str]:
    specs_map: dict[str, SpecProfile] = {}
    max_s, max_ep = 1, 0
    best_sp: SpecProfile | None = None
    for _, p, sp in items:
        specs_map[sp.spec_key] = sp
        if best_sp is None or (sp.tier, sp.score) > (best_sp.tier, best_sp.score):
            best_sp = sp
        s_num = int(p.season or 1)
        e_num = max(p.episodes) if p.episodes else 0
        if (s_num, e_num) > (max_s, max_ep):
            max_s, max_ep = s_num, e_num
    latest_ep = f"S{max_s:02d}E{max_ep:02d}" if max_ep > 0 else (f"S{max_s:02d}" if items and cat != "movie" else "")
    return len(specs_map), best_sp, latest_ep


def collect_media_groups(
    wall: Any,
    *,
    cat_map: dict[tuple[int, str], dict[str, Any]] | None = None,
    emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
    chase_policy: dict[str, Any] | None = None,
    persist_bindings: bool = True,
) -> tuple[dict[tuple[int, str], dict[str, Any]], list[dict[str, Any]]]:
    """Group cached RSS items by resolved (tmdb_id, tmdb_kind), returning unrecognized groups separately."""
    wall.tmdb_resolver.ensure_loaded()
    all_enabled = wall.feeds_repo.list(enabled_only=True)
    chase_ids = {int(f["id"]) for f in all_enabled if bool(f.get("for_chase", True))}
    backfill_only_ids = {
        int(f["id"])
        for f in all_enabled
        if not bool(f.get("for_chase", True)) and bool(f.get("for_backfill", False))
    }
    enabled_ids = sorted(chase_ids | backfill_only_ids)
    raw_items = wall.rss_items_repo.list(feed_ids=enabled_ids or None, limit=3000) if enabled_ids else []
    tracked_sub_keys = (
        {
            (int(s["tmdb_id"]), str(s.get("tmdb_kind") or "tv"))
            for s in wall.subs_repo.list()
            if s.get("status") in ("active", "completed")
        }
        if backfill_only_ids
        else set()
    )
    if cat_map is None:
        cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in wall.catalog_repo.list_all()}
    if emby_by_tmdb is None:
        emby_by_tmdb = {int(r["tmdb_id"]): r for r in wall.emby_repo.list_series() if r.get("tmdb_id") is not None}
    if chase_policy is None:
        chase_policy = wall.settings_repo.get("chase_policy")

    grouped: dict[tuple[int, str], dict[str, Any]] = {}
    unrecognized: dict[str, dict[str, Any]] = {}
    pending_binds: dict[tuple[int, str], list[str]] = {}

    for row in raw_items:
        row_fid = int(row.get("feed_id") or 0)
        if row_fid in backfill_only_ids:
            if row.get("tmdb_id") is None or (int(row["tmdb_id"]), str(row.get("tmdb_kind") or "tv")) not in tracked_sub_keys:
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
            res = wall.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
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
        category = (
            "donghua"
            if (emby_row or {}).get("category") == "donghua"
            else (
                (cat_row or {}).get("category")
                or (emby_row or {}).get("category")
                or classify_tmdb_category(tk, [], parsed.media_type)
            )
        )
        sp = build_spec_profile(parsed, category)
        grp = grouped.get(key)
        if grp is None:
            grp = _make_group_stub(tid=tid_int, tk=tk, category=category, cat_row=cat_row, emby_row=emby_row, parsed=parsed)
            grouped[key] = grp
        grp["items"].append((row, parsed, sp))

    if persist_bindings:
        for (b_tid, b_tk), gks in pending_binds.items():
            wall.rss_items_repo.bind_tmdb_for_guid_keys(gks, b_tid, b_tk)
    return grouped, list(unrecognized.values())


def collect_single_media_group(
    wall: Any,
    tmdb_id: int,
    tmdb_kind: str,
    *,
    cat_row: dict[str, Any] | None,
    emby_row: dict[str, Any] | None,
    sub: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Collect RSS items for a single (tmdb_id, tmdb_kind) without scanning the entire RSS table."""
    tid_int = int(tmdb_id)
    all_enabled = wall.feeds_repo.list(enabled_only=True)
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

    raw_items = wall.rss_items_repo.list_for_tmdb(tid_int, tmdb_kind)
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
        category = (
            "donghua"
            if (emby_row or {}).get("category") == "donghua"
            else (
                (cat_row or {}).get("category")
                or (emby_row or {}).get("category")
                or classify_tmdb_category(tmdb_kind, [], parsed.media_type)
            )
        )
        sp = build_spec_profile(parsed, category)
        if grp is None:
            grp = _make_group_stub(tid=tid_int, tk=tmdb_kind, category=category, cat_row=cat_row, emby_row=emby_row, parsed=parsed)
        grp["items"].append((row, parsed, sp))
    return grp


def build_wall(
    wall: Any,
    *,
    category: str = "all",
    filter_mode: str = "all",
    search: str = "",
    refresh_qb: bool = False,
) -> dict[str, Any]:
    """Home poster wall: strictly read-only view of unsubscribed, non-Emby candidates."""
    wall.get_qb_inventory(force_refresh=refresh_qb)
    cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in wall.catalog_repo.list_all()}
    emby_by_tmdb = {int(r["tmdb_id"]): r for r in wall.emby_repo.list_series() if r.get("tmdb_id") is not None}
    chase_policy = wall.settings_repo.get("chase_policy")
    grouped, unrec_groups = wall._collect_media_groups(
        cat_map=cat_map, emby_by_tmdb=emby_by_tmdb, chase_policy=chase_policy, persist_bindings=False
    )
    subs = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in wall.subs_repo.list()}
    chase_targets = list_chase_targets(wall.settings_repo)

    cat_counts = {"all": 0, "tv": 0, "anime": 0, "donghua": 0, "variety": 0, "doc": 0, "movie": 0}
    cards: list[dict[str, Any]] = []
    search_low = search.strip().lower()

    for key, grp in grouped.items():
        sub = subs.get(key)
        if (sub and sub["status"] in ("active", "completed", "ignored")) or grp.get("emby_series_id"):
            continue
        cat = grp["category"] if grp["category"] in cat_counts else "tv"
        qb_info = wall.planner._qb_show_status.get(key)
        if not qb_info and not search_low:
            if not any(is_item_eligible_untracked(cat, p, sp, chase_policy=chase_policy) for _, p, sp in grp["items"]):
                continue
        if filter_mode == "subscribed":
            continue
        if search_low and search_low not in f"{grp['title']} {grp['original_title']} {grp['tmdb_id']}".lower():
            continue

        cat_counts["all"] += 1
        cat_counts[cat] += 1
        if category != "all" and cat != category:
            continue

        spec_count, best_sp, latest_ep = _summarize_group_specs(grp["items"], cat)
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
                "qb_status": qb_badge_text(qb_info),
                "in_emby": False,
                "emby_ep_count": 0,
                "latest_ep_code": latest_ep,
                "best_spec_badge": best_sp.label if best_sp else "",
                "spec_count": spec_count,
                "rss_item_count": len(grp["items"]),
            }
        )

    cards.sort(key=lambda c: (bool(c["qb_status"]), c["rss_item_count"], c["year"] or 0, int(c["tmdb_id"])), reverse=True)
    filtered_qb = [
        p
        for p in wall.pending_ident_repo.list(status="pending")
        if p.get("category") != "short_drama"
        and (category == "all" or (p.get("category") or "tv") == category)
        and (not p.get("qb_client") or is_client_in_chase_scope(chase_targets, str(p["qb_client"])))
    ]
    filtered_rss = [
        r
        for r in unrec_groups
        if r.get("category") != "short_drama" and (category == "all" or (r.get("category") or "tv") == category)
    ]
    low_rating_alerts = wall.list_low_rating_alerts(emby_by_tmdb=emby_by_tmdb, cat_map=cat_map, subs_by_key=subs)
    return {
        "mode": wall.settings_repo.get("mode"),
        "has_tmdb_key": wall.tmdb_resolver.get_tmdb_client() is not None,
        "counts": cat_counts,
        "pending_ident_count": len(filtered_qb) + len(filtered_rss),
        "pending_qb": filtered_qb,
        "pending_rss": filtered_rss[:50],
        "low_rating_count": len(low_rating_alerts),
        "low_rating_alerts": low_rating_alerts,
        "cards": cards[:240],
    }


def _compute_following_progress(
    *,
    tid: int,
    sub: dict[str, Any],
    cat_row: dict[str, Any] | None,
    emby_cnt: int,
    emby_eps_tid: dict[tuple[int, int], Any],
    qb_info: dict[str, Any] | None,
    show_ig: dict[int, int],
    season_ig: dict[int, dict[int, int]],
    ep_ig: dict[int, dict[tuple[int, int], int]],
) -> tuple[int, int, int]:
    aired_set = parse_aired_set((cat_row or {}).get("aired_episodes") or [])
    anchor_s = int(sub.get("anchor_season") or 0)
    anchor_e = int(sub.get("anchor_episode") or 0)
    if bool(sub.get("only_new")) and (anchor_s > 0 or anchor_e > 0):
        aired_set = {(s_i, e_i) for (s_i, e_i) in aired_set if (s_i, e_i) > (anchor_s, anchor_e)}
    if tid in show_ig:
        eff_aired: set[tuple[int, int]] = set()
    else:
        s_igs = season_ig.get(tid, {})
        e_igs = ep_ig.get(tid, {})
        eff_aired = {(s_i, e_i) for (s_i, e_i) in aired_set if s_i not in s_igs and (s_i, e_i) not in e_igs}
    aired_cnt = len(eff_aired)
    if qb_info and 0.0 < float(qb_info.get("progress") or 0.0) < 1.0:
        prog_pct = max(1, min(99, round(float(qb_info["progress"]) * 100)))
    elif aired_cnt > 0:
        prog_pct = min(100, round(emby_cnt * 100 / aired_cnt))
    elif qb_info and float(qb_info.get("progress") or 0.0) >= 1.0:
        prog_pct = 100
    else:
        prog_pct = 0
    if aired_cnt > 0 and emby_cnt > 0:
        missing_cnt = len([pair for pair in eff_aired if pair not in emby_eps_tid]) if emby_eps_tid else max(0, aired_cnt - emby_cnt)
    else:
        missing_cnt = 0
    return aired_cnt, prog_pct, missing_cnt


def build_following_wall(
    wall: Any,
    *,
    state: str = "active",
    category: str = "all",
    search: str = "",
    refresh_qb: bool = False,
) -> dict[str, Any]:
    """Dedicated following wall (strictly read-only), separated by active vs completed."""
    wall.get_qb_inventory(force_refresh=refresh_qb)
    cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in wall.catalog_repo.list_all()}
    emby_by_tmdb = {int(r["tmdb_id"]): r for r in wall.emby_repo.list_series() if r.get("tmdb_id") is not None}
    _, emby_eps_by_tmdb = wall.emby_repo.get_all_episodes_map()
    chase_policy = wall.settings_repo.get("chase_policy")
    grouped, _ = wall._collect_media_groups(
        cat_map=cat_map, emby_by_tmdb=emby_by_tmdb, chase_policy=chase_policy, persist_bindings=False
    )
    subs = [s for s in wall.subs_repo.list() if s["status"] in ("active", "completed")]
    show_ig, season_ig, ep_ig = build_ignores_index(wall.gap_ignores_repo)
    upg_counts = wall.downloads_repo.count_upgrades_by_tmdb()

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

        tid, tkind = int(sub["tmdb_id"]), str(sub["tmdb_kind"])
        key = (tid, tkind)
        grp, cat_row, emby_row = grouped.get(key), cat_map.get(key), emby_by_tmdb.get(tid)
        raw_cat = (
            "donghua"
            if (emby_row or {}).get("category") == "donghua"
            else ((grp or {}).get("category") or sub.get("category") or (cat_row or {}).get("category") or "tv")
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

        spec_count, best_sp, latest_ep = _summarize_group_specs((grp or {}).get("items", []), cat)
        qb_info = wall.planner._qb_show_status.get(key)
        p_path = (cat_row or {}).get("poster_path") or sub.get("poster_path") or (grp or {}).get("poster_path") or ""
        emby_sid = (emby_row or {}).get("emby_series_id") or ""
        emby_cnt = int((emby_row or {}).get("episode_count") or 0)
        aired_cnt, prog_pct, missing_cnt = _compute_following_progress(
            tid=tid,
            sub=sub,
            cat_row=cat_row,
            emby_cnt=emby_cnt,
            emby_eps_tid=emby_eps_by_tmdb.get(tid, {}),
            qb_info=qb_info,
            show_ig=show_ig,
            season_ig=season_ig,
            ep_ig=ep_ig,
        )
        cards.append(
            {
                "tmdb_id": tid,
                "tmdb_kind": tkind,
                "category": cat,
                "title": title,
                "original_title": orig,
                "year": year,
                "poster_url": poster_url(poster_path=p_path, emby_series_id=emby_sid),
                "subscribed": True,
                "sub_status": st,
                "sub_spec_label": sub["target_spec_key"],
                "sub_platform": sub.get("target_platform", ""),
                "qb_status": qb_badge_text(qb_info),
                "in_emby": bool(emby_sid),
                "emby_ep_count": emby_cnt,
                "aired_ep_count": aired_cnt,
                "progress_pct": prog_pct,
                "missing_ep_count": missing_cnt,
                "latest_ep_code": latest_ep,
                "best_spec_badge": best_sp.label if best_sp else sub["target_spec_key"],
                "spec_count": spec_count,
                "rss_item_count": len((grp or {}).get("items", [])),
                "upgrade_count": upg_counts.get(key, 0),
            }
        )

    cards.sort(
        key=lambda c: (bool(c["qb_status"]), c["rss_item_count"], c["emby_ep_count"], c["year"] or 0, int(c["tmdb_id"])),
        reverse=True,
    )
    return {
        "mode": wall.settings_repo.get("mode"),
        "state": state,
        "state_counts": state_counts,
        "counts": cat_counts,
        "cards": cards[:240],
    }


def _build_detail_specs_and_episodes(
    wall: Any,
    *,
    tid_int: int,
    tmdb_kind: str,
    grp: dict[str, Any] | None,
    sub: dict[str, Any] | None,
    cat_row: dict[str, Any] | None,
    emby_eps: dict[tuple[int, int], dict[str, Any]],
    offset_rules: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[tuple[int, int], dict[str, Any]]]:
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
        raw_s = int(parsed.season or 1)
        raw_e_chk = max(parsed.episodes) if parsed.episodes else 0
        if (raw_s, raw_e_chk) > sa["max_se"]:
            sa["max_se"] = (raw_s, raw_e_chk)

        eps = [0] if tmdb_kind == "movie" else ([-1] if parsed.is_complete_pack else (parsed.episodes or [-1]))
        for raw_ep in eps:
            ms, me = (
                map_and_normalize_episode(
                    [parsed.main_title, row["raw_title"]], raw_s, int(raw_ep), offset_rules, tmdb_id=tid_int, cat_row=cat_row
                )
                if raw_ep > 0
                else (raw_s, raw_ep)
            )
            ek = (ms, me)
            eb = ep_map.get(ek)
            if eb is None:
                qb_e = wall.planner._qb_inv_map.get((tid_int, tmdb_kind, ms, me))
                ep_code = f"S{ms:02d} 合集" if me < 0 else ("电影" if tmdb_kind == "movie" else f"S{ms:02d}E{me:02d}")
                eb = {
                    "season": ms,
                    "episode": me,
                    "code": ep_code,
                    "in_emby": ek in emby_eps,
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
    return specs_out, ep_map


def get_media_detail(wall: Any, tmdb_id: int, tmdb_kind: str = "tv") -> dict[str, Any]:
    wall.get_qb_inventory(force_refresh=False)
    tid_int = int(tmdb_id)
    cat_row = wall.catalog_repo.get(tid_int, tmdb_kind)
    sub = wall.subs_repo.get(tid_int, tmdb_kind)
    emby_row = wall.emby_repo.get_series_by_tmdb(tid_int)
    grp = collect_single_media_group(wall, tid_int, tmdb_kind, cat_row=cat_row, emby_row=emby_row, sub=sub)
    if tmdb_kind == "tv" and any(
        p_chk.episodes and (int(p_chk.season or 1) >= 2 or max(p_chk.episodes) > 12)
        for _, p_chk, _ in (grp or {}).get("items", [])
    ):
        cat_row = wall.tmdb_resolver.ensure_seasons_meta(tid_int, tmdb_kind) or cat_row
    _, ep_by_tmdb = wall.emby_repo.get_all_episodes_map()
    emby_eps = ep_by_tmdb.get(tid_int, {})
    offset_rules = wall.renamer_repo.list_rules(enabled_only=True)

    if grp is None and cat_row is None and sub is None and emby_row is None:
        raise ValueError("未找到该影视条目")

    category = (
        (grp or {}).get("category")
        or (sub or {}).get("category")
        or (cat_row or {}).get("category")
        or (emby_row or {}).get("category")
        or ("movie" if tmdb_kind == "movie" else "tv")
    )
    p_path = (grp or {}).get("poster_path") or (cat_row or {}).get("poster_path") or (sub or {}).get("poster_path") or ""
    emby_sid = (emby_row or {}).get("emby_series_id") or ""

    specs_out, ep_map = _build_detail_specs_and_episodes(
        wall, tid_int=tid_int, tmdb_kind=tmdb_kind, grp=grp, sub=sub, cat_row=cat_row, emby_eps=emby_eps, offset_rules=offset_rules
    )

    show_ig, season_ig, ep_ig = build_ignores_index(wall.gap_ignores_repo)
    is_show_ignored = tid_int in show_ig
    s_igs, e_igs = season_ig.get(tid_int, {}), ep_ig.get(tid_int, {})
    dl_best = wall.downloads_repo.list_best_by_episode(include_dry_run=False, tmdb_id=tid_int, tmdb_kind=tmdb_kind)

    known_pairs: set[tuple[int, int]] = set()
    if tmdb_kind != "movie":
        known_pairs |= parse_aired_set((cat_row or {}).get("aired_episodes") or [])
        known_pairs |= set(emby_eps.keys())
        for d_tid, d_tk, d_s, d_e in dl_best:
            if d_tid == tid_int and d_tk == tmdb_kind and d_e > 0:
                known_pairs.add((d_s, d_e))

    anchor_s = int((sub or {}).get("anchor_season") or 0)
    anchor_e = int((sub or {}).get("anchor_episode") or 0)
    use_anchor = bool((sub or {}).get("only_new")) and (anchor_s > 0 or anchor_e > 0)

    for ms, me in sorted(known_pairs):
        if me <= 0 or (ms, me) in ep_map:
            continue
        qb_e = wall.planner._qb_inv_map.get((tid_int, tmdb_kind, ms, me))
        ep_map[(ms, me)] = {
            "season": ms,
            "episode": me,
            "code": f"S{ms:02d}E{me:02d}",
            "in_emby": (ms, me) in emby_eps,
            "emby_resolution": (emby_eps.get((ms, me)) or {}).get("resolution", ""),
            "qb_state": qb_e["state"] if qb_e else "",
            "qb_progress": qb_e["progress"] if qb_e else None,
            "pushed_history": dl_best.get((tid_int, tmdb_kind, ms, me)) is not None,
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
        "tmdb_id": tid_int,
        "tmdb_kind": tmdb_kind,
        "category": category,
        "title": (grp or {}).get("title") or (cat_row or {}).get("title") or (sub or {}).get("title") or f"TMDB {tid_int}",
        "original_title": (grp or {}).get("original_title") or (cat_row or {}).get("original_title") or "",
        "year": (grp or {}).get("year") or (cat_row or {}).get("year") or (emby_row or {}).get("year"),
        "overview": (cat_row or {}).get("overview") or "",
        "status": (cat_row or {}).get("status") or (emby_row or {}).get("status") or "",
        "poster_url": poster_url(poster_path=p_path, emby_series_id=emby_sid),
        "emby_ep_count": int((emby_row or {}).get("episode_count") or 0),
        "subscription": sub,
        "specs": specs_out,
        "episodes": episodes_out,
    }

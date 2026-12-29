"""TMDB missing-episode scanner and Emby/RSS gap report generator."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.db.connection import utc_now_iso
from app.domain.episode_mapping import map_episode_with_offset_rules
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.spec import score_spec
from app.services.tmdb_resolver import classify_tmdb_category

logger = logging.getLogger(__name__)

LIB_CODE_MAP: dict[str, tuple[str, str]] = {
    "cnshow": ("国语剧", "tv"),
    "enshow": ("欧美剧", "tv"),
    "jkshow": ("日韩剧", "tv"),
    "anime": ("日漫", "anime"),
    "cnanime": ("国漫", "donghua"),
    "doc": ("纪录片", "doc"),
    "liveshow": ("综艺", "variety"),
}


def compact_episode_ranges(missing_eps: list[dict[str, Any]]) -> str:
    if not missing_eps:
        return ""
    by_season: dict[int, list[int]] = {}
    for item in missing_eps:
        by_season.setdefault(int(item["season"]), []).append(int(item["episode"]))

    parts: list[str] = []
    for s in sorted(by_season):
        eps = sorted(set(by_season[s]))
        start = prev = eps[0]
        for e in eps[1:]:
            if e == prev + 1:
                prev = e
            else:
                parts.append(f"S{s:02d}E{start:02d}" if start == prev else f"S{s:02d}E{start:02d}-E{prev:02d}")
                start = prev = e
        parts.append(f"S{s:02d}E{start:02d}" if start == prev else f"S{s:02d}E{start:02d}-E{prev:02d}")
    if len(parts) > 6:
        return ", ".join(parts[:6]) + f" 等共{len(missing_eps)}集"
    return ", ".join(parts)


def extract_aired_dicts(tc: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [
        x
        for x in ((tc or {}).get("aired_episodes") or [])
        if isinstance(x, dict) and int(x.get("season") or 0) >= 1 and int(x.get("episode") or 0) >= 1
    ]


def is_full_gap_snapshot(tc: dict[str, Any] | None, rec: dict[str, Any] | None) -> bool:
    if rec is not None:
        return tc is not None
    aired = extract_aired_dicts(tc)
    return bool(aired) and all(bool(x.get("air_date")) for x in aired)


def positive_emby_stats(emby_eps: dict[tuple[int, int], Any]) -> tuple[int, int]:
    pos_keys = [(int(s), int(e)) for (s, e) in emby_eps if int(s) >= 1 and int(e) >= 1]
    if not pos_keys:
        return 0, 0
    return len(pos_keys), max(s for s, _ in pos_keys)


def compute_missing_episodes(
    aired_list: list[dict[str, Any]],
    emby_eps: dict[tuple[int, int], Any],
    ig_seasons: set[int],
    ig_eps: set[tuple[int, int]],
) -> list[dict[str, Any]]:
    missing: list[dict[str, Any]] = []
    for ae in aired_list:
        key = (int(ae["season"]), int(ae["episode"]))
        if key[0] in ig_seasons or key in ig_eps:
            continue
        if key not in emby_eps:
            missing.append(
                {
                    "season": key[0],
                    "episode": key[1],
                    "code": f"S{key[0]:02d}E{key[1]:02d}",
                    "air_date": ae.get("air_date") or "",
                }
            )
    missing.sort(key=lambda x: (x["season"], x["episode"]))
    return missing


def is_ongoing_cache_fresh(
    scanned_at: str,
    aired_list: list[dict[str, Any]],
    gap_cfg: dict[str, Any],
    today_iso: str,
) -> bool:
    if not scanned_at:
        return False
    try:
        scanned_dt = datetime.fromisoformat(scanned_at)
        if scanned_dt.tzinfo is None:
            scanned_dt = scanned_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    max_air = max((str(x.get("air_date") or "") for x in aired_list), default="")
    days_since: int | None = None
    if max_air:
        try:
            days_since = (date.fromisoformat(today_iso) - date.fromisoformat(max_air[:10])).days
        except ValueError:
            days_since = None
    ttl_hours = (
        float(gap_cfg.get("cache_hours_ended", 720))
        if days_since is not None and days_since > 180
        else float(gap_cfg.get("cache_hours_continuing", 12))
    )
    return datetime.now(timezone.utc) - scanned_dt < timedelta(hours=ttl_hours)


def _select_shows_to_scan(
    unique_shows: dict[int, dict[str, Any]],
    *,
    force_refresh: bool,
    today: str,
    now_iso: str,
    gap_cfg: dict[str, Any],
    ep_by_tmdb: dict[int, dict[tuple[int, int], Any]],
    cat_map: dict[int, dict[str, Any]],
    rec_map: dict[int, dict[str, Any]],
    ignored_show_ids: dict[str, int],
    ignored_seasons: dict[str, set[int]],
    ignored_eps: dict[str, set[tuple[int, int]]],
) -> tuple[list[tuple[int, dict[str, Any]]], list[dict[str, Any]], int, int, int, int]:
    to_scan: list[tuple[int, dict[str, Any]]] = []
    bootstrap_upserts: list[dict[str, Any]] = []
    skipped_completed = 0
    skipped_cache = 0
    skipped_ignored = 0
    newly_completed = 0

    for tid, show in unique_shows.items():
        sk = f"tmdb:{tid}"
        if not force_refresh and sk in ignored_show_ids:
            skipped_ignored += 1
            continue

        tc = cat_map.get(tid)
        rec = rec_map.get(tid)
        aired_list = extract_aired_dicts(tc)
        emby_eps = ep_by_tmdb.get(tid, {})
        emby_cnt, emby_max_s = positive_emby_stats(emby_eps)

        if force_refresh or not is_full_gap_snapshot(tc, rec):
            to_scan.append((tid, show))
            continue

        missing_eps = compute_missing_episodes(
            aired_list, emby_eps, ignored_seasons.get(sk, set()), ignored_eps.get(sk, set())
        )
        missing_cnt = len(missing_eps)
        is_ended = bool((tc or {}).get("is_ended")) or (show.get("status") == "Ended")
        emby_grew = (rec is not None) and (
            emby_max_s > int(rec.get("emby_max_season") or 0) or emby_cnt > int(rec.get("emby_count") or 0)
        )

        if is_ended and len(aired_list) > 0 and missing_cnt == 0 and not emby_grew:
            if rec is None or rec.get("state") != "completed":
                if rec is not None and rec.get("state") != "completed":
                    newly_completed += 1
                bootstrap_upserts.append(
                    {
                        "tmdb_id": tid,
                        "title": show.get("title") or (tc or {}).get("title") or "",
                        "state": "completed",
                        "is_ended": 1,
                        "aired_count": len(aired_list),
                        "emby_count": emby_cnt,
                        "emby_max_season": emby_max_s,
                        "missing_count": 0,
                        "scanned_at": (rec or {}).get("scanned_at") or (tc or {}).get("fetched_at") or now_iso,
                        "completed_at": now_iso,
                    }
                )
            skipped_completed += 1
            continue

        if missing_cnt > 0 or emby_grew or (rec is not None and rec.get("state") == "missing" and not is_ended):
            to_scan.append((tid, show))
            continue

        ref_ts = (rec or {}).get("scanned_at") or (tc or {}).get("fetched_at") or ""
        if rec is None:
            bootstrap_upserts.append(
                {
                    "tmdb_id": tid,
                    "title": show.get("title") or (tc or {}).get("title") or "",
                    "state": "ongoing",
                    "is_ended": 1 if is_ended else 0,
                    "aired_count": len(aired_list),
                    "emby_count": emby_cnt,
                    "emby_max_season": emby_max_s,
                    "missing_count": 0,
                    "scanned_at": ref_ts or now_iso,
                    "completed_at": "",
                }
            )
        if is_ongoing_cache_fresh(ref_ts, aired_list, gap_cfg, today):
            skipped_cache += 1
        else:
            to_scan.append((tid, show))

    return to_scan, bootstrap_upserts, skipped_completed, skipped_cache, skipped_ignored, newly_completed


def _scan_single_show(
    service: Any,
    tmdb: Any,
    tid: int,
    show: dict[str, Any],
    *,
    cached: dict[str, Any] | None,
    today: str,
    ep_by_tmdb: dict[int, dict[tuple[int, int], Any]],
    ignored_seasons: dict[str, set[int]],
    ignored_eps: dict[str, set[tuple[int, int]]],
) -> bool:
    """Fetch TMDB aired episodes for one TV show, persist catalog + gap record, and return True if newly completed."""
    details = tmdb.get_tv_details(tid)
    seasons = [s for s in (details.get("seasons") or []) if int(s.get("season_number") or 0) >= 1]
    aired: list[dict[str, Any]] = []
    for s_info in seasons:
        s_num = int(s_info["season_number"])
        for ep in tmdb.get_season_episodes(tid, s_num):
            ep_num = int(ep.get("episode_number") or 0)
            air_date = (ep.get("air_date") or "").strip()
            if ep_num >= 1 and air_date and air_date <= today:
                aired.append({"season": s_num, "episode": ep_num, "air_date": air_date})

    status_val = details.get("status") or ""
    alt = [
        a.get("title")
        for a in ((details.get("alternative_titles") or {}).get("results") or [])
        if a.get("title")
    ]
    aliases = [
        a
        for a in dict.fromkeys([details.get("name") or "", details.get("original_name") or "", show.get("title") or "", *alt])
        if a
    ]
    first_air = (details.get("first_air_date") or "")[:4]
    det_genres = [int(g["id"]) for g in (details.get("genres") or []) if g.get("id")]
    eff_cat = classify_tmdb_category(
        "tv",
        det_genres,
        show.get("category") or "",
        origin_country=details.get("origin_country"),
        original_language=details.get("original_language") or "",
    )
    if show.get("category") == "donghua":
        eff_cat = "donghua"
    up_title = details.get("name") or show.get("title") or ""
    tmdb_ended = status_val in ("Ended", "Canceled")
    service.catalog_repo.upsert(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": eff_cat or show.get("category") or "tv",
            "title": up_title,
            "original_title": details.get("original_name") or "",
            "aliases": aliases,
            "year": int(first_air) if first_air.isdigit() else show.get("year"),
            "poster_path": details.get("poster_path") or (cached or {}).get("poster_path", ""),
            "overview": details.get("overview") or (cached or {}).get("overview", ""),
            "status": status_val,
            "is_ended": tmdb_ended,
            "number_of_seasons": int(details.get("number_of_seasons") or 0),
            "aired_episodes": aired,
        }
    )

    if not service.gap_records_repo:
        return False

    sk = f"tmdb:{tid}"
    emby_eps = ep_by_tmdb.get(tid, {})
    emby_cnt, emby_max_s = positive_emby_stats(emby_eps)
    post_missing = compute_missing_episodes(aired, emby_eps, ignored_seasons.get(sk, set()), ignored_eps.get(sk, set()))
    post_ended = tmdb_ended or (show.get("status") == "Ended")
    newly_done = False
    if post_ended and len(aired) > 0 and len(post_missing) == 0:
        new_state = "completed"
        newly_done = True
    elif len(post_missing) > 0:
        new_state = "missing"
    else:
        new_state = "ongoing"
    scan_ts = utc_now_iso()
    service.gap_records_repo.upsert(
        {
            "tmdb_id": tid,
            "title": up_title,
            "state": new_state,
            "is_ended": 1 if post_ended else 0,
            "aired_count": len(aired),
            "emby_count": emby_cnt,
            "emby_max_season": emby_max_s,
            "missing_count": len(post_missing),
            "scanned_at": scan_ts,
            "completed_at": scan_ts if new_state == "completed" else "",
        }
    )
    return newly_done


def scan_missing_episodes(
    service: Any,
    *,
    library_codes: list[str] | None = None,
    status_filter: str = "all",
    force_refresh: bool = False,
) -> dict[str, Any]:
    if not service._scan_lock.acquire(blocking=False):
        return {"status": "already_running", "scan_progress": dict(service.scan_progress)}

    try:
        tmdb = service.tmdb_resolver.get_tmdb_client()
        if tmdb is None:
            service.scan_progress.update({"running": False, "status": "error", "error": "未配置 TMDB API Key", "current": ""})
            return {"status": "error", "error": "未配置 TMDB API Key", "scan_progress": dict(service.scan_progress)}

        gap_cfg = service.settings_repo.get("gap_check")
        raw_libs = library_codes if library_codes is not None else list(gap_cfg.get("libraries") or [])
        target_libs = [str(x).strip() for x in raw_libs if str(x).strip()]
        if not target_libs:
            service.scan_progress.update(
                {"running": False, "status": "skipped", "error": "未选择媒体库", "current": "", "total": 0, "done": 0}
            )
            return {
                "status": "skipped",
                "reason": "未选择媒体库",
                "total": 0,
                "synced": 0,
                "scan_progress": dict(service.scan_progress),
            }

        rows = service.emby_repo.list_series(library_codes=target_libs, status=status_filter)
        unique_shows: dict[int, dict[str, Any]] = {}
        for r in rows:
            tid = r.get("tmdb_id")
            if tid is None:
                continue
            tid_int = int(tid)
            existing = unique_shows.get(tid_int)
            if existing is None:
                unique_shows[tid_int] = dict(r)
            elif r.get("status") == "Continuing":
                existing["status"] = "Continuing"

        today = date.today().isoformat()
        now_iso = utc_now_iso()
        _, ep_by_tmdb = service.emby_repo.get_all_episodes_map()
        cat_map = {int(c["tmdb_id"]): c for c in service.catalog_repo.list_all() if c.get("tmdb_kind") == "tv"}
        rec_map = service.gap_records_repo.get_all_map() if service.gap_records_repo else {}
        _, ignored_show_ids, ignored_seasons, ignored_eps = service._load_ignore_sets()

        (
            to_scan,
            bootstrap_upserts,
            skipped_completed,
            skipped_cache,
            skipped_ignored,
            newly_completed,
        ) = _select_shows_to_scan(
            unique_shows,
            force_refresh=force_refresh,
            today=today,
            now_iso=now_iso,
            gap_cfg=gap_cfg,
            ep_by_tmdb=ep_by_tmdb,
            cat_map=cat_map,
            rec_map=rec_map,
            ignored_show_ids=ignored_show_ids,
            ignored_seasons=ignored_seasons,
            ignored_eps=ignored_eps,
        )
        if bootstrap_upserts and service.gap_records_repo:
            service.gap_records_repo.upsert_many(bootstrap_upserts)

        total = len(to_scan)
        candidates_total = len(unique_shows)
        service.scan_progress = {
            "running": True,
            "total": total,
            "candidates_total": candidates_total,
            "done": 0,
            "synced": 0,
            "skipped_completed": skipped_completed,
            "skipped_cache": skipped_cache,
            "newly_completed": newly_completed,
            "current": "",
            "errors": 0,
            "last_completed_at": service.scan_progress.get("last_completed_at", ""),
        }

        synced = 0
        errors = 0
        for idx, (tid, show) in enumerate(to_scan, start=1):
            service.scan_progress["done"] = idx - 1
            service.scan_progress["current"] = show.get("title") or str(tid)
            try:
                if _scan_single_show(
                    service,
                    tmdb,
                    tid,
                    show,
                    cached=cat_map.get(tid),
                    today=today,
                    ep_by_tmdb=ep_by_tmdb,
                    ignored_seasons=ignored_seasons,
                    ignored_eps=ignored_eps,
                ):
                    newly_completed += 1
                synced += 1
                service.scan_progress["synced"] = synced
                service.scan_progress["newly_completed"] = newly_completed
            except Exception as exc:
                errors += 1
                service.scan_progress["errors"] = errors
                logger.warning("TMDB 缺集扫描失败 (%s / tmdb=%s): %s", show.get("title"), tid, exc)

        if synced > 0:
            service.tmdb_resolver.refresh_indexes()
        done_at = utc_now_iso()
        final_status = "partial" if errors > 0 else "ok"
        final_err = f"有 {errors} 部剧集核对失败" if errors > 0 else ""
        service.scan_progress = {
            "running": False,
            "status": final_status,
            "error": final_err,
            "total": total,
            "candidates_total": candidates_total,
            "done": total,
            "synced": synced,
            "skipped_completed": skipped_completed,
            "skipped_cache": skipped_cache,
            "newly_completed": newly_completed,
            "current": "",
            "errors": errors,
            "last_completed_at": done_at,
        }
        return {
            "status": final_status,
            "error": final_err,
            "total": total,
            "candidates_total": candidates_total,
            "synced": synced,
            "skipped_completed": skipped_completed,
            "cached": skipped_cache,
            "skipped_ignored": skipped_ignored,
            "newly_completed": newly_completed,
            "errors": errors,
            "scan_progress": dict(service.scan_progress),
        }
    except Exception as exc:
        service.scan_progress.update({"running": False, "status": "error", "error": str(exc)[:240], "current": ""})
        raise
    finally:
        service.scan_progress["running"] = False
        service._scan_lock.release()


def _build_rss_gap_indexes(
    rss_items: list[dict[str, Any]] | None,
    offset_rules: list[dict[str, Any]],
) -> tuple[dict[tuple[str, int, int], list[dict[str, Any]]], dict[tuple[int, int, int], list[dict[str, Any]]]]:
    rss_index_title: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
    rss_index_tmdb: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
    for entry in rss_items or []:
        p = parse_torrent_title(
            entry["raw_title"],
            site_name=entry.get("feed_name", ""),
            rss_category=entry.get("rss_category", ""),
            enclosure_bytes=int(entry.get("enclosure_bytes", 0) or 0),
        )
        if not p.episodes and not p.is_complete_pack:
            continue
        tier, score, label = score_spec(p)
        raw_s = p.season or 1
        e_tid = entry.get("tmdb_id")
        e_tkind = str(entry.get("tmdb_kind") or ("movie" if p.media_type == "movie" else "tv"))
        if e_tkind == "movie":
            continue
        info = {
            "guid_key": entry["guid_key"],
            "feed_name": entry.get("feed_name", ""),
            "raw_title": entry["raw_title"],
            "label": label,
            "tier": tier,
            "score": score,
            "size_gb": p.size_gb,
            "per_episode_gb": p.per_episode_gb,
            "tmdb_id": int(e_tid) if e_tid else None,
            "tmdb_kind": e_tkind,
            "year": p.year,
        }
        if p.is_complete_pack and not p.episodes:
            ms, _ = map_episode_with_offset_rules(
                [p.main_title, entry["raw_title"]], raw_s, 1, offset_rules, tmdb_id=int(e_tid) if e_tid else None
            )
            if e_tid:
                rss_index_tmdb.setdefault((int(e_tid), ms, -1), []).append(info)
            for cand_name in p.all_title_candidates:
                nk = norm_title(cand_name)
                if nk:
                    rss_index_title.setdefault((nk, ms, -1), []).append(info)
            continue

        for ep_num in p.episodes:
            ms, me = map_episode_with_offset_rules(
                [p.main_title, entry["raw_title"]],
                raw_s,
                int(ep_num),
                offset_rules,
                tmdb_id=int(e_tid) if e_tid else None,
            )
            if e_tid:
                rss_index_tmdb.setdefault((int(e_tid), ms, me), []).append(info)
            for cand_name in p.all_title_candidates:
                nk = norm_title(cand_name)
                if nk:
                    rss_index_title.setdefault((nk, ms, me), []).append(info)
    return rss_index_title, rss_index_tmdb


def _match_missing_to_rss(
    show: dict[str, Any],
    tc: dict[str, Any] | None,
    missing_eps: list[dict[str, Any]],
    rss_index_tmdb: dict[tuple[int, int, int], list[dict[str, Any]]],
    rss_index_title: dict[tuple[str, int, int], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    tid = show["tmdb_id"]
    names = [show["title"], show["original_title"]]
    if tc:
        names.extend([tc.get("title") or "", tc.get("original_title") or "", *(tc.get("aliases") or [])])
    norm_names = {norm_title(n) for n in names if n}
    rss_matches: list[dict[str, Any]] = []
    for m_ep in missing_eps:
        cands: list[dict[str, Any]] = []
        seen_g: set[str] = set()
        if tid is not None:
            for ep_k in (m_ep["episode"], -1):
                for hit in rss_index_tmdb.get((int(tid), m_ep["season"], ep_k), []):
                    if hit["guid_key"] not in seen_g:
                        seen_g.add(hit["guid_key"])
                        cands.append(hit)
        for nk in norm_names:
            for ep_k in (m_ep["episode"], -1):
                for hit in rss_index_title.get((nk, m_ep["season"], ep_k), []):
                    if hit["guid_key"] in seen_g:
                        continue
                    hit_tid = hit.get("tmdb_id")
                    if tid is not None and hit_tid is not None and int(hit_tid) != int(tid):
                        continue
                    if hit_tid is None and show.get("year") and hit.get("year"):
                        if abs(int(show["year"]) - int(hit["year"])) > 1:
                            continue
                    seen_g.add(hit["guid_key"])
                    cands.append(hit)
        if cands:
            cands.sort(
                key=lambda x: (
                    int(tid is not None and x.get("tmdb_id") is not None and int(x["tmdb_id"]) == int(tid)),
                    x["tier"],
                    x["score"],
                    x["per_episode_gb"],
                ),
                reverse=True,
            )
            best_hit = cands[0]
            rss_matches.append(
                {
                    "code": m_ep["code"],
                    "guid_key": best_hit["guid_key"],
                    "feed_name": best_hit["feed_name"],
                    "raw_title": best_hit["raw_title"],
                    "label": best_hit["label"],
                    "tier": best_hit["tier"],
                    "score": best_hit["score"],
                    "size_gb": best_hit["size_gb"],
                    "per_episode_gb": best_hit["per_episode_gb"],
                }
            )
    return rss_matches


def _fallback_emby_libraries(service: Any) -> list[dict[str, Any]]:
    libs: list[dict[str, Any]] = []
    emby = service.get_emby_client()
    if emby is None:
        return libs
    try:
        seen_codes: set[str] = set()
        for vf in emby.get_libraries():
            if vf.get("CollectionType") == "movies":
                continue
            vname = vf.get("Name") or ""
            for loc in vf.get("Locations") or []:
                norm_loc = str(loc or "").replace("\\", "/").rstrip("/")
                code = os.path.basename(norm_loc)
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                mapped = LIB_CODE_MAP.get(code)
                libs.append(
                    {
                        "library_code": code,
                        "library_name": vname or (mapped[0] if mapped else code),
                        "category": mapped[1] if mapped else "tv",
                        "series_count": 0,
                    }
                )
    except Exception as exc:
        logger.debug("读取 Emby 媒体库列表失败: %s", exc)
    return libs


def get_gap_report(
    service: Any,
    *,
    library_codes: list[str] | None = None,
    status_filter: str = "all",
    only_missing: bool = True,
    only_in_rss: bool = False,
    include_ignored: bool = False,
    search: str = "",
    rss_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    gap_cfg = service.settings_repo.get("gap_check")
    if library_codes is not None and len(library_codes) == 0:
        series_rows = []
    else:
        target_libs = library_codes if library_codes is not None else list(gap_cfg.get("libraries") or [])
        series_rows = service.emby_repo.list_series(library_codes=target_libs or None, status=status_filter)
    ep_by_sid, ep_by_tmdb = service.emby_repo.get_all_episodes_map()
    cat_map = {(c["tmdb_id"], c["tmdb_kind"]): c for c in service.catalog_repo.list_all()}
    rec_map = service.gap_records_repo.get_all_map() if service.gap_records_repo else {}
    ignore_rows, ignored_show_ids, ignored_seasons, ignored_eps = service._load_ignore_sets()

    grouped_shows: dict[str, dict[str, Any]] = {}
    for row in series_rows:
        tid = row.get("tmdb_id")
        gkey = f"tmdb:{tid}" if tid is not None else f"sid:{row['emby_series_id']}"
        existing = grouped_shows.get(gkey)
        if existing is None:
            grouped_shows[gkey] = {
                "show_key": gkey,
                "tmdb_id": int(tid) if tid is not None else None,
                "emby_series_ids": [row["emby_series_id"]],
                "title": row["title"],
                "original_title": row.get("original_title") or "",
                "year": row.get("year"),
                "library_names": [row.get("library_name") or row.get("library_code") or ""],
                "category": row.get("category") or "tv",
                "status": row.get("status") or "",
            }
        else:
            existing["emby_series_ids"].append(row["emby_series_id"])
            ln = row.get("library_name") or row.get("library_code") or ""
            if ln and ln not in existing["library_names"]:
                existing["library_names"].append(ln)
            if row.get("status") == "Continuing":
                existing["status"] = "Continuing"

    offset_rules = service.renamer_repo.list_rules(enabled_only=True) if service.renamer_repo is not None else []
    rss_index_title, rss_index_tmdb = _build_rss_gap_indexes(rss_items, offset_rules)

    search_low = search.strip().lower()
    items: list[dict[str, Any]] = []
    synced_shows = 0
    completed_shows = 0
    shows_with_gaps = 0
    total_missing_eps = 0
    rss_available_shows = 0

    for show in grouped_shows.values():
        sk = show["show_key"]
        is_ignored = sk in ignored_show_ids
        tid = show["tmdb_id"]
        emby_eps = ep_by_tmdb.get(tid, {}) if tid is not None else ep_by_sid.get(show["emby_series_ids"][0], {})
        tc = cat_map.get((tid, "tv")) if tid is not None else None
        aired_list = extract_aired_dicts(tc)
        tmdb_synced = bool(tc and aired_list)
        if tmdb_synced:
            synced_shows += 1

        missing_eps = (
            compute_missing_episodes(aired_list, emby_eps, ignored_seasons.get(sk, set()), ignored_eps.get(sk, set()))
            if tmdb_synced
            else []
        )

        scan_state = "unscanned"
        if tid is not None:
            rec = rec_map.get(int(tid))
            if is_full_gap_snapshot(tc, rec):
                is_ended = bool((tc or {}).get("is_ended")) or (show.get("status") == "Ended")
                emby_cnt, emby_max_s = positive_emby_stats(emby_eps)
                emby_grew = (rec is not None) and (
                    emby_max_s > int(rec.get("emby_max_season") or 0)
                    or emby_cnt > int(rec.get("emby_count") or 0)
                )
                if is_ended and len(aired_list) > 0 and len(missing_eps) == 0 and not emby_grew:
                    scan_state = "completed"
                    completed_shows += 1
                elif len(missing_eps) > 0:
                    scan_state = "missing"
                else:
                    scan_state = "ongoing"

        if missing_eps and not is_ignored:
            shows_with_gaps += 1
            total_missing_eps += len(missing_eps)

        rss_matches = (
            _match_missing_to_rss(show, tc, missing_eps, rss_index_tmdb, rss_index_title)
            if (missing_eps and (rss_index_tmdb or rss_index_title) and not is_ignored)
            else []
        )
        if rss_matches:
            rss_available_shows += 1
        if search_low and search_low not in f"{show['title']} {show['original_title']} {tid or ''}".lower():
            continue
        if is_ignored and not include_ignored:
            continue
        if only_missing and not missing_eps and not (include_ignored and is_ignored):
            continue
        if only_in_rss and not rss_matches:
            continue

        items.append(
            {
                "show_key": sk,
                "tmdb_id": tid,
                "emby_series_id": show["emby_series_ids"][0] if show.get("emby_series_ids") else "",
                "title": show["title"],
                "year": show["year"],
                "library_names": show["library_names"],
                "category": show["category"],
                "status": show["status"] or (tc.get("status") if tc else ""),
                "tmdb_synced": tmdb_synced,
                "aired_count": len(aired_list),
                "emby_count": len([k for k in emby_eps if k[0] > 0]),
                "missing_count": len(missing_eps),
                "missing_summary": compact_episode_ranges(missing_eps),
                "rss_matches": rss_matches,
                "is_ignored": is_ignored,
                "ignore_id": ignored_show_ids.get(sk),
                "scan_state": scan_state,
            }
        )

    items.sort(
        key=lambda x: (not x["is_ignored"], len(x["rss_matches"]) > 0, x["missing_count"], x["emby_count"], x["show_key"]),
        reverse=True,
    )
    libs = service.emby_repo.library_counts() or _fallback_emby_libraries(service)
    return {
        "summary": {
            "total_shows": len(grouped_shows),
            "synced_shows": synced_shows,
            "completed_shows": completed_shows,
            "shows_with_gaps": shows_with_gaps,
            "total_missing_eps": total_missing_eps,
            "rss_available_shows": rss_available_shows,
            "ignored_count": len(ignore_rows),
        },
        "libraries": libs,
        "scan_progress": dict(service.scan_progress),
        "items": items[:300],
    }

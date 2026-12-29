"""Slow-torrent cross-site failover evaluation and replacement workflow."""

from __future__ import annotations

import logging
from typing import Any

from app.clients.qbittorrent import is_url_jwt_expired
from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.parser import parse_torrent_title
from app.domain.spec import build_spec_profile, match_candidate_to_subscription

logger = logging.getLogger(__name__)

_ACTIVE_DL_STATES = {"downloading", "stalledDL", "metaDL", "forcedDL"}


def find_failover_alternative(wall_service: Any, dl_rec: dict[str, Any]) -> dict[str, Any] | None:
    """Return a viable faster/alternative RSS candidate covering the stalled download record, or None."""
    if wall_service is None:
        return None
    tid = dl_rec.get("tmdb_id")
    if not tid:
        return None
    tid_int = int(tid)
    tkind = str(dl_rec.get("tmdb_kind") or "tv")
    sub = wall_service.subs_repo.get(tid_int, tkind)
    if not sub or sub.get("status") not in ("active", "completed"):
        return None

    old_raw = str(dl_rec.get("raw_title") or "").strip()
    old_site = str(dl_rec.get("site_name") or "").strip().lower()
    target_season = int(dl_rec.get("season") or 1)
    target_eps = {int(x) for x in (dl_rec.get("episodes") or []) if int(x) != 0}

    cat_row = wall_service.catalog_repo.get(tid_int, tkind)
    offset_rules = wall_service.renamer_repo.list_rules(enabled_only=True)
    items = wall_service.rss_items_repo.list_for_tmdb(tid_int, tkind)
    planner = wall_service.planner

    best_row: dict[str, Any] | None = None
    best_rank: tuple[int, int, int, int] = (-1, -1, -1, -1)
    for row in items:
        raw_title = str(row.get("raw_title") or "").strip()
        if not raw_title or raw_title == old_raw:
            continue
        if is_url_jwt_expired(str(row.get("download_url") or "")):
            continue
        seeders = int(row.get("seeders", -1) if row.get("seeders") is not None else -1)
        if seeders == 0:
            continue
        if planner.is_slow_candidate(row):
            continue
        if planner._has_already_pushed(raw_title, guid_key=str(row.get("guid_key") or "")):
            continue

        cand_site = str(row.get("feed_name") or "").strip().lower()
        is_other_site = (not old_site) or (cand_site != old_site)
        if not is_other_site and seeders < 2:
            continue

        parsed = parse_torrent_title(
            raw_title,
            site_name=str(row.get("feed_name") or ""),
            rss_category=str(row.get("rss_category") or ""),
            enclosure_bytes=int(row.get("enclosure_bytes") or 0),
        )
        sp = build_spec_profile(parsed, str(sub.get("category") or "tv"))
        ml = match_candidate_to_subscription(sp, sub)
        if ml <= 0:
            continue

        covers = False
        if tkind == "movie":
            covers = True
        else:
            raw_s = int(parsed.season or 1)
            if parsed.is_complete_pack:
                ms, _ = map_and_normalize_episode(
                    [parsed.main_title, raw_title],
                    raw_s,
                    1,
                    offset_rules,
                    tmdb_id=tid_int,
                    cat_row=cat_row,
                )
                covers = ms == target_season
            elif parsed.episodes:
                for ep_raw in parsed.episodes:
                    ms, me = map_and_normalize_episode(
                        [parsed.main_title, raw_title],
                        raw_s,
                        int(ep_raw),
                        offset_rules,
                        tmdb_id=tid_int,
                        cat_row=cat_row,
                    )
                    if ms == target_season and (not target_eps or -1 in target_eps or me in target_eps):
                        covers = True
                        break
        if not covers:
            continue

        rank = (int(is_other_site), ml, sp.tier, max(0, seeders))
        if rank > best_rank:
            best_rank = rank
            best_row = row
    return best_row


def handle_slow_failover(
    manager: Any,
    *,
    client_cfg: dict[str, Any],
    client_name: str,
    torrent: Any,
    category: str,
    now_ts: float,
    dry_run: bool,
    c_stats: dict[str, Any],
    actions: list[dict[str, Any]],
    deleted_hashes: set[str],
    active_slow_keys: set[str],
    slow_failover_seconds: float,
    search_cooldown_seconds: float,
    slow_speed_bps: int,
    healthy_speed_bps: int,
    slow_max_progress: float,
) -> bool:
    """Detect chase torrents stalled/slow for >=30m and switch to an alternative site when available."""
    if manager.downloads_repo is None or manager.wall_service is None:
        return False
    t_hash = str(getattr(torrent, "hash", "") or "")
    t_state = str(getattr(torrent, "state", "") or "")
    prog = float(getattr(torrent, "progress", 0.0) or 0.0)
    if not t_hash or t_state not in _ACTIVE_DL_STATES or prog >= slow_max_progress:
        return False

    slow_key = f"{client_name}:{t_hash.lower()}"
    dlspeed = int(getattr(torrent, "dlspeed", 0) or 0)
    if dlspeed >= healthy_speed_bps:
        manager._slow_dl_since.pop(slow_key, None)
        return False

    dl_rec = manager.downloads_repo.find_by_hash(t_hash)
    if not dl_rec or dl_rec.get("status") != "pushed" or not dl_rec.get("tmdb_id"):
        return False

    active_slow_keys.add(slow_key)
    prev = manager._slow_dl_since.get(slow_key)
    if prev is None:
        if dlspeed < slow_speed_bps:
            manager._slow_dl_since[slow_key] = (now_ts, prog)
        return False

    first_slow_ts, ref_prog = prev
    elapsed = now_ts - first_slow_ts
    if elapsed < slow_failover_seconds:
        return False

    total_size = int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)
    prog_delta = max(0.0, prog - ref_prog)
    if total_size > 0:
        avg_bps = (prog_delta * total_size) / max(elapsed, 1.0)
        if avg_bps >= slow_speed_bps:
            if dlspeed < slow_speed_bps:
                manager._slow_dl_since[slow_key] = (now_ts, prog)
            else:
                manager._slow_dl_since.pop(slow_key, None)
            return False
    elif prog_delta > 0.10:
        if dlspeed < slow_speed_bps:
            manager._slow_dl_since[slow_key] = (now_ts, prog)
        else:
            manager._slow_dl_since.pop(slow_key, None)
        return False

    tid = int(dl_rec["tmdb_id"])
    tkind = str(dl_rec.get("tmdb_kind") or "tv")
    old_site = str(dl_rec.get("site_name") or "").strip()
    old_raw = str(dl_rec.get("raw_title") or "").strip()

    alt = manager._find_failover_alternative(dl_rec)
    if alt is None:
        last_s = manager._failover_search_ts.get((tid, tkind), 0.0)
        if (now_ts - last_s) >= search_cooldown_seconds:
            manager._failover_search_ts[(tid, tkind)] = now_ts
            try:
                manager.wall_service.rss_ingest.search_missing_via_rss(
                    tid,
                    title=str(dl_rec.get("title") or ""),
                    force=True,
                    tmdb_kind=tkind,
                    exclude_feeds={old_site} if old_site else None,
                    run_auto_download=False,
                )
                alt = manager._find_failover_alternative(dl_rec)
            except Exception as exc:
                logger.debug("慢种跨站补搜失败 (tmdb=%s): %s", tid, exc)

    if alt is None:
        return False

    alt_site = str(alt.get("feed_name") or "").strip()
    if not dry_run:
        manager.wall_service.planner.mark_slow_candidate(raw_title=old_raw)
        dl_id = int(dl_rec["id"])
        push_res: dict[str, Any] = {}
        push_err = ""
        try:
            push_res = manager.wall_service.run_auto_download(
                only_tmdb=(tid, tkind),
                immediate_start=True,
                exclude_hashes={t_hash.lower()},
                exclude_download_ids={dl_id},
                require_disk_ok=True,
            )
        except Exception as exc:
            push_err = str(exc)
            logger.warning("慢种切站推送替代任务失败 (tmdb=%s): %s", tid, exc)

        pushed_ok = (
            not push_err
            and isinstance(push_res, dict)
            and not push_res.get("dry_run")
            and (int(push_res.get("pushed") or 0) + int(push_res.get("upgraded") or 0)) > 0
        )
        if not pushed_ok:
            err_detail = push_err or "; ".join(str(e) for e in (push_res.get("errors") or []) if e) or "替代任务未推送成功"
            logger.warning("慢种切站未完成，保留原任务 (%s): %s", str(getattr(torrent, "name", "") or "")[:60], err_detail)
            manager._slow_dl_since[slow_key] = (now_ts, prog)
            c_stats["failover_failed"] = int(c_stats.get("failover_failed", 0)) + 1
            actions.append(
                {
                    "client": client_name,
                    "action": "slow_failover_failed",
                    "category": category,
                    "name": str(getattr(torrent, "name", "") or "")[:80],
                    "old_site": old_site,
                    "alt_site": alt_site,
                    "error": err_detail[:200],
                    "dry_run": False,
                }
            )
            return False

        manager.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=True)
        manager.downloads_repo.update(dl_id, {"status": "failed", "cleanup_status": "cleaned"})
        manager.qb_repo.delete_seeding_state(f"{client_name}:{t_hash}")
        if manager.pending_ident_repo:
            manager.pending_ident_repo.dismiss_by_hash(t_hash)
        deleted_hashes.add(t_hash)
        manager._slow_dl_since.pop(slow_key, None)
        manager.wall_service.planner.invalidate_qb_inventory()

    c_stats["failover"] = int(c_stats.get("failover", 0)) + 1
    actions.append(
        {
            "client": client_name,
            "action": "slow_failover",
            "category": category,
            "name": str(getattr(torrent, "name", "") or "")[:80],
            "old_site": old_site,
            "alt_site": alt_site,
            "dry_run": dry_run,
        }
    )
    return not dry_run

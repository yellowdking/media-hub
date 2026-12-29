"""Release pushing to qBittorrent, selective pack priority, auto-offset, and superseded cleanup."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlparse

from app.domain.episode_mapping import map_and_normalize_episode, map_episode_with_offset_rules
from app.domain.models import ParsedTorrent, norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import VIDEO_EXTS
from app.domain.spec import SpecProfile, build_spec_profile
from app.domain.target_scope import choose_chase_target, list_chase_targets, logical_mount_root
from app.services.auto_offset import ensure_auto_single_season_offset_rule

logger = logging.getLogger(__name__)
PAUSED_DL_STATES = {"stoppedDL", "pausedDL"}


def site_key(url: str) -> str:
    try:
        host = (urlparse(url or "").netloc or "").split(":")[0].lower()
    except Exception:
        return ""
    for prefix in ("rss.", "www."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host


def can_supersede_record(old_rec: dict[str, Any] | None, new_season: int, new_eps: list[int]) -> bool:
    """Return True only when the replacement covers all episodes of the old download record."""
    if not old_rec or not old_rec.get("id"):
        return False
    if int(old_rec.get("season") or 1) != int(new_season):
        return False
    clean_new = [int(x) for x in (new_eps or [])]
    if not clean_new:
        return False
    if clean_new == [-1]:
        return True
    old_eps = [int(x) for x in (old_rec.get("episodes") or [])]
    if not old_eps or old_eps == [-1]:
        return False
    return set(old_eps).issubset(set(clean_new))


def delete_old_if_paused_zero(
    planner: Any,
    *,
    old_records: list[dict[str, Any]],
    qb_torrents_cache: dict[str, dict[str, Any]],
    only_if_paused_zero: bool = False,
) -> None:
    seen_old: set[int] = set()
    for orec in old_records:
        if not orec or not orec.get("id") or not orec.get("torrent_hash"):
            continue
        oid = int(orec["id"])
        if oid in seen_old:
            continue
        seen_old.add(oid)
        old_qb = str(orec.get("qb_client") or "").strip()
        old_hash = str(orec.get("torrent_hash") or "").strip()
        deleted_now = False
        old_cfg = planner.qb_repo.get_client(old_qb) if old_qb else None
        if old_cfg and old_hash:
            if old_qb not in qb_torrents_cache:
                try:
                    qb_torrents_cache[old_qb] = {t.hash: t for t in planner.qb_pool.list_torrents(old_cfg)}
                except Exception:
                    qb_torrents_cache[old_qb] = {}
            old_t = qb_torrents_cache[old_qb].get(old_hash)
            if old_t is not None:
                st = str(getattr(old_t, "state", "") or "")
                prog = float(getattr(old_t, "progress", 0.0) or 0.0)
                if st in PAUSED_DL_STATES and prog <= 0.001:
                    try:
                        planner.qb_pool.delete_torrent(old_cfg, old_hash, delete_files=True)
                        planner.qb_repo.delete_seeding_state(f"{old_qb}:{old_hash}")
                        planner.pending_ident_repo.dismiss_by_hash(old_hash)
                        planner.downloads_repo.update(oid, {"status": "cleaned", "cleanup_status": "cleaned"})
                        deleted_now = True
                    except Exception as exc:
                        logger.warning("立即清理 0%% 暂停旧种失败 (%s): %s", old_hash, exc)
                elif not only_if_paused_zero and st not in PAUSED_DL_STATES and 0.0 < prog < 0.85:
                    pause_fn = getattr(planner.qb_pool, "pause_torrent", None)
                    if callable(pause_fn):
                        try:
                            pause_fn(old_cfg, old_hash)
                        except Exception as exc:
                            logger.debug("暂停被洗版下载中旧种失败 (%s): %s", old_hash, exc)
        if not deleted_now and not only_if_paused_zero:
            planner.downloads_repo.update(oid, {"cleanup_status": "waiting_new_complete"})


def apply_pack_selective_priority(
    planner: Any,
    *,
    qb_cfg: dict[str, Any],
    torrent_hash: str,
    tmdb_id: int | None,
    wanted_eps: list[int],
    offset_rules: list[dict[str, Any]],
) -> None:
    set_fp = getattr(planner.qb_pool, "set_file_priority", None)
    list_files_fn = getattr(planner.qb_pool, "list_torrent_files", None)
    if not callable(set_fp) or not callable(list_files_fn):
        return
    try:
        raw_files = list_files_fn(qb_cfg, torrent_hash)
    except Exception:
        return
    wanted_set = {int(e) for e in wanted_eps if int(e) > 0}
    if not wanted_set:
        return
    keep_ids: list[int] = []
    skip_ids: list[int] = []
    for idx, f in enumerate(raw_files):
        fname = str(getattr(f, "name", "") or "").replace("\\", "/")
        if not fname or not any(fname.lower().endswith(ext) for ext in VIDEO_EXTS):
            continue
        f_idx = int(getattr(f, "index", idx))
        fp = parse_torrent_title(fname.rsplit("/", 1)[-1])
        if not fp.episodes:
            keep_ids.append(f_idx)
            continue
        f_season = int(fp.season or 1)
        mapped_eps = {
            map_episode_with_offset_rules([fname, fp.main_title], f_season, int(e), offset_rules, tmdb_id=tmdb_id)[1]
            for e in fp.episodes
            if int(e) > 0
        }
        if mapped_eps and not (mapped_eps & wanted_set):
            skip_ids.append(f_idx)
        else:
            keep_ids.append(f_idx)
    if skip_ids and keep_ids:
        try:
            set_fp(qb_cfg, torrent_hash, skip_ids, 0)
        except Exception as exc:
            logger.debug("全集包按需跳过已有集失败 (%s): %s", torrent_hash, exc)


def _post_add_torrent_setup(
    planner: Any,
    *,
    qb_cfg: dict[str, Any],
    qb_name: str,
    category: str,
    save_path: str,
    torrent_hash: str,
    row: dict[str, Any],
    parsed: ParsedTorrent,
    tmdb_id: int | None,
    episodes: list[int],
    wanted_eps: list[int] | None,
    offset_rules: list[dict[str, Any]] | None,
    add_paused: bool,
    disk_ok: bool,
    immediate_start: bool,
) -> None:
    if (
        (parsed.is_complete_pack or len([int(x) for x in episodes if int(x) > 0]) >= 2)
        and wanted_eps
        and episodes
        and {int(x) for x in wanted_eps} < {int(x) for x in episodes if int(x) > 0}
    ):
        apply_pack_selective_priority(
            planner,
            qb_cfg=qb_cfg,
            torrent_hash=torrent_hash,
            tmdb_id=tmdb_id,
            wanted_eps=wanted_eps,
            offset_rules=offset_rules or planner.renamer_repo.list_rules(enabled_only=True),
        )
    if planner.renamer_service is not None:
        try:
            t_list = planner.qb_pool.list_torrents(qb_cfg)
            t_obj = next((t for t in t_list if t.hash == torrent_hash), None)
            if t_obj is None:
                t_obj = SimpleNamespace(
                    hash=torrent_hash,
                    name=row["raw_title"],
                    save_path=save_path,
                    state="stoppedDL",
                    progress=0.0,
                )
            planner.renamer_service.rename_torrent_pre_download(qb_cfg, t_obj, known_tmdb_id=tmdb_id)
        except Exception as exc:
            logger.warning("添加种子后预重命名失败 (%s): %s", torrent_hash, exc)
    if not (add_paused and disk_ok):
        return
    should_resume_now = bool(immediate_start)
    if not should_resume_now:
        mode_cfg = planner.settings_repo.get("mode")
        if not bool(mode_cfg.get("qb_manager_dry_run", True)) and not bool(mode_cfg.get("renamer_dry_run", True)):
            rule = next(
                (
                    r
                    for r in planner.qb_repo.list_rules(client_name=qb_name, enabled_only=True)
                    if (r.get("category") or "").strip().lower() == category.lower()
                ),
                None,
            )
            delay_h = float((rule or {}).get("delay_start_hours") or 0)
            should_resume_now = delay_h <= 0
    if should_resume_now:
        resume_fn = getattr(planner.qb_pool, "resume_torrent", None)
        if callable(resume_fn):
            try:
                resume_fn(qb_cfg, torrent_hash)
            except Exception as exc:
                logger.warning("预改名后立即启动下载失败 (%s): %s", torrent_hash, exc)


def _deduct_pushed_metrics(
    eff_metrics: dict[str, dict[str, Any]],
    chosen_target: dict[str, Any] | None,
    qb_name: str,
    save_path: str,
    req_bytes: int,
) -> None:
    target_metric_key = f"id:{chosen_target['id']}" if chosen_target and chosen_target.get("id") else ""
    chosen_root = logical_mount_root(save_path)
    for mk, mval in eff_metrics.items():
        if not mk.startswith("id:") or not isinstance(mval, dict):
            continue
        if mk == target_metric_key:
            mval["unfinished_chase_count"] = int(mval.get("unfinished_chase_count", 0)) + 1
            if mval.get("effective_free_bytes") is not None:
                mval["effective_free_bytes"] = max(0, int(mval["effective_free_bytes"]) - req_bytes)
        elif mval.get("qb_client") == qb_name and (
            not chosen_root or not mval.get("mount_root") or mval.get("mount_root") == chosen_root
        ):
            if mval.get("effective_free_bytes") is not None:
                mval["effective_free_bytes"] = max(0, int(mval["effective_free_bytes"]) - req_bytes)
    if qb_name in eff_metrics:
        eff_metrics[qb_name]["unfinished_chase_count"] = int(eff_metrics[qb_name].get("unfinished_chase_count", 0)) + 1
        if eff_metrics[qb_name].get("effective_free_bytes") is not None:
            eff_metrics[qb_name]["effective_free_bytes"] = max(
                0, int(eff_metrics[qb_name]["effective_free_bytes"]) - req_bytes
            )


def _add_torrent_live(
    planner: Any,
    *,
    row: dict[str, Any],
    parsed: ParsedTorrent,
    tmdb_id: int | None,
    episodes: list[int],
    wanted_eps: list[int] | None,
    offset_rules: list[dict[str, Any]] | None,
    chosen_target: dict[str, Any] | None,
    qb_name: str,
    category: str,
    save_path: str,
    add_paused: bool,
    uncertain: bool,
    req_bytes: int,
    min_free_gb: float,
    metric_disk_ok: bool,
    eff_metrics: dict[str, dict[str, Any]],
    site_last_push: dict[str, float] | None,
    immediate_start: bool,
    require_disk_ok: bool,
    check_disk_space_fn: Callable[..., tuple[bool, Any]],
) -> str:
    if not qb_name:
        raise ValueError("未配置追更下载路径与分类")
    qb_cfg = planner.qb_repo.get_client(qb_name)
    if not qb_cfg:
        raise ValueError(f"qBittorrent 客户端 {qb_name} 不存在")
    if not row.get("download_url"):
        raise ValueError("种子缺少下载链接")
    chosen_metric = (eff_metrics.get(f"id:{chosen_target['id']}") if chosen_target else None) or eff_metrics.get(qb_name) or {}
    if chosen_metric.get("effective_free_bytes") is not None:
        disk_ok = metric_disk_ok
    else:
        disk_ok, _ = check_disk_space_fn(
            save_path,
            req_bytes,
            min_free_gb,
            qb_pool=None if (chosen_target and f"id:{chosen_target['id']}" in eff_metrics) or qb_name in eff_metrics else planner.qb_pool,
            qb_cfg=qb_cfg,
        )
    if require_disk_ok and not disk_ok:
        raise RuntimeError("磁盘空间不足，跳过推送")
    feed = planner.feeds_repo.get(int(row["feed_id"])) if row.get("feed_id") else None
    dl_proxy = planner._global_proxy() if (feed and feed.get("use_proxy")) else ""
    dl_cookie = str((feed or {}).get("site_cookie") or "").strip()
    dl_url = str(row["download_url"])
    dom = site_key((feed or {}).get("url") or dl_url) if dl_url.lower().startswith(("http://", "https://")) else ""
    if dom and site_last_push is not None and planner.same_site_push_delay > 0:
        last_p = site_last_push.get(dom, 0.0)
        wait_s = planner.same_site_push_delay - (time.monotonic() - last_p)
        if wait_s > 0:
            time.sleep(min(wait_s, 2.0))
    if dom and site_last_push is not None:
        site_last_push[dom] = time.monotonic()
    add_kwargs: dict[str, Any] = {
        "urls": dl_url,
        "proxy": dl_proxy,
        "category": category,
        "save_path": save_path,
        "is_paused": True if (uncertain or not disk_ok) else add_paused,
    }
    if dl_cookie:
        add_kwargs["cookie"] = dl_cookie
    torrent_hash = planner.qb_pool.add_torrent(qb_cfg, **add_kwargs)
    if not torrent_hash:
        raise RuntimeError("推送种子到 qBittorrent 未返回有效 Hash")
    if (uncertain or add_paused or not disk_ok) and not uncertain:
        _post_add_torrent_setup(
            planner,
            qb_cfg=qb_cfg,
            qb_name=qb_name,
            category=category,
            save_path=save_path,
            torrent_hash=torrent_hash,
            row=row,
            parsed=parsed,
            tmdb_id=tmdb_id,
            episodes=episodes,
            wanted_eps=wanted_eps,
            offset_rules=offset_rules,
            add_paused=add_paused,
            disk_ok=disk_ok,
            immediate_start=immediate_start,
        )
    return torrent_hash


def push_release(
    planner: Any,
    *,
    row: dict[str, Any],
    parsed: ParsedTorrent,
    spec: SpecProfile,
    tmdb_id: int | None,
    tmdb_kind: str,
    title: str,
    season: int,
    episodes: list[int],
    match_level: int,
    is_upgrade: bool = False,
    old_rec: dict[str, Any] | None = None,
    extra_superseded: list[dict[str, Any]] | None = None,
    redundant_paused_recs: list[dict[str, Any]] | None = None,
    media_category: str = "",
    dry_run: bool,
    wanted_eps: list[int] | None = None,
    offset_rules: list[dict[str, Any]] | None = None,
    client_metrics: dict[str, dict[str, Any]] | None = None,
    site_last_push: dict[str, float] | None = None,
    immediate_start: bool = False,
    require_disk_ok: bool = False,
    check_disk_space_fn: Callable[..., tuple[bool, Any]],
) -> dict[str, Any]:
    chase_targets = list_chase_targets(planner.settings_repo)
    req_bytes = int(row.get("enclosure_bytes") or parsed.size_bytes or 0)
    is_large_pack = bool(parsed.is_complete_pack) or episodes == [-1] or len(episodes) >= 6

    dt_cfg = planner.settings_repo.get("download_target")
    min_free_gb = float(dt_cfg.get("min_free_disk_gb", 50) or 0) if isinstance(dt_cfg, dict) else 50.0
    balance_mode = str(dt_cfg.get("balance_mode") or "load_balance") if isinstance(dt_cfg, dict) else "load_balance"
    large_torrent_gb = float(dt_cfg.get("large_torrent_gb", 15) or 0) if isinstance(dt_cfg, dict) else 15.0

    eff_metrics = (
        client_metrics
        if client_metrics is not None
        else (planner._collect_client_metrics(chase_targets) if chase_targets else {})
    )
    chosen_target, metric_disk_ok, _ = choose_chase_target(
        chase_targets,
        media_category=media_category,
        required_bytes=req_bytes,
        is_large_pack=is_large_pack,
        min_free_gb=min_free_gb,
        balance_mode=balance_mode,
        large_torrent_gb=large_torrent_gb,
        client_metrics=eff_metrics,
    )
    qb_name = (chosen_target["qb_client"] if chosen_target else "").strip()
    category = (chosen_target["category"] if chosen_target else "").strip()
    save_path = (chosen_target["save_path"] if chosen_target else "").strip()
    add_paused = bool(chosen_target.get("add_paused", True)) if chosen_target else True

    rename_cfg = planner.settings_repo.get("tmdb_rename")
    hold_unident = bool(rename_cfg.get("enabled", True)) and bool(rename_cfg.get("block_unidentified_start", True))
    uncertain = tmdb_id is None and hold_unident

    torrent_hash = ""
    if not dry_run:
        torrent_hash = _add_torrent_live(
            planner,
            row=row,
            parsed=parsed,
            tmdb_id=tmdb_id,
            episodes=episodes,
            wanted_eps=wanted_eps,
            offset_rules=offset_rules,
            chosen_target=chosen_target,
            qb_name=qb_name,
            category=category,
            save_path=save_path,
            add_paused=add_paused,
            uncertain=uncertain,
            req_bytes=req_bytes,
            min_free_gb=min_free_gb,
            metric_disk_ok=metric_disk_ok,
            eff_metrics=eff_metrics,
            site_last_push=site_last_push,
            immediate_start=immediate_start,
            require_disk_ok=require_disk_ok,
            check_disk_space_fn=check_disk_space_fn,
        )

    rec = planner.downloads_repo.create(
        {
            "tmdb_id": tmdb_id,
            "tmdb_kind": tmdb_kind,
            "title": title,
            "season": season,
            "episodes": episodes,
            "spec_key": spec.spec_key,
            "match_level": match_level,
            "torrent_hash": torrent_hash,
            "qb_client": qb_name,
            "category": category,
            "save_path": save_path,
            "raw_title": row["raw_title"],
            "site_name": row.get("feed_name", ""),
            "download_url": row.get("download_url", ""),
            "resolution": spec.resolution,
            "is_hdr": spec.is_hdr,
            "is_hfr": spec.is_hfr,
            "platform": spec.platform,
            "per_episode_gb": parsed.per_episode_gb,
            "quality_tier": spec.tier,
            "quality_score": spec.score,
            "is_upgrade": is_upgrade,
            "supersedes_id": old_rec["id"] if (is_upgrade and can_supersede_record(old_rec, season, episodes)) else None,
            "status": "dry_run" if dry_run else "pushed",
            "cleanup_status": "none",
        }
    )
    _deduct_pushed_metrics(eff_metrics, chosen_target, qb_name, save_path, req_bytes)

    safe_superseded = [
        o for o in [*([old_rec] if old_rec else []), *(extra_superseded or [])]
        if can_supersede_record(o, season, episodes)
    ]
    if not dry_run and is_upgrade and safe_superseded:
        delete_old_if_paused_zero(planner, old_records=safe_superseded, qb_torrents_cache={})
    safe_redundant = [o for o in (redundant_paused_recs or []) if can_supersede_record(o, season, episodes)]
    if not dry_run and safe_redundant:
        delete_old_if_paused_zero(planner, old_records=safe_redundant, qb_torrents_cache={}, only_if_paused_zero=True)

    if not dry_run and uncertain:
        nk = norm_title(title) or torrent_hash or row["raw_title"][:40]
        planner.pending_ident_repo.upsert_pending(
            {
                "norm_key": nk,
                "torrent_hash": torrent_hash,
                "qb_client": qb_name,
                "download_id": rec["id"],
                "raw_title": row["raw_title"],
                "title_guess": title,
                "title_en": parsed.title_en,
                "year": parsed.year,
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
                "reason": "TMDB 未识别，已保持暂停",
            }
        )
    return rec


def try_auto_offset(
    planner: Any,
    *,
    tid: int,
    tkind: str,
    parsed: ParsedTorrent,
    row: dict[str, Any],
    offset_rules: list[dict[str, Any]],
    media_cat: str,
    dry_run: bool,
) -> bool:
    if tkind != "tv" or tid <= 0 or int(parsed.season or 1) < 2:
        return False
    rule_row, created_new = ensure_auto_single_season_offset_rule(
        renamer_repo=planner.renamer_repo,
        tmdb_resolver=planner.tmdb_resolver,
        tmdb_id=int(tid),
        tmdb_kind=tkind,
        raw_season=int(parsed.season or 1),
        raw_episodes=list(parsed.episodes or []),
        text_candidates=[parsed.main_title, str(row.get("raw_title") or "")],
        title_en=parsed.title_en,
        title_cn=parsed.title_cn,
        main_title=parsed.main_title,
        pub_date=row.get("pub_date"),
        source_year=parsed.year,
        is_complete_pack=parsed.is_complete_pack,
        pack_episode_count=parsed.pack_episode_count,
        parsed_media_type=media_cat,
        existing_rules=offset_rules if dry_run else None,
        persist=not dry_run,
    )
    if not rule_row:
        return False
    rid = rule_row.get("id")
    if rid is not None:
        if not any(r.get("id") == rid for r in offset_rules):
            offset_rules.append(rule_row)
    else:
        offset_rules.append(rule_row)
    if created_new and planner.renamer_service is not None and hasattr(planner.renamer_service, "invalidate_cache"):
        planner.renamer_service.invalidate_cache()
    return True


def _resolve_single_release_eps(
    planner: Any,
    *,
    row: dict[str, Any],
    parsed: ParsedTorrent,
    tid: int | None,
    tkind: str,
    category: str,
    cat_row: dict[str, Any] | None,
    offset_rules: list[dict[str, Any]],
    dry_run: bool,
) -> tuple[int, list[int]]:
    raw_s = int(parsed.season or 1)
    if parsed.episodes:
        mapped = [
            map_and_normalize_episode(
                [parsed.main_title, row["raw_title"]],
                raw_s,
                int(ep),
                offset_rules,
                tmdb_id=int(tid) if tid else None,
                cat_row=cat_row,
            )
            for ep in parsed.episodes
        ]
        push_season = mapped[0][0]
        if (
            tid is not None
            and tkind == "tv"
            and raw_s >= 2
            and push_season == raw_s
            and try_auto_offset(
                planner,
                tid=int(tid),
                tkind=tkind,
                parsed=parsed,
                row=row,
                offset_rules=offset_rules,
                media_cat=category,
                dry_run=dry_run,
            )
        ):
            mapped = [
                map_and_normalize_episode(
                    [parsed.main_title, row["raw_title"]],
                    raw_s,
                    int(ep),
                    offset_rules,
                    tmdb_id=int(tid),
                    cat_row=cat_row,
                )
                for ep in parsed.episodes
            ]
            push_season = mapped[0][0]
        return push_season, sorted({ep_i for _, ep_i in mapped})
    if tkind == "movie":
        return raw_s, [0]
    if parsed.is_complete_pack:
        push_season, _ = map_and_normalize_episode(
            [parsed.main_title, row["raw_title"]],
            raw_s,
            1,
            offset_rules,
            tmdb_id=int(tid) if tid else None,
            cat_row=cat_row,
        )
        if (
            tid is not None
            and tkind == "tv"
            and raw_s >= 2
            and push_season == raw_s
            and try_auto_offset(
                planner,
                tid=int(tid),
                tkind=tkind,
                parsed=parsed,
                row=row,
                offset_rules=offset_rules,
                media_cat=category,
                dry_run=dry_run,
            )
        ):
            push_season, _ = map_and_normalize_episode(
                [parsed.main_title, row["raw_title"]],
                raw_s,
                1,
                offset_rules,
                tmdb_id=int(tid),
                cat_row=cat_row,
            )
        push_eps = list(range(1, int(parsed.pack_episode_count) + 1)) if parsed.pack_episode_count > 0 else [-1]
        return push_season, push_eps
    return raw_s, []


def push_single_release(planner: Any, guid_key: str) -> dict[str, Any]:
    row = planner.rss_items_repo.get(guid_key)
    if not row:
        raise ValueError("RSS 缓存条目不存在")
    mode_cfg = planner.settings_repo.get("mode")
    dry_run = bool(mode_cfg.get("auto_download_dry_run", True))
    parsed = parse_torrent_title(
        row["raw_title"],
        site_name=row.get("feed_name", ""),
        rss_category=row.get("rss_category", ""),
        enclosure_bytes=int(row.get("enclosure_bytes", 0) or 0),
    )
    tid = row.get("tmdb_id")
    tkind = row.get("tmdb_kind") or ("movie" if parsed.media_type == "movie" else "tv")
    if tid is None:
        res = planner.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
        if res.get("confident") and res.get("tmdb_id"):
            tid = int(res["tmdb_id"])
            tkind = str(res["tmdb_kind"])
            planner.rss_items_repo.bind_tmdb_for_guid_keys([guid_key], tid, tkind)
    cat_row = planner.catalog_repo.get(int(tid), tkind) if tid is not None else None
    if (
        tid is not None
        and tkind == "tv"
        and parsed.episodes
        and (int(parsed.season or 1) >= 2 or max(parsed.episodes) > 12)
    ):
        cat_row = planner.tmdb_resolver.ensure_seasons_meta(int(tid), tkind, parsed.media_type) or cat_row
    category = (cat_row or {}).get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv")
    sp = build_spec_profile(parsed, category)

    offset_rules = planner.renamer_repo.list_rules(enabled_only=True)
    push_season, push_eps = _resolve_single_release_eps(
        planner,
        row=row,
        parsed=parsed,
        tid=int(tid) if tid is not None else None,
        tkind=tkind,
        category=category,
        cat_row=cat_row,
        offset_rules=offset_rules,
        dry_run=dry_run,
    )
    rec = planner.push_release(
        row=row,
        parsed=parsed,
        spec=sp,
        tmdb_id=int(tid) if tid is not None else None,
        tmdb_kind=tkind,
        title=(cat_row or {}).get("title") or parsed.title_cn or parsed.title_en or parsed.main_title,
        season=push_season,
        episodes=push_eps,
        match_level=2,
        media_category=category,
        dry_run=dry_run,
    )
    return {"dry_run": dry_run, "record": rec}


def cleanup_superseded(planner: Any) -> dict[str, Any]:
    with planner._download_lock:
        dry_run = bool(planner.settings_repo.get("mode").get("auto_download_dry_run", True))
        waiting = planner.downloads_repo.list_waiting_cleanup()
        clients = {c["name"]: c for c in planner.qb_repo.list_clients(enabled_only=True)}
        torrents_cache: dict[str, dict[str, Any] | None] = {}
        cleaned = 0
        pending = 0

        all_with_tmdb = planner.downloads_repo.list_with_tmdb(limit=500)
        for old_dl in waiting:
            raw_repls = planner.downloads_repo.find_replacements(int(old_dl["id"]))
            repls = [
                r
                for r in raw_repls
                if can_supersede_record(old_dl, int(r.get("season") or 1), r.get("episodes") or [])
            ]
            if raw_repls and not repls:
                if not dry_run:
                    planner.downloads_repo.update(int(old_dl["id"]), {"cleanup_status": "none"})
                continue
            if not repls:
                repls = [
                    r
                    for r in all_with_tmdb
                    if r.get("is_upgrade")
                    and r.get("tmdb_id") == old_dl.get("tmdb_id")
                    and r.get("tmdb_kind") == old_dl.get("tmdb_kind")
                    and int(r.get("season") or 1) == int(old_dl.get("season") or 1)
                    and r.get("status") in ("pushed", "completed")
                    and int(r["id"]) > int(old_dl["id"])
                    and can_supersede_record(old_dl, int(r.get("season") or 1), r.get("episodes") or [])
                ]
            if not repls:
                pending += 1
                continue
            new_dl = repls[0]
            new_qb, new_hash = new_dl.get("qb_client") or "", new_dl.get("torrent_hash") or ""
            old_qb, old_hash = old_dl.get("qb_client") or "", old_dl.get("torrent_hash") or ""
            if not new_hash or new_qb not in clients or not old_hash or old_qb not in clients:
                pending += 1
                continue
            for qbn in (new_qb, old_qb):
                if qbn not in torrents_cache:
                    try:
                        torrents_cache[qbn] = {t.hash: t for t in planner.qb_pool.list_torrents(clients[qbn])}
                    except Exception:
                        torrents_cache[qbn] = None
            old_map = torrents_cache.get(old_qb)
            new_map = torrents_cache.get(new_qb)
            if old_map is None or new_map is None:
                pending += 1
                continue
            old_t = old_map.get(old_hash)
            if old_t is None:
                if not dry_run:
                    planner.downloads_repo.update(int(old_dl["id"]), {"status": "cleaned", "cleanup_status": "cleaned"})
                cleaned += 1
                continue
            new_t = new_map.get(new_hash)
            old_paused_zero = (
                str(getattr(old_t, "state", "") or "") in PAUSED_DL_STATES
                and float(getattr(old_t, "progress", 0.0) or 0.0) <= 0.001
            )
            if not new_t or (float(new_t.progress) < 1.0 and not old_paused_zero):
                pending += 1
                continue
            if not dry_run:
                try:
                    planner.qb_pool.delete_torrent(clients[old_qb], old_hash, delete_files=True)
                    planner.qb_repo.delete_seeding_state(f"{old_qb}:{old_hash}")
                    planner.downloads_repo.update(int(old_dl["id"]), {"status": "cleaned", "cleanup_status": "cleaned"})
                except Exception as exc:
                    logger.warning("清理旧种失败 (%s): %s", old_dl["id"], exc)
                    pending += 1
                    continue
            cleaned += 1

        return {"dry_run": dry_run, "cleaned": cleaned, "pending": pending}

"""qBittorrent pre-download rename planning, instant watcher, and add-hook handlers."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from app.domain.episode_mapping import (
    matches_offset_pattern,
    matches_offset_qualifiers,
    normalize_tmdb_season_episode,
)
from app.domain.models import RenameRuleConfig, norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import (
    VIDEO_EXTS,
    compute_new_filename,
    extract_tmdb_id_from_text,
    has_tmdb_tag,
    plan_qb_torrent_renames,
)
from app.domain.target_scope import is_torrent_in_chase_scope, list_chase_targets
from app.services.auto_offset import ensure_auto_single_season_offset_rule
from app.services.tmdb_resolver import is_same_show_dub_variant

logger = logging.getLogger(__name__)
QB_SKIP_RENAME_STATES = frozenset(
    {"metaDL", "moving", "checkingDL", "checkingUP", "checkingResumeData", "allocating", "error", "missingFiles"}
)


def _resolve_qb_tmdb_id(
    service: Any,
    *,
    t_hash: str,
    t_name: str,
    rel_files: list[str],
    known_tmdb_id: int | None,
    manual_override: bool,
    tmdb_enabled: bool,
    tmdb_dir_ok: bool,
    all_downloads: list[dict[str, Any]] | None,
    all_rss: list[dict[str, Any]] | None,
) -> tuple[int | None, str]:
    resolved_tid = int(known_tmdb_id) if known_tmdb_id else None
    resolved_title = t_name
    local_res: dict[str, Any] = {}
    if not manual_override and service.tmdb_resolver is not None:
        cand_texts = [t_name]
        if "/" in rel_files[0]:
            cand_texts.append(rel_files[0].split("/", 1)[0])
        video_name = ""
        for rf in rel_files:
            if Path(rf).suffix.lower() in VIDEO_EXTS:
                video_name = Path(rf).name
                cand_texts.append(video_name)
                break
        probe_order = list(cand_texts)
        if video_name and not parse_torrent_title(service._strip_tmdb_tag(t_name)).episodes:
            if parse_torrent_title(service._strip_tmdb_tag(video_name)).episodes:
                probe_order = [video_name, *[x for x in cand_texts if x != video_name]]
        for ct in probe_order:
            clean_ct = service._strip_tmdb_tag(ct)
            if not clean_ct:
                continue
            lr = service.tmdb_resolver.resolve_parsed(parse_torrent_title(clean_ct), allow_api=False)
            if lr.get("confident") and lr.get("tmdb_id"):
                local_res = lr
                break
        if resolved_tid is not None and local_res.get("tmdb_id") and int(local_res["tmdb_id"]) != resolved_tid:
            known_matches_torrent = False
            cat_repo = getattr(service.tmdb_resolver, "catalog_repo", None)
            if cat_repo is not None:
                known_refs: list[str] = []
                known_tv_row = cat_repo.get(resolved_tid, "tv")
                local_tv_row = cat_repo.get(int(local_res["tmdb_id"]), "tv")
                if is_same_show_dub_variant(known_tv_row, local_tv_row):
                    known_matches_torrent = True
                if not known_matches_torrent:
                    for tk in ("tv", "movie"):
                        krow = known_tv_row if tk == "tv" else cat_repo.get(resolved_tid, tk)
                        if krow:
                            known_refs.extend(
                                [
                                    str(krow.get("title") or ""),
                                    str(krow.get("original_title") or ""),
                                    *(str(a or "") for a in (krow.get("aliases") or [])),
                                ]
                            )
                    if known_refs:
                        known_matches_torrent = service._titles_consistent_with_torrent(cand_texts, known_refs)
            if not known_matches_torrent:
                logger.warning(
                    "下载前重命名拦截 TMDB 错位 (%s): 传入 %s，片名匹配 %s，已自动纠正",
                    t_name,
                    resolved_tid,
                    local_res["tmdb_id"],
                )
                resolved_tid = int(local_res["tmdb_id"])
                resolved_title = str(local_res.get("title") or t_name)

    if tmdb_enabled and tmdb_dir_ok and resolved_tid is None:
        if local_res.get("confident") and local_res.get("tmdb_id"):
            resolved_tid = int(local_res["tmdb_id"])
            resolved_title = str(local_res.get("title") or t_name)
        if resolved_tid is None:
            existing_tags = {tid for rf in rel_files if (tid := extract_tmdb_id_from_text(rf)) is not None}
            if len(existing_tags) == 1:
                resolved_tid = next(iter(existing_tags))
        if resolved_tid is None and service.downloads_repo:
            dl_rec = service.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                if manual_override or service._titles_consistent_with_torrent(
                    [t_name, *rel_files[:2]],
                    [str(dl_rec.get("raw_title") or ""), str(dl_rec.get("title") or "")],
                ):
                    resolved_tid = int(dl_rec["tmdb_id"])
                    resolved_title = str(dl_rec.get("title") or t_name)
        if resolved_tid is None:
            dls = all_downloads if all_downloads is not None else (
                service.downloads_repo.list_with_tmdb() if service.downloads_repo else []
            )
            rss = all_rss if all_rss is not None else (
                service.rss_items_repo.list(limit=800) if service.rss_items_repo else []
            )
            candidates = [t_name]
            if "/" in rel_files[0]:
                candidates.append(rel_files[0].split("/", 1)[0])
            for rf in rel_files:
                if Path(rf).suffix.lower() in VIDEO_EXTS:
                    candidates.append(Path(rf).name)
                    break
            if service.rss_rules_repo is not None and t_hash:
                rh = service.rss_rules_repo.find_history_by_hash(t_hash)
                if (
                    rh
                    and rh.get("raw_title")
                    and service._titles_consistent_with_torrent([t_name, *rel_files[:2]], [str(rh["raw_title"])])
                ):
                    candidates.insert(0, str(rh["raw_title"]))
            for cand in candidates:
                if not cand:
                    continue
                res = service._resolve_media_entry(cand, dls, rss)
                if res:
                    resolved_tid, resolved_title = res
                    break
    return resolved_tid, resolved_title


def _filter_and_guard_qb_rules(
    service: Any,
    *,
    matched_rules: list[RenameRuleConfig],
    match_refs: list[str],
    rel_files: list[str],
    t_hash: str,
    resolved_tid: int | None,
) -> tuple[list[RenameRuleConfig], list[int]]:
    eff_rules: list[RenameRuleConfig] = []
    eligible_rule_ids: list[int] = []
    for r in matched_rules:
        if r.id is not None and r.source_season == r.target_season and service.renamer_repo.is_qb_applied(r.id, t_hash):
            continue
        tmdb_hit = bool(r.tmdb_id and resolved_tid and int(r.tmdb_id) == int(resolved_tid)) and matches_offset_qualifiers(
            r.match_pattern, match_refs
        )
        if r.tmdb_id is not None:
            if tmdb_hit:
                eff_rules.append(replace(r, match_pattern=""))
                if r.id is not None:
                    eligible_rule_ids.append(r.id)
            elif resolved_tid is None and r.match_pattern and any(
                matches_offset_pattern(r.match_pattern, ref) for ref in match_refs if ref
            ):
                eff_rules.append(replace(r, match_pattern=""))
                if r.id is not None:
                    eligible_rule_ids.append(r.id)
        elif not r.match_pattern:
            eff_rules.append(r)
            if r.id is not None:
                eligible_rule_ids.append(r.id)
        elif any(matches_offset_pattern(r.match_pattern, ref) for ref in match_refs if ref):
            eff_rules.append(replace(r, match_pattern=""))
            if r.id is not None:
                eligible_rule_ids.append(r.id)
        else:
            eff_rules.append(r)

    if resolved_tid and service.tmdb_resolver is not None and any(
        er.mode == "offset" and er.source_season >= 2 and er.target_season == 1 and er.episode_offset > 0 and er.max_source_ep == 0
        for er in eff_rules
    ):
        guard_cat = service.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
        raw_counts = ((guard_cat or {}).get("seasons_meta") or {}).get("counts") or {}
        c1 = int(raw_counts.get("1") or 0) if isinstance(raw_counts, dict) else 0
        if c1 > 0:
            eff_rules = [
                replace(er, max_source_ep=max(1, (c1 + 4) - er.episode_offset))
                if (
                    er.mode == "offset"
                    and er.source_season >= 2
                    and er.target_season == 1
                    and er.episode_offset > 0
                    and er.max_source_ep == 0
                )
                else er
                for er in eff_rules
            ]

    applied_rule_ids = [
        rid
        for rid, er in zip(eligible_rule_ids, [x for x in eff_rules if x.id in set(eligible_rule_ids)], strict=False)
        if plan_qb_torrent_renames(rel_files, offset_rules=[er], tmdb_id=None)
    ]
    return eff_rules, applied_rule_ids


def _append_auto_tmdb_and_offset_rules(
    service: Any,
    *,
    torrent: Any,
    t_name: str,
    rel_files: list[str],
    match_refs: list[str],
    resolved_tid: int,
    eff_rules: list[RenameRuleConfig],
    applied_rule_ids: list[int],
    all_rss: list[dict[str, Any]] | None,
    persist_auto_rules: bool,
) -> None:
    cat_row = None
    auto_offsets: dict[int, tuple[int, int]] = {}
    season_eps: dict[int, list[int]] = {}
    season_sample: dict[int, Any] = {}
    for rf in rel_files:
        if Path(rf).suffix.lower() not in VIDEO_EXTS:
            continue
        rf_base = Path(rf).name
        if any(compute_new_filename(rf_base, er) is not None for er in eff_rules):
            continue
        fp = parse_torrent_title(service._strip_tmdb_tag(rf_base))
        if not fp.episodes:
            continue
        raw_fs = int(fp.season or 1)
        season_eps.setdefault(raw_fs, []).extend(int(e) for e in fp.episodes if int(e) > 0)
        season_sample.setdefault(raw_fs, fp)
        raw_fe = int(fp.episodes[0])
        if raw_fs >= 2 or raw_fe > 12:
            if cat_row is None:
                cat_row = service.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
            if cat_row:
                ns, ne = normalize_tmdb_season_episode(
                    raw_fs, raw_fe, cat_row.get("seasons_meta"), show_status=str(cat_row.get("status") or "")
                )
                if (ns, ne) != (raw_fs, raw_fe) and raw_fs not in auto_offsets:
                    auto_offsets[raw_fs] = (ns, ne - raw_fe)

    for s_src, (s_dst, ep_off) in auto_offsets.items():
        year_src, year_dst = "", ""
        for er in eff_rules:
            if er.mode == "offset" and er.source_season == s_src and er.source_year and er.target_year:
                year_src, year_dst = er.source_year, er.target_year
                break
        eff_rules.append(
            RenameRuleConfig(
                id=None,
                name=f"auto_tmdb_cumulative_S{s_src}",
                scan_dir="",
                match_pattern="",
                mode="offset",
                source_season=s_src,
                target_season=s_dst,
                episode_offset=ep_off,
                episode_pad_width=2,
                source_year=year_src,
                target_year=year_dst,
                apply_scope="file" if applied_rule_ids else "both",
            )
        )

    if applied_rule_ids:
        return
    for raw_fs, eps_for_s in season_eps.items():
        if raw_fs < 2 or raw_fs in auto_offsets or not eps_for_s:
            continue
        if cat_row is None:
            cat_row = service.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
        if not cat_row or int(cat_row.get("number_of_seasons") or 0) != 1:
            continue
        sample_fp = season_sample[raw_fs]
        pub_date: Any = None
        rss_pool = all_rss if all_rss is not None else (service.rss_items_repo.list(limit=800) if service.rss_items_repo else [])
        clean_t_key = norm_title(service._strip_tmdb_tag(t_name))
        for rss_row in rss_pool or []:
            r_raw = str(rss_row.get("raw_title") or "")
            if not r_raw:
                continue
            r_tid = rss_row.get("tmdb_id")
            if (r_tid and int(r_tid) == int(resolved_tid)) or (clean_t_key and norm_title(r_raw) == clean_t_key):
                rp = parse_torrent_title(r_raw)
                if int(rp.season or 1) == raw_fs and (set(rp.episodes or []) & set(eps_for_s)):
                    pub_date = rss_row.get("pub_date")
                    if pub_date:
                        break
        if not pub_date:
            pub_date = getattr(torrent, "added_on", None)
        uniq_eps = sorted(set(eps_for_s))
        rule_row, _ = ensure_auto_single_season_offset_rule(
            renamer_repo=service.renamer_repo,
            tmdb_resolver=service.tmdb_resolver,
            tmdb_id=int(resolved_tid),
            tmdb_kind="tv",
            raw_season=raw_fs,
            raw_episodes=uniq_eps,
            text_candidates=match_refs,
            title_en=sample_fp.title_en,
            title_cn=sample_fp.title_cn,
            main_title=sample_fp.main_title,
            pub_date=pub_date,
            source_year=sample_fp.year,
            is_complete_pack=(len(uniq_eps) >= 2),
            pack_episode_count=len(uniq_eps),
            persist=persist_auto_rules,
        )
        if rule_row:
            eff_rules.append(replace(service._row_to_config(rule_row), match_pattern=""))
            if rule_row.get("id") is not None:
                applied_rule_ids.append(int(rule_row["id"]))


def plan_qb_torrent_ops(
    service: Any,
    client_cfg: dict[str, Any],
    torrent: Any,
    *,
    known_tmdb_id: int | None = None,
    manual_override: bool = False,
    all_downloads: list[dict[str, Any]] | None = None,
    all_rss: list[dict[str, Any]] | None = None,
    persist_auto_rules: bool = True,
) -> tuple[int | None, list[dict[str, Any]], list[int]]:
    t_hash = str(getattr(torrent, "hash", "") or "")
    t_name = str(getattr(torrent, "name", "") or "")
    save_path = (getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")
    if not t_hash:
        return known_tmdb_id, [], []
    try:
        raw_files = service.qb_pool.list_torrent_files(client_cfg, t_hash)
    except Exception as exc:
        logger.debug("读取 QB 种子文件列表失败 (%s): %s", t_hash, exc)
        return known_tmdb_id, [], []
    rel_files = [str(getattr(f, "name", "") or "").replace("\\", "/").strip("/") for f in raw_files if getattr(f, "name", "")]
    if not rel_files:
        return known_tmdb_id, [], []

    all_rules = [service._row_to_config(r) for r in service.renamer_repo.list_rules(enabled_only=True)]
    chase_targets = list_chase_targets(service.settings_repo)
    in_chase = bool(known_tmdb_id) or is_torrent_in_chase_scope(chase_targets, str(client_cfg.get("name") or ""), torrent)
    in_scope = in_chase or service.is_torrent_in_rename_scope(chase_targets, str(client_cfg.get("name") or ""), torrent)
    matched_rules = [
        r for r in all_rules if (r.tmdb_id is not None) or in_chase or service._path_matches_prefix(save_path, r.scan_dir)
    ]

    cfg = service._tmdb_rename_cfg()
    tmdb_enabled = bool(cfg.get("enabled", True))
    scan_dirs = list(cfg.get("scan_dirs") or [])
    tmdb_dir_ok = in_scope or (not scan_dirs) or any(service._path_matches_prefix(save_path, sd) for sd in scan_dirs)

    resolved_tid, resolved_title = _resolve_qb_tmdb_id(
        service,
        t_hash=t_hash,
        t_name=t_name,
        rel_files=rel_files,
        known_tmdb_id=known_tmdb_id,
        manual_override=manual_override,
        tmdb_enabled=tmdb_enabled,
        tmdb_dir_ok=tmdb_dir_ok,
        all_downloads=all_downloads,
        all_rss=all_rss,
    )
    match_refs = [t_name, resolved_title or "", *(rel_files[:2])]
    if resolved_tid:
        match_refs.append(f"tmdb={resolved_tid}")
    eff_rules, applied_rule_ids = _filter_and_guard_qb_rules(
        service, matched_rules=matched_rules, match_refs=match_refs, rel_files=rel_files, t_hash=t_hash, resolved_tid=resolved_tid
    )
    if resolved_tid and service.tmdb_resolver is not None:
        _append_auto_tmdb_and_offset_rules(
            service,
            torrent=torrent,
            t_name=t_name,
            rel_files=rel_files,
            match_refs=match_refs,
            resolved_tid=resolved_tid,
            eff_rules=eff_rules,
            applied_rule_ids=applied_rule_ids,
            all_rss=all_rss,
            persist_auto_rules=persist_auto_rules,
        )

    planned = plan_qb_torrent_renames(
        rel_files,
        offset_rules=eff_rules,
        tmdb_id=resolved_tid if (tmdb_enabled and tmdb_dir_ok) else None,
        rename_files=bool(cfg.get("rename_files", True)),
        rename_folder=bool(cfg.get("rename_folder", True)),
        tag_style=str(cfg.get("tag_style") or "replace_group"),
    )
    ops = [
        {"title": resolved_title or t_name, "tmdb_id": resolved_tid, "old_path": old_rel, "new_path": new_rel, "is_dir": is_dir}
        for old_rel, new_rel, is_dir in planned
    ]
    return resolved_tid, ops, applied_rule_ids


def rename_torrent_pre_download(
    service: Any,
    client_cfg: dict[str, Any],
    torrent: Any,
    *,
    known_tmdb_id: int | None = None,
    manual_override: bool = False,
    dry_run: bool | None = None,
    all_downloads: list[dict[str, Any]] | None = None,
    all_rss: list[dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Rename a paused torrent's files and folder via QB API before starting download."""
    with service._run_lock:
        eff_dry_run = bool(service.settings_repo.get("mode").get("renamer_dry_run", True)) if dry_run is None else bool(dry_run)
        t_hash = str(getattr(torrent, "hash", "") or "")
        save_path = (getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")
        resolved_tid, ops, applied_rule_ids = service._plan_qb_torrent_ops(
            client_cfg,
            torrent,
            known_tmdb_id=known_tmdb_id,
            manual_override=manual_override,
            all_downloads=all_downloads,
            all_rss=all_rss,
            persist_auto_rules=not eff_dry_run,
        )
        executed, failed = 0, 0
        out: list[dict[str, Any]] = []
        file_ops = [op for op in ops if not bool(op["is_dir"])]
        dir_ops = [op for op in ops if bool(op["is_dir"])]
        for op in file_ops:
            old_rel, new_rel = op["old_path"], op["new_path"]
            out.append({**op, "rule": "下载前自动重命名", "dry_run": eff_dry_run})
            if eff_dry_run:
                continue
            try:
                service.qb_pool.rename_file(client_cfg, t_hash, old_rel, new_rel)
                service.renamer_repo.add_history(None, old_rel, new_rel, "renamed")
                executed += 1
            except Exception as exc:
                service.renamer_repo.add_history(None, old_rel, new_rel, "failed", str(exc))
                failed += 1
        if not eff_dry_run and file_ops and dir_ops and executed > 0:
            sleep_fn(0.3)
        for op in dir_ops:
            old_rel, new_rel = op["old_path"], op["new_path"]
            out.append({**op, "rule": "下载前自动重命名", "dry_run": eff_dry_run})
            if eff_dry_run:
                continue
            try:
                service.qb_pool.rename_folder(client_cfg, t_hash, old_rel, new_rel)
                service.renamer_repo.add_history(None, old_rel, new_rel, "renamed")
                executed += 1
            except Exception as exc:
                service.renamer_repo.add_history(None, old_rel, new_rel, "failed", str(exc))
                failed += 1
        if not eff_dry_run and executed > 0 and applied_rule_ids:
            for rid in applied_rule_ids:
                service.renamer_repo.mark_applied(rid, f"qb:{t_hash.lower()}")
                for op in ops:
                    if not op["is_dir"] and save_path:
                        full_new = Path(save_path, op["new_path"]).as_posix()
                        service.renamer_repo.mark_applied(rid, full_new, service._file_inode_key(full_new))
        if not eff_dry_run and failed == 0 and t_hash:
            tmdb_enabled = bool(service._tmdb_rename_cfg().get("enabled", True))
            if resolved_tid is not None or not tmdb_enabled:
                verified_clean = True
                if executed > 0 and file_ops:
                    try:
                        post_files = {
                            str(getattr(f, "name", "") or "").replace("\\", "/").strip("/")
                            for f in service.qb_pool.list_torrent_files(client_cfg, t_hash)
                            if getattr(f, "name", "")
                        }
                        if post_files and ({Path(op["old_path"]).name for op in file_ops} & {Path(p).name for p in post_files}):
                            verified_clean = False
                    except Exception:
                        verified_clean = False
                if verified_clean:
                    service._verified_clean_hashes.add(t_hash.lower())
                    service._unidentified_retry_after.pop(t_hash.lower(), None)
        return {"matched": len(ops), "executed": executed, "failed": failed, "tmdb_id": resolved_tid, "ops": out}


def preview_qb_pre_download(service: Any) -> list[dict[str, Any]]:
    chase_targets = list_chase_targets(service.settings_repo)
    scan_keys = service._explicit_scan_dir_keys()
    all_downloads = service.downloads_repo.list_with_tmdb() if service.downloads_repo else []
    all_rss = service.rss_items_repo.list(limit=800) if service.rss_items_repo else []
    ops: list[dict[str, Any]] = []
    for client_cfg in service.qb_repo.list_clients(enabled_only=True):
        cname = client_cfg["name"]
        if not service.is_client_in_rename_scope(chase_targets, cname, scan_keys):
            continue
        try:
            torrents = service.qb_pool.list_torrents(client_cfg)
        except Exception:
            continue
        for t in torrents:
            if not (is_torrent_in_chase_scope(chase_targets, cname, t) or service.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys)):
                continue
            t_hash = str(getattr(t, "hash", "") or "")
            if service.pending_ident_repo and service.pending_ident_repo.is_hash_held(t_hash):
                continue
            if str(getattr(t, "state", "") or "") not in QB_SKIP_RENAME_STATES:
                _, t_ops, _ = service._plan_qb_torrent_ops(
                    client_cfg, t, all_downloads=all_downloads, all_rss=all_rss, persist_auto_rules=False
                )
                ops.extend(t_ops)
    return ops


def run_qb_pre_download(service: Any, *, dry_run: bool) -> dict[str, Any]:
    chase_targets = list_chase_targets(service.settings_repo)
    scan_keys = service._explicit_scan_dir_keys()
    all_downloads: list[dict[str, Any]] | None = None
    all_rss: list[dict[str, Any]] | None = None
    tmdb_enabled = bool(service._tmdb_rename_cfg().get("enabled", True))
    now_mono = time.monotonic()
    matched, executed, failed = 0, 0, 0
    ops: list[dict[str, Any]] = []
    for client_cfg in service.qb_repo.list_clients(enabled_only=True):
        cname = client_cfg["name"]
        if not service.is_client_in_rename_scope(chase_targets, cname, scan_keys):
            continue
        try:
            torrents = service.qb_pool.list_torrents(client_cfg)
        except Exception:
            continue
        for t in torrents:
            in_chase = is_torrent_in_chase_scope(chase_targets, cname, t)
            if not (in_chase or service.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys)):
                continue
            t_hash = str(getattr(t, "hash", "") or "")
            h_low = t_hash.lower()
            if not dry_run and h_low:
                if h_low in service._verified_clean_hashes or now_mono < service._unidentified_retry_after.get(h_low, 0.0):
                    continue
            if service.pending_ident_repo and service.pending_ident_repo.is_hash_held(t_hash):
                continue
            if str(getattr(t, "state", "") or "") not in QB_SKIP_RENAME_STATES:
                if all_downloads is None:
                    all_downloads = service.downloads_repo.list_with_tmdb() if service.downloads_repo else []
                if all_rss is None:
                    all_rss = service.rss_items_repo.list(limit=800) if service.rss_items_repo else []
                res = service.rename_torrent_pre_download(
                    client_cfg, t, dry_run=dry_run, all_downloads=all_downloads, all_rss=all_rss
                )
                matched += int(res["matched"])
                executed += int(res["executed"])
                failed += int(res["failed"])
                ops.extend(res["ops"])
                if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                    if h_low:
                        service._verified_clean_hashes.add(h_low)
                        service._unidentified_retry_after.pop(h_low, None)
                elif not dry_run and res.get("tmdb_id") is None and tmdb_enabled:
                    if h_low:
                        service._unidentified_retry_after[h_low] = now_mono + 300.0
                    if in_chase:
                        record_unidentified_torrent(service, client_cfg, t)
    return {"matched": matched, "executed": executed, "failed": failed, "ops": ops}


def record_unidentified_torrent(service: Any, client_cfg: dict[str, Any], torrent: Any) -> bool:
    if service.pending_ident_repo is None or service.tmdb_resolver is None:
        return False
    t_hash = str(getattr(torrent, "hash", "") or "").strip()
    t_name = str(getattr(torrent, "name", "") or "").strip()
    client_name = str(client_cfg.get("name") or "")
    if not t_hash or not t_name or has_tmdb_tag(t_name):
        return False
    if service.pending_ident_repo.is_hash_held(t_hash):
        return False
    if hasattr(service.pending_ident_repo, "is_hash_dismissed") and service.pending_ident_repo.is_hash_dismissed(t_hash):
        return False
    if service.downloads_repo is not None:
        dl_rec = service.downloads_repo.find_by_hash(t_hash)
        if dl_rec and dl_rec.get("tmdb_id"):
            return False
    try:
        inner_files = service.qb_pool.list_torrent_files(client_cfg, t_hash)
        if any(has_tmdb_tag(str(getattr(f, "name", "") or "")) for f in inner_files):
            return False
    except Exception:
        pass

    parsed = parse_torrent_title(t_name)
    if parsed.media_type == "short_drama" or (not parsed.all_title_candidates and not parsed.main_title):
        return False
    is_likely_movie = parsed.media_type == "movie" or (
        parsed.media_type == "unknown" and parsed.season is None and not parsed.episodes and not parsed.is_complete_pack
    )
    res = service.tmdb_resolver.resolve_parsed(replace(parsed, media_type="movie") if is_likely_movie else parsed, allow_api=True)
    if res.get("confident") and res.get("tmdb_id"):
        return False

    guess = parsed.title_cn or parsed.title_en or parsed.main_title or t_name
    nk = norm_title(guess) or t_hash.lower()
    if parsed.year and nk != t_hash.lower():
        nk = f"{nk}:{parsed.year}"
    service.pending_ident_repo.upsert_pending(
        {
            "norm_key": nk,
            "torrent_hash": t_hash,
            "qb_client": client_name,
            "raw_title": t_name,
            "title_guess": guess,
            "title_en": parsed.title_en or "",
            "year": parsed.year,
            "category": "movie" if is_likely_movie else (res.get("category") or "tv"),
            "candidates": res.get("candidates") or [],
            "reason": res.get("reason") or "TMDB 未高置信匹配",
        }
    )
    return True


def watch_new_torrents(service: Any) -> dict[str, Any]:
    if not service._run_lock.acquire(blocking=False):
        return {"skipped_busy": True}
    try:
        dry_run = bool(service.settings_repo.get("mode").get("renamer_dry_run", True))
        tmdb_enabled = bool(service._tmdb_rename_cfg().get("enabled", True))
        chase_targets = list_chase_targets(service.settings_repo)
        scan_keys = service._explicit_scan_dir_keys()
        now_mono = time.monotonic()
        all_downloads: list[dict[str, Any]] | None = None
        all_rss: list[dict[str, Any]] | None = None
        seen_hashes: set[str] = set()
        checked_clients: set[str] = set()
        all_clients_ok = True
        matched, executed, failed = 0, 0, 0

        for client_cfg in service.qb_repo.list_clients(enabled_only=True):
            cname = client_cfg["name"]
            if not service.is_client_in_rename_scope(chase_targets, cname, scan_keys):
                continue
            try:
                torrents = service.qb_pool.list_torrents(client_cfg)
            except Exception:
                all_clients_ok = False
                continue
            checked_clients.add(cname)
            for t in torrents:
                t_hash = str(getattr(t, "hash", "") or "").strip()
                if not t_hash:
                    continue
                h_low = t_hash.lower()
                seen_hashes.add(h_low)
                if h_low in service._verified_clean_hashes:
                    continue
                if not service.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys):
                    service._verified_clean_hashes.add(h_low)
                    continue
                if now_mono < service._unidentified_retry_after.get(h_low, 0.0):
                    continue
                if service.pending_ident_repo and service.pending_ident_repo.is_hash_held(t_hash):
                    healed = False
                    if not dry_run and service.tmdb_resolver is not None:
                        t_nm = str(getattr(t, "name", "") or "").strip()
                        if t_nm:
                            lr = service.tmdb_resolver.resolve_parsed(parse_torrent_title(service._strip_tmdb_tag(t_nm)), allow_api=False)
                            if lr.get("confident") and lr.get("tmdb_id"):
                                service.pending_ident_repo.dismiss_by_hash(t_hash)
                                healed = True
                    if not healed:
                        continue
                if str(getattr(t, "state", "") or "") in QB_SKIP_RENAME_STATES:
                    continue
                if all_downloads is None:
                    all_downloads = service.downloads_repo.list_with_tmdb() if service.downloads_repo else []
                if all_rss is None:
                    all_rss = service.rss_items_repo.list(limit=800) if service.rss_items_repo else []
                res = service.rename_torrent_pre_download(
                    client_cfg, t, dry_run=dry_run, all_downloads=all_downloads, all_rss=all_rss
                )
                matched += int(res["matched"])
                executed += int(res["executed"])
                failed += int(res["failed"])
                if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                    service._verified_clean_hashes.add(h_low)
                    service._unidentified_retry_after.pop(h_low, None)
                elif res.get("tmdb_id") is None and tmdb_enabled:
                    service._unidentified_retry_after[h_low] = now_mono + 300.0
                    if not dry_run and is_torrent_in_chase_scope(chase_targets, cname, t):
                        record_unidentified_torrent(service, client_cfg, t)

        if all_clients_ok:
            service._verified_clean_hashes.intersection_update(seen_hashes)
            for stale_h in list(service._unidentified_retry_after):
                if stale_h not in seen_hashes:
                    service._unidentified_retry_after.pop(stale_h, None)
            if not dry_run and service.pending_ident_repo is not None:
                for prow in service.pending_ident_repo.list(status="pending"):
                    ph = str(prow.get("torrent_hash") or "").strip().lower()
                    pc = str(prow.get("qb_client") or "")
                    if ph and pc in checked_clients and ph not in seen_hashes:
                        service.pending_ident_repo.dismiss_by_hash(ph)
        return {"dry_run": dry_run, "matched": matched, "executed": executed, "failed": failed}
    finally:
        service._run_lock.release()


def rename_torrent_by_hash(service: Any, torrent_hash: str, *, sleep_fn: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    target_h = (torrent_hash or "").strip().lower()
    if len(target_h) < 32:
        return {"matched": 0, "executed": 0, "failed": 0}
    chase_targets = list_chase_targets(service.settings_repo)
    scan_keys = service._explicit_scan_dir_keys()
    dry_run = bool(service.settings_repo.get("mode").get("renamer_dry_run", True))
    tmdb_enabled = bool(service._tmdb_rename_cfg().get("enabled", True))
    clients = [
        cfg
        for cfg in service.qb_repo.list_clients(enabled_only=True)
        if service.is_client_in_rename_scope(chase_targets, cfg["name"], scan_keys)
    ]
    if not clients:
        return {"matched": 0, "executed": 0, "failed": 0}

    for delay in (0.0, 0.3, 0.7, 1.2):
        if delay > 0:
            sleep_fn(delay)
        for client_cfg in clients:
            cname = client_cfg["name"]
            try:
                torrents = service.qb_pool.list_torrents(client_cfg)
            except Exception:
                continue
            t = next((item for item in torrents if str(getattr(item, "hash", "") or "").lower() == target_h), None)
            if t is None:
                continue
            if not service.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys):
                return {"matched": 0, "executed": 0, "failed": 0, "skipped": "not_in_rename_scope"}
            if str(getattr(t, "state", "") or "") in ("metaDL", "checkingResumeData", "allocating"):
                break
            with service._run_lock:
                service._verified_clean_hashes.discard(target_h)
                service._unidentified_retry_after.pop(target_h, None)
                res = service.rename_torrent_pre_download(client_cfg, t, dry_run=dry_run)
                if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                    service._verified_clean_hashes.add(target_h)
                elif res.get("tmdb_id") is None and tmdb_enabled:
                    service._unidentified_retry_after[target_h] = time.monotonic() + 300.0
                    if not dry_run and is_torrent_in_chase_scope(chase_targets, cname, t):
                        record_unidentified_torrent(service, client_cfg, t)
                return res
    return {"matched": 0, "executed": 0, "failed": 0}

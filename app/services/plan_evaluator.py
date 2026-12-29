"""Season-pack and per-episode candidate evaluation helpers for AutoDownloadPlanner."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.models import ParsedTorrent
from app.domain.parser import parse_torrent_title
from app.domain.spec import SpecProfile
from app.domain.upgrade_policy import evaluate_episode_action
from app.services import release_pusher


def seeder_rank(row: dict[str, Any]) -> int:
    """Rank known seeder health: >=5 healthy (2), unknown RSS or 2..4 (1), single seeder (0)."""
    raw = row.get("seeders", -1)
    try:
        cnt = int(raw) if raw is not None else -1
    except (TypeError, ValueError):
        cnt = -1
    if cnt >= 5:
        return 2
    if cnt >= 2 or cnt < 0:
        return 1
    return 0


def seeder_count(row: dict[str, Any]) -> int:
    raw = row.get("seeders", -1)
    try:
        return int(raw) if raw is not None else -1
    except (TypeError, ValueError):
        return -1


def infer_unknown_pack_episodes(
    planner: Any,
    ctx: Any,
    ms: int,
    parsed: ParsedTorrent,
) -> tuple[list[int], bool, float]:
    aired_list = list((ctx.cat_row or {}).get("aired_episodes") or [])
    season_eps = [int(x["episode"]) for x in aired_list if int(x.get("season") or 0) == ms and int(x.get("episode") or 0) > 0]
    if not season_eps and ctx.tkind == "tv":
        tmdb_cli = planner.tmdb_resolver.get_tmdb_client()
        if tmdb_cli is not None:
            try:
                api_eps = tmdb_cli.get_season_episodes(ctx.tid, ms)
                fetched_nums = [int(e["episode_number"]) for e in api_eps if int(e.get("episode_number") or 0) > 0]
                if fetched_nums:
                    season_eps = fetched_nums
                    merged_aired = list(aired_list) + [{"season": ms, "episode": n} for n in fetched_nums]
                    if ctx.cat_row is not None:
                        ctx.cat_row = planner.catalog_repo.upsert({**ctx.cat_row, "aired_episodes": merged_aired})
            except Exception:
                pass
    max_cat = max(season_eps, default=0)
    if max_cat > 0:
        eff_gb = round(parsed.size_gb / max_cat, 3) if parsed.size_gb > 0 else 0.0
        return list(range(1, max_cat + 1)), True, eff_gb
    max_emby = max((e for (s, e) in ctx.emby_eps if s == ms and e > 0), default=0)
    max_qb = max((e for (t, k, s, e) in ctx.qb_inv if t == ctx.tid and k == ctx.tkind and s == ms and e > 0), default=0)
    max_dl = max((e for (t, k, s, e) in ctx.dl_best if t == ctx.tid and k == ctx.tkind and s == ms and e > 0), default=0)
    known_max_ep = max(max_emby, max_qb, max_dl)
    if 0 < known_max_ep < 6:
        known_max_ep = 6
    return (list(range(1, known_max_ep + 1)) if known_max_ep > 0 else []), False, 0.0


def resolve_pack_entry(
    planner: Any,
    ctx: Any,
    ml: int,
    row: dict[str, Any],
    parsed: ParsedTorrent,
    sp: SpecProfile,
    raw_s: int,
) -> tuple[int, tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float]] | None:
    raw_pack_eps = list(parsed.episodes) or (
        list(range(1, int(parsed.pack_episode_count) + 1)) if parsed.pack_episode_count > 0 else []
    )
    if raw_pack_eps:
        mapped = [
            map_and_normalize_episode(
                [parsed.main_title, row["raw_title"]], raw_s, int(ep), ctx.offset_rules, tmdb_id=ctx.tid, cat_row=ctx.cat_row
            )
            for ep in raw_pack_eps
        ]
        ms = mapped[0][0]
        if raw_s >= 2 and ms == raw_s and planner._season_exceeds_tmdb(ctx, raw_s, ms):
            if release_pusher.try_auto_offset(
                planner,
                tid=ctx.tid,
                tkind=ctx.tkind,
                parsed=parsed,
                row=row,
                offset_rules=ctx.offset_rules,
                media_cat=str(ctx.sub.get("category") or ""),
                dry_run=ctx.dry_run,
            ):
                mapped = [
                    map_and_normalize_episode(
                        [parsed.main_title, row["raw_title"]],
                        raw_s,
                        int(ep),
                        ctx.offset_rules,
                        tmdb_id=ctx.tid,
                        cat_row=ctx.cat_row,
                    )
                    for ep in raw_pack_eps
                ]
                ms = mapped[0][0]
        if planner._season_exceeds_tmdb(ctx, raw_s, ms):
            return None
        peps = sorted({e for _, e in mapped})
        if peps and planner._episode_exceeds_tmdb(ctx, ms, max(peps), ml):
            return None
        return ms, (ml, row, parsed, sp, peps, True, parsed.per_episode_gb)

    ms, _ = map_and_normalize_episode(
        [parsed.main_title, row["raw_title"]], raw_s, 1, ctx.offset_rules, tmdb_id=ctx.tid, cat_row=ctx.cat_row
    )
    if raw_s >= 2 and ms == raw_s and planner._season_exceeds_tmdb(ctx, raw_s, ms):
        if release_pusher.try_auto_offset(
            planner,
            tid=ctx.tid,
            tkind=ctx.tkind,
            parsed=parsed,
            row=row,
            offset_rules=ctx.offset_rules,
            media_cat=str(ctx.sub.get("category") or ""),
            dry_run=ctx.dry_run,
        ):
            ms, _ = map_and_normalize_episode(
                [parsed.main_title, row["raw_title"]], raw_s, 1, ctx.offset_rules, tmdb_id=ctx.tid, cat_row=ctx.cat_row
            )
    if planner._season_exceeds_tmdb(ctx, raw_s, ms):
        return None
    peps, exact_cnt, eff_gb = infer_unknown_pack_episodes(planner, ctx, ms, parsed)
    return ms, (ml, row, parsed, sp, peps, exact_cnt, eff_gb)


def _evaluate_pack_episodes(
    ctx: Any,
    *,
    ms: int,
    peps: list[int],
    pml: int,
    psp: SpecProfile,
    cand_gb: float,
    sentinel_qb: dict[str, Any] | None,
    sentinel_dl: dict[str, Any] | None,
) -> tuple[list[int], list[int], list[dict[str, Any]]]:
    dl_eps: list[int] = []
    upg_eps: list[int] = []
    upg_old_recs: list[dict[str, Any]] = [sentinel_dl] if sentinel_dl is not None else []
    for ep in peps:
        if ctx.only_new_anchor and (ms, ep) <= ctx.only_new_anchor:
            continue
        qb_e = ctx.qb_inv.get((ctx.tid, ctx.tkind, ms, ep)) or sentinel_qb
        dl_rec = ctx.dl_best.get((ctx.tid, ctx.tkind, ms, ep)) or sentinel_dl
        emby_ep = ctx.emby_eps.get((ms, ep))
        act, _ = evaluate_episode_action(
            cand_match_level=pml,
            cand_tier=psp.tier,
            cand_score=psp.score,
            cand_gb=cand_gb,
            cand_res=psp.resolution,
            cand_label=psp.label,
            qb_entry=qb_e,
            in_emby=emby_ep is not None,
            emby_ep=emby_ep,
            dl_rec=dl_rec,
            sub=ctx.sub,
            cand_is_hfr=psp.is_hfr,
            cand_source=psp.source,
            cand_is_hdr=psp.is_hdr,
        )
        if act == "download":
            dl_eps.append(ep)
        elif act == "upgrade":
            upg_eps.append(ep)
            if dl_rec is not None:
                upg_old_recs.append(dl_rec)
    return dl_eps, upg_eps, upg_old_recs


def _push_pack_and_cover(
    planner: Any,
    ctx: Any,
    *,
    ms: int,
    prow: dict[str, Any],
    pparsed: ParsedTorrent,
    psp: SpecProfile,
    pml: int,
    peps: list[int],
    is_upgrade: bool,
    upg_old_recs: list[dict[str, Any]],
    wanted_pack_eps: list[int],
    show_cat: str,
) -> None:
    if not planner._has_already_pushed(
        prow["raw_title"], guid_key=str(prow.get("guid_key") or ""), include_dry_run=ctx.dry_run
    ):
        if planner._try_push(
            ctx,
            prow,
            pparsed,
            psp,
            pml,
            ms,
            peps,
            is_upgrade=is_upgrade,
            old_rec=upg_old_recs[0] if upg_old_recs else None,
            extra_old_recs=upg_old_recs[1:] if len(upg_old_recs) > 1 else None,
            wanted_eps=wanted_pack_eps,
            show_cat=show_cat,
        ):
            ctx.covered_episodes.update((ms, ep, "") for ep in peps)
    else:
        ctx.skipped_dup += 1
        ctx.covered_episodes.update((ms, ep, "") for ep in peps)


def _select_best_unpushed_pack(
    planner: Any,
    ctx: Any,
    cands: list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float]],
) -> tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float] | None:
    cands.sort(
        key=lambda x: (x[0], x[3].tier, int(x[3].is_hfr), seeder_rank(x[1]), x[3].score, x[6], max(0, seeder_count(x[1]))),
        reverse=True,
    )
    for cand_pack in cands:
        if planner._has_already_pushed(
            cand_pack[1]["raw_title"], guid_key=str(cand_pack[1].get("guid_key") or ""), include_dry_run=ctx.dry_run
        ):
            ctx.skipped_dup += 1
            continue
        return cand_pack
    return None


def process_pack_buckets(
    planner: Any,
    ctx: Any,
    pack_buckets: dict[int, list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float]]],
    ep_buckets: dict[tuple[int, int, str], Any],
    show_cat: str,
) -> list[tuple[int, tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float], list[int]]]:
    deferred_packs: list[
        tuple[int, tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float], list[int]]
    ] = []
    for ms in sorted(pack_buckets):
        best_pack = _select_best_unpushed_pack(planner, ctx, pack_buckets[ms])
        if best_pack is None:
            continue
        pml, prow, pparsed, psp, peps, exact_cnt, eff_pack_gb = best_pack
        if exact_cnt and eff_pack_gb > 0:
            pparsed.per_episode_gb = eff_pack_gb
        cand_gb = eff_pack_gb if exact_cnt else 0.0

        sentinel_qb = ctx.qb_inv.get((ctx.tid, ctx.tkind, ms, -1))
        sentinel_dl = ctx.dl_best.get((ctx.tid, ctx.tkind, ms, -1))
        if sentinel_qb is not None or sentinel_dl is not None:
            s_act, _ = evaluate_episode_action(
                cand_match_level=pml,
                cand_tier=psp.tier,
                cand_score=psp.score,
                cand_gb=cand_gb,
                cand_res=psp.resolution,
                cand_label=psp.label,
                qb_entry=sentinel_qb,
                in_emby=False,
                emby_ep=None,
                dl_rec=sentinel_dl,
                sub=ctx.sub,
                cand_is_hfr=psp.is_hfr,
                cand_source=psp.source,
                cand_is_hdr=psp.is_hdr,
            )
            if s_act not in ("download", "upgrade"):
                if peps:
                    ctx.covered_episodes.update((ms, ep, "") for ep in peps)
                else:
                    ctx.covered_seasons.add(ms)
                continue

        if not peps:
            if not planner._has_already_pushed(
                prow["raw_title"], guid_key=str(prow.get("guid_key") or ""), include_dry_run=ctx.dry_run
            ):
                if planner._try_push(
                    ctx, prow, pparsed, psp, pml, ms, [-1], is_upgrade=bool(sentinel_qb or sentinel_dl), old_rec=sentinel_dl, show_cat=show_cat
                ):
                    ctx.covered_seasons.add(ms)
            else:
                ctx.skipped_dup += 1
                ctx.covered_seasons.add(ms)
            continue

        dl_eps, upg_eps, upg_old_recs = _evaluate_pack_episodes(
            ctx, ms=ms, peps=peps, pml=pml, psp=psp, cand_gb=cand_gb, sentinel_qb=sentinel_qb, sentinel_dl=sentinel_dl
        )
        wanted_pack_eps = sorted(set(dl_eps) | set(upg_eps))
        if ctx.only_new_anchor and not wanted_pack_eps:
            ctx.covered_episodes.update((ms, ep, "") for ep in peps)
            continue

        if dl_eps:
            owned_eps = [ep for ep in peps if ep not in dl_eps]
            max_owned_ep = max(owned_eps, default=0)
            should_push_now = (
                (not owned_eps)
                or (1 in dl_eps)
                or any(ep < max_owned_ep for ep in dl_eps)
                or any((ms, ep, "") not in ep_buckets for ep in dl_eps)
                or (len(dl_eps) >= 2 and len(dl_eps) > len(peps) / 2)
            )
            is_upgrade_on_owned = bool(owned_eps) and (
                len(upg_eps) > len(owned_eps) / 2
                or any(ep in upg_eps and (ms, ep, "") not in ep_buckets for ep in owned_eps)
            )
            if should_push_now or is_upgrade_on_owned:
                _push_pack_and_cover(
                    planner,
                    ctx,
                    ms=ms,
                    prow=prow,
                    pparsed=pparsed,
                    psp=psp,
                    pml=pml,
                    peps=peps,
                    is_upgrade=True if (not should_push_now) else bool(upg_old_recs),
                    upg_old_recs=upg_old_recs,
                    wanted_pack_eps=wanted_pack_eps,
                    show_cat=show_cat,
                )
            else:
                deferred_packs.append((ms, best_pack, dl_eps))
        elif len(upg_eps) > len(peps) / 2 or any(ep in upg_eps and (ms, ep, "") not in ep_buckets for ep in peps):
            _push_pack_and_cover(
                planner,
                ctx,
                ms=ms,
                prow=prow,
                pparsed=pparsed,
                psp=psp,
                pml=pml,
                peps=peps,
                is_upgrade=True,
                upg_old_recs=upg_old_recs,
                wanted_pack_eps=wanted_pack_eps,
                show_cat=show_cat,
            )
    return deferred_packs


def _collect_active_platform_seasons(planner: Any, ctx: Any, grp: dict[str, Any], target_plat: str) -> set[int]:
    active: set[int] = set()
    if not target_plat:
        return active
    for _, p_chk, sp_chk in grp["items"]:
        if sp_chk.platform.lower() == target_plat:
            s_chk = int(p_chk.season or 1)
            if p_chk.episodes:
                s_chk, _ = map_and_normalize_episode(
                    [p_chk.main_title], s_chk, int(p_chk.episodes[0]), ctx.offset_rules, tmdb_id=ctx.tid, cat_row=ctx.cat_row
                )
            active.add(s_chk)
    if not active:
        for dl_h in planner.downloads_repo.list_by_tmdb(ctx.tid, ctx.tkind):
            if dl_h.get("status") in ("pushed", "completed") and str(dl_h.get("platform") or "").lower() == target_plat:
                active.add(int(dl_h.get("season") or 1))
    return active


def _lookup_ep_sources(
    planner: Any, ctx: Any, ms: int, me: int, ep_part: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, bool]:
    if ep_part:
        qb_e = planner._qb_part_inv.get((ctx.tid, ctx.tkind, ms, me, ep_part)) or ctx.qb_inv.get((ctx.tid, ctx.tkind, ms, -1))
        cand_dl = ctx.dl_best.get((ctx.tid, ctx.tkind, ms, me))
        if cand_dl and (parse_torrent_title(cand_dl["raw_title"]).episode_part or "") != ep_part:
            dl_rec = None
        else:
            dl_rec = cand_dl or ctx.dl_best.get((ctx.tid, ctx.tkind, ms, -1))
        return qb_e, dl_rec, None, False
    qb_e = ctx.qb_inv.get((ctx.tid, ctx.tkind, ms, me)) or ctx.qb_inv.get((ctx.tid, ctx.tkind, ms, -1))
    dl_rec = ctx.dl_best.get((ctx.tid, ctx.tkind, ms, me)) or ctx.dl_best.get((ctx.tid, ctx.tkind, ms, -1))
    emby_ep = ctx.emby_eps.get((ms, me))
    return qb_e, dl_rec, emby_ep, emby_ep is not None


def _select_episode_candidate(
    planner: Any,
    ctx: Any,
    *,
    ms: int,
    cands: list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile]],
    qb_e: dict[str, Any] | None,
    dl_rec: dict[str, Any] | None,
    emby_ep: dict[str, Any] | None,
    in_emby_ep: bool,
    target_plat: str,
    active_plat_seasons: set[int],
    now_utc_ts: float,
) -> tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, str] | None:
    for cand_ml, cand_row, cand_parsed, cand_sp in cands:
        if target_plat and cand_ml == 1 and cand_sp.platform.lower() != target_plat and ms in active_plat_seasons:
            raw_pub = str(cand_row.get("pub_date") or "").strip()
            if raw_pub:
                try:
                    pub_dt = parsedate_to_datetime(raw_pub)
                    if pub_dt.tzinfo is None:
                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                    if 0 <= (now_utc_ts - pub_dt.astimezone(timezone.utc).timestamp()) < 5400:
                        return None
                except Exception:
                    pass

        cand_action, _ = evaluate_episode_action(
            cand_match_level=cand_ml,
            cand_tier=cand_sp.tier,
            cand_score=cand_sp.score,
            cand_gb=cand_parsed.per_episode_gb,
            cand_res=cand_sp.resolution,
            cand_label=cand_sp.label,
            qb_entry=qb_e,
            in_emby=in_emby_ep,
            emby_ep=emby_ep,
            dl_rec=dl_rec,
            sub=ctx.sub,
            cand_is_hfr=cand_sp.is_hfr,
            cand_source=cand_sp.source,
            cand_is_hdr=cand_sp.is_hdr,
        )
        if cand_action not in ("download", "upgrade"):
            continue
        if planner._has_already_pushed(
            cand_row["raw_title"], guid_key=str(cand_row.get("guid_key") or ""), include_dry_run=ctx.dry_run
        ):
            ctx.skipped_dup += 1
            continue
        return cand_ml, cand_row, cand_parsed, cand_sp, cand_action
    return None


def _collect_sibling_records_and_wanted(
    planner: Any,
    ctx: Any,
    *,
    ms: int,
    me: int,
    ep_part: str,
    action: str,
    dl_rec: dict[str, Any] | None,
    mapped_all: list[tuple[int, int]],
    ep_arg: list[int],
    best_ml: int,
    best_parsed: ParsedTorrent,
    best_sp: SpecProfile,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int] | None]:
    all_old_recs: list[dict[str, Any]] = []
    redundant_paused_recs: list[dict[str, Any]] = []
    seen_old_ids: set[int] = set()
    seen_redundant_ids: set[int] = set()
    if action == "upgrade" and dl_rec is not None and dl_rec.get("id"):
        all_old_recs.append(dl_rec)
        seen_old_ids.add(int(dl_rec["id"]))

    for ms_i, me_i in mapped_all:
        if (ms_i, me_i) == (ms, me):
            continue
        sib_qb, sib_dl, _, _ = _lookup_ep_sources(planner, ctx, ms_i, me_i, ep_part)
        if not sib_dl or not sib_dl.get("id"):
            continue
        sid_int = int(sib_dl["id"])
        if sid_int in seen_old_ids or not release_pusher.can_supersede_record(sib_dl, ms, ep_arg):
            continue
        sib_act, _ = evaluate_episode_action(
            cand_match_level=best_ml,
            cand_tier=best_sp.tier,
            cand_score=best_sp.score,
            cand_gb=best_parsed.per_episode_gb,
            cand_res=best_sp.resolution,
            cand_label=best_sp.label,
            qb_entry=sib_qb,
            in_emby=False,
            emby_ep=None,
            dl_rec=sib_dl,
            sub=ctx.sub,
            cand_is_hfr=best_sp.is_hfr,
            cand_source=best_sp.source,
            cand_is_hdr=best_sp.is_hdr,
        )
        if sib_act == "upgrade":
            all_old_recs.append(sib_dl)
            seen_old_ids.add(sid_int)
        elif (
            sib_act == "in_qb"
            and len(ep_arg) >= 2
            and len(sib_dl.get("episodes") or []) < len(ep_arg)
            and sib_qb is not None
            and str(sib_qb.get("state") or "") in release_pusher.PAUSED_DL_STATES
            and float(sib_qb.get("progress") or 0.0) <= 0.001
            and best_ml >= int(sib_dl.get("match_level") or 0)
            and (best_sp.tier, int(best_sp.is_hfr))
            >= (int(sib_dl.get("quality_tier") or 0), int(bool(sib_dl.get("is_hfr"))))
            and sid_int not in seen_redundant_ids
        ):
            redundant_paused_recs.append(sib_dl)
            seen_redundant_ids.add(sid_int)

    multi_wanted_eps: list[int] | None = None
    if not ep_part and ctx.tkind != "movie" and len(ep_arg) >= 2:
        wanted_set: list[int] = [me]
        for ms_i, me_i in mapped_all:
            if (ms_i, me_i) == (ms, me) or me_i <= 0:
                continue
            sib_qb_w, sib_dl_w, sib_emby_w, in_emby_w = _lookup_ep_sources(planner, ctx, ms_i, me_i, "")
            sib_w_act, _ = evaluate_episode_action(
                cand_match_level=best_ml,
                cand_tier=best_sp.tier,
                cand_score=best_sp.score,
                cand_gb=best_parsed.per_episode_gb,
                cand_res=best_sp.resolution,
                cand_label=best_sp.label,
                qb_entry=sib_qb_w,
                in_emby=in_emby_w,
                emby_ep=sib_emby_w,
                dl_rec=sib_dl_w,
                sub=ctx.sub,
                cand_is_hfr=best_sp.is_hfr,
                cand_source=best_sp.source,
                cand_is_hdr=best_sp.is_hdr,
            )
            if sib_w_act in ("download", "upgrade") and me_i not in wanted_set:
                wanted_set.append(me_i)
        multi_wanted_eps = sorted(wanted_set)
    return all_old_recs, redundant_paused_recs, multi_wanted_eps


def process_episode_buckets(
    planner: Any,
    ctx: Any,
    ep_buckets: dict[tuple[int, int, str], list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile]]],
    grp: dict[str, Any],
    show_cat: str,
) -> None:
    target_plat = str(ctx.sub.get("target_platform") or "").strip().lower()
    active_plat_seasons = _collect_active_platform_seasons(planner, ctx, grp, target_plat)
    now_utc_ts = datetime.now(timezone.utc).timestamp()

    for (ms, me, ep_part), cands in ep_buckets.items():
        if ms in ctx.covered_seasons or (ms, me, ep_part) in ctx.covered_episodes:
            continue
        cands.sort(
            key=lambda x: (
                x[0],
                x[3].tier,
                int(x[3].is_hfr),
                seeder_rank(x[1]),
                x[3].score,
                x[2].per_episode_gb,
                max(0, seeder_count(x[1])),
            ),
            reverse=True,
        )
        qb_e, dl_rec, emby_ep, in_emby_ep = _lookup_ep_sources(planner, ctx, ms, me, ep_part)
        chosen = _select_episode_candidate(
            planner,
            ctx,
            ms=ms,
            cands=cands,
            qb_e=qb_e,
            dl_rec=dl_rec,
            emby_ep=emby_ep,
            in_emby_ep=in_emby_ep,
            target_plat=target_plat,
            active_plat_seasons=active_plat_seasons,
            now_utc_ts=now_utc_ts,
        )
        if chosen is None:
            continue
        best_ml, best_row, best_parsed, best_sp, action = chosen
        if best_parsed.episodes:
            raw_best_s = int(best_parsed.season or 1)
            mapped_all = [
                map_and_normalize_episode(
                    [best_parsed.main_title, best_row["raw_title"]],
                    raw_best_s,
                    int(ep_raw),
                    ctx.offset_rules,
                    tmdb_id=ctx.tid,
                    cat_row=ctx.cat_row,
                )
                if ep_raw > 0
                else (raw_best_s, ep_raw)
                for ep_raw in best_parsed.episodes
            ]
            ep_arg = sorted({ep_i for _, ep_i in mapped_all})
        else:
            mapped_all = [(ms, me)]
            ep_arg = [0] if ctx.tkind == "movie" else []

        all_old_recs, redundant_paused_recs, multi_wanted_eps = _collect_sibling_records_and_wanted(
            planner,
            ctx,
            ms=ms,
            me=me,
            ep_part=ep_part,
            action=action,
            dl_rec=dl_rec,
            mapped_all=mapped_all,
            ep_arg=ep_arg,
            best_ml=best_ml,
            best_parsed=best_parsed,
            best_sp=best_sp,
        )
        if planner._try_push(
            ctx,
            best_row,
            best_parsed,
            best_sp,
            best_ml,
            ms,
            ep_arg,
            is_upgrade=(action == "upgrade") or bool(all_old_recs),
            old_rec=all_old_recs[0] if all_old_recs else None,
            extra_old_recs=all_old_recs[1:] if len(all_old_recs) > 1 else None,
            redundant_paused_recs=redundant_paused_recs or None,
            wanted_eps=multi_wanted_eps,
            show_cat=show_cat,
        ):
            for ms_i, me_i in mapped_all:
                ctx.covered_episodes.add((ms_i, me_i, ep_part))

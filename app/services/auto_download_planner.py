"""3-phase season-pack vs episode auto-download planner orchestrating inventory and release pushing."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.clients.qbittorrent import PermanentTorrentError, QbClientPool, is_url_jwt_expired
from app.clients.rss import redact_rss_secrets
from app.db.repos import (
    DownloadsRepo,
    EmbyRepo,
    FeedsRepo,
    PendingIdentRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
)
from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.models import ParsedTorrent
from app.domain.parser import parse_torrent_title
from app.domain.spec import SpecProfile, match_candidate_to_subscription
from app.domain.target_scope import check_disk_space_ok, list_chase_targets
from app.services import plan_evaluator, qb_inventory, release_pusher
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
_FAILED_RETRY_COOLDOWN_SEC = 900.0
_MAX_FAILED_RETRIES = 3
_TMDB_SEASON_TTL_SEC = 43200.0
_SLOW_CANDIDATE_TTL_SEC = 86400.0


def _is_catalog_fresh(cat_row: dict[str, Any] | None, ttl_seconds: float = _TMDB_SEASON_TTL_SEC) -> bool:
    fetched_s = str((cat_row or {}).get("fetched_at") or "").strip()
    if not fetched_s:
        return False
    try:
        dt = datetime.fromisoformat(fetched_s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc).timestamp() - dt.timestamp()) < ttl_seconds
    except Exception:
        return False


@dataclass
class _ShowPlanCtx:
    """Per-show mutable state during a single run_auto_download cycle."""

    tid: int
    tkind: str
    title: str
    sub: dict[str, Any]
    cat_row: dict[str, Any] | None
    emby_eps: dict[tuple[int, int], dict[str, Any]]
    qb_inv: dict[tuple[int, str, int, int], dict[str, Any]]
    dl_best: dict[tuple[int, str, int, int], dict[str, Any]]
    dl_part_best: dict[tuple[int, str, int, int, str], dict[str, Any]]
    offset_rules: list[dict[str, Any]]
    cycle_metrics: dict[str, dict[str, Any]]
    site_last_push: dict[str, float]
    dry_run: bool
    immediate_start: bool
    require_disk_ok: bool
    only_new_anchor: tuple[int, int] | None
    tmdb_refreshed_seasons: bool = False
    covered_seasons: set[int] = field(default_factory=set)
    covered_episodes: set[tuple[int, int, str]] = field(default_factory=set)
    pushed: int = 0
    upgraded: int = 0
    skipped_dup: int = 0
    errors: list[str] = field(default_factory=list)


class AutoDownloadPlanner:
    """Plan and push auto-downloads, upgrades/washes, and clean up superseded torrents."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        feeds_repo: FeedsRepo,
        rss_items_repo: RssItemsRepo,
        catalog_repo: TmdbCatalogRepo,
        subs_repo: SubscriptionsRepo,
        pending_ident_repo: PendingIdentRepo,
        downloads_repo: DownloadsRepo,
        qb_repo: QbRepo,
        renamer_repo: RenamerRepo,
        emby_repo: EmbyRepo,
        qb_pool: QbClientPool,
        tmdb_resolver: TmdbResolver,
        rss_rules_repo: Any = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.feeds_repo = feeds_repo
        self.rss_items_repo = rss_items_repo
        self.catalog_repo = catalog_repo
        self.subs_repo = subs_repo
        self.pending_ident_repo = pending_ident_repo
        self.downloads_repo = downloads_repo
        self.qb_repo = qb_repo
        self.renamer_repo = renamer_repo
        self.emby_repo = emby_repo
        self.qb_pool = qb_pool
        self.tmdb_resolver = tmdb_resolver
        self.rss_rules_repo = rss_rules_repo
        self.renamer_service: Any = None

        self._download_lock = threading.Lock()
        self._inv_lock = threading.Lock()
        self._qb_files_cache: dict[str, list[str]] = {}
        self._qb_inv_loaded: bool = False
        self._qb_inv_ts: float = 0.0
        self._qb_inv_map: dict[tuple[int, str, int, int], dict[str, Any]] = {}
        self._qb_part_inv: dict[tuple[int, str, int, int, str], dict[str, Any]] = {}
        self._qb_show_status: dict[tuple[int, str], dict[str, Any]] = {}
        self._failed_guids: dict[str, tuple[int, float]] = {}
        self._slow_guids: dict[str, float] = {}
        self._slow_titles: dict[str, float] = {}
        self.same_site_push_delay: float = 1.5

    def invalidate_qb_inventory(self) -> None:
        with self._inv_lock:
            self._qb_inv_loaded = False
            self._qb_inv_ts = 0.0

    def mark_slow_candidate(
        self,
        *,
        raw_title: str = "",
        guid_key: str = "",
        ttl_seconds: float = _SLOW_CANDIDATE_TTL_SEC,
    ) -> None:
        exp = time.monotonic() + max(60.0, float(ttl_seconds))
        gk = (guid_key or "").strip()
        rt = (raw_title or "").strip()
        if gk:
            self._slow_guids[gk] = exp
        if rt:
            self._slow_titles[rt] = exp

    def is_slow_candidate(self, row: dict[str, Any], *, now_mono: float | None = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        gk = str(row.get("guid_key") or "").strip()
        if gk:
            exp = self._slow_guids.get(gk)
            if exp is not None:
                if now < exp:
                    return True
                self._slow_guids.pop(gk, None)
        rt = str(row.get("raw_title") or "").strip()
        if rt:
            exp = self._slow_titles.get(rt)
            if exp is not None:
                if now < exp:
                    return True
                self._slow_titles.pop(rt, None)
            has_failed = getattr(self.downloads_repo, "has_recent_failed_title", None)
            if callable(has_failed) and has_failed(rt, within_seconds=_SLOW_CANDIDATE_TTL_SEC):
                return True
        return False

    def _global_proxy(self) -> str:
        return (self.settings_repo.get("proxy").get("url") or "").strip()

    def _has_already_pushed(self, raw_title: str, *, guid_key: str = "", include_dry_run: bool = False) -> bool:
        if self.downloads_repo.has_title_pushed(raw_title, include_dry_run=include_dry_run):
            return True
        if self.rss_rules_repo is not None and self.rss_rules_repo.has_pushed(
            guid_key=guid_key,
            raw_title=raw_title,
            include_dry_run=include_dry_run,
        ):
            return True
        return False

    def get_qb_inventory(
        self,
        *,
        force_refresh: bool = False,
        exclude_hashes: set[str] | None = None,
    ) -> dict[tuple[int, str, int, int], dict[str, Any]]:
        return qb_inventory.refresh_qb_inventory(
            self,
            force_refresh=force_refresh,
            exclude_hashes=exclude_hashes,
        )

    def _collect_client_metrics(self, chase_targets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return qb_inventory.collect_client_metrics(self, chase_targets)

    def push_release(self, **kwargs: Any) -> dict[str, Any]:
        return release_pusher.push_release(
            self,
            check_disk_space_fn=check_disk_space_ok,
            **kwargs,
        )

    def push_single_release(self, guid_key: str) -> dict[str, Any]:
        return release_pusher.push_single_release(self, guid_key)

    def cleanup_superseded(self) -> dict[str, Any]:
        return release_pusher.cleanup_superseded(self)

    def _try_push(
        self,
        ctx: _ShowPlanCtx,
        cand_row: dict[str, Any],
        cand_parsed: ParsedTorrent,
        cand_sp: SpecProfile,
        cand_ml: int,
        push_season: int,
        push_eps: list[int],
        *,
        is_upgrade: bool,
        old_rec: dict[str, Any] | None,
        extra_old_recs: list[dict[str, Any]] | None = None,
        redundant_paused_recs: list[dict[str, Any]] | None = None,
        wanted_eps: list[int] | None = None,
        show_cat: str,
    ) -> bool:
        gk = str(cand_row.get("guid_key") or "")
        try:
            self.push_release(
                row=cand_row,
                parsed=cand_parsed,
                spec=cand_sp,
                tmdb_id=ctx.tid,
                tmdb_kind=ctx.tkind,
                title=ctx.title,
                season=push_season,
                episodes=push_eps,
                match_level=cand_ml,
                is_upgrade=is_upgrade,
                old_rec=old_rec if is_upgrade else None,
                extra_superseded=extra_old_recs if is_upgrade else None,
                redundant_paused_recs=redundant_paused_recs,
                media_category=show_cat,
                dry_run=ctx.dry_run,
                wanted_eps=wanted_eps,
                offset_rules=ctx.offset_rules,
                client_metrics=ctx.cycle_metrics,
                site_last_push=ctx.site_last_push,
                immediate_start=ctx.immediate_start,
                require_disk_ok=ctx.require_disk_ok,
            )
            if gk:
                self._failed_guids.pop(gk, None)
            if is_upgrade:
                ctx.upgraded += 1
            else:
                ctx.pushed += 1
            return True
        except PermanentTorrentError as exc:
            err_msg = redact_rss_secrets(str(exc))
            if gk:
                self.rss_items_repo.delete_by_guid_keys([gk])
                self._failed_guids.pop(gk, None)
            logger.warning("永久失效种子链接已清理 (%s): %s", cand_row.get("raw_title", "")[:60], err_msg)
            ctx.errors.append(f"{ctx.title}: {err_msg}")
            return False
        except Exception as exc:
            err_msg = redact_rss_secrets(str(exc))
            if gk:
                prev_cnt = self._failed_guids.get(gk, (0, 0.0))[0]
                self._failed_guids[gk] = (prev_cnt + 1, time.monotonic())
            ctx.errors.append(f"{ctx.title}: {err_msg}")
            return False

    def _refresh_catalog_once(self, ctx: _ShowPlanCtx) -> None:
        if ctx.tmdb_refreshed_seasons:
            return
        ctx.tmdb_refreshed_seasons = True
        tmdb_cli = self.tmdb_resolver.get_tmdb_client()
        if tmdb_cli is None:
            return
        try:
            ctx.cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                tmdb=tmdb_cli,
                tmdb_id=ctx.tid,
                tmdb_kind=ctx.tkind,
                parsed_media_type=str(ctx.sub.get("category") or ""),
            )
        except Exception:
            pass

    def _season_exceeds_tmdb(self, ctx: _ShowPlanCtx, raw_s: int, mapped_s: int) -> bool:
        if ctx.tkind != "tv" or mapped_s != raw_s or not ctx.cat_row:
            return False
        n_seasons = int(ctx.cat_row.get("number_of_seasons") or 0)
        if n_seasons < 1 or mapped_s <= n_seasons:
            return False
        if _is_catalog_fresh(ctx.cat_row):
            return True
        self._refresh_catalog_once(ctx)
        n_seasons2 = int((ctx.cat_row or {}).get("number_of_seasons") or 0)
        return n_seasons2 >= 1 and mapped_s > n_seasons2

    def _episode_exceeds_tmdb(self, ctx: _ShowPlanCtx, mapped_s: int, mapped_ep: int, cand_ml: int) -> bool:
        if ctx.tkind != "tv" or mapped_ep <= 0 or not ctx.cat_row:
            return False

        def _eval(cr: dict[str, Any] | None) -> bool:
            s_meta = (cr or {}).get("seasons_meta") or {}
            if not isinstance(s_meta, dict):
                return False
            counts = s_meta.get("counts") or {}
            s_cnt = int(counts.get(str(mapped_s)) or 0) if isinstance(counts, dict) else 0
            if s_cnt <= 0:
                return False
            f_ep = 0
            for fk in ("last_aired", "next_aired"):
                f_info = s_meta.get(fk)
                if isinstance(f_info, dict) and int(f_info.get("season") or 0) == mapped_s:
                    f_ep = max(f_ep, int(f_info.get("episode") or 0))
            max_emby = max((e for (s, e) in ctx.emby_eps if s == mapped_s and e > 0), default=0)
            base_ceil = max(s_cnt, f_ep, max_emby)
            is_ended = bool((cr or {}).get("is_ended")) or str((cr or {}).get("status") or "").strip().lower() in (
                "ended",
                "canceled",
            )
            is_prior = int((cr or {}).get("number_of_seasons") or 0) > mapped_s
            is_plat_fb = bool(str(ctx.sub.get("target_platform") or "").strip()) and cand_ml == 1 and f_ep > 0 and s_cnt >= f_ep
            margin = 0 if (is_ended or is_prior or is_plat_fb) else 10
            return mapped_ep > base_ceil + margin

        if not _eval(ctx.cat_row):
            return False
        if not _is_catalog_fresh(ctx.cat_row) and not ctx.tmdb_refreshed_seasons:
            self._refresh_catalog_once(ctx)
            return _eval(ctx.cat_row)
        return True

    def _collect_show_buckets(
        self,
        ctx: _ShowPlanCtx,
        grp: dict[str, Any],
        now_mono: float,
        expired_guids: list[str],
    ) -> tuple[
        dict[tuple[int, int, str], list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile]]],
        dict[int, list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float]]],
    ]:
        ep_buckets: dict[tuple[int, int, str], list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile]]] = {}
        pack_buckets: dict[int, list[tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float]]] = {}
        for row, parsed, sp in grp["items"]:
            row_gk = str(row.get("guid_key") or "")
            if is_url_jwt_expired(str(row.get("download_url") or "")):
                if row_gk:
                    expired_guids.append(row_gk)
                continue
            if row_gk and row_gk in self._failed_guids:
                fail_cnt, fail_ts = self._failed_guids[row_gk]
                if fail_cnt >= _MAX_FAILED_RETRIES or (now_mono - fail_ts) < _FAILED_RETRY_COOLDOWN_SEC:
                    continue
            if plan_evaluator.seeder_count(row) == 0 or self.is_slow_candidate(row, now_mono=now_mono):
                continue
            ml = match_candidate_to_subscription(sp, ctx.sub)
            if ml == 0:
                continue
            raw_s = int(parsed.season or 1)
            if parsed.is_complete_pack and ctx.tkind != "movie":
                pack_entry = plan_evaluator.resolve_pack_entry(self, ctx, ml, row, parsed, sp, raw_s)
                if pack_entry is not None:
                    pack_buckets.setdefault(pack_entry[0], []).append(pack_entry[1])
                continue

            eps = parsed.episodes if parsed.episodes else ([0] if ctx.tkind == "movie" else [])
            ep_part = parsed.episode_part or ""
            for raw_ep in eps:
                ms, me = (
                    map_and_normalize_episode(
                        [parsed.main_title, row["raw_title"]], raw_s, int(raw_ep), ctx.offset_rules, tmdb_id=ctx.tid, cat_row=ctx.cat_row
                    )
                    if raw_ep > 0
                    else (raw_s, raw_ep)
                )
                if raw_ep > 0 and raw_s >= 2 and ms == raw_s and self._season_exceeds_tmdb(ctx, raw_s, ms):
                    if release_pusher.try_auto_offset(
                        self,
                        tid=ctx.tid,
                        tkind=ctx.tkind,
                        parsed=parsed,
                        row=row,
                        offset_rules=ctx.offset_rules,
                        media_cat=str(ctx.sub.get("category") or ""),
                        dry_run=ctx.dry_run,
                    ):
                        ms, me = map_and_normalize_episode(
                            [parsed.main_title, row["raw_title"]],
                            raw_s,
                            int(raw_ep),
                            ctx.offset_rules,
                            tmdb_id=ctx.tid,
                            cat_row=ctx.cat_row,
                        )
                if self._season_exceeds_tmdb(ctx, raw_s, ms) or self._episode_exceeds_tmdb(ctx, ms, me, ml):
                    continue
                if ctx.only_new_anchor and me > 0 and (ms, me) <= ctx.only_new_anchor:
                    continue
                ep_buckets.setdefault((ms, me, ep_part), []).append((ml, row, parsed, sp))
        return ep_buckets, pack_buckets

    def _plan_single_show(
        self,
        *,
        tid: int,
        tkind: str,
        grp: dict[str, Any],
        sub: dict[str, Any],
        emby_eps: dict[tuple[int, int], dict[str, Any]],
        qb_inv: dict[tuple[int, str, int, int], dict[str, Any]],
        dl_best: dict[tuple[int, str, int, int], dict[str, Any]],
        dl_part_best: dict[tuple[int, str, int, int, str], dict[str, Any]],
        offset_rules: list[dict[str, Any]],
        cycle_metrics: dict[str, dict[str, Any]],
        site_last_push: dict[str, float],
        dry_run: bool,
        immediate_start: bool,
        require_disk_ok: bool,
        expired_guids: list[str],
    ) -> _ShowPlanCtx:
        cat_row = self.catalog_repo.get(tid, tkind)
        if tkind == "tv" and any(
            int(p_chk.season or 1) >= 1900
            or (p_chk.episodes and (int(p_chk.season or 1) >= 2 or max(p_chk.episodes) > 12))
            for _, p_chk, _ in grp["items"]
        ):
            cat_row = self.tmdb_resolver.ensure_seasons_meta(tid, tkind, str(sub.get("category") or "")) or cat_row
        only_new_anchor = (
            (int(sub.get("anchor_season") or 0), int(sub.get("anchor_episode") or 0))
            if sub.get("only_new")
            and (int(sub.get("anchor_season") or 0) > 0 or int(sub.get("anchor_episode") or 0) > 0)
            else None
        )
        ctx = _ShowPlanCtx(
            tid=tid,
            tkind=tkind,
            title=grp["title"],
            sub=sub,
            cat_row=cat_row,
            emby_eps=emby_eps,
            qb_inv=qb_inv,
            dl_best=dl_best,
            dl_part_best=dl_part_best,
            offset_rules=offset_rules,
            cycle_metrics=cycle_metrics,
            site_last_push=site_last_push,
            dry_run=dry_run,
            immediate_start=immediate_start,
            require_disk_ok=require_disk_ok,
            only_new_anchor=only_new_anchor,
        )
        show_cat = str(sub.get("category") or grp.get("category") or "")
        ep_buckets, pack_buckets = self._collect_show_buckets(ctx, grp, time.monotonic(), expired_guids)
        deferred_packs = plan_evaluator.process_pack_buckets(self, ctx, pack_buckets, ep_buckets, show_cat)
        plan_evaluator.process_episode_buckets(self, ctx, ep_buckets, grp, show_cat)
        for ms, best_pack, dl_eps in deferred_packs:
            if any((ms, ep, "") not in ctx.covered_episodes for ep in dl_eps):
                pml, prow, pparsed, psp, peps, _, _ = best_pack
                if not self._has_already_pushed(
                    prow["raw_title"], guid_key=str(prow.get("guid_key") or ""), include_dry_run=dry_run
                ):
                    if self._try_push(ctx, prow, pparsed, psp, pml, ms, peps, is_upgrade=False, old_rec=None, show_cat=show_cat):
                        ctx.covered_episodes.update((ms, ep, "") for ep in peps)
                else:
                    ctx.skipped_dup += 1
                    ctx.covered_episodes.update((ms, ep, "") for ep in peps)
        return ctx

    def run_auto_download(
        self,
        *,
        grouped: dict[tuple[int, str], dict[str, Any]],
        only_tmdb: tuple[int, str] | None = None,
        immediate_start: bool = False,
        exclude_hashes: set[str] | None = None,
        exclude_download_ids: set[int] | None = None,
        require_disk_ok: bool = False,
    ) -> dict[str, Any]:
        with self._download_lock:
            mode_cfg = self.settings_repo.get("mode")
            dry_run = bool(mode_cfg.get("auto_download_dry_run", True))
            qb_inv = self.get_qb_inventory(force_refresh=True, exclude_hashes=exclude_hashes)
            dl_best, dl_part_best = self.downloads_repo.list_best_by_episode_and_part(
                include_dry_run=dry_run,
                exclude_ids=exclude_download_ids,
                part_extractor=lambda raw: parse_torrent_title(raw).episode_part or "",
            )
            _, emby_by_tmdb = self.emby_repo.get_all_episodes_map()
            offset_rules = self.renamer_repo.list_rules(enabled_only=True)
            subs = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in self.subs_repo.list()}
            cycle_targets = list_chase_targets(self.settings_repo)
            cycle_metrics = self._collect_client_metrics(cycle_targets) if cycle_targets else {}
            site_last_push: dict[str, float] = {}

            pushed = 0
            upgraded = 0
            skipped_dup = 0
            errors: list[str] = []
            expired_guids: list[str] = []

            for key, grp in grouped.items():
                if only_tmdb is not None and key != only_tmdb:
                    continue
                sub = subs.get(key)
                if sub is None or sub["status"] in ("ignored", "paused"):
                    continue
                ctx = self._plan_single_show(
                    tid=key[0],
                    tkind=key[1],
                    grp=grp,
                    sub=sub,
                    emby_eps=emby_by_tmdb.get(key[0], {}),
                    qb_inv=qb_inv,
                    dl_best=dl_best,
                    dl_part_best=dl_part_best,
                    offset_rules=offset_rules,
                    cycle_metrics=cycle_metrics,
                    site_last_push=site_last_push,
                    dry_run=dry_run,
                    immediate_start=immediate_start,
                    require_disk_ok=require_disk_ok,
                    expired_guids=expired_guids,
                )
                pushed += ctx.pushed
                upgraded += ctx.upgraded
                skipped_dup += ctx.skipped_dup
                errors.extend(ctx.errors)

            if not dry_run and expired_guids:
                unique_expired = list(dict.fromkeys(expired_guids))
                self.rss_items_repo.delete_by_guid_keys(unique_expired)
                for gk in unique_expired:
                    self._failed_guids.pop(gk, None)

            return {
                "dry_run": dry_run,
                "auto_subscribed": 0,
                "pushed": pushed,
                "upgraded": upgraded,
                "skipped_dup": skipped_dup,
                "errors": errors,
            }

"""qBittorrent multi-client automation (delayed start + TMDB hold gate, seeding timers, post-complete move)."""

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app.clients.qbittorrent import QbClientPool
from app.db.repos import DownloadsRepo, PendingIdentRepo, QbRepo, RssRulesRepo, SettingsRepo
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import has_tmdb_tag
from app.domain.target_scope import (
    check_disk_space_ok,
    is_torrent_in_chase_scope,
    list_chase_targets,
    logical_mount_root,
)
from app.services.qb_cleanup import (
    apply_delete_rules,
    clean_dead_trackers,
    detect_dead_tracker_message,
    preview_delete_rule,
)
from app.services.qb_failover import find_failover_alternative, handle_slow_failover
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
TZ_UTC8 = timezone(timedelta(hours=8))
SEEDING_STATES = {"uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP"}
_STOPPED_STATES = {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"}
SLOW_FAILOVER_SECONDS = 1800.0
SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS = 14400.0
SLOW_SPEED_THRESHOLD_BPS = 50 * 1024
HEALTHY_SPEED_THRESHOLD_BPS = 100 * 1024
SLOW_MAX_PROGRESS = 0.85

__all__ = [
    "HEALTHY_SPEED_THRESHOLD_BPS",
    "QbManagerService",
    "SEEDING_STATES",
    "SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS",
    "SLOW_FAILOVER_SECONDS",
    "SLOW_MAX_PROGRESS",
    "SLOW_SPEED_THRESHOLD_BPS",
    "detect_dead_tracker_message",
]


class QbManagerService:
    """Replicate localqbmanager.py with TMDB identification pause-hold, dead-tracker cleanup, and Dry-Run protection."""

    def __init__(
        self,
        settings_repo: SettingsRepo,
        qb_repo: QbRepo,
        qb_pool: QbClientPool,
        *,
        pending_ident_repo: PendingIdentRepo | None = None,
        tmdb_resolver: TmdbResolver | None = None,
        downloads_repo: DownloadsRepo | None = None,
        renamer_service: Any = None,
        rss_rules_repo: RssRulesRepo | None = None,
        emby_repo: Any = None,
        wall_service: Any = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.qb_repo = qb_repo
        self.qb_pool = qb_pool
        self.pending_ident_repo = pending_ident_repo
        self.tmdb_resolver = tmdb_resolver
        self.downloads_repo = downloads_repo
        self.renamer_service = renamer_service
        self.rss_rules_repo = rss_rules_repo
        self.emby_repo = emby_repo
        self.wall_service = wall_service
        self._checked_hashes: set[str] = set()
        self._delete_match_since: dict[tuple[int, str, str], float] = {}
        self._slow_dl_since: dict[str, tuple[float, float]] = {}
        self._failover_search_ts: dict[tuple[int, str], float] = {}
        self._cycle_lock = threading.Lock()
        self.last_tracker_errors: dict[str, str] = {}
        self.last_disk_warning: str = ""

    def clear_checked_cache(self) -> None:
        self._checked_hashes.clear()

    def _should_hold_for_tmdb(
        self,
        client_name: str,
        torrent: Any,
        client_cfg: dict[str, Any] | None = None,
    ) -> bool:
        t_hash = str(getattr(torrent, "hash", "") or "")
        t_name = str(getattr(torrent, "name", "") or "")
        if not t_hash or not t_name:
            return False

        if has_tmdb_tag(t_name) or t_hash in self._checked_hashes:
            if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            return False

        if self.downloads_repo is not None:
            dl_rec = self.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                self._checked_hashes.add(t_hash)
                if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                    self.pending_ident_repo.dismiss_by_hash(t_hash)
                return False

        if (
            self.rss_rules_repo is not None
            and self.rss_rules_repo.has_client_hash(client_name, t_hash)
            and (self.downloads_repo is None or self.downloads_repo.find_by_hash(t_hash) is None)
        ):
            self._checked_hashes.add(t_hash)
            if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            return False

        if client_cfg and getattr(self.qb_pool, "list_torrent_files", None):
            try:
                inner_files = self.qb_pool.list_torrent_files(client_cfg, t_hash)
                if any(has_tmdb_tag(str(getattr(f, "name", "") or "")) for f in inner_files):
                    self._checked_hashes.add(t_hash)
                    if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                        self.pending_ident_repo.dismiss_by_hash(t_hash)
                    return False
            except Exception:
                pass

        is_held = bool(self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash))
        tmdb_rename = self.settings_repo.get("tmdb_rename")
        if not tmdb_rename.get("enabled", True) or not tmdb_rename.get("block_unidentified_start", True):
            return False
        if not self.tmdb_resolver or not self.pending_ident_repo:
            return is_held

        parsed = parse_torrent_title(t_name)
        if parsed.media_type == "short_drama":
            self._checked_hashes.add(t_hash)
            if is_held:
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            return False
        if not parsed.all_title_candidates and not parsed.main_title:
            return is_held

        res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=not is_held)
        if res.get("confident") and res.get("tmdb_id"):
            self._checked_hashes.add(t_hash)
            if is_held:
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            return False

        if is_held:
            return True

        guess = parsed.title_cn or parsed.title_en or parsed.main_title or t_name
        nk = norm_title(guess) or t_hash.lower()
        self.pending_ident_repo.upsert_pending(
            {
                "norm_key": nk,
                "torrent_hash": t_hash,
                "qb_client": client_name,
                "raw_title": t_name,
                "title_guess": guess,
                "title_en": parsed.title_en or "",
                "year": parsed.year,
                "category": res.get("category") or "tv",
                "candidates": res.get("candidates") or [],
                "reason": res.get("reason") or "TMDB 未高置信匹配",
            }
        )
        return True

    def _delete_torrent_and_cleanup(
        self,
        client_cfg: dict[str, Any],
        client_name: str,
        torrent: Any,
        *,
        delete_files: bool,
    ) -> None:
        done_on_disk = float(getattr(torrent, "progress", 0.0) or 0.0) >= 1.0
        self.qb_pool.delete_torrent(client_cfg, torrent.hash, delete_files=delete_files)
        self.qb_repo.delete_seeding_state(f"{client_name}:{torrent.hash}")
        if self.downloads_repo:
            dl_rec = self.downloads_repo.find_by_hash(torrent.hash)
            if dl_rec:
                self.downloads_repo.update(
                    int(dl_rec["id"]),
                    {"status": "completed" if done_on_disk else "cleaned", "cleanup_status": "cleaned"},
                )
        if self.pending_ident_repo:
            self.pending_ident_repo.dismiss_by_hash(torrent.hash)

    def _clean_dead_trackers(
        self,
        client_cfg: dict[str, Any],
        name: str,
        torrents: list[Any],
        *,
        now_ts: float,
        dry_run: bool,
        active_seeding_keys: set[str],
        next_tracker_errors: dict[str, str],
        deleted_hashes: set[str],
        c_stats: dict[str, Any],
        actions: list[dict[str, Any]],
    ) -> None:
        clean_dead_trackers(
            self,
            client_cfg,
            name,
            torrents,
            now_ts=now_ts,
            dry_run=dry_run,
            active_seeding_keys=active_seeding_keys,
            next_tracker_errors=next_tracker_errors,
            deleted_hashes=deleted_hashes,
            c_stats=c_stats,
            actions=actions,
        )

    def _apply_delete_rules(
        self,
        client_cfg: dict[str, Any],
        name: str,
        torrents: list[Any],
        rules: dict[str, dict[str, Any]],
        *,
        now_ts: float,
        dry_run: bool,
        deleted_hashes: set[str],
        c_stats: dict[str, Any],
        actions: list[dict[str, Any]],
    ) -> None:
        apply_delete_rules(
            self,
            client_cfg,
            name,
            torrents,
            rules,
            now_ts=now_ts,
            dry_run=dry_run,
            deleted_hashes=deleted_hashes,
            c_stats=c_stats,
            actions=actions,
        )

    def _handle_delayed_start(
        self,
        *,
        client_cfg: dict[str, Any],
        name: str,
        torrent: Any,
        cat: str,
        rule: dict[str, Any],
        in_chase: bool,
        in_rename_scope: bool,
        now_dt: datetime,
        min_free_gb: float,
        mode_cfg: dict[str, Any],
        dry_run: bool,
        active_dl_bytes_by_root: dict[str, int],
        c_stats: dict[str, Any],
        actions: list[dict[str, Any]],
    ) -> tuple[bool, str]:
        """Handle delayed-start, TMDB hold gate, pre-rename, and disk check. Returns (handled_continue, disk_warn)."""
        delay_h = float(rule.get("delay_start_hours") or 0)
        if not (float(torrent.progress) < 1.0 and torrent.state in ("stoppedDL", "pausedDL") and (in_chase or bool(rule))):
            return False, ""
        added_dt = (
            datetime.fromtimestamp(torrent.added_on, TZ_UTC8)
            if int(getattr(torrent, "added_on", 0) or 0) > 0
            else now_dt
        )
        if now_dt < added_dt + timedelta(hours=max(0.0, delay_h)):
            return False, ""

        if in_chase and self._should_hold_for_tmdb(name, torrent, client_cfg=client_cfg):
            c_stats["held"] += 1
            actions.append(
                {"client": name, "action": "hold_identify", "category": cat, "name": torrent.name[:80], "dry_run": dry_run}
            )
            return True, ""

        if in_rename_scope and self.renamer_service is not None:
            ren_dry = dry_run or bool(mode_cfg.get("renamer_dry_run", True))
            try:
                pre_res = self.renamer_service.rename_torrent_pre_download(client_cfg, torrent, dry_run=ren_dry)
                if pre_res.get("matched", 0) > 0:
                    actions.append(
                        {
                            "client": name,
                            "action": "pre_rename",
                            "category": cat,
                            "name": torrent.name[:80],
                            "count": int(pre_res["matched"]),
                            "dry_run": ren_dry,
                        }
                    )
            except Exception as exc:
                logger.warning("下载前自动重命名失败 (%s): %s", torrent.name[:80], exc)

        req_bytes = int(getattr(torrent, "amount_left", 0) or getattr(torrent, "size", 0) or 0)
        sp_str = str(getattr(torrent, "save_path", "") or "")
        sp_root = logical_mount_root(sp_str)
        pending_root_bytes = active_dl_bytes_by_root.get(sp_root, 0)
        disk_ok, free_gb = check_disk_space_ok(
            sp_str,
            req_bytes + pending_root_bytes,
            min_free_gb,
            qb_pool=self.qb_pool,
            qb_cfg=client_cfg,
        )
        if not disk_ok:
            c_stats["held"] += 1
            actions.append(
                {
                    "client": name,
                    "action": "hold_disk_low",
                    "category": cat,
                    "name": torrent.name[:80],
                    "free_gb": free_gb,
                    "dry_run": dry_run,
                }
            )
            return True, f"剩余 {free_gb} GB，已暂停新下载"

        if not dry_run:
            self.qb_pool.resume_torrent(client_cfg, torrent.hash)
        active_dl_bytes_by_root[sp_root] = active_dl_bytes_by_root.get(sp_root, 0) + max(0, req_bytes)
        c_stats["started"] += 1
        actions.append({"client": name, "action": "start", "category": cat, "name": torrent.name[:80], "dry_run": dry_run})
        return False, ""

    def _handle_post_complete_move(
        self,
        *,
        client_cfg: dict[str, Any],
        name: str,
        torrent: Any,
        cat: str,
        rule: dict[str, Any],
        now_ts: float,
        min_free_gb: float,
        dry_run: bool,
        c_stats: dict[str, Any],
        actions: list[dict[str, Any]],
    ) -> None:
        move_h = float(rule.get("move_after_hours") or 0)
        move_target = (rule.get("move_target_dir") or "").replace("\\", "/").rstrip("/")
        t_state = str(getattr(torrent, "state", "") or "")
        if not (
            move_h > 0
            and move_target
            and float(torrent.progress) >= 1.0
            and int(torrent.completion_on) > 0
            and t_state not in ("moving", "checkingUP", "checkingDL", "allocating")
        ):
            return
        hours_done = (now_ts - int(torrent.completion_on)) / 3600.0
        cur_path = (getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")
        if hours_done < move_h or cur_path.lower() == move_target.lower():
            return
        cur_root = logical_mount_root(cur_path)
        tgt_root = logical_mount_root(move_target)
        if cur_root and tgt_root and cur_root != tgt_root:
            move_bytes = int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)
            move_ok, move_free_gb = check_disk_space_ok(
                move_target, move_bytes, min_free_gb, qb_pool=self.qb_pool, qb_cfg=client_cfg
            )
            if not move_ok:
                actions.append(
                    {
                        "client": name,
                        "action": "hold_move_disk_low",
                        "category": cat,
                        "name": torrent.name[:80],
                        "free_gb": move_free_gb,
                        "dry_run": dry_run,
                    }
                )
                return
        if not dry_run:
            self.qb_pool.set_location(client_cfg, torrent.hash, move_target)
        c_stats["moved"] += 1
        actions.append(
            {
                "client": name,
                "action": "move",
                "category": cat,
                "name": torrent.name[:80],
                "target": move_target,
                "dry_run": dry_run,
            }
        )

    def _reconcile_and_clean_tags(
        self,
        client_cfg: dict[str, Any],
        name: str,
        torrents: list[Any],
        deleted_hashes: set[str],
        *,
        now_ts: float,
        dry_run: bool,
        c_stats: dict[str, Any],
    ) -> None:
        if dry_run:
            return
        if self.downloads_repo is not None and hasattr(self.downloads_repo, "mark_completed_by_hashes"):
            done_hashes = [
                str(tr_item.hash).lower()
                for tr_item in torrents
                if tr_item.hash not in deleted_hashes
                and float(getattr(tr_item, "progress", 0.0) or 0.0) >= 1.0
                and getattr(tr_item, "hash", "")
            ]
            if done_hashes:
                self.downloads_repo.mark_completed_by_hashes(done_hashes)
        if self.downloads_repo is not None and hasattr(self.downloads_repo, "reconcile_missing_pushed_for_client"):
            live_hashes = {
                str(tr_item.hash).strip().lower()
                for tr_item in torrents
                if tr_item.hash not in deleted_hashes and getattr(tr_item, "hash", "")
            }
            emby_by_tmdb = self.emby_repo.get_all_episodes_map()[1] if self.emby_repo is not None else None
            self.downloads_repo.reconcile_missing_pushed_for_client(name, live_hashes, emby_eps_by_tmdb=emby_by_tmdb)

        if hasattr(self.qb_pool, "list_tags") and hasattr(self.qb_pool, "delete_tags"):
            used_tags: set[str] = set()
            for tr_item in torrents:
                if tr_item.hash in deleted_hashes:
                    continue
                item_tags = [tg.strip() for tg in str(getattr(tr_item, "tags", "") or "").split(",") if tg.strip()]
                mh_tags = [tg for tg in item_tags if tg.startswith("mh-add-")]
                tr_added = int(getattr(tr_item, "added_on", 0) or 0)
                stripped: set[str] = set()
                if mh_tags and tr_added > 0 and (now_ts - tr_added) >= 60 and hasattr(self.qb_pool, "remove_tags"):
                    try:
                        self.qb_pool.remove_tags(client_cfg, tr_item.hash, mh_tags)
                        stripped = set(mh_tags)
                    except Exception:
                        stripped = set()
                for tg in item_tags:
                    if tg not in stripped:
                        used_tags.add(tg)
            try:
                all_tags = self.qb_pool.list_tags(client_cfg)
            except Exception:
                all_tags = []
            stale_mh_tags = [tg for tg in all_tags if tg.startswith("mh-add-") and tg not in used_tags]
            if stale_mh_tags:
                self.qb_pool.delete_tags(client_cfg, stale_mh_tags)
                c_stats["cleaned_tags"] = len(stale_mh_tags)

    def run_cycle(self) -> dict[str, Any]:
        with self._cycle_lock:
            return self._run_cycle_locked()

    def _run_cycle_locked(self) -> dict[str, Any]:
        mode_cfg = self.settings_repo.get("mode")
        dry_run = bool(mode_cfg.get("qb_manager_dry_run", True))
        chase_targets = list_chase_targets(self.settings_repo)
        dt_cfg = self.settings_repo.get("download_target")
        min_free_gb = float(dt_cfg.get("min_free_disk_gb", 50) or 0) if isinstance(dt_cfg, dict) else 50.0
        clients = self.qb_repo.list_clients(enabled_only=True)
        now_dt = datetime.now(TZ_UTC8)
        now_ts = time.time()
        next_tracker_errors: dict[str, str] = {}
        active_seeding_keys: set[str] = set()
        all_clients_ok = True
        disk_warn = ""
        report: dict[str, Any] = {"dry_run": dry_run, "clients": {}, "actions": []}

        for client_cfg in clients:
            name = client_cfg["name"]
            rules = {r["category"].lower(): r for r in self.qb_repo.list_rules(client_name=name, enabled_only=True)}
            try:
                torrents = self.qb_pool.list_torrents(client_cfg)
                self.qb_repo.update_client_status(name, "ok", "")
            except Exception as exc:
                all_clients_ok = False
                self.qb_repo.update_client_status(name, "error", str(exc))
                report["clients"][name] = {"error": str(exc)}
                continue

            c_stats = {
                "torrents": len(torrents),
                "started": 0,
                "held": 0,
                "paused": 0,
                "moved": 0,
                "cleaned_dead": 0,
                "cleaned_rules": 0,
                "failover": 0,
            }
            deleted_hashes: set[str] = set()
            active_slow_keys: set[str] = set()

            self._clean_dead_trackers(
                client_cfg,
                name,
                torrents,
                now_ts=now_ts,
                dry_run=dry_run,
                active_seeding_keys=active_seeding_keys,
                next_tracker_errors=next_tracker_errors,
                deleted_hashes=deleted_hashes,
                c_stats=c_stats,
                actions=report["actions"],
            )
            self._apply_delete_rules(
                client_cfg,
                name,
                torrents,
                rules,
                now_ts=now_ts,
                dry_run=dry_run,
                deleted_hashes=deleted_hashes,
                c_stats=c_stats,
                actions=report["actions"],
            )

            active_dl_bytes_by_root: dict[str, int] = {}
            for tr_item in torrents:
                if tr_item.hash in deleted_hashes:
                    continue
                tr_prog = float(getattr(tr_item, "progress", 0.0) or 0.0)
                tr_st = str(getattr(tr_item, "state", "") or "")
                if tr_prog < 1.0 and tr_st not in _STOPPED_STATES and tr_st not in ("error", "missingFiles"):
                    tr_amt = int(getattr(tr_item, "amount_left", 0) or 0)
                    if tr_amt > 0:
                        rk = logical_mount_root(str(getattr(tr_item, "save_path", "") or ""))
                        active_dl_bytes_by_root[rk] = active_dl_bytes_by_root.get(rk, 0) + tr_amt

            for t in torrents:
                if t.hash in deleted_hashes:
                    continue
                cat = (getattr(t, "category", "") or "").strip().lower()
                rule = rules.get(cat) or {}
                in_chase = is_torrent_in_chase_scope(chase_targets, name, t)
                in_rename_scope = in_chase or (
                    self.renamer_service is not None
                    and self.renamer_service.is_torrent_in_rename_scope(chase_targets, name, t)
                )
                if not rule and not in_chase:
                    continue

                if in_chase and self._handle_slow_failover(
                    client_cfg=client_cfg,
                    client_name=name,
                    torrent=t,
                    category=cat,
                    now_ts=now_ts,
                    dry_run=dry_run or bool(mode_cfg.get("auto_download_dry_run", True)),
                    c_stats=c_stats,
                    actions=report["actions"],
                    deleted_hashes=deleted_hashes,
                    active_slow_keys=active_slow_keys,
                ):
                    continue

                should_cont, warn_msg = self._handle_delayed_start(
                    client_cfg=client_cfg,
                    name=name,
                    torrent=t,
                    cat=cat,
                    rule=rule,
                    in_chase=in_chase,
                    in_rename_scope=in_rename_scope,
                    now_dt=now_dt,
                    min_free_gb=min_free_gb,
                    mode_cfg=mode_cfg,
                    dry_run=dry_run,
                    active_dl_bytes_by_root=active_dl_bytes_by_root,
                    c_stats=c_stats,
                    actions=report["actions"],
                )
                if warn_msg:
                    disk_warn = warn_msg
                if should_cont:
                    continue

                if rule.get("seed_mode", "none") in ("fixed", "random"):
                    self._handle_seeding_torrent(
                        client_cfg=client_cfg,
                        torrent=t,
                        rule=rule,
                        now_ts=now_ts,
                        dry_run=dry_run,
                        c_stats=c_stats,
                        actions=report["actions"],
                    )

                self._handle_post_complete_move(
                    client_cfg=client_cfg,
                    name=name,
                    torrent=t,
                    cat=cat,
                    rule=rule,
                    now_ts=now_ts,
                    min_free_gb=min_free_gb,
                    dry_run=dry_run,
                    c_stats=c_stats,
                    actions=report["actions"],
                )

            for stale_sk in [k for k in self._slow_dl_since if k.startswith(f"{name}:") and k not in active_slow_keys]:
                self._slow_dl_since.pop(stale_sk, None)

            self._reconcile_and_clean_tags(
                client_cfg, name, torrents, deleted_hashes, now_ts=now_ts, dry_run=dry_run, c_stats=c_stats
            )
            report["clients"][name] = c_stats

        if all_clients_ok and not dry_run:
            self.qb_repo.prune_orphan_seeding_states(active_seeding_keys)
        self.last_tracker_errors = next_tracker_errors
        self.last_disk_warning = disk_warn
        return report

    def preview_delete_rule(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a draft or saved delete rule across live torrents without deleting anything."""
        return preview_delete_rule(self, payload, now_ts=time.time())

    def _handle_seeding_torrent(
        self,
        *,
        client_cfg: dict[str, Any],
        torrent: Any,
        rule: dict[str, Any],
        now_ts: float,
        dry_run: bool,
        c_stats: dict[str, int],
        actions: list[dict[str, Any]],
    ) -> None:
        client_name = client_cfg["name"]
        h = torrent.hash
        state_key = f"{client_name}:{h}"
        existing = self.qb_repo.get_seeding_state(state_key)

        if float(torrent.progress) < 1.0:
            if existing and not dry_run:
                self.qb_repo.delete_seeding_state(state_key)
            return

        if torrent.state not in SEEDING_STATES:
            if existing and existing.get("last_active_ts") is not None and not dry_run:
                self.qb_repo.upsert_seeding_state(
                    state_key, client_name, h, float(existing["elapsed_minutes"]), existing["target_minutes"], None
                )
            return

        seed_mode = rule["seed_mode"]
        if seed_mode == "fixed":
            target_min = int(rule.get("seed_fixed_minutes") or 0)
        elif existing and existing.get("target_minutes") is not None:
            target_min = int(existing["target_minutes"])
        else:
            rmin = int(rule.get("seed_random_min") or 1)
            rmax = int(rule.get("seed_random_max") or 30)
            target_min = random.randint(min(rmin, rmax), max(rmin, rmax))

        elapsed = float(existing["elapsed_minutes"]) if existing else 0.0
        last_ts = existing.get("last_active_ts") if existing else None
        if last_ts is not None:
            elapsed += max(0.0, (now_ts - float(last_ts)) / 60.0)

        if elapsed >= target_min:
            if not dry_run:
                self.qb_pool.pause_torrent(client_cfg, h)
                self.qb_repo.delete_seeding_state(state_key)
            c_stats["paused"] += 1
            actions.append(
                {
                    "client": client_name,
                    "action": "pause_seed",
                    "category": rule["category"],
                    "name": torrent.name[:80],
                    "elapsed_min": round(elapsed, 1),
                    "target_min": target_min,
                    "dry_run": dry_run,
                }
            )
        elif not dry_run:
            self.qb_repo.upsert_seeding_state(
                state_key, client_name, h, elapsed, target_min if seed_mode == "random" else None, now_ts
            )

    def _find_failover_alternative(self, dl_rec: dict[str, Any]) -> dict[str, Any] | None:
        return find_failover_alternative(self.wall_service, dl_rec)

    def _handle_slow_failover(
        self,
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
    ) -> bool:
        return handle_slow_failover(
            self,
            client_cfg=client_cfg,
            client_name=client_name,
            torrent=torrent,
            category=category,
            now_ts=now_ts,
            dry_run=dry_run,
            c_stats=c_stats,
            actions=actions,
            deleted_hashes=deleted_hashes,
            active_slow_keys=active_slow_keys,
            slow_failover_seconds=SLOW_FAILOVER_SECONDS,
            search_cooldown_seconds=SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS,
            slow_speed_bps=SLOW_SPEED_THRESHOLD_BPS,
            healthy_speed_bps=HEALTHY_SPEED_THRESHOLD_BPS,
            slow_max_progress=SLOW_MAX_PROGRESS,
        )

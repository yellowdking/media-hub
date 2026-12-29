"""qBittorrent multi-client automation (delayed start + TMDB hold gate, seeding timers, post-complete move)."""

import logging
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from app.clients.qbittorrent import QbClientPool, is_url_jwt_expired
from app.db.repositories import DownloadsRepo, PendingIdentRepo, QbRepo, RssRulesRepo, SettingsRepo
from app.domain.delete_rule_matcher import (
    evaluate_delete_rule_on_torrent,
    sort_matched_torrents,
    validate_delete_rule_payload,
)
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import has_tmdb_tag
from app.domain.spec import build_spec_profile, map_and_normalize_episode, match_candidate_to_subscription
from app.domain.target_scope import (
    check_disk_space_ok,
    is_torrent_in_chase_scope,
    list_chase_targets,
    logical_mount_root,
    measure_target_free_bytes,
)
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
TZ_UTC8 = timezone(timedelta(hours=8))
SEEDING_STATES = {"uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP"}
_STOPPED_STATES = {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"}
_ACTIVE_DL_STATES = {"downloading", "stalledDL", "metaDL", "forcedDL"}
SLOW_FAILOVER_SECONDS = 1800.0
SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS = 14400.0
SLOW_SPEED_THRESHOLD_BPS = 50 * 1024
HEALTHY_SPEED_THRESHOLD_BPS = 100 * 1024
SLOW_MAX_PROGRESS = 0.85
_DEAD_TRACKER_RE = re.compile(
    r"torrent\s+not\s+exists?|torrent\s+does\s+not\s+exist|torrent\s+not\s+found"
    r"|unregistered\s+torrent|torrent\s+(?:is\s+)?(?:not\s+registered|unregistered|deleted|has\s+been\s+deleted|banned)"
    r"|deleted\s+torrent|info[_\s-]?hash\s+not\s+found|unknown\s+torrent"
    r"|种子不存在|种子已被?删除|种子未注册|未注册的?种子|无效的?种子",
    re.IGNORECASE,
)


def detect_dead_tracker_message(trackers: list[Any]) -> str | None:
    """Return fatal tracker error message when real trackers confirm the torrent was deleted/unregistered."""
    real_trackers: list[tuple[int, str]] = []
    for tr in trackers or []:
        url = str(tr.get("url", "") if isinstance(tr, dict) else getattr(tr, "url", "") or "")
        tier = int((tr.get("tier", 0) if isinstance(tr, dict) else getattr(tr, "tier", 0)) or 0)
        if tier < 0 or url.startswith("**"):
            continue
        status = int((tr.get("status", 0) if isinstance(tr, dict) else getattr(tr, "status", 0)) or 0)
        msg = str((tr.get("msg", "") if isinstance(tr, dict) else getattr(tr, "msg", "")) or "").strip()
        real_trackers.append((status, msg))

    if not real_trackers:
        return None
    if any(st == 2 for st, _ in real_trackers):
        return None
    for st, msg in real_trackers:
        if st == 4 and msg and _DEAD_TRACKER_RE.search(msg):
            return msg
    return None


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

        # Unify identification ledger: never re-hold a hash already pushed with a TMDB ID
        if self.downloads_repo is not None:
            dl_rec = self.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                self._checked_hashes.add(t_hash)
                if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                    self.pending_ident_repo.dismiss_by_hash(t_hash)
                return False

        # Pure RSS-rule downloads are outside TMDB chase identification scope
        if (
            self.rss_rules_repo is not None
            and self.rss_rules_repo.has_client_hash(client_name, t_hash)
            and (self.downloads_repo is None or self.downloads_repo.find_by_hash(t_hash) is None)
        ):
            self._checked_hashes.add(t_hash)
            if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            return False

        # Check inner torrent files for existing -[tmdb=ID] pre-rename marker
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

        # For already-held torrents, run a fast local/cached re-resolve so fixed parser/mappings auto-heal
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
            del_rules = [
                dr
                for dr in self.qb_repo.list_delete_rules(enabled_only=True)
                if not dr.get("client_name") or dr.get("client_name") == name
            ]
            free_gb_cache: dict[str, float | None] = {}

            def _root_free_gb(
                sp: str,
                *,
                _cfg: dict[str, Any] = client_cfg,
                _cache: dict[str, float | None] = free_gb_cache,
            ) -> float | None:
                rk = logical_mount_root(sp)
                if rk not in _cache:
                    fb, _ = measure_target_free_bytes(sp, qb_pool=self.qb_pool, qb_cfg=_cfg)
                    _cache[rk] = round(fb / (1024**3), 2) if fb is not None else None
                return _cache[rk]

            for t in torrents:
                t_state = str(getattr(t, "state", "") or "")
                t_added = int(getattr(t, "added_on", 0) or 0)
                t_key = f"{name}:{t.hash}"
                active_seeding_keys.add(t_key)
                if t_state not in _STOPPED_STATES and (t_added <= 0 or (now_ts - t_added) >= 120):
                    try:
                        trks = self.qb_pool.list_torrent_trackers(client_cfg, t.hash)
                        dead_msg = detect_dead_tracker_message(trks)
                    except Exception:
                        dead_msg = None
                    if dead_msg:
                        next_tracker_errors[t_key] = dead_msg
                        deleted_hashes.add(t.hash)
                        if not dry_run:
                            done_on_disk = float(getattr(t, "progress", 0.0) or 0.0) >= 1.0
                            self.qb_pool.delete_torrent(client_cfg, t.hash, delete_files=True)
                            self.qb_repo.delete_seeding_state(t_key)
                            if self.downloads_repo:
                                dl_rec = self.downloads_repo.find_by_hash(t.hash)
                                if dl_rec:
                                    self.downloads_repo.update(
                                        int(dl_rec["id"]),
                                        {
                                            "status": "completed" if done_on_disk else "cleaned",
                                            "cleanup_status": "cleaned",
                                        },
                                    )
                            if self.pending_ident_repo:
                                self.pending_ident_repo.dismiss_by_hash(t.hash)
                            next_tracker_errors.pop(t_key, None)
                        c_stats["cleaned_dead"] += 1
                        report["actions"].append(
                            {
                                "client": name,
                                "action": "delete_dead_tracker",
                                "category": (getattr(t, "category", "") or "").strip().lower(),
                                "name": t.name[:80],
                                "reason": dead_msg,
                                "dry_run": dry_run,
                            }
                        )

            active_rule_match_keys: set[tuple[int, str, str]] = set()
            for dr in del_rules:
                dr_id = int(dr["id"])
                needs_free = any(str(c.get("field") or "") == "free_space_gb" for c in (dr.get("conditions") or []))
                eligible: list[tuple[Any, dict[str, Any]]] = []
                for t in torrents:
                    if t.hash in deleted_hashes:
                        continue
                    t_cat = (getattr(t, "category", "") or "").strip().lower()
                    t_delay_h = float((rules.get(t_cat) or {}).get("delay_start_hours") or 0.0)
                    f_gb = _root_free_gb(str(getattr(t, "save_path", "") or "")) if needs_free else None
                    ok, metrics = evaluate_delete_rule_on_torrent(
                        t,
                        dr,
                        now_ts=now_ts,
                        free_space_gb=f_gb,
                        category_delay_hours=t_delay_h,
                    )
                    if not ok:
                        continue
                    mkey = (dr_id, name, t.hash)
                    active_rule_match_keys.add(mkey)
                    first_ts = self._delete_match_since.setdefault(mkey, now_ts)
                    if (now_ts - first_ts) >= int(dr.get("duration_seconds") or 0):
                        eligible.append((t, metrics))

                ordered = sort_matched_torrents(eligible, str(dr.get("sort_by") or "added_asc"))
                max_cnt = int(dr.get("max_delete_count") or 0)
                if max_cnt > 0:
                    ordered = ordered[:max_cnt]
                for t, metrics in ordered:
                    deleted_hashes.add(t.hash)
                    t_key = f"{name}:{t.hash}"
                    mkey = (dr_id, name, t.hash)
                    if not dry_run:
                        done_on_disk = float(getattr(t, "progress", 0.0) or 0.0) >= 1.0
                        self.qb_pool.delete_torrent(client_cfg, t.hash, delete_files=bool(dr.get("delete_files", True)))
                        self.qb_repo.delete_seeding_state(t_key)
                        if self.downloads_repo:
                            dl_rec = self.downloads_repo.find_by_hash(t.hash)
                            if dl_rec:
                                self.downloads_repo.update(
                                    int(dl_rec["id"]),
                                    {
                                        "status": "completed" if done_on_disk else "cleaned",
                                        "cleanup_status": "cleaned",
                                    },
                                )
                        if self.pending_ident_repo:
                            self.pending_ident_repo.dismiss_by_hash(t.hash)
                        self._delete_match_since.pop(mkey, None)
                    c_stats["cleaned_rules"] += 1
                    report["actions"].append(
                        {
                            "client": name,
                            "action": "delete_by_rule",
                            "rule_name": dr["name"],
                            "category": (getattr(t, "category", "") or "").strip().lower(),
                            "name": t.name[:80],
                            "reason": f"{dr['name']} ({metrics['summary']})",
                            "dry_run": dry_run,
                        }
                    )

            for stale_k in [k for k in self._delete_match_since if k[1] == name and k not in active_rule_match_keys]:
                self._delete_match_since.pop(stale_k, None)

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
                t_state = str(getattr(t, "state", "") or "")
                t_added = int(getattr(t, "added_on", 0) or 0)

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

                delay_h = float(rule.get("delay_start_hours") or 0)
                should_check_start = (
                    float(t.progress) < 1.0
                    and t.state in ("stoppedDL", "pausedDL")
                    and (in_chase or bool(rule))
                )
                if should_check_start:
                    added_dt = datetime.fromtimestamp(t.added_on, TZ_UTC8) if int(getattr(t, "added_on", 0) or 0) > 0 else now_dt
                    if now_dt >= added_dt + timedelta(hours=max(0.0, delay_h)):
                        if in_chase and self._should_hold_for_tmdb(name, t, client_cfg=client_cfg):
                            c_stats["held"] += 1
                            report["actions"].append(
                                {
                                    "client": name,
                                    "action": "hold_identify",
                                    "category": cat,
                                    "name": t.name[:80],
                                    "dry_run": dry_run,
                                }
                            )
                            continue
                        if in_rename_scope and self.renamer_service is not None:
                            ren_dry = dry_run or bool(mode_cfg.get("renamer_dry_run", True))
                            try:
                                pre_res = self.renamer_service.rename_torrent_pre_download(client_cfg, t, dry_run=ren_dry)
                                if pre_res.get("matched", 0) > 0:
                                    report["actions"].append(
                                        {
                                            "client": name,
                                            "action": "pre_rename",
                                            "category": cat,
                                            "name": t.name[:80],
                                            "count": int(pre_res["matched"]),
                                            "dry_run": ren_dry,
                                        }
                                    )
                            except Exception as exc:
                                logger.warning("下载前自动重命名失败 (%s): %s", t.name[:80], exc)

                        req_bytes = int(getattr(t, "amount_left", 0) or getattr(t, "size", 0) or 0)
                        sp_str = str(getattr(t, "save_path", "") or "")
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
                            disk_warn = f"剩余 {free_gb} GB，已暂停新下载"
                            c_stats["held"] += 1
                            report["actions"].append(
                                {
                                    "client": name,
                                    "action": "hold_disk_low",
                                    "category": cat,
                                    "name": t.name[:80],
                                    "free_gb": free_gb,
                                    "dry_run": dry_run,
                                }
                            )
                            continue

                        if not dry_run:
                            self.qb_pool.resume_torrent(client_cfg, t.hash)
                        active_dl_bytes_by_root[sp_root] = active_dl_bytes_by_root.get(sp_root, 0) + max(0, req_bytes)
                        c_stats["started"] += 1
                        report["actions"].append(
                            {"client": name, "action": "start", "category": cat, "name": t.name[:80], "dry_run": dry_run}
                        )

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

                move_h = float(rule.get("move_after_hours") or 0)
                move_target = (rule.get("move_target_dir") or "").replace("\\", "/").rstrip("/")
                if (
                    move_h > 0
                    and move_target
                    and float(t.progress) >= 1.0
                    and int(t.completion_on) > 0
                    and t_state not in ("moving", "checkingUP", "checkingDL", "allocating")
                ):
                    hours_done = (now_ts - int(t.completion_on)) / 3600.0
                    cur_path = (getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
                    if hours_done >= move_h and cur_path.lower() != move_target.lower():
                        cur_root = logical_mount_root(cur_path)
                        tgt_root = logical_mount_root(move_target)
                        if cur_root and tgt_root and cur_root != tgt_root:
                            move_bytes = int(getattr(t, "total_size", 0) or getattr(t, "size", 0) or 0)
                            move_ok, move_free_gb = check_disk_space_ok(
                                move_target,
                                move_bytes,
                                min_free_gb,
                                qb_pool=self.qb_pool,
                                qb_cfg=client_cfg,
                            )
                            if not move_ok:
                                report["actions"].append(
                                    {
                                        "client": name,
                                        "action": "hold_move_disk_low",
                                        "category": cat,
                                        "name": t.name[:80],
                                        "free_gb": move_free_gb,
                                        "dry_run": dry_run,
                                    }
                                )
                                continue
                        if not dry_run:
                            self.qb_pool.set_location(client_cfg, t.hash, move_target)
                        c_stats["moved"] += 1
                        report["actions"].append(
                            {
                                "client": name,
                                "action": "move",
                                "category": cat,
                                "name": t.name[:80],
                                "target": move_target,
                                "dry_run": dry_run,
                            }
                        )

            for stale_sk in [k for k in self._slow_dl_since if k.startswith(f"{name}:") and k not in active_slow_keys]:
                self._slow_dl_since.pop(stale_sk, None)

            if not dry_run and self.downloads_repo is not None and hasattr(self.downloads_repo, "mark_completed_by_hashes"):
                done_hashes = [
                    str(tr_item.hash).lower()
                    for tr_item in torrents
                    if tr_item.hash not in deleted_hashes
                    and float(getattr(tr_item, "progress", 0.0) or 0.0) >= 1.0
                    and getattr(tr_item, "hash", "")
                ]
                if done_hashes:
                    self.downloads_repo.mark_completed_by_hashes(done_hashes)
            if (
                not dry_run
                and self.downloads_repo is not None
                and hasattr(self.downloads_repo, "reconcile_missing_pushed_for_client")
            ):
                live_hashes = {
                    str(tr_item.hash).strip().lower()
                    for tr_item in torrents
                    if tr_item.hash not in deleted_hashes and getattr(tr_item, "hash", "")
                }
                emby_by_tmdb = self.emby_repo.get_all_episodes_map()[1] if self.emby_repo is not None else None
                self.downloads_repo.reconcile_missing_pushed_for_client(
                    name,
                    live_hashes,
                    emby_eps_by_tmdb=emby_by_tmdb,
                )

            if not dry_run and hasattr(self.qb_pool, "list_tags") and hasattr(self.qb_pool, "delete_tags"):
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

            report["clients"][name] = c_stats
        if all_clients_ok and not dry_run:
            self.qb_repo.prune_orphan_seeding_states(active_seeding_keys)
        self.last_tracker_errors = next_tracker_errors
        self.last_disk_warning = disk_warn
        return report

    def preview_delete_rule(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a draft or saved delete rule across live torrents without deleting anything."""
        rule = validate_delete_rule_payload(payload, require_name=False)
        clients = self.qb_repo.list_clients(enabled_only=True)
        target_client = rule["client_name"]
        if target_client:
            clients = [c for c in clients if c["name"] == target_client]
            if not clients:
                raise ValueError(f"未找到启用中的客户端: {target_client}")

        now_ts = time.time()
        needs_free = any(str(c.get("field") or "") == "free_space_gb" for c in rule["conditions"])
        total_scanned = 0
        matched: list[tuple[str, Any, dict[str, Any]]] = []

        for cfg in clients:
            cname = cfg["name"]
            rules = {r["category"].lower(): r for r in self.qb_repo.list_rules(client_name=cname, enabled_only=True)}
            try:
                torrents = self.qb_pool.list_torrents(cfg)
            except Exception as exc:
                if target_client:
                    raise ValueError(f"客户端 {cname} 读取失败: {exc}") from exc
                continue
            free_cache: dict[str, float | None] = {}
            for t in torrents:
                total_scanned += 1
                f_gb: float | None = None
                if needs_free:
                    sp = str(getattr(t, "save_path", "") or "")
                    rk = logical_mount_root(sp)
                    if rk not in free_cache:
                        fb, _ = measure_target_free_bytes(sp, qb_pool=self.qb_pool, qb_cfg=cfg)
                        free_cache[rk] = round(fb / (1024**3), 2) if fb is not None else None
                    f_gb = free_cache[rk]
                t_cat = (getattr(t, "category", "") or "").strip().lower()
                t_delay_h = float((rules.get(t_cat) or {}).get("delay_start_hours") or 0.0)
                ok, metrics = evaluate_delete_rule_on_torrent(
                    t,
                    rule,
                    now_ts=now_ts,
                    free_space_gb=f_gb,
                    category_delay_hours=t_delay_h,
                )
                if ok:
                    matched.append((cname, t, metrics))

        ordered = sort_matched_torrents([(t, {**m, "_cname": cn}) for cn, t, m in matched], rule["sort_by"])
        items = [
            {
                "client_name": metrics["_cname"],
                "hash": t.hash,
                "name": str(getattr(t, "name", "") or ""),
                "category": str(getattr(t, "category", "") or ""),
                "size_gb": metrics["size_gb"],
                "progress_pct": metrics["progress"],
                "added_hours": metrics["added_hours"],
                "dlspeed_kb": metrics["dlspeed_kb"],
                "state": metrics["state"],
                "summary": metrics["summary"],
            }
            for t, metrics in ordered[:60]
        ]
        return {"total_scanned": total_scanned, "matched_count": len(matched), "items": items}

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
        """Return a viable faster/alternative RSS candidate covering the stalled download record, or None."""
        ws = self.wall_service
        if ws is None:
            return None
        tid = dl_rec.get("tmdb_id")
        if not tid:
            return None
        tid_int = int(tid)
        tkind = str(dl_rec.get("tmdb_kind") or "tv")
        sub = ws.subs_repo.get(tid_int, tkind)
        if not sub or sub.get("status") not in ("active", "completed"):
            return None

        old_raw = str(dl_rec.get("raw_title") or "").strip()
        old_site = str(dl_rec.get("site_name") or "").strip().lower()
        target_season = int(dl_rec.get("season") or 1)
        target_eps = {int(x) for x in (dl_rec.get("episodes") or []) if int(x) != 0}

        cat_row = ws.catalog_repo.get(tid_int, tkind)
        offset_rules = ws.renamer_repo.list_rules(enabled_only=True)
        items = ws.rss_items_repo.list_for_tmdb(tid_int, tkind)
        planner = ws.planner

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
        """Detect chase torrents stalled/slow for >=30m and switch to an alternative site when available."""
        if self.downloads_repo is None or self.wall_service is None:
            return False
        t_hash = str(getattr(torrent, "hash", "") or "")
        t_state = str(getattr(torrent, "state", "") or "")
        prog = float(getattr(torrent, "progress", 0.0) or 0.0)
        if not t_hash or t_state not in _ACTIVE_DL_STATES or prog >= SLOW_MAX_PROGRESS:
            return False

        slow_key = f"{client_name}:{t_hash.lower()}"
        dlspeed = int(getattr(torrent, "dlspeed", 0) or 0)
        if dlspeed >= HEALTHY_SPEED_THRESHOLD_BPS:
            self._slow_dl_since.pop(slow_key, None)
            return False

        dl_rec = self.downloads_repo.find_by_hash(t_hash)
        if not dl_rec or dl_rec.get("status") != "pushed" or not dl_rec.get("tmdb_id"):
            return False

        active_slow_keys.add(slow_key)
        prev = self._slow_dl_since.get(slow_key)
        if prev is None:
            if dlspeed < SLOW_SPEED_THRESHOLD_BPS:
                self._slow_dl_since[slow_key] = (now_ts, prog)
            return False

        first_slow_ts, ref_prog = prev
        elapsed = now_ts - first_slow_ts
        if elapsed < SLOW_FAILOVER_SECONDS:
            return False

        total_size = int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)
        prog_delta = max(0.0, prog - ref_prog)
        if total_size > 0:
            avg_bps = (prog_delta * total_size) / max(elapsed, 1.0)
            if avg_bps >= SLOW_SPEED_THRESHOLD_BPS:
                if dlspeed < SLOW_SPEED_THRESHOLD_BPS:
                    self._slow_dl_since[slow_key] = (now_ts, prog)
                else:
                    self._slow_dl_since.pop(slow_key, None)
                return False
        elif prog_delta > 0.10:
            if dlspeed < SLOW_SPEED_THRESHOLD_BPS:
                self._slow_dl_since[slow_key] = (now_ts, prog)
            else:
                self._slow_dl_since.pop(slow_key, None)
            return False

        tid = int(dl_rec["tmdb_id"])
        tkind = str(dl_rec.get("tmdb_kind") or "tv")
        old_site = str(dl_rec.get("site_name") or "").strip()
        old_raw = str(dl_rec.get("raw_title") or "").strip()

        alt = self._find_failover_alternative(dl_rec)
        if alt is None:
            last_s = self._failover_search_ts.get((tid, tkind), 0.0)
            if (now_ts - last_s) >= SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS:
                self._failover_search_ts[(tid, tkind)] = now_ts
                try:
                    self.wall_service.rss_ingest.search_missing_via_rss(
                        tid,
                        title=str(dl_rec.get("title") or ""),
                        force=True,
                        tmdb_kind=tkind,
                        exclude_feeds={old_site} if old_site else None,
                        run_auto_download=False,
                    )
                    alt = self._find_failover_alternative(dl_rec)
                except Exception as exc:
                    logger.debug("慢种跨站补搜失败 (tmdb=%s): %s", tid, exc)

        if alt is None:
            return False

        alt_site = str(alt.get("feed_name") or "").strip()
        if not dry_run:
            # 1. Push and verify replacement BEFORE deleting the existing torrent/files
            self.wall_service.planner.mark_slow_candidate(raw_title=old_raw)
            dl_id = int(dl_rec["id"])
            old_season = int(dl_rec.get("season") or 1)
            old_eps = [int(x) for x in (dl_rec.get("episodes") or [])]
            push_res: dict[str, Any] = {}
            push_err = ""
            try:
                try:
                    push_res = self.wall_service.run_auto_download(
                        only_tmdb=(tid, tkind),
                        immediate_start=True,
                        exclude_hashes={t_hash.lower()},
                        exclude_download_ids={dl_id},
                        require_disk_ok=True,
                    )
                except TypeError:
                    try:
                        push_res = self.wall_service.run_auto_download(only_tmdb=(tid, tkind), immediate_start=True)
                    except TypeError:
                        push_res = self.wall_service.run_auto_download(only_tmdb=(tid, tkind))
            except Exception as exc:
                push_err = str(exc)
                logger.warning("慢种切站推送替代任务失败 (tmdb=%s): %s", tid, exc)

            def _is_valid_replacement(res_obj: Any) -> bool:
                if not isinstance(res_obj, dict) or res_obj.get("dry_run"):
                    return False
                pushed_recs = res_obj.get("pushed_records")
                if isinstance(pushed_recs, list):
                    for rec in pushed_recs:
                        if not isinstance(rec, dict):
                            continue
                        new_hash = str(rec.get("torrent_hash") or "").strip().lower()
                        new_client = str(rec.get("qb_client") or "").strip()
                        if not new_hash or new_hash == t_hash.lower() or not new_client:
                            continue
                        if str(rec.get("status") or "") == "dry_run":
                            continue
                        if tkind == "movie":
                            if str(rec.get("tmdb_kind") or "tv") == "movie":
                                return True
                            continue
                        rec_season = int(rec.get("season") or 1)
                        rec_eps = [int(x) for x in (rec.get("episodes") or [])]
                        if rec_season != old_season:
                            continue
                        if not old_eps or -1 in old_eps or -1 in rec_eps or set(old_eps).issubset(set(rec_eps)):
                            return True
                    return False
                return (int(res_obj.get("pushed") or 0) + int(res_obj.get("upgraded") or 0)) > 0

            if push_err or not _is_valid_replacement(push_res):
                err_detail = push_err or "; ".join(str(e) for e in (push_res.get("errors") or []) if e) or "替代任务未推送成功"
                logger.warning("慢种切站未完成，保留原任务 (%s): %s", str(getattr(torrent, "name", "") or "")[:60], err_detail)
                # Reset slow timer so we wait another interval before retrying instead of thrashing
                self._slow_dl_since[slow_key] = (now_ts, prog)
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

            # 2. Replacement verified: now safely remove the stalled torrent & update old record
            self.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=True)
            self.downloads_repo.update(dl_id, {"status": "failed", "cleanup_status": "cleaned"})
            self.qb_repo.delete_seeding_state(f"{client_name}:{t_hash}")
            if self.pending_ident_repo:
                self.pending_ident_repo.dismiss_by_hash(t_hash)
            deleted_hashes.add(t_hash)
            self._slow_dl_since.pop(slow_key, None)
            self.wall_service.planner.invalidate_qb_inventory()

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

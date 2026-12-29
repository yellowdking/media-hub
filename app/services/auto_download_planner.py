"""qBittorrent chase-scope inventory, 3-phase season-pack vs episode planner, and superseded torrent cleanup."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from app.clients.qbittorrent import PermanentTorrentError, QbClientPool, is_url_jwt_expired
from app.clients.rss import redact_rss_secrets
from app.db.repositories import (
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
from app.domain.models import ParsedTorrent, norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import VIDEO_EXTS, extract_tmdb_id_from_text
from app.domain.spec import (
    SpecProfile,
    build_spec_profile,
    evaluate_episode_action,
    map_and_normalize_episode,
    map_episode_with_offset_rules,
    match_candidate_to_subscription,
)
from app.domain.target_scope import (
    check_disk_space_ok,
    choose_chase_target,
    is_client_in_chase_scope,
    is_torrent_in_chase_scope,
    list_chase_targets,
    logical_mount_root,
    measure_target_free_bytes,
)
from app.services.auto_offset import ensure_auto_single_season_offset_rule
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
_PAUSED_DL_STATES = {"stoppedDL", "pausedDL"}
_FAILED_RETRY_COOLDOWN_SEC = 900.0
_MAX_FAILED_RETRIES = 3
_TMDB_SEASON_TTL_SEC = 43200.0
_SLOW_CANDIDATE_TTL_SEC = 86400.0


def _seeder_rank(row: dict[str, Any]) -> int:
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


def _seeder_count(row: dict[str, Any]) -> int:
    raw = row.get("seeders", -1)
    try:
        return int(raw) if raw is not None else -1
    except (TypeError, ValueError):
        return -1


def _site_key(url: str) -> str:
    try:
        host = (urlparse(url or "").netloc or "").split(":")[0].lower()
    except Exception:
        return ""
    for prefix in ("rss.", "www."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host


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


def _can_supersede_record(old_rec: dict[str, Any] | None, new_season: int, new_eps: list[int]) -> bool:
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

    def _has_already_pushed(
        self,
        raw_title: str,
        *,
        guid_key: str = "",
        include_dry_run: bool = False,
    ) -> bool:
        if self.downloads_repo.has_title_pushed(raw_title, include_dry_run=include_dry_run):
            return True
        if self.rss_rules_repo is not None and self.rss_rules_repo.has_pushed(
            guid_key=guid_key,
            raw_title=raw_title,
            include_dry_run=include_dry_run,
        ):
            return True
        return False

    def _resolve_torrent_tmdb(self, parsed: ParsedTorrent, t_name: str, t_hash: str) -> dict[str, Any]:
        tag_tid = extract_tmdb_id_from_text(t_name)
        if tag_tid:
            for tk in ("movie", "tv") if parsed.media_type == "movie" else ("tv", "movie"):
                cr = self.catalog_repo.get(tag_tid, tk)
                if cr:
                    return {
                        "confident": True,
                        "tmdb_id": tag_tid,
                        "tmdb_kind": tk,
                        "category": cr.get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv"),
                    }
            return {
                "confident": True,
                "tmdb_id": tag_tid,
                "tmdb_kind": "movie" if parsed.media_type == "movie" else "tv",
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
            }

        if t_hash:
            dl_rec = self.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                tid = int(dl_rec["tmdb_id"])
                tk = str(dl_rec.get("tmdb_kind") or "tv")
                cr = self.catalog_repo.get(tid, tk)
                return {
                    "confident": True,
                    "tmdb_id": tid,
                    "tmdb_kind": tk,
                    "category": (cr or {}).get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv"),
                }

        return self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)

    def get_qb_inventory(
        self,
        *,
        force_refresh: bool = False,
        exclude_hashes: set[str] | None = None,
    ) -> dict[tuple[int, str, int, int], dict[str, Any]]:
        norm_excl = {h.strip().lower() for h in (exclude_hashes or set()) if h and h.strip()}
        now = time.monotonic()
        if not norm_excl:
            with self._inv_lock:
                if not force_refresh and self._qb_inv_loaded and (now - self._qb_inv_ts) < 45.0:
                    return self._qb_inv_map

        self.tmdb_resolver.ensure_loaded()
        offset_rules = self.renamer_repo.list_rules(enabled_only=True)
        chase_targets = list_chase_targets(self.settings_repo)
        subs_by_key = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in self.subs_repo.list()}
        clients = self.qb_repo.list_clients(enabled_only=True)
        inv: dict[tuple[int, str, int, int], dict[str, Any]] = {}
        part_inv: dict[tuple[int, str, int, int, str], dict[str, Any]] = {}
        show_status: dict[tuple[int, str], dict[str, Any]] = {}

        for cfg in clients:
            cname = cfg["name"]
            if not is_client_in_chase_scope(chase_targets, cname):
                continue
            try:
                torrents = self.qb_pool.list_torrents(cfg)
            except Exception as exc:
                logger.warning("读取 %s 种子列表失败: %s", cname, exc)
                continue

            now_ts = time.time()
            rule_hashes = self.rss_rules_repo.list_pushed_hashes(cname) if self.rss_rules_repo is not None else set()
            for t in torrents:
                if not is_torrent_in_chase_scope(chase_targets, cname, t):
                    continue
                t_hash = str(getattr(t, "hash", "") or "")
                if norm_excl and t_hash.lower() in norm_excl:
                    continue
                if t_hash and t_hash.lower() in rule_hashes and self.downloads_repo.find_by_hash(t_hash) is None:
                    continue
                t_name = str(getattr(t, "name", "") or "")
                t_size = int(getattr(t, "total_size", 0) or getattr(t, "size", 0) or 0)
                t_prog = float(getattr(t, "progress", 0.0) or 0.0)
                t_state = str(getattr(t, "state", "") or "")
                t_added = int(getattr(t, "added_on", 0) or 0)
                if not t_name:
                    continue
                if t_state in ("error", "missingFiles") or (
                    t_state in ("stalledDL", "metaDL")
                    and t_prog < 0.05
                    and t_added > 0
                    and (now_ts - t_added) > 72 * 3600
                ):
                    continue

                parsed = parse_torrent_title(t_name, enclosure_bytes=t_size)
                resolved = self._resolve_torrent_tmdb(parsed, t_name, t_hash)

                pairs: list[tuple[int, int]] = []
                if parsed.episodes:
                    s_num = int(parsed.season or 1)
                    for ep in parsed.episodes:
                        pairs.append((s_num, int(ep)))
                elif parsed.media_type == "movie":
                    pairs = [(1, 0)]
                elif t_hash:
                    cached_files = self._qb_files_cache.get(t_hash)
                    if cached_files is None:
                        try:
                            raw_files = self.qb_pool.list_torrent_files(cfg, t_hash)
                            cached_files = [
                                str(getattr(f, "name", "") or "")
                                for f in raw_files
                                if any(str(getattr(f, "name", "") or "").lower().endswith(ext) for ext in VIDEO_EXTS)
                            ]
                            if len(self._qb_files_cache) >= 2000:
                                self._qb_files_cache.clear()
                            self._qb_files_cache[t_hash] = cached_files
                        except Exception:
                            cached_files = []
                    for fn in cached_files:
                        fp = parse_torrent_title(fn.split("/")[-1])
                        if fp.episodes:
                            fs = int(fp.season or parsed.season or 1)
                            for ep in fp.episodes:
                                pairs.append((fs, int(ep)))
                            if not resolved.get("tmdb_id"):
                                resolved = self._resolve_torrent_tmdb(fp, fn, t_hash)
                if not pairs and parsed.is_complete_pack:
                    s_num = int(parsed.season or 1)
                    if parsed.pack_episode_count > 0:
                        pairs = [(s_num, ep) for ep in range(1, int(parsed.pack_episode_count) + 1)]
                    else:
                        pairs = [(s_num, -1)]

                if not resolved.get("tmdb_id") or not pairs:
                    continue

                tid = int(resolved["tmdb_id"])
                tkind = str(resolved.get("tmdb_kind") or "tv")
                cat_r = resolved.get("category") or "tv"
                ep_cnt = max(len(set(pairs)), 1)
                ep_gb = round((t_size / (1024**3)) / ep_cnt, 3) if t_size > 0 else 0.0
                parsed.per_episode_gb = ep_gb
                sp = build_spec_profile(parsed, cat_r)

                sub = subs_by_key.get((tid, tkind))
                if sub is not None:
                    matched_ml = match_candidate_to_subscription(sp, sub)
                    qb_ml = matched_ml if matched_ml > 0 else 1
                elif tkind == "movie":
                    qb_ml = 2
                elif cat_r == "anime":
                    qb_ml = 2 if sp.platform.upper() == "CR" else 1
                else:
                    qb_ml = 2 if sp.is_hdr else 1

                info = {
                    "client_name": cname,
                    "hash": t_hash,
                    "name": t_name,
                    "progress": t_prog,
                    "state": t_state,
                    "tier": sp.tier,
                    "score": sp.score,
                    "is_hfr": sp.is_hfr,
                    "source": sp.source,
                    "label": sp.label,
                    "spec_key": sp.spec_key,
                    "per_episode_gb": ep_gb,
                    "match_level": qb_ml,
                    "episode_part": parsed.episode_part,
                }
                show_status[(tid, tkind)] = info

                rank = (info["tier"], int(bool(info["is_hfr"])), info["score"], ep_gb)
                qb_cat_row = self.catalog_repo.get(tid, tkind)
                for raw_s, raw_ep in set(pairs):
                    ms, me = (
                        map_and_normalize_episode(
                            [t_name, parsed.main_title],
                            raw_s,
                            raw_ep,
                            offset_rules,
                            tmdb_id=tid,
                            cat_row=qb_cat_row,
                        )
                        if raw_ep > 0
                        else (raw_s, raw_ep)
                    )
                    for ts, tep in ((raw_s, raw_ep), (ms, me)):
                        k = (tid, tkind, ts, tep)
                        cur = inv.get(k)
                        if cur is None or rank > (cur["tier"], int(bool(cur.get("is_hfr"))), cur["score"], cur["per_episode_gb"]):
                            inv[k] = info
                        pk = (tid, tkind, ts, tep, parsed.episode_part)
                        cur_p = part_inv.get(pk)
                        if cur_p is None or rank > (cur_p["tier"], int(bool(cur_p.get("is_hfr"))), cur_p["score"], cur_p["per_episode_gb"]):
                            part_inv[pk] = info
                if parsed.is_complete_pack and pairs:
                    raw_ps = int(parsed.season or 1)
                    mps, _ = map_and_normalize_episode(
                        [t_name, parsed.main_title],
                        raw_ps,
                        1,
                        offset_rules,
                        tmdb_id=tid,
                        cat_row=qb_cat_row,
                    )
                    for ts in (raw_ps, mps):
                        sk = (tid, tkind, ts, -1)
                        cur = inv.get(sk)
                        if cur is None or rank > (cur["tier"], int(bool(cur.get("is_hfr"))), cur["score"], cur["per_episode_gb"]):
                            inv[sk] = info

        with self._inv_lock:
            self._qb_part_inv = part_inv
            if not norm_excl:
                self._qb_inv_map = inv
                self._qb_show_status = show_status
                self._qb_inv_ts = now
                self._qb_inv_loaded = True
            else:
                self._qb_inv_loaded = False
        return inv

    def _delete_old_if_paused_zero(
        self,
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
            old_cfg = self.qb_repo.get_client(old_qb) if old_qb else None
            if old_cfg and old_hash:
                if old_qb not in qb_torrents_cache:
                    try:
                        qb_torrents_cache[old_qb] = {t.hash: t for t in self.qb_pool.list_torrents(old_cfg)}
                    except Exception:
                        qb_torrents_cache[old_qb] = {}
                old_t = qb_torrents_cache[old_qb].get(old_hash)
                if old_t is not None:
                    st = str(getattr(old_t, "state", "") or "")
                    prog = float(getattr(old_t, "progress", 0.0) or 0.0)
                    if st in _PAUSED_DL_STATES and prog <= 0.001:
                        try:
                            self.qb_pool.delete_torrent(old_cfg, old_hash, delete_files=True)
                            self.qb_repo.delete_seeding_state(f"{old_qb}:{old_hash}")
                            self.pending_ident_repo.dismiss_by_hash(old_hash)
                            self.downloads_repo.update(oid, {"status": "cleaned", "cleanup_status": "cleaned"})
                            deleted_now = True
                        except Exception as exc:
                            logger.warning("立即清理 0%% 暂停旧种失败 (%s): %s", old_hash, exc)
                    elif not only_if_paused_zero and st not in _PAUSED_DL_STATES and 0.0 < prog < 0.85:
                        pause_fn = getattr(self.qb_pool, "pause_torrent", None)
                        if callable(pause_fn):
                            try:
                                pause_fn(old_cfg, old_hash)
                            except Exception as exc:
                                logger.debug("暂停被洗版下载中旧种失败 (%s): %s", old_hash, exc)
            if not deleted_now and not only_if_paused_zero:
                self.downloads_repo.update(oid, {"cleanup_status": "waiting_new_complete"})

    def _apply_pack_selective_priority(
        self,
        *,
        qb_cfg: dict[str, Any],
        torrent_hash: str,
        tmdb_id: int | None,
        wanted_eps: list[int],
        offset_rules: list[dict[str, Any]],
    ) -> None:
        set_fp = getattr(self.qb_pool, "set_file_priority", None)
        list_files_fn = getattr(self.qb_pool, "list_torrent_files", None)
        if not callable(set_fp) or not callable(list_files_fn):
            return
        try:
            raw_files = list_files_fn(qb_cfg, torrent_hash)
        except Exception:
            return
        wanted_set = set(int(e) for e in wanted_eps if int(e) > 0)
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

    def _collect_client_metrics(self, chase_targets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        all_clients = {c["name"]: c for c in self.qb_repo.list_clients(enabled_only=False)}
        metrics: dict[str, dict[str, Any]] = {}
        client_cache: dict[str, tuple[bool, bool, list[Any], int | None]] = {}

        for tgt in chase_targets:
            cname = (tgt.get("qb_client") or "").strip()
            if not cname:
                continue
            if cname not in client_cache:
                cfg = all_clients.get(cname)
                if not cfg or not cfg.get("enabled", True):
                    client_cache[cname] = (False, False, [], None)
                else:
                    try:
                        torrents = self.qb_pool.list_torrents(cfg)
                        get_free_fn = getattr(self.qb_pool, "get_free_space_bytes", None)
                        qb_free = None
                        if callable(get_free_fn):
                            try:
                                qb_free = get_free_fn(cfg)
                            except Exception:
                                qb_free = None
                        client_cache[cname] = (True, True, torrents, int(qb_free) if qb_free is not None else None)
                    except Exception as exc:
                        logger.warning("负载评估读取 %s 失败: %s", cname, exc)
                        client_cache[cname] = (True, False, [], None)

            enabled, reachable, torrents, qb_free = client_cache[cname]
            tgt_path = str(tgt.get("save_path") or "").replace("\\", "/").rstrip("/")
            tgt_cat = str(tgt.get("category") or "").strip().lower()
            tgt_root = logical_mount_root(tgt_path)
            if not enabled or not reachable:
                entry = {
                    "enabled": enabled,
                    "reachable": reachable,
                    "qb_client": cname,
                    "mount_root": tgt_root,
                    "effective_free_bytes": None,
                    "unfinished_chase_count": 0,
                }
                metrics[f"id:{tgt['id']}"] = entry
                metrics.setdefault(cname, entry)
                continue

            cfg = all_clients[cname]
            raw_free, _ = measure_target_free_bytes(tgt_path, qb_pool=self.qb_pool, qb_cfg=cfg)
            if raw_free is None:
                raw_free = qb_free

            pending_bytes = 0
            unfinished_target = 0
            unfinished_client = 0
            same_cat_targets = sum(
                1
                for x in chase_targets
                if (x.get("qb_client") or "").strip() == cname
                and str(x.get("category") or "").strip().lower() == tgt_cat
            )
            rule_hashes = self.rss_rules_repo.list_pushed_hashes(cname) if self.rss_rules_repo is not None else set()
            for t in torrents:
                st = str(getattr(t, "state", "") or "")
                prog = float(getattr(t, "progress", 0.0) or 0.0)
                if prog >= 1.0 or st in ("error", "missingFiles"):
                    continue
                amt = getattr(t, "amount_left", None)
                if amt is None:
                    sz = int(getattr(t, "total_size", 0) or getattr(t, "size", 0) or 0)
                    amt = int((1.0 - max(0.0, min(1.0, prog))) * sz)
                amt_int = max(0, int(amt or 0))
                t_path = str(getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
                t_cat = str(getattr(t, "category", "") or "").strip().lower()
                t_root = logical_mount_root(t_path)
                if not tgt_root or not t_root or t_root == tgt_root:
                    pending_bytes += amt_int
                t_hash_low = str(getattr(t, "hash", "") or "").strip().lower()
                is_pure_rule = bool(
                    t_hash_low
                    and t_hash_low in rule_hashes
                    and self.downloads_repo.find_by_hash(t_hash_low) is None
                )
                if not is_pure_rule and is_torrent_in_chase_scope(chase_targets, cname, t):
                    unfinished_client += 1
                    path_match = bool(tgt_path and t_path and (t_path == tgt_path or t_path.startswith(tgt_path + "/")))
                    cat_match = (not tgt_cat) or (t_cat == tgt_cat)
                    if path_match or (cat_match and same_cat_targets <= 1):
                        unfinished_target += 1

            eff_free = max(0, int(raw_free) - pending_bytes) if raw_free is not None else None
            metrics[f"id:{tgt['id']}"] = {
                "enabled": True,
                "reachable": True,
                "qb_client": cname,
                "mount_root": tgt_root,
                "effective_free_bytes": eff_free,
                "unfinished_chase_count": unfinished_target,
            }
            metrics.setdefault(
                cname,
                {
                    "enabled": True,
                    "reachable": True,
                    "effective_free_bytes": max(0, int(qb_free) - pending_bytes) if qb_free is not None else eff_free,
                    "unfinished_chase_count": unfinished_client,
                },
            )
        return metrics

    def push_release(
        self,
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
    ) -> dict[str, Any]:
        chase_targets = list_chase_targets(self.settings_repo)
        req_bytes = int(row.get("enclosure_bytes") or parsed.size_bytes or 0)
        is_large_pack = bool(parsed.is_complete_pack) or episodes == [-1] or len(episodes) >= 6

        dt_cfg = self.settings_repo.get("download_target")
        min_free_gb = float(dt_cfg.get("min_free_disk_gb", 50) or 0) if isinstance(dt_cfg, dict) else 50.0
        balance_mode = str(dt_cfg.get("balance_mode") or "load_balance") if isinstance(dt_cfg, dict) else "load_balance"
        large_torrent_gb = float(dt_cfg.get("large_torrent_gb", 15) or 0) if isinstance(dt_cfg, dict) else 15.0

        eff_metrics = client_metrics if client_metrics is not None else (self._collect_client_metrics(chase_targets) if chase_targets else {})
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

        rename_cfg = self.settings_repo.get("tmdb_rename")
        hold_unident = bool(rename_cfg.get("enabled", True)) and bool(rename_cfg.get("block_unidentified_start", True))
        uncertain = tmdb_id is None and hold_unident

        torrent_hash = ""
        if not dry_run:
            if not qb_name:
                raise ValueError("未配置追更下载路径与分类")
            qb_cfg = self.qb_repo.get_client(qb_name)
            if not qb_cfg:
                raise ValueError(f"qBittorrent 客户端 {qb_name} 不存在")
            if not row.get("download_url"):
                raise ValueError("种子缺少下载链接")
            chosen_metric = (eff_metrics.get(f"id:{chosen_target['id']}") if chosen_target else None) or eff_metrics.get(qb_name) or {}
            if chosen_metric.get("effective_free_bytes") is not None:
                disk_ok = metric_disk_ok
            else:
                disk_ok, _ = check_disk_space_ok(
                    save_path,
                    req_bytes,
                    min_free_gb,
                    qb_pool=None if (chosen_target and f"id:{chosen_target['id']}" in eff_metrics) or qb_name in eff_metrics else self.qb_pool,
                    qb_cfg=qb_cfg,
                )
            if require_disk_ok and not disk_ok:
                raise RuntimeError("磁盘空间不足，跳过推送")
            feed = self.feeds_repo.get(int(row["feed_id"])) if row.get("feed_id") else None
            dl_proxy = self._global_proxy() if (feed and feed.get("use_proxy")) else ""
            dl_cookie = str((feed or {}).get("site_cookie") or "").strip()
            dl_url = str(row["download_url"])
            dom = _site_key((feed or {}).get("url") or dl_url) if dl_url.lower().startswith(("http://", "https://")) else ""
            if dom and site_last_push is not None and self.same_site_push_delay > 0:
                last_p = site_last_push.get(dom, 0.0)
                wait_s = self.same_site_push_delay - (time.monotonic() - last_p)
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
            torrent_hash = self.qb_pool.add_torrent(qb_cfg, **add_kwargs)
            if not torrent_hash:
                raise RuntimeError("推送种子到 qBittorrent 未返回有效 Hash")
            if (uncertain or add_paused or not disk_ok) and not uncertain:
                if (
                    (parsed.is_complete_pack or len([int(x) for x in episodes if int(x) > 0]) >= 2)
                    and wanted_eps
                    and episodes
                    and set(int(x) for x in wanted_eps) < set(int(x) for x in episodes if int(x) > 0)
                ):
                    self._apply_pack_selective_priority(
                        qb_cfg=qb_cfg,
                        torrent_hash=torrent_hash,
                        tmdb_id=tmdb_id,
                        wanted_eps=wanted_eps,
                        offset_rules=offset_rules or self.renamer_repo.list_rules(enabled_only=True),
                    )
                if self.renamer_service is not None:
                    try:
                        t_list = self.qb_pool.list_torrents(qb_cfg)
                        t_obj = next((t for t in t_list if t.hash == torrent_hash), None)
                        if t_obj is None:
                            t_obj = SimpleNamespace(
                                hash=torrent_hash,
                                name=row["raw_title"],
                                save_path=save_path,
                                state="stoppedDL",
                                progress=0.0,
                            )
                        self.renamer_service.rename_torrent_pre_download(qb_cfg, t_obj, known_tmdb_id=tmdb_id)
                    except Exception as exc:
                        logger.warning("添加种子后预重命名失败 (%s): %s", torrent_hash, exc)
                if add_paused and disk_ok:
                    should_resume_now = bool(immediate_start)
                    if not should_resume_now:
                        mode_cfg = self.settings_repo.get("mode")
                        if not bool(mode_cfg.get("qb_manager_dry_run", True)) and not bool(
                            mode_cfg.get("renamer_dry_run", True)
                        ):
                            rule = next(
                                (
                                    r
                                    for r in self.qb_repo.list_rules(client_name=qb_name, enabled_only=True)
                                    if (r.get("category") or "").strip().lower() == category.lower()
                                ),
                                None,
                            )
                            delay_h = float((rule or {}).get("delay_start_hours") or 0)
                            should_resume_now = delay_h <= 0
                    if should_resume_now:
                        resume_fn = getattr(self.qb_pool, "resume_torrent", None)
                        if callable(resume_fn):
                            try:
                                resume_fn(qb_cfg, torrent_hash)
                            except Exception as exc:
                                logger.warning("预改名后立即启动下载失败 (%s): %s", torrent_hash, exc)

        rec = self.downloads_repo.create(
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
                "supersedes_id": old_rec["id"] if (is_upgrade and _can_supersede_record(old_rec, season, episodes)) else None,
                "status": "dry_run" if dry_run else "pushed",
                "cleanup_status": "none",
            }
        )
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
        safe_superseded = [
            o for o in [*([old_rec] if old_rec else []), *(extra_superseded or [])]
            if _can_supersede_record(o, season, episodes)
        ]
        if not dry_run and is_upgrade and safe_superseded:
            self._delete_old_if_paused_zero(
                old_records=safe_superseded,
                qb_torrents_cache={},
            )
        safe_redundant = [
            o for o in (redundant_paused_recs or [])
            if _can_supersede_record(o, season, episodes)
        ]
        if not dry_run and safe_redundant:
            self._delete_old_if_paused_zero(
                old_records=safe_redundant,
                qb_torrents_cache={},
                only_if_paused_zero=True,
            )

        if not dry_run and uncertain:
            nk = norm_title(title) or torrent_hash or row["raw_title"][:40]
            self.pending_ident_repo.upsert_pending(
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

    def _try_auto_offset(
        self,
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
            renamer_repo=self.renamer_repo,
            tmdb_resolver=self.tmdb_resolver,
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
        if created_new and self.renamer_service is not None and hasattr(self.renamer_service, "invalidate_cache"):
            self.renamer_service.invalidate_cache()
        return True

    def push_single_release(self, guid_key: str) -> dict[str, Any]:
        row = self.rss_items_repo.get(guid_key)
        if not row:
            raise ValueError("RSS 缓存条目不存在")
        mode_cfg = self.settings_repo.get("mode")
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
            res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
            if res.get("confident") and res.get("tmdb_id"):
                tid = int(res["tmdb_id"])
                tkind = str(res["tmdb_kind"])
                self.rss_items_repo.bind_tmdb_for_guid_keys([guid_key], tid, tkind)
        cat_row = self.catalog_repo.get(int(tid), tkind) if tid is not None else None
        if (
            tid is not None
            and tkind == "tv"
            and parsed.episodes
            and (int(parsed.season or 1) >= 2 or max(parsed.episodes) > 12)
        ):
            cat_row = self.tmdb_resolver.ensure_seasons_meta(int(tid), tkind, parsed.media_type) or cat_row
        category = (cat_row or {}).get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv")
        sp = build_spec_profile(parsed, category)

        offset_rules = self.renamer_repo.list_rules(enabled_only=True)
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
                and self._try_auto_offset(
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
            push_eps = sorted({ep_i for _, ep_i in mapped})
        elif tkind == "movie":
            push_season, push_eps = raw_s, [0]
        elif parsed.is_complete_pack:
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
                and self._try_auto_offset(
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
        else:
            push_season, push_eps = raw_s, []

        rec = self.push_release(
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
            dl_best = self.downloads_repo.list_best_by_episode(
                include_dry_run=dry_run,
                exclude_ids=exclude_download_ids,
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
            pushed_records: list[dict[str, Any]] = []

            for key, grp in grouped.items():
                if only_tmdb is not None and key != only_tmdb:
                    continue
                tid, tkind = key
                sub = subs.get(key)
                if sub is None or sub["status"] in ("ignored", "paused"):
                    continue

                def _try_push(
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
                    show_tid: int = tid,
                    show_tkind: str = tkind,
                    show_title: str = grp["title"],
                    show_cat: str = str(sub.get("category") or grp.get("category") or ""),
                ) -> bool:
                    nonlocal pushed, upgraded
                    gk = str(cand_row.get("guid_key") or "")
                    try:
                        push_out = self.push_release(
                            row=cand_row,
                            parsed=cand_parsed,
                            spec=cand_sp,
                            tmdb_id=show_tid,
                            tmdb_kind=show_tkind,
                            title=show_title,
                            season=push_season,
                            episodes=push_eps,
                            match_level=cand_ml,
                            is_upgrade=is_upgrade,
                            old_rec=old_rec if is_upgrade else None,
                            extra_superseded=extra_old_recs if is_upgrade else None,
                            redundant_paused_recs=redundant_paused_recs,
                            media_category=show_cat,
                            dry_run=dry_run,
                            wanted_eps=wanted_eps,
                            offset_rules=offset_rules,
                            client_metrics=cycle_metrics,
                            site_last_push=site_last_push,
                            immediate_start=immediate_start,
                            require_disk_ok=require_disk_ok,
                        )
                        if gk:
                            self._failed_guids.pop(gk, None)
                        if isinstance(push_out, dict):
                            pushed_records.append(push_out.get("record") if isinstance(push_out.get("record"), dict) else push_out)
                        if is_upgrade:
                            upgraded += 1
                        else:
                            pushed += 1
                        return True
                    except PermanentTorrentError as exc:
                        err_msg = redact_rss_secrets(str(exc))
                        if gk:
                            self.rss_items_repo.delete_by_guid_keys([gk])
                            self._failed_guids.pop(gk, None)
                        logger.warning("永久失效种子链接已清理 (%s): %s", cand_row.get("raw_title", "")[:60], err_msg)
                        errors.append(f"{show_title}: {err_msg}")
                        return False
                    except Exception as exc:
                        err_msg = redact_rss_secrets(str(exc))
                        if gk:
                            prev_cnt = self._failed_guids.get(gk, (0, 0.0))[0]
                            self._failed_guids[gk] = (prev_cnt + 1, time.monotonic())
                        errors.append(f"{show_title}: {err_msg}")
                        return False

                emby_eps = emby_by_tmdb.get(tid, {})
                cat_row = self.catalog_repo.get(tid, tkind)
                if tkind == "tv" and any(
                    p_chk.episodes and (int(p_chk.season or 1) >= 2 or max(p_chk.episodes) > 12)
                    for _, p_chk, _ in grp["items"]
                ):
                    cat_row = self.tmdb_resolver.ensure_seasons_meta(tid, tkind, str(sub.get("category") or "")) or cat_row
                only_new_anchor = (
                    (int(sub.get("anchor_season") or 0), int(sub.get("anchor_episode") or 0))
                    if sub.get("only_new")
                    and (int(sub.get("anchor_season") or 0) > 0 or int(sub.get("anchor_episode") or 0) > 0)
                    else None
                )
                tmdb_refreshed_seasons = False

                def _season_exceeds_tmdb(
                    raw_s_chk: int,
                    mapped_s_chk: int,
                    *,
                    s_tid: int = tid,
                    s_tkind: str = tkind,
                    s_cat: str = str(sub.get("category") or ""),
                ) -> bool:
                    nonlocal cat_row, tmdb_refreshed_seasons
                    if s_tkind != "tv" or mapped_s_chk != raw_s_chk or not cat_row:
                        return False
                    n_seasons = int(cat_row.get("number_of_seasons") or 0)
                    if n_seasons < 1 or mapped_s_chk <= n_seasons:
                        return False
                    if _is_catalog_fresh(cat_row):
                        return True
                    if not tmdb_refreshed_seasons:
                        tmdb_refreshed_seasons = True
                        tmdb_cli = self.tmdb_resolver.get_tmdb_client()
                        if tmdb_cli is not None:
                            try:
                                cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                                    tmdb=tmdb_cli,
                                    tmdb_id=s_tid,
                                    tmdb_kind=s_tkind,
                                    parsed_media_type=s_cat,
                                )
                            except Exception:
                                pass
                    n_seasons2 = int((cat_row or {}).get("number_of_seasons") or 0)
                    return n_seasons2 >= 1 and mapped_s_chk > n_seasons2

                def _episode_exceeds_tmdb(
                    mapped_s_chk: int,
                    mapped_ep_chk: int,
                    cand_ml_chk: int,
                    *,
                    s_tid: int = tid,
                    s_tkind: str = tkind,
                    s_cat: str = str(sub.get("category") or ""),
                    s_sub: dict[str, Any] = sub,
                    s_emby_eps: dict[tuple[int, int], Any] = emby_eps,
                ) -> bool:
                    nonlocal cat_row, tmdb_refreshed_seasons
                    if s_tkind != "tv" or mapped_ep_chk <= 0 or not cat_row:
                        return False

                    def _eval_ep_exceeds(cr: dict[str, Any] | None) -> bool:
                        s_meta = (cr or {}).get("seasons_meta") or {}
                        if not isinstance(s_meta, dict):
                            return False
                        counts = s_meta.get("counts") or {}
                        s_cnt = int(counts.get(str(mapped_s_chk)) or 0) if isinstance(counts, dict) else 0
                        if s_cnt <= 0:
                            return False
                        f_ep = 0
                        for fk in ("last_aired", "next_aired"):
                            f_info = s_meta.get(fk)
                            if isinstance(f_info, dict) and int(f_info.get("season") or 0) == mapped_s_chk:
                                f_ep = max(f_ep, int(f_info.get("episode") or 0))
                        max_emby = max((e for (s, e) in s_emby_eps if s == mapped_s_chk and e > 0), default=0)
                        base_ceil = max(s_cnt, f_ep, max_emby)
                        is_ended_show = bool((cr or {}).get("is_ended")) or str(
                            (cr or {}).get("status") or ""
                        ).strip().lower() in ("ended", "canceled")
                        is_prior_season = int((cr or {}).get("number_of_seasons") or 0) > mapped_s_chk
                        is_plat_fallback = (
                            bool(str(s_sub.get("target_platform") or "").strip())
                            and cand_ml_chk == 1
                            and f_ep > 0
                            and s_cnt >= f_ep
                        )
                        margin = 0 if (is_ended_show or is_prior_season or is_plat_fallback) else 10
                        return mapped_ep_chk > base_ceil + margin

                    if not _eval_ep_exceeds(cat_row):
                        return False
                    if not _is_catalog_fresh(cat_row) and not tmdb_refreshed_seasons:
                        tmdb_refreshed_seasons = True
                        tmdb_cli = self.tmdb_resolver.get_tmdb_client()
                        if tmdb_cli is not None:
                            try:
                                cat_row = self.tmdb_resolver._fetch_and_store_catalog(
                                    tmdb=tmdb_cli,
                                    tmdb_id=s_tid,
                                    tmdb_kind=s_tkind,
                                    parsed_media_type=s_cat,
                                )
                            except Exception:
                                pass
                        return _eval_ep_exceeds(cat_row)
                    return True

                now_mono = time.monotonic()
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
                    if _seeder_count(row) == 0 or self.is_slow_candidate(row, now_mono=now_mono):
                        continue
                    ml = match_candidate_to_subscription(sp, sub)
                    if ml == 0:
                        continue
                    raw_s = int(parsed.season or 1)
                    if parsed.is_complete_pack and tkind != "movie":
                        raw_pack_eps = list(parsed.episodes) or (
                            list(range(1, int(parsed.pack_episode_count) + 1))
                            if parsed.pack_episode_count > 0
                            else []
                        )
                        if raw_pack_eps:
                            mapped = [
                                map_and_normalize_episode(
                                    [parsed.main_title, row["raw_title"]],
                                    raw_s,
                                    int(ep),
                                    offset_rules,
                                    tmdb_id=tid,
                                    cat_row=cat_row,
                                )
                                for ep in raw_pack_eps
                            ]
                            ms = mapped[0][0]
                            if raw_s >= 2 and ms == raw_s and _season_exceeds_tmdb(raw_s, ms):
                                if self._try_auto_offset(
                                    tid=tid,
                                    tkind=tkind,
                                    parsed=parsed,
                                    row=row,
                                    offset_rules=offset_rules,
                                    media_cat=str(sub.get("category") or ""),
                                    dry_run=dry_run,
                                ):
                                    mapped = [
                                        map_and_normalize_episode(
                                            [parsed.main_title, row["raw_title"]],
                                            raw_s,
                                            int(ep),
                                            offset_rules,
                                            tmdb_id=tid,
                                            cat_row=cat_row,
                                        )
                                        for ep in raw_pack_eps
                                    ]
                                    ms = mapped[0][0]
                            if _season_exceeds_tmdb(raw_s, ms):
                                continue
                            peps = sorted({e for _, e in mapped})
                            if peps and _episode_exceeds_tmdb(ms, max(peps), ml):
                                continue
                            pack_buckets.setdefault(ms, []).append((ml, row, parsed, sp, peps, True, parsed.per_episode_gb))
                        else:
                            ms, _ = map_and_normalize_episode(
                                [parsed.main_title, row["raw_title"]],
                                raw_s,
                                1,
                                offset_rules,
                                tmdb_id=tid,
                                cat_row=cat_row,
                            )
                            if raw_s >= 2 and ms == raw_s and _season_exceeds_tmdb(raw_s, ms):
                                if self._try_auto_offset(
                                    tid=tid,
                                    tkind=tkind,
                                    parsed=parsed,
                                    row=row,
                                    offset_rules=offset_rules,
                                    media_cat=str(sub.get("category") or ""),
                                    dry_run=dry_run,
                                ):
                                    ms, _ = map_and_normalize_episode(
                                        [parsed.main_title, row["raw_title"]],
                                        raw_s,
                                        1,
                                        offset_rules,
                                        tmdb_id=tid,
                                        cat_row=cat_row,
                                    )
                            if _season_exceeds_tmdb(raw_s, ms):
                                continue
                            aired_list = list((cat_row or {}).get("aired_episodes") or [])
                            season_eps = [
                                int(x["episode"])
                                for x in aired_list
                                if int(x.get("season") or 0) == ms and int(x.get("episode") or 0) > 0
                            ]
                            if not season_eps and tkind == "tv":
                                tmdb_cli = self.tmdb_resolver.get_tmdb_client()
                                if tmdb_cli is not None:
                                    try:
                                        api_eps = tmdb_cli.get_season_episodes(tid, ms)
                                        fetched_nums = [
                                            int(e["episode_number"]) for e in api_eps if int(e.get("episode_number") or 0) > 0
                                        ]
                                        if fetched_nums:
                                            season_eps = fetched_nums
                                            merged_aired = list(aired_list) + [{"season": ms, "episode": n} for n in fetched_nums]
                                            if cat_row is not None:
                                                cat_row = self.catalog_repo.upsert({**cat_row, "aired_episodes": merged_aired})
                                    except Exception:
                                        pass
                            max_cat = max(season_eps, default=0)
                            if max_cat > 0:
                                peps = list(range(1, max_cat + 1))
                                eff_gb = round(parsed.size_gb / max_cat, 3) if parsed.size_gb > 0 else 0.0
                                exact_cnt = True
                            else:
                                max_emby = max((e for (s, e) in emby_eps if s == ms and e > 0), default=0)
                                max_qb = max(
                                    (e for (t, k, s, e) in qb_inv if t == tid and k == tkind and s == ms and e > 0), default=0
                                )
                                max_dl = max(
                                    (e for (t, k, s, e) in dl_best if t == tid and k == tkind and s == ms and e > 0), default=0
                                )
                                known_max_ep = max(max_emby, max_qb, max_dl)
                                if 0 < known_max_ep < 6:
                                    known_max_ep = 6
                                peps = list(range(1, known_max_ep + 1)) if known_max_ep > 0 else []
                                eff_gb = 0.0
                                exact_cnt = False
                            pack_buckets.setdefault(ms, []).append((ml, row, parsed, sp, peps, exact_cnt, eff_gb))
                        continue

                    if parsed.episodes:
                        eps = parsed.episodes
                    elif tkind == "movie":
                        eps = [0]
                    else:
                        eps = []
                    ep_part = parsed.episode_part or ""
                    for raw_ep in eps:
                        ms, me = (
                            map_and_normalize_episode(
                                [parsed.main_title, row["raw_title"]],
                                raw_s,
                                int(raw_ep),
                                offset_rules,
                                tmdb_id=tid,
                                cat_row=cat_row,
                            )
                            if raw_ep > 0
                            else (raw_s, raw_ep)
                        )
                        if raw_ep > 0 and raw_s >= 2 and ms == raw_s and _season_exceeds_tmdb(raw_s, ms):
                            if self._try_auto_offset(
                                tid=tid,
                                tkind=tkind,
                                parsed=parsed,
                                row=row,
                                offset_rules=offset_rules,
                                media_cat=str(sub.get("category") or ""),
                                dry_run=dry_run,
                            ):
                                ms, me = map_and_normalize_episode(
                                    [parsed.main_title, row["raw_title"]],
                                    raw_s,
                                    int(raw_ep),
                                    offset_rules,
                                    tmdb_id=tid,
                                    cat_row=cat_row,
                                )
                        if _season_exceeds_tmdb(raw_s, ms) or _episode_exceeds_tmdb(ms, me, ml):
                            continue
                        if only_new_anchor and me > 0 and (ms, me) <= only_new_anchor:
                            continue
                        ep_buckets.setdefault((ms, me, ep_part), []).append((ml, row, parsed, sp))

                covered_seasons: set[int] = set()
                covered_episodes: set[tuple[int, int, str]] = set()
                deferred_packs: list[
                    tuple[int, tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, list[int], bool, float], list[int]]
                ] = []

                for ms in sorted(pack_buckets):
                    cands = pack_buckets[ms]
                    cands.sort(
                        key=lambda x: (
                            x[0],
                            x[3].tier,
                            int(x[3].is_hfr),
                            _seeder_rank(x[1]),
                            x[3].score,
                            x[6],
                            max(0, _seeder_count(x[1])),
                        ),
                        reverse=True,
                    )
                    best_pack = None
                    for cand_pack in cands:
                        if self._has_already_pushed(
                            cand_pack[1]["raw_title"],
                            guid_key=str(cand_pack[1].get("guid_key") or ""),
                            include_dry_run=dry_run,
                        ):
                            skipped_dup += 1
                            continue
                        best_pack = cand_pack
                        break
                    if best_pack is None:
                        continue
                    pml, prow, pparsed, psp, peps, exact_cnt, eff_pack_gb = best_pack
                    if exact_cnt and eff_pack_gb > 0:
                        pparsed.per_episode_gb = eff_pack_gb
                    cand_gb = eff_pack_gb if exact_cnt else 0.0

                    sentinel_qb = qb_inv.get((tid, tkind, ms, -1))
                    sentinel_dl = dl_best.get((tid, tkind, ms, -1))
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
                            sub=sub,
                            cand_is_hfr=psp.is_hfr,
                            cand_source=psp.source,
                            cand_is_hdr=psp.is_hdr,
                        )
                        if s_act not in ("download", "upgrade"):
                            if peps:
                                covered_episodes.update((ms, ep, "") for ep in peps)
                            else:
                                covered_seasons.add(ms)
                            continue

                    if not peps:
                        if not self._has_already_pushed(
                            prow["raw_title"],
                            guid_key=str(prow.get("guid_key") or ""),
                            include_dry_run=dry_run,
                        ):
                            if _try_push(
                                prow, pparsed, psp, pml, ms, [-1], is_upgrade=bool(sentinel_qb or sentinel_dl), old_rec=sentinel_dl
                            ):
                                covered_seasons.add(ms)
                        else:
                            skipped_dup += 1
                            covered_seasons.add(ms)
                        continue

                    dl_eps: list[int] = []
                    upg_eps: list[int] = []
                    upg_old_recs: list[dict[str, Any]] = [sentinel_dl] if sentinel_dl is not None else []
                    for ep in peps:
                        if only_new_anchor and (ms, ep) <= only_new_anchor:
                            continue
                        qb_e = qb_inv.get((tid, tkind, ms, ep)) or sentinel_qb
                        dl_rec = dl_best.get((tid, tkind, ms, ep)) or sentinel_dl
                        emby_ep = emby_eps.get((ms, ep))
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
                            sub=sub,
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

                    wanted_pack_eps = sorted(set(dl_eps) | set(upg_eps))
                    if only_new_anchor and not wanted_pack_eps:
                        covered_episodes.update((ms, ep, "") for ep in peps)
                        continue

                    if dl_eps:
                        owned_eps = [ep for ep in peps if ep not in dl_eps]
                        max_owned_ep = max(owned_eps, default=0)
                        is_mid_season_or_unowned = (
                            (not owned_eps) or (1 in dl_eps) or any(ep < max_owned_ep for ep in dl_eps)
                        )
                        has_unfillable_missing = any((ms, ep, "") not in ep_buckets for ep in dl_eps)
                        mostly_missing = len(dl_eps) >= 2 and len(dl_eps) > len(peps) / 2
                        is_upgrade_on_owned = bool(owned_eps) and (
                            len(upg_eps) > len(owned_eps) / 2
                            or any(ep in upg_eps and (ms, ep, "") not in ep_buckets for ep in owned_eps)
                        )

                        if is_mid_season_or_unowned or has_unfillable_missing or mostly_missing:
                            if not self._has_already_pushed(
                                prow["raw_title"],
                                guid_key=str(prow.get("guid_key") or ""),
                                include_dry_run=dry_run,
                            ):
                                if _try_push(
                                    prow,
                                    pparsed,
                                    psp,
                                    pml,
                                    ms,
                                    peps,
                                    is_upgrade=bool(upg_old_recs),
                                    old_rec=upg_old_recs[0] if upg_old_recs else None,
                                    extra_old_recs=upg_old_recs[1:] if len(upg_old_recs) > 1 else None,
                                    wanted_eps=wanted_pack_eps,
                                ):
                                    covered_episodes.update((ms, ep, "") for ep in peps)
                            else:
                                skipped_dup += 1
                                covered_episodes.update((ms, ep, "") for ep in peps)
                        elif is_upgrade_on_owned:
                            if not self._has_already_pushed(
                                prow["raw_title"],
                                guid_key=str(prow.get("guid_key") or ""),
                                include_dry_run=dry_run,
                            ):
                                if _try_push(
                                    prow,
                                    pparsed,
                                    psp,
                                    pml,
                                    ms,
                                    peps,
                                    is_upgrade=True,
                                    old_rec=upg_old_recs[0] if upg_old_recs else None,
                                    extra_old_recs=upg_old_recs[1:],
                                    wanted_eps=wanted_pack_eps,
                                ):
                                    covered_episodes.update((ms, ep, "") for ep in peps)
                            else:
                                skipped_dup += 1
                                covered_episodes.update((ms, ep, "") for ep in peps)
                        else:
                            deferred_packs.append((ms, best_pack, dl_eps))
                    else:
                        is_pack_better = len(upg_eps) > len(peps) / 2 or any(
                            ep in upg_eps and (ms, ep, "") not in ep_buckets for ep in peps
                        )
                        if is_pack_better:
                            if not self._has_already_pushed(
                                prow["raw_title"],
                                guid_key=str(prow.get("guid_key") or ""),
                                include_dry_run=dry_run,
                            ):
                                if _try_push(
                                    prow,
                                    pparsed,
                                    psp,
                                    pml,
                                    ms,
                                    peps,
                                    is_upgrade=True,
                                    old_rec=upg_old_recs[0] if upg_old_recs else None,
                                    extra_old_recs=upg_old_recs[1:],
                                    wanted_eps=wanted_pack_eps,
                                ):
                                    covered_episodes.update((ms, ep, "") for ep in peps)
                            else:
                                skipped_dup += 1
                                covered_episodes.update((ms, ep, "") for ep in peps)

                target_plat = str(sub.get("target_platform") or "").strip().lower()
                active_plat_seasons: set[int] = set()
                if target_plat:
                    for _, p_chk, sp_chk in grp["items"]:
                        if sp_chk.platform.lower() == target_plat:
                            s_chk = int(p_chk.season or 1)
                            if p_chk.episodes:
                                s_chk, _ = map_and_normalize_episode(
                                    [p_chk.main_title], s_chk, int(p_chk.episodes[0]), offset_rules, tmdb_id=tid, cat_row=cat_row
                                )
                            active_plat_seasons.add(s_chk)
                    if not active_plat_seasons:
                        for dl_h in self.downloads_repo.list_by_tmdb(tid, tkind):
                            if (
                                dl_h.get("status") in ("pushed", "completed")
                                and str(dl_h.get("platform") or "").lower() == target_plat
                            ):
                                active_plat_seasons.add(int(dl_h.get("season") or 1))
                now_utc_ts = datetime.now(timezone.utc).timestamp()

                for (ms, me, ep_part), cands in ep_buckets.items():
                    if ms in covered_seasons or (ms, me, ep_part) in covered_episodes:
                        continue
                    cands.sort(
                        key=lambda x: (
                            x[0],
                            x[3].tier,
                            int(x[3].is_hfr),
                            _seeder_rank(x[1]),
                            x[3].score,
                            x[2].per_episode_gb,
                            max(0, _seeder_count(x[1])),
                        ),
                        reverse=True,
                    )
                    if ep_part:
                        qb_e = self._qb_part_inv.get((tid, tkind, ms, me, ep_part)) or qb_inv.get((tid, tkind, ms, -1))
                        cand_dl = dl_best.get((tid, tkind, ms, me))
                        if cand_dl and (parse_torrent_title(cand_dl["raw_title"]).episode_part or "") != ep_part:
                            dl_rec = None
                        else:
                            dl_rec = cand_dl or dl_best.get((tid, tkind, ms, -1))
                        in_emby_ep = False
                        emby_ep = None
                    else:
                        qb_e = qb_inv.get((tid, tkind, ms, me)) or qb_inv.get((tid, tkind, ms, -1))
                        dl_rec = dl_best.get((tid, tkind, ms, me)) or dl_best.get((tid, tkind, ms, -1))
                        emby_ep = emby_eps.get((ms, me))
                        in_emby_ep = emby_ep is not None

                    chosen_cand: tuple[int, dict[str, Any], ParsedTorrent, SpecProfile, str] | None = None
                    waiting_target_plat = False
                    for cand_ml, cand_row, cand_parsed, cand_sp in cands:
                        if (
                            target_plat
                            and cand_ml == 1
                            and cand_sp.platform.lower() != target_plat
                            and ms in active_plat_seasons
                        ):
                            raw_pub = str(cand_row.get("pub_date") or "").strip()
                            if raw_pub:
                                try:
                                    pub_dt = parsedate_to_datetime(raw_pub)
                                    if pub_dt.tzinfo is None:
                                        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
                                    age_sec = now_utc_ts - pub_dt.astimezone(timezone.utc).timestamp()
                                    if 0 <= age_sec < 5400:
                                        waiting_target_plat = True
                                        break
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
                            sub=sub,
                            cand_is_hfr=cand_sp.is_hfr,
                            cand_source=cand_sp.source,
                            cand_is_hdr=cand_sp.is_hdr,
                        )
                        if cand_action not in ("download", "upgrade"):
                            continue
                        if self._has_already_pushed(
                            cand_row["raw_title"],
                            guid_key=str(cand_row.get("guid_key") or ""),
                            include_dry_run=dry_run,
                        ):
                            skipped_dup += 1
                            continue
                        chosen_cand = (cand_ml, cand_row, cand_parsed, cand_sp, cand_action)
                        break

                    if waiting_target_plat or chosen_cand is None:
                        continue
                    best_ml, best_row, best_parsed, best_sp, action = chosen_cand

                    if best_parsed.episodes:
                        raw_best_s = int(best_parsed.season or 1)
                        mapped_all = [
                            map_and_normalize_episode(
                                [best_parsed.main_title, best_row["raw_title"]],
                                raw_best_s,
                                int(ep_raw),
                                offset_rules,
                                tmdb_id=tid,
                                cat_row=cat_row,
                            )
                            if ep_raw > 0
                            else (raw_best_s, ep_raw)
                            for ep_raw in best_parsed.episodes
                        ]
                        ep_arg = sorted({ep_i for _, ep_i in mapped_all})
                    else:
                        mapped_all = [(ms, me)]
                        ep_arg = [0] if tkind == "movie" else []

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
                        if ep_part:
                            sib_qb = self._qb_part_inv.get((tid, tkind, ms_i, me_i, ep_part)) or qb_inv.get(
                                (tid, tkind, ms_i, -1)
                            )
                            cand_sib_dl = dl_best.get((tid, tkind, ms_i, me_i))
                            if cand_sib_dl and (parse_torrent_title(cand_sib_dl["raw_title"]).episode_part or "") != ep_part:
                                sib_dl = None
                            else:
                                sib_dl = cand_sib_dl or dl_best.get((tid, tkind, ms_i, -1))
                        else:
                            sib_qb = qb_inv.get((tid, tkind, ms_i, me_i)) or qb_inv.get((tid, tkind, ms_i, -1))
                            sib_dl = dl_best.get((tid, tkind, ms_i, me_i)) or dl_best.get((tid, tkind, ms_i, -1))
                        if not sib_dl or not sib_dl.get("id"):
                            continue
                        sid_int = int(sib_dl["id"])
                        if sid_int in seen_old_ids or not _can_supersede_record(sib_dl, ms, ep_arg):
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
                            sub=sub,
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
                            and str(sib_qb.get("state") or "") in _PAUSED_DL_STATES
                            and float(sib_qb.get("progress") or 0.0) <= 0.001
                            and best_ml >= int(sib_dl.get("match_level") or 0)
                            and (best_sp.tier, int(best_sp.is_hfr))
                            >= (int(sib_dl.get("quality_tier") or 0), int(bool(sib_dl.get("is_hfr"))))
                            and sid_int not in seen_redundant_ids
                        ):
                            redundant_paused_recs.append(sib_dl)
                            seen_redundant_ids.add(sid_int)

                    multi_wanted_eps: list[int] | None = None
                    if not ep_part and tkind != "movie" and len(ep_arg) >= 2:
                        wanted_set: list[int] = [me]
                        for ms_i, me_i in mapped_all:
                            if (ms_i, me_i) == (ms, me) or me_i <= 0:
                                continue
                            sib_qb_w = qb_inv.get((tid, tkind, ms_i, me_i)) or qb_inv.get((tid, tkind, ms_i, -1))
                            sib_dl_w = dl_best.get((tid, tkind, ms_i, me_i)) or dl_best.get((tid, tkind, ms_i, -1))
                            sib_emby_w = emby_eps.get((ms_i, me_i))
                            sib_w_act, _ = evaluate_episode_action(
                                cand_match_level=best_ml,
                                cand_tier=best_sp.tier,
                                cand_score=best_sp.score,
                                cand_gb=best_parsed.per_episode_gb,
                                cand_res=best_sp.resolution,
                                cand_label=best_sp.label,
                                qb_entry=sib_qb_w,
                                in_emby=sib_emby_w is not None,
                                emby_ep=sib_emby_w,
                                dl_rec=sib_dl_w,
                                sub=sub,
                                cand_is_hfr=best_sp.is_hfr,
                                cand_source=best_sp.source,
                                cand_is_hdr=best_sp.is_hdr,
                            )
                            if sib_w_act in ("download", "upgrade") and me_i not in wanted_set:
                                wanted_set.append(me_i)
                        multi_wanted_eps = sorted(wanted_set)

                    if _try_push(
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
                    ):
                        for ms_i, me_i in mapped_all:
                            covered_episodes.add((ms_i, me_i, ep_part))

                for ms, best_pack, dl_eps in deferred_packs:
                    if any((ms, ep, "") not in covered_episodes for ep in dl_eps):
                        pml, prow, pparsed, psp, peps, _, _ = best_pack
                        if not self._has_already_pushed(
                            prow["raw_title"],
                            guid_key=str(prow.get("guid_key") or ""),
                            include_dry_run=dry_run,
                        ):
                            if _try_push(prow, pparsed, psp, pml, ms, peps, is_upgrade=False, old_rec=None):
                                covered_episodes.update((ms, ep, "") for ep in peps)
                        else:
                            skipped_dup += 1
                            covered_episodes.update((ms, ep, "") for ep in peps)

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
                "pushed_records": pushed_records,
            }

    def cleanup_superseded(self) -> dict[str, Any]:
        with self._download_lock:
            dry_run = bool(self.settings_repo.get("mode").get("auto_download_dry_run", True))
            waiting = self.downloads_repo.list_waiting_cleanup()
            clients = {c["name"]: c for c in self.qb_repo.list_clients(enabled_only=True)}
            torrents_cache: dict[str, dict[str, Any]] = {}
            cleaned = 0
            pending = 0

            all_with_tmdb = self.downloads_repo.list_with_tmdb(limit=500)
            for old_dl in waiting:
                raw_repls = self.downloads_repo.find_replacements(int(old_dl["id"]))
                repls = [
                    r
                    for r in raw_repls
                    if _can_supersede_record(old_dl, int(r.get("season") or 1), r.get("episodes") or [])
                ]
                if raw_repls and not repls:
                    if not dry_run:
                        self.downloads_repo.update(int(old_dl["id"]), {"cleanup_status": "none"})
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
                        and _can_supersede_record(old_dl, int(r.get("season") or 1), r.get("episodes") or [])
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
                            torrents_cache[qbn] = {t.hash: t for t in self.qb_pool.list_torrents(clients[qbn])}
                        except Exception:
                            torrents_cache[qbn] = None  # type: ignore[assignment]
                if torrents_cache.get(old_qb) is None or torrents_cache.get(new_qb) is None:
                    pending += 1
                    continue
                old_t = torrents_cache[old_qb].get(old_hash)
                if old_t is None:
                    if not dry_run:
                        self.downloads_repo.update(int(old_dl["id"]), {"status": "cleaned", "cleanup_status": "cleaned"})
                    cleaned += 1
                    continue
                new_t = torrents_cache[new_qb].get(new_hash)
                old_paused_zero = (
                    str(getattr(old_t, "state", "") or "") in _PAUSED_DL_STATES
                    and float(getattr(old_t, "progress", 0.0) or 0.0) <= 0.001
                )
                if not new_t or (float(new_t.progress) < 1.0 and not old_paused_zero):
                    pending += 1
                    continue
                if not dry_run:
                    try:
                        self.qb_pool.delete_torrent(clients[old_qb], old_hash, delete_files=True)
                        self.qb_repo.delete_seeding_state(f"{old_qb}:{old_hash}")
                        self.downloads_repo.update(int(old_dl["id"]), {"status": "cleaned", "cleanup_status": "cleaned"})
                    except Exception as exc:
                        logger.warning("清理旧种失败 (%s): %s", old_dl["id"], exc)
                        pending += 1
                        continue
                cleaned += 1

            return {"dry_run": dry_run, "cleaned": cleaned, "pending": pending}

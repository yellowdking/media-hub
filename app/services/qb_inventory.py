"""qBittorrent chase-scope inventory scanning and client load/space metrics."""

from __future__ import annotations

import logging
import time
from typing import Any

from app.domain.episode_mapping import map_and_normalize_episode
from app.domain.models import ParsedTorrent
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import VIDEO_EXTS, extract_tmdb_id_from_text
from app.domain.spec import build_spec_profile, match_candidate_to_subscription
from app.domain.target_scope import (
    is_client_in_chase_scope,
    is_torrent_in_chase_scope,
    list_chase_targets,
    logical_mount_root,
    measure_target_free_bytes,
)

logger = logging.getLogger(__name__)


def resolve_torrent_tmdb(planner: Any, parsed: ParsedTorrent, t_name: str, t_hash: str) -> dict[str, Any]:
    """Resolve a qBittorrent item to TMDB via explicit tag, download ledger, or offline index."""
    tag_tid = extract_tmdb_id_from_text(t_name)
    if tag_tid:
        for tk in ("movie", "tv") if parsed.media_type == "movie" else ("tv", "movie"):
            cr = planner.catalog_repo.get(tag_tid, tk)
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
        dl_rec = planner.downloads_repo.find_by_hash(t_hash)
        if dl_rec and dl_rec.get("tmdb_id"):
            tid = int(dl_rec["tmdb_id"])
            tk = str(dl_rec.get("tmdb_kind") or "tv")
            cr = planner.catalog_repo.get(tid, tk)
            return {
                "confident": True,
                "tmdb_id": tid,
                "tmdb_kind": tk,
                "category": (cr or {}).get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv"),
            }

    return planner.tmdb_resolver.resolve_parsed(parsed, allow_api=False)


def _extract_torrent_pairs(
    planner: Any,
    cfg: dict[str, Any],
    parsed: ParsedTorrent,
    resolved: dict[str, Any],
    t_hash: str,
) -> tuple[list[tuple[int, int]], dict[str, Any]]:
    pairs: list[tuple[int, int]] = []
    if parsed.episodes:
        s_num = int(parsed.season or 1)
        pairs = [(s_num, int(ep)) for ep in parsed.episodes]
    elif parsed.media_type == "movie":
        pairs = [(1, 0)]
    elif t_hash:
        cached_files = planner._qb_files_cache.get(t_hash)
        if cached_files is None:
            try:
                raw_files = planner.qb_pool.list_torrent_files(cfg, t_hash)
                cached_files = [
                    str(getattr(f, "name", "") or "")
                    for f in raw_files
                    if any(str(getattr(f, "name", "") or "").lower().endswith(ext) for ext in VIDEO_EXTS)
                ]
                if len(planner._qb_files_cache) >= 2000:
                    planner._qb_files_cache.clear()
                planner._qb_files_cache[t_hash] = cached_files
            except Exception:
                cached_files = []
        for fn in cached_files:
            fp = parse_torrent_title(fn.split("/")[-1])
            if fp.episodes:
                fs = int(fp.season or parsed.season or 1)
                for ep in fp.episodes:
                    pairs.append((fs, int(ep)))
                if not resolved.get("tmdb_id"):
                    resolved = resolve_torrent_tmdb(planner, fp, fn, t_hash)
    if not pairs and parsed.is_complete_pack:
        s_num = int(parsed.season or 1)
        if parsed.pack_episode_count > 0:
            pairs = [(s_num, ep) for ep in range(1, int(parsed.pack_episode_count) + 1)]
        else:
            pairs = [(s_num, -1)]
    return pairs, resolved


def _index_torrent_entry(
    planner: Any,
    *,
    cname: str,
    t_hash: str,
    t_name: str,
    t_size: int,
    t_prog: float,
    t_state: str,
    parsed: ParsedTorrent,
    resolved: dict[str, Any],
    pairs: list[tuple[int, int]],
    subs_by_key: dict[tuple[int, str], dict[str, Any]],
    offset_rules: list[dict[str, Any]],
    inv: dict[tuple[int, str, int, int], dict[str, Any]],
    part_inv: dict[tuple[int, str, int, int, str], dict[str, Any]],
    show_status: dict[tuple[int, str], dict[str, Any]],
) -> None:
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
    qb_cat_row = planner.catalog_repo.get(tid, tkind)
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


def refresh_qb_inventory(
    planner: Any,
    *,
    force_refresh: bool = False,
    exclude_hashes: set[str] | None = None,
) -> dict[tuple[int, str, int, int], dict[str, Any]]:
    """Build or reuse cached qBittorrent chase-scope episode inventory."""
    norm_excl = {h.strip().lower() for h in (exclude_hashes or set()) if h and h.strip()}
    now = time.monotonic()
    if not norm_excl:
        with planner._inv_lock:
            if not force_refresh and planner._qb_inv_loaded and (now - planner._qb_inv_ts) < 45.0:
                return planner._qb_inv_map

    planner.tmdb_resolver.ensure_loaded()
    offset_rules = planner.renamer_repo.list_rules(enabled_only=True)
    chase_targets = list_chase_targets(planner.settings_repo)
    subs_by_key = {(int(s["tmdb_id"]), s["tmdb_kind"]): s for s in planner.subs_repo.list()}
    clients = planner.qb_repo.list_clients(enabled_only=True)
    inv: dict[tuple[int, str, int, int], dict[str, Any]] = {}
    part_inv: dict[tuple[int, str, int, int, str], dict[str, Any]] = {}
    show_status: dict[tuple[int, str], dict[str, Any]] = {}

    for cfg in clients:
        cname = cfg["name"]
        if not is_client_in_chase_scope(chase_targets, cname):
            continue
        try:
            torrents = planner.qb_pool.list_torrents(cfg)
        except Exception as exc:
            logger.warning("读取 %s 种子列表失败: %s", cname, exc)
            continue

        now_ts = time.time()
        rule_hashes = planner.rss_rules_repo.list_pushed_hashes(cname) if planner.rss_rules_repo is not None else set()
        for t in torrents:
            if not is_torrent_in_chase_scope(chase_targets, cname, t):
                continue
            t_hash = str(getattr(t, "hash", "") or "")
            if norm_excl and t_hash.lower() in norm_excl:
                continue
            if t_hash and t_hash.lower() in rule_hashes and planner.downloads_repo.find_by_hash(t_hash) is None:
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
            resolved = resolve_torrent_tmdb(planner, parsed, t_name, t_hash)
            pairs, resolved = _extract_torrent_pairs(planner, cfg, parsed, resolved, t_hash)
            if not resolved.get("tmdb_id") or not pairs:
                continue

            _index_torrent_entry(
                planner,
                cname=cname,
                t_hash=t_hash,
                t_name=t_name,
                t_size=t_size,
                t_prog=t_prog,
                t_state=t_state,
                parsed=parsed,
                resolved=resolved,
                pairs=pairs,
                subs_by_key=subs_by_key,
                offset_rules=offset_rules,
                inv=inv,
                part_inv=part_inv,
                show_status=show_status,
            )

    with planner._inv_lock:
        planner._qb_part_inv = part_inv
        if not norm_excl:
            planner._qb_inv_map = inv
            planner._qb_show_status = show_status
            planner._qb_inv_ts = now
            planner._qb_inv_loaded = True
        else:
            planner._qb_inv_loaded = False
    return inv


def _fetch_client_snapshot(planner: Any, cname: str, cfg: dict[str, Any] | None) -> tuple[bool, bool, list[Any], int | None]:
    if not cfg or not cfg.get("enabled", True):
        return False, False, [], None
    try:
        torrents = planner.qb_pool.list_torrents(cfg)
        get_free_fn = getattr(planner.qb_pool, "get_free_space_bytes", None)
        qb_free = None
        if callable(get_free_fn):
            try:
                qb_free = get_free_fn(cfg)
            except Exception:
                qb_free = None
        return True, True, torrents, int(qb_free) if qb_free is not None else None
    except Exception as exc:
        logger.warning("负载评估读取 %s 失败: %s", cname, exc)
        return True, False, [], None


def collect_client_metrics(planner: Any, chase_targets: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Measure effective free space and unfinished chase load for each configured download target."""
    all_clients = {c["name"]: c for c in planner.qb_repo.list_clients(enabled_only=False)}
    metrics: dict[str, dict[str, Any]] = {}
    client_cache: dict[str, tuple[bool, bool, list[Any], int | None]] = {}

    for tgt in chase_targets:
        cname = (tgt.get("qb_client") or "").strip()
        if not cname:
            continue
        if cname not in client_cache:
            client_cache[cname] = _fetch_client_snapshot(planner, cname, all_clients.get(cname))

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
        raw_free, _ = measure_target_free_bytes(tgt_path, qb_pool=planner.qb_pool, qb_cfg=cfg)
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
        rule_hashes = planner.rss_rules_repo.list_pushed_hashes(cname) if planner.rss_rules_repo is not None else set()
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
                and planner.downloads_repo.find_by_hash(t_hash_low) is None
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

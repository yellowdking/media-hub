"""qBittorrent dead-tracker detection, delete-rule evaluation, and live rule preview."""

from __future__ import annotations

import re
from typing import Any

from app.domain.delete_rule_matcher import (
    evaluate_delete_rule_on_torrent,
    sort_matched_torrents,
    validate_delete_rule_payload,
)
from app.domain.target_scope import logical_mount_root, measure_target_free_bytes

_STOPPED_STATES = {"stoppedDL", "pausedDL", "stoppedUP", "pausedUP"}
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


def clean_dead_trackers(
    manager: Any,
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
    for t in torrents:
        t_state = str(getattr(t, "state", "") or "")
        t_added = int(getattr(t, "added_on", 0) or 0)
        t_key = f"{name}:{t.hash}"
        active_seeding_keys.add(t_key)
        if t_state in _STOPPED_STATES or (t_added > 0 and (now_ts - t_added) < 120):
            continue
        try:
            trks = manager.qb_pool.list_torrent_trackers(client_cfg, t.hash)
            dead_msg = detect_dead_tracker_message(trks)
        except Exception:
            dead_msg = None
        if not dead_msg:
            continue
        next_tracker_errors[t_key] = dead_msg
        deleted_hashes.add(t.hash)
        if not dry_run:
            manager._delete_torrent_and_cleanup(client_cfg, name, t, delete_files=True)
            next_tracker_errors.pop(t_key, None)
        c_stats["cleaned_dead"] += 1
        actions.append(
            {
                "client": name,
                "action": "delete_dead_tracker",
                "category": (getattr(t, "category", "") or "").strip().lower(),
                "name": t.name[:80],
                "reason": dead_msg,
                "dry_run": dry_run,
            }
        )


def apply_delete_rules(
    manager: Any,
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
    del_rules = [
        dr
        for dr in manager.qb_repo.list_delete_rules(enabled_only=True)
        if not dr.get("client_name") or dr.get("client_name") == name
    ]
    free_gb_cache: dict[str, float | None] = {}

    def _root_free_gb(sp: str) -> float | None:
        rk = logical_mount_root(sp)
        if rk not in free_gb_cache:
            fb, _ = measure_target_free_bytes(sp, qb_pool=manager.qb_pool, qb_cfg=client_cfg)
            free_gb_cache[rk] = round(fb / (1024**3), 2) if fb is not None else None
        return free_gb_cache[rk]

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
                t, dr, now_ts=now_ts, free_space_gb=f_gb, category_delay_hours=t_delay_h
            )
            if not ok:
                continue
            mkey = (dr_id, name, t.hash)
            active_rule_match_keys.add(mkey)
            first_ts = manager._delete_match_since.setdefault(mkey, now_ts)
            if (now_ts - first_ts) >= int(dr.get("duration_seconds") or 0):
                eligible.append((t, metrics))

        ordered = sort_matched_torrents(eligible, str(dr.get("sort_by") or "added_asc"))
        max_cnt = int(dr.get("max_delete_count") or 0)
        if max_cnt > 0:
            ordered = ordered[:max_cnt]
        for t, metrics in ordered:
            deleted_hashes.add(t.hash)
            mkey = (dr_id, name, t.hash)
            if not dry_run:
                manager._delete_torrent_and_cleanup(
                    client_cfg, name, t, delete_files=bool(dr.get("delete_files", True))
                )
                manager._delete_match_since.pop(mkey, None)
            c_stats["cleaned_rules"] += 1
            actions.append(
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

    for stale_k in [k for k in manager._delete_match_since if k[1] == name and k not in active_rule_match_keys]:
        manager._delete_match_since.pop(stale_k, None)


def preview_delete_rule(manager: Any, payload: dict[str, Any], *, now_ts: float) -> dict[str, Any]:
    """Evaluate a draft or saved delete rule across live torrents without deleting anything."""
    rule = validate_delete_rule_payload(payload, require_name=False)
    clients = manager.qb_repo.list_clients(enabled_only=True)
    target_client = rule["client_name"]
    if target_client:
        clients = [c for c in clients if c["name"] == target_client]
        if not clients:
            raise ValueError(f"未找到启用中的客户端: {target_client}")

    needs_free = any(str(c.get("field") or "") == "free_space_gb" for c in rule["conditions"])
    total_scanned = 0
    matched: list[tuple[str, Any, dict[str, Any]]] = []

    for cfg in clients:
        cname = cfg["name"]
        rules = {r["category"].lower(): r for r in manager.qb_repo.list_rules(client_name=cname, enabled_only=True)}
        try:
            torrents = manager.qb_pool.list_torrents(cfg)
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
                    fb, _ = measure_target_free_bytes(sp, qb_pool=manager.qb_pool, qb_cfg=cfg)
                    free_cache[rk] = round(fb / (1024**3), 2) if fb is not None else None
                f_gb = free_cache[rk]
            t_cat = (getattr(t, "category", "") or "").strip().lower()
            t_delay_h = float((rules.get(t_cat) or {}).get("delay_start_hours") or 0.0)
            ok, metrics = evaluate_delete_rule_on_torrent(
                t, rule, now_ts=now_ts, free_space_gb=f_gb, category_delay_hours=t_delay_h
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

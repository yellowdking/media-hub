"""Shared chase-download target normalization, media routing, and client/torrent scope checks."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

VALID_TARGET_MEDIA_TYPES = ("tv", "anime", "donghua", "variety", "doc", "movie")
VALID_SIZE_ROLES = ("any", "small", "large", "pack")


def logical_mount_root(path_val: str) -> str:
    """Map save_path to logical host storage root (merging /8t, /8T, and /mnt/8t)."""
    clean = (path_val or "").replace("\\", "/").strip()
    if not clean.startswith("/"):
        return ""
    low = clean.lower().rstrip("/")
    if low == "/mnt/8t" or low.startswith("/mnt/8t/") or low == "/8t" or low.startswith("/8t/"):
        return "/8t"
    parts = [p for p in low.split("/") if p]
    return f"/{parts[0]}" if parts else ""


def _mount_path_candidates(clean_sp: str) -> list[str]:
    out = [clean_sp]
    low = clean_sp.lower()
    if low == "/8t" or low.startswith("/8t/"):
        suffix = clean_sp[3:]
        out.append("/mnt/8t" + suffix)
        out.append("/8T" + suffix)
    elif low == "/mnt/8t" or low.startswith("/mnt/8t/"):
        suffix = clean_sp[7:]
        out.append("/8t" + suffix)
        out.append("/8T" + suffix)
    return out


_STOP_ANCESTORS = {"/", "\\", ".", "", "/mnt", "/media"}


def _probe_local_save_path(save_path: str) -> Path | None:
    clean_sp = (save_path or "").strip()
    if not clean_sp:
        return None
    for cand in _mount_path_candidates(clean_sp):
        cur = Path(cand)
        while True:
            cur_norm = cur.as_posix().rstrip("/").lower()
            if cur_norm in _STOP_ANCESTORS or str(cur) in ("/", "\\", cur.anchor, ".", ""):
                break
            if cur.exists():
                return cur
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
    if clean_sp.lower().startswith("/downloads") and os.path.exists("/downloads"):
        return Path("/downloads")
    return None


def measure_target_free_bytes(
    save_path: str,
    *,
    qb_pool: Any = None,
    qb_cfg: dict[str, Any] | None = None,
) -> tuple[int | None, str]:
    """Probe destination free bytes: separate 8T/mnt mount first, then QB API, then local mount."""
    clean_sp = (save_path or "").strip()
    probe = _probe_local_save_path(clean_sp)
    is_separate_mount = False
    if probe is not None and clean_sp:
        if clean_sp.lower().startswith(("/8t/", "/mnt/")) or clean_sp.lower() in ("/8t", "/mnt"):
            is_separate_mount = True
        elif os.path.exists("/downloads"):
            try:
                is_separate_mount = os.stat(probe).st_dev != os.stat("/downloads").st_dev
            except OSError:
                is_separate_mount = False

    if is_separate_mount and probe is not None:
        try:
            return int(shutil.disk_usage(probe).free), "mount"
        except OSError:
            pass

    if qb_pool is not None and qb_cfg is not None:
        get_free_fn = getattr(qb_pool, "get_free_space_bytes", None)
        if callable(get_free_fn):
            try:
                val = get_free_fn(qb_cfg)
                if val is not None and int(val) >= 0:
                    return int(val), "qb"
            except Exception:
                pass

    if probe is not None:
        try:
            return int(shutil.disk_usage(probe).free), "mount"
        except OSError:
            pass
    return None, ""


def check_disk_space_ok(
    save_path: str,
    required_bytes: int,
    min_free_gb: float,
    qb_pool: Any = None,
    qb_cfg: dict[str, Any] | None = None,
) -> tuple[bool, float]:
    """Check whether destination filesystem satisfies min_free_gb."""
    free_bytes, _ = measure_target_free_bytes(save_path, qb_pool=qb_pool, qb_cfg=qb_cfg)
    if free_bytes is None:
        return True, -1.0

    free_gb = round(free_bytes / (1024**3), 1)
    if float(min_free_gb or 0) <= 0:
        need_bytes = float(required_bytes or 0) * 1.1
    else:
        need_bytes = max(
            float(min_free_gb) * (1024**3) + float(required_bytes or 0),
            float(required_bytes or 0) * 1.1,
        )
    return (free_bytes >= need_bytes), free_gb


def normalize_target_item(raw: dict[str, Any], *, item_id: int) -> dict[str, Any]:
    """Normalize a chase-download target entry with deterministic media-type ordering and size role."""
    raw_types = {str(x).strip().lower() for x in (raw.get("media_types") or [])}
    raw_role = str(raw.get("size_role") or "any").strip().lower()
    return {
        "id": int(item_id),
        "qb_client": str(raw.get("qb_client") or "").strip(),
        "category": str(raw.get("category") or "").strip(),
        "save_path": str(raw.get("save_path") or "").strip(),
        "media_types": [m for m in VALID_TARGET_MEDIA_TYPES if m in raw_types],
        "size_role": raw_role if raw_role in VALID_SIZE_ROLES else "any",
        "add_paused": bool(raw.get("add_paused", True)),
    }


def list_chase_targets(settings_repo: Any) -> list[dict[str, Any]]:
    """Return configured chase-download targets, falling back to legacy single download_target."""
    dt_multi = settings_repo.get("download_targets")
    raw_items = dt_multi.get("items") if isinstance(dt_multi, dict) else None
    if isinstance(raw_items, list):
        items: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_items, start=1):
            if not isinstance(raw, dict):
                continue
            item = normalize_target_item(raw, item_id=int(raw.get("id") or idx))
            if item["qb_client"]:
                items.append(item)
        if items:
            return items

    dt_single = settings_repo.get("download_target")
    if isinstance(dt_single, dict) and str(dt_single.get("qb_client") or "").strip():
        return [normalize_target_item(dt_single, item_id=1)]
    return []


def save_chase_targets(
    settings_repo: Any,
    items: list[dict[str, Any]],
    *,
    next_id: int | None = None,
) -> list[dict[str, Any]]:
    """Persist multi-target chase config and keep legacy download_target synchronized."""
    valid: list[dict[str, Any]] = []
    for idx, raw in enumerate(items, start=1):
        if not isinstance(raw, dict):
            continue
        item = normalize_target_item(raw, item_id=int(raw.get("id") or idx))
        if item["qb_client"]:
            valid.append(item)

    eff_next = max([int(next_id or 1), *(int(x["id"]) + 1 for x in valid)], default=1)
    settings_repo.set("download_targets", {"next_id": eff_next, "items": valid})

    existing_dt = settings_repo.get("download_target")
    min_free = int(existing_dt.get("min_free_disk_gb", 50) or 0) if isinstance(existing_dt, dict) else 50
    raw_bm = str(existing_dt.get("balance_mode") or "load_balance") if isinstance(existing_dt, dict) else "load_balance"
    balance_mode = raw_bm if raw_bm in ("load_balance", "order") else "load_balance"
    large_gb = int(existing_dt.get("large_torrent_gb", 15) or 0) if isinstance(existing_dt, dict) else 15
    if valid:
        first = valid[0]
        settings_repo.set(
            "download_target",
            {
                "qb_client": first["qb_client"],
                "category": first["category"],
                "save_path": first["save_path"],
                "add_paused": bool(first["add_paused"]),
                "min_free_disk_gb": min_free,
                "balance_mode": balance_mode,
                "large_torrent_gb": large_gb,
            },
        )
    else:
        settings_repo.set(
            "download_target",
            {
                "qb_client": "",
                "category": "",
                "save_path": "",
                "add_paused": True,
                "min_free_disk_gb": min_free,
                "balance_mode": balance_mode,
                "large_torrent_gb": large_gb,
            },
        )
    return valid


def choose_chase_target(
    targets: list[dict[str, Any]],
    *,
    media_category: str = "",
    required_bytes: int = 0,
    is_large_pack: bool = False,
    min_free_gb: float = 50.0,
    balance_mode: str = "load_balance",
    large_torrent_gb: float = 15.0,
    client_metrics: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, bool, float]:
    """Select the best chase target with free-space-aware load balancing and large-torrent preference."""
    if not targets:
        return None, True, -1.0

    pool = targets
    metrics = client_metrics or {}
    if metrics:
        enabled_pool = [
            t
            for t in targets
            if (metrics.get(f"id:{t['id']}") or metrics.get(t["qb_client"], {})).get("enabled", True)
        ]
        if enabled_pool:
            pool = enabled_pool

    cat = (media_category or "").strip().lower()
    exact = [t for t in pool if cat and cat in (t.get("media_types") or [])]
    catch_all = [t for t in pool if not (t.get("media_types") or [])]
    primary = exact or catch_all or pool
    secondary = [t for t in catch_all if t not in primary]

    def _eval_pool(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        evaluated: list[dict[str, Any]] = []
        for idx, tgt in enumerate(candidates):
            m = metrics.get(f"id:{tgt['id']}") or metrics.get(tgt["qb_client"], {})
            reachable = bool(m.get("reachable", True))
            eff_free = m.get("effective_free_bytes")
            unfinished = int(m.get("unfinished_chase_count", 0) or 0)
            if eff_free is None:
                disk_ok, free_gb = True, -1.0
            else:
                eff_int = int(eff_free)
                free_gb = round(eff_int / (1024**3), 1)
                if float(min_free_gb or 0) <= 0:
                    need = float(required_bytes or 0) * 1.1
                else:
                    need = max(
                        float(min_free_gb) * (1024**3) + float(required_bytes or 0),
                        float(required_bytes or 0) * 1.1,
                    )
                disk_ok = eff_int >= need
            evaluated.append(
                {
                    "idx": idx,
                    "target": tgt,
                    "reachable": reachable,
                    "disk_ok": disk_ok,
                    "free_gb": free_gb,
                    "eff_free": int(eff_free) if eff_free is not None else None,
                    "unfinished": unfinished,
                }
            )
        return evaluated

    eval_pri = _eval_pool(primary)
    healthy = [e for e in eval_pri if e["reachable"] and e["disk_ok"]]
    if not healthy and secondary:
        healthy = [e for e in _eval_pool(secondary) if e["reachable"] and e["disk_ok"]]

    is_pack = bool(is_large_pack)
    is_big_size = float(large_torrent_gb or 0) > 0 and int(required_bytes or 0) >= float(large_torrent_gb) * (1024**3)
    is_large = is_pack or is_big_size
    role_priority = (
        ("pack", "large", "any", "small")
        if is_pack
        else ("large", "any", "small", "pack")
        if is_big_size
        else ("small", "any", "large", "pack")
    )

    if healthy:
        pool_final = healthy
        for wanted_role in role_priority:
            matched_role = [e for e in healthy if (e["target"].get("size_role") or "any") == wanted_role]
            if matched_role:
                pool_final = matched_role
                break
        if balance_mode == "order":
            picked = pool_final[0]
        elif is_large:
            picked = max(
                pool_final,
                key=lambda e: (
                    e["eff_free"] if e["eff_free"] is not None else -1,
                    -e["unfinished"],
                    -e["idx"],
                ),
            )
        else:
            picked = max(
                pool_final,
                key=lambda e: (
                    -e["unfinished"],
                    e["eff_free"] if e["eff_free"] is not None else -1,
                    -e["idx"],
                ),
            )
        return picked["target"], True, float(picked["free_gb"])

    fallback = [e for e in eval_pri if e["reachable"]] or eval_pri
    picked = max(
        fallback,
        key=lambda e: (e["eff_free"] if e["eff_free"] is not None else -1, -e["idx"]),
    )
    return picked["target"], bool(picked["disk_ok"]), float(picked["free_gb"])


def select_chase_target(targets: list[dict[str, Any]], media_category: str = "") -> dict[str, Any] | None:
    """Pick the best chase target by exact media category match, default catch-all, then first entry."""
    if not targets:
        return None
    cat = (media_category or "").strip().lower()
    if cat:
        for tgt in targets:
            if cat in (tgt.get("media_types") or []):
                return tgt
    for tgt in targets:
        if not (tgt.get("media_types") or []):
            return tgt
    return targets[0]


def is_client_in_chase_scope(targets: list[dict[str, Any]], client_name: str) -> bool:
    """Return True if client_name has at least one configured chase-download target."""
    cn = (client_name or "").strip()
    return bool(cn) and any(t.get("qb_client") == cn for t in targets)


def is_torrent_in_chase_scope(targets: list[dict[str, Any]], client_name: str, torrent: Any) -> bool:
    """Return True if a client and torrent belong to configured chase-download categories/paths."""
    cn = (client_name or "").strip()
    client_targets = [t for t in targets if t.get("qb_client") == cn]
    if not client_targets:
        return False

    t_cat = str(getattr(torrent, "category", "") or "").strip().lower()
    t_path = str(getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")

    for ct in client_targets:
        cfg_cat = str(ct.get("category") or "").strip().lower()
        cfg_path = str(ct.get("save_path") or "").replace("\\", "/").rstrip("/")
        if not cfg_cat:
            if not cfg_path or t_path == cfg_path or t_path.startswith(cfg_path + "/"):
                return True
        else:
            if t_cat == cfg_cat:
                return True
            if not t_cat and cfg_path and (t_path == cfg_path or t_path.startswith(cfg_path + "/")):
                return True
    return False

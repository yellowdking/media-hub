"""Downloader clients, target config, category rules, renamer, TMDB tagging, and CD2 cleanup API."""

from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.domain.delete_rule_matcher import validate_delete_rule_payload
from app.domain.renamer_logic import compute_offset_from_codes
from app.domain.target_scope import (
    is_client_in_chase_scope,
    list_chase_targets,
    measure_target_free_bytes,
    normalize_target_item,
    save_chase_targets,
)
from app.services.renamer_service import canonical_dir_key

router = APIRouter(prefix="/api/downloader", tags=["downloader"])


class QbClientReq(BaseModel):
    name: str
    host: str
    username: str = ""
    password: str = ""
    enabled: bool = True
    original_name: str = ""


class DownloadTargetReq(BaseModel):
    qb_client: str = ""
    category: str = ""
    save_path: str = ""
    media_types: list[str] = []
    size_role: str = "any"
    add_paused: bool = True
    min_free_disk_gb: int | None = None
    balance_mode: str | None = None
    large_torrent_gb: int | None = None


class QbDeleteCondReq(BaseModel):
    field: str
    op: str
    value: Any


class QbDeleteRuleReq(BaseModel):
    name: str
    client_name: str = ""
    categories: Any = ""
    duration_seconds: int = 0
    delete_files: bool = True
    max_delete_count: int = 0
    sort_by: str = "added_asc"
    conditions: list[QbDeleteCondReq] = []
    enabled: bool = True


class QbRuleReq(BaseModel):
    client_name: str
    category: str
    delay_start_hours: float = 0
    seed_mode: str = "none"
    seed_fixed_minutes: int = 0
    seed_random_min: int = 1
    seed_random_max: int = 30
    move_after_hours: float = 0
    move_target_dir: str = ""
    enabled: bool = True


class RenameRuleReq(BaseModel):
    name: str
    enabled: bool = True
    scan_dir: str = ""
    match_pattern: str = ""
    mode: str = "offset"
    source_code: str | None = None
    target_code: str | None = None
    source_season: int = 1
    target_season: int = 1
    episode_offset: int = 0
    episode_pad_width: int = 0
    source_year: str = ""
    target_year: str = ""
    replace_find: str = ""
    replace_with: str = ""
    use_regex: bool = False
    apply_scope: str = "both"
    rename_folder: bool = True
    use_qb_api_first: bool = True
    tmdb_id: int | None = None
    max_source_ep: int = 0


class TmdbTagTestReq(BaseModel):
    sample_text: str = Field(..., max_length=2000)
    sample_folder: str = ""
    sample_file: str = ""


class HookPayload(BaseModel):
    path: str | None = None


class OnTorrentAddedPayload(BaseModel):
    hash: str = ""


@router.get("/clients")
def list_qb_clients(request: Request) -> list[dict[str, Any]]:
    c = request.app.state.container
    rows = c.qb_repo.list_clients()
    has_mock_free = "get_free_space_bytes" in c.qb_pool.__dict__
    for r in rows:
        if r.get("enabled") and (
            r.get("last_status") == "ok" or c.qb_pool.has_session(r["name"]) or has_mock_free
        ):
            fb = c.qb_pool.get_free_space_bytes(r)
            r["free_space_gb"] = round(fb / (1024**3), 1) if fb is not None else None
        else:
            r["free_space_gb"] = None
        r["has_password"] = bool(r.pop("password", ""))
    return rows


@router.post("/clients")
def upsert_qb_client(payload: QbClientReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    try:
        row = c.qb_repo.upsert_client(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    old_name = payload.original_name.strip()
    new_name = payload.name.strip()
    c.qb_pool.evict_client(new_name)
    if old_name and old_name != new_name:
        c.qb_pool.evict_client(old_name)
        targets = list_chase_targets(c.settings_repo)
        if any(t.get("qb_client") == old_name for t in targets):
            updated_targets = [
                {**t, "qb_client": new_name if t.get("qb_client") == old_name else t.get("qb_client")}
                for t in targets
            ]
            raw_multi = c.settings_repo.get("download_targets")
            raw_next = raw_multi.get("next_id") if isinstance(raw_multi, dict) else None
            save_chase_targets(c.settings_repo, updated_targets, next_id=raw_next)
        cd2 = c.settings_repo.get("clouddrive2")
        raw_targets = cd2.get("cleanup_targets") if isinstance(cd2, dict) else None
        if isinstance(raw_targets, list) and any(isinstance(t, dict) and t.get("client_name") == old_name for t in raw_targets):
            deduped: list[dict[str, str]] = []
            seen: set[tuple[str, str]] = set()
            for item in raw_targets:
                if not isinstance(item, dict):
                    continue
                cn = new_name if item.get("client_name") == old_name else str(item.get("client_name") or "").strip()
                cat = str(item.get("category") or "").strip()
                key = (cn, cat.lower())
                if cn and cat and key not in seen:
                    seen.add(key)
                    deduped.append({"client_name": cn, "category": cat})
            cd2["cleanup_targets"] = deduped
            c.settings_repo.set("clouddrive2", cd2)

    row["has_password"] = bool(row.pop("password", ""))
    return row


@router.post("/clients/{name}/test")
def test_qb_client(name: str, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    cfg = c.qb_repo.get_client(name)
    if not cfg:
        raise HTTPException(status_code=404, detail="客户端不存在")
    ok, ms, msg = c.qb_pool.test_connection(cfg)
    c.qb_repo.update_client_status(name, "ok" if ok else "error", "" if ok else msg)
    return {"ok": ok, "latency_ms": ms, "message": msg}


@router.get("/clients/{name}/categories")
def list_client_categories(name: str, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    cfg = c.qb_repo.get_client(name)
    if not cfg:
        raise HTTPException(status_code=404, detail="客户端不存在")
    cats: set[str] = set()
    try:
        cats.update(c.qb_pool.list_categories(cfg))
    except Exception:
        for r in c.qb_repo.list_rules(client_name=name):
            cat = str(r.get("category") or "").strip()
            if cat:
                cats.add(cat)
    return {"client_name": name, "categories": sorted(cats)}


@router.delete("/clients/{name}")
def delete_qb_client(name: str, request: Request) -> dict[str, bool]:
    c = request.app.state.container
    if not c.qb_repo.delete_client(name):
        raise HTTPException(status_code=404, detail="客户端不存在")
    c.qb_pool.evict_client(name)
    targets = list_chase_targets(c.settings_repo)
    if any(t.get("qb_client") == name for t in targets):
        remaining = [t for t in targets if t.get("qb_client") != name]
        raw_multi = c.settings_repo.get("download_targets")
        raw_next = raw_multi.get("next_id") if isinstance(raw_multi, dict) else None
        save_chase_targets(c.settings_repo, remaining, next_id=raw_next)
    cd2 = c.settings_repo.get("clouddrive2")
    raw_cd2_targets = cd2.get("cleanup_targets") if isinstance(cd2, dict) else None
    if isinstance(raw_cd2_targets, list) and any(
        isinstance(t, dict) and t.get("client_name") == name for t in raw_cd2_targets
    ):
        cd2["cleanup_targets"] = [
            t for t in raw_cd2_targets if not (isinstance(t, dict) and t.get("client_name") == name)
        ]
        c.settings_repo.set("clouddrive2", cd2)
    c.pending_ident_repo.dismiss_by_client(name)
    return {"ok": True}


@router.get("/target")
def get_download_target(request: Request) -> dict[str, Any]:
    return request.app.state.container.settings_repo.get("download_target")


@router.put("/target")
def update_download_target(payload: DownloadTargetReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    has_strategy_patch = any(
        x is not None for x in (payload.min_free_disk_gb, payload.balance_mode, payload.large_torrent_gb)
    )
    if payload.qb_client.strip():
        save_chase_targets(c.settings_repo, [normalize_target_item(payload.model_dump(), item_id=1)])
    elif not has_strategy_patch:
        save_chase_targets(c.settings_repo, [])
    patch_fields: dict[str, Any] = {}
    if payload.min_free_disk_gb is not None:
        patch_fields["min_free_disk_gb"] = max(0, int(payload.min_free_disk_gb))
    if payload.balance_mode is not None:
        if payload.balance_mode not in ("load_balance", "order"):
            raise HTTPException(status_code=400, detail="无效的分配模式")
        patch_fields["balance_mode"] = payload.balance_mode
    if payload.large_torrent_gb is not None:
        patch_fields["large_torrent_gb"] = max(0, int(payload.large_torrent_gb))
    if patch_fields:
        c.settings_repo.patch("download_target", patch_fields)
    return c.settings_repo.get("download_target")


@router.get("/targets")
def list_download_targets(request: Request) -> list[dict[str, Any]]:
    c = request.app.state.container
    targets = list_chase_targets(c.settings_repo)
    clients = {cli["name"]: cli for cli in c.qb_repo.list_clients(enabled_only=False)}
    qb_free_cache: dict[str, int | None] = {}
    enriched: list[dict[str, Any]] = []
    for item in targets:
        cname = item["qb_client"]
        cfg = clients.get(cname)

        class _CachedFreePool:
            def get_free_space_bytes(self, qb_cfg: dict[str, Any]) -> int | None:
                key = qb_cfg["name"]
                if key not in qb_free_cache:
                    qb_free_cache[key] = c.qb_pool.get_free_space_bytes(qb_cfg)
                return qb_free_cache[key]

        free_bytes, source = measure_target_free_bytes(
            item["save_path"],
            qb_pool=_CachedFreePool() if cfg else None,
            qb_cfg=cfg,
        )
        enriched.append(
            {
                **item,
                "free_space_gb": round(free_bytes / (1024**3), 1) if free_bytes is not None else None,
                "free_space_source": source,
            }
        )
    return enriched


@router.post("/targets")
def create_download_target(payload: DownloadTargetReq, request: Request) -> dict[str, Any]:
    if not payload.qb_client.strip():
        raise HTTPException(status_code=400, detail="请选择 qBittorrent 客户端")
    c = request.app.state.container
    cur_items = list_chase_targets(c.settings_repo)
    raw_multi = c.settings_repo.get("download_targets")
    raw_next = int(raw_multi.get("next_id") or 1) if isinstance(raw_multi, dict) else 1
    next_id = max([raw_next, *(int(x["id"]) + 1 for x in cur_items)], default=1)
    item = normalize_target_item(payload.model_dump(), item_id=next_id)
    key = (item["qb_client"].lower(), item["category"].lower(), item["save_path"].rstrip("/").lower())
    if any(
        (x["qb_client"].lower(), x["category"].lower(), x["save_path"].rstrip("/").lower()) == key
        for x in cur_items
    ):
        raise HTTPException(status_code=409, detail="相同的追更下载目标已存在")
    save_chase_targets(c.settings_repo, [*cur_items, item], next_id=next_id + 1)
    return item


@router.patch("/targets/{target_id}")
def update_download_target_item(target_id: int, payload: dict[str, Any], request: Request) -> dict[str, Any]:
    c = request.app.state.container
    cur_items = list_chase_targets(c.settings_repo)
    idx = next((i for i, x in enumerate(cur_items) if int(x["id"]) == int(target_id)), None)
    if idx is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    old_client = str(cur_items[idx].get("qb_client") or "").strip()
    merged = {**cur_items[idx], **payload}
    updated = normalize_target_item(merged, item_id=int(target_id))
    if not updated["qb_client"]:
        raise HTTPException(status_code=400, detail="请选择 qBittorrent 客户端")
    key = (updated["qb_client"].lower(), updated["category"].lower(), updated["save_path"].rstrip("/").lower())
    if any(
        int(x["id"]) != int(target_id)
        and (x["qb_client"].lower(), x["category"].lower(), x["save_path"].rstrip("/").lower()) == key
        for x in cur_items
    ):
        raise HTTPException(status_code=409, detail="相同的追更下载目标已存在")
    cur_items[idx] = updated
    raw_multi = c.settings_repo.get("download_targets")
    raw_next = int(raw_multi.get("next_id") or 1) if isinstance(raw_multi, dict) else 1
    saved = save_chase_targets(c.settings_repo, cur_items, next_id=raw_next)
    if old_client and old_client != updated["qb_client"] and not is_client_in_chase_scope(saved, old_client):
        c.pending_ident_repo.dismiss_by_client(old_client)
    return updated


@router.delete("/targets/{target_id}")
def delete_download_target_item(target_id: int, request: Request) -> dict[str, bool]:
    c = request.app.state.container
    cur_items = list_chase_targets(c.settings_repo)
    removed = next((x for x in cur_items if int(x["id"]) == int(target_id)), None)
    if removed is None:
        raise HTTPException(status_code=404, detail="配置不存在")
    remaining = [x for x in cur_items if int(x["id"]) != int(target_id)]
    raw_multi = c.settings_repo.get("download_targets")
    raw_next = int(raw_multi.get("next_id") or 1) if isinstance(raw_multi, dict) else 1
    saved = save_chase_targets(c.settings_repo, remaining, next_id=raw_next)
    if removed:
        old_client = str(removed.get("qb_client") or "").strip()
        if old_client and not is_client_in_chase_scope(saved, old_client):
            c.pending_ident_repo.dismiss_by_client(old_client)
    return {"ok": True}


@router.get("/rules")
def list_qb_rules(request: Request) -> list[dict[str, Any]]:
    return request.app.state.container.qb_repo.list_rules()


@router.post("/rules")
def upsert_qb_rule(payload: QbRuleReq, request: Request) -> dict[str, Any]:
    return request.app.state.container.qb_repo.upsert_rule(payload.model_dump())


@router.patch("/rules/{rule_id}")
def update_qb_rule(rule_id: int, payload: dict[str, Any], request: Request) -> dict[str, Any]:
    row = request.app.state.container.qb_repo.update_rule(rule_id, payload)
    if not row:
        raise HTTPException(status_code=404, detail="规则不存在")
    return row


@router.delete("/rules/{rule_id}")
def delete_qb_rule(rule_id: int, request: Request) -> dict[str, bool]:
    if not request.app.state.container.qb_repo.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="规则不存在")
    return {"ok": True}


@router.get("/delete-rules")
def list_qb_delete_rules(request: Request) -> list[dict[str, Any]]:
    return request.app.state.container.qb_repo.list_delete_rules()


@router.post("/delete-rules")
def create_qb_delete_rule(payload: QbDeleteRuleReq, request: Request) -> dict[str, Any]:
    try:
        clean = validate_delete_rule_payload(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return request.app.state.container.qb_repo.create_delete_rule(clean)


@router.patch("/delete-rules/{rule_id}")
def update_qb_delete_rule(rule_id: int, payload: dict[str, Any], request: Request) -> dict[str, Any]:
    repo = request.app.state.container.qb_repo
    existing = repo.get_delete_rule(rule_id)
    if not existing:
        raise HTTPException(status_code=404, detail="删种规则不存在")
    merged = {**existing, **payload}
    try:
        clean = validate_delete_rule_payload(merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    row = repo.update_delete_rule(rule_id, clean)
    if not row:
        raise HTTPException(status_code=404, detail="删种规则不存在")
    return row


@router.delete("/delete-rules/{rule_id}")
def delete_qb_delete_rule(rule_id: int, request: Request) -> dict[str, bool]:
    if not request.app.state.container.qb_repo.delete_delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="删种规则不存在")
    return {"ok": True}


@router.post("/delete-rules/preview")
def preview_qb_delete_rule(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.qb_manager_service.preview_delete_rule(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/run-cycle")
def run_qb_cycle(request: Request) -> dict[str, Any]:
    return request.app.state.container.qb_manager_service.run_cycle()


@router.get("/torrents")
def list_live_qb_torrents(request: Request) -> list[dict[str, Any]]:
    c = request.app.state.container
    clients = c.qb_repo.list_clients(enabled_only=True)
    timers = {s["state_key"]: s for s in c.qb_repo.list_seeding_states()}
    out: list[dict[str, Any]] = []
    for cfg in clients:
        cname = cfg["name"]
        try:
            torrents = c.qb_pool.list_torrents(cfg)
            if cfg.get("last_status") != "ok":
                c.qb_repo.update_client_status(cname, "ok", "")
        except Exception as exc:
            c.qb_repo.update_client_status(cname, "error", str(exc)[:300])
            continue
        for t in torrents:
            h = str(getattr(t, "hash", "") or "")
            st = timers.get(f"{cname}:{h}")
            t_state = str(getattr(t, "state", "") or "")
            size_bytes = int(getattr(t, "total_size", 0) or getattr(t, "size", 0) or 0)
            tracker_error = c.qb_manager_service.last_tracker_errors.get(f"{cname}:{h}", "")
            out.append(
                {
                    "client_name": cname,
                    "hash": h,
                    "name": str(getattr(t, "name", "") or ""),
                    "category": str(getattr(t, "category", "") or ""),
                    "state": t_state,
                    "progress": round(float(getattr(t, "progress", 0.0) or 0.0), 4),
                    "size_gb": round(size_bytes / (1024**3), 2) if size_bytes > 0 else 0.0,
                    "save_path": str(getattr(t, "save_path", "") or ""),
                    "added_on": int(getattr(t, "added_on", 0) or 0),
                    "elapsed_minutes": round(float(st["elapsed_minutes"]), 1) if st else None,
                    "target_minutes": st["target_minutes"] if st else None,
                    "tracker_error": tracker_error,
                }
            )
    out.sort(key=lambda x: x["added_on"], reverse=True)
    return out


@router.get("/rename-rules")
def list_rename_rules(request: Request) -> list[dict[str, Any]]:
    return request.app.state.container.renamer_repo.list_rules()


@router.post("/rename-rules")
def create_rename_rule(payload: RenameRuleReq, request: Request) -> dict[str, Any]:
    data = payload.model_dump()
    src_code = (data.pop("source_code", None) or "").strip()
    dst_code = (data.pop("target_code", None) or "").strip()
    if data.get("mode", "offset") == "offset" and src_code and dst_code:
        try:
            data.update(compute_offset_from_codes(src_code, dst_code))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    c = request.app.state.container
    try:
        row = c.renamer_repo.create_rule(data)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    c.renamer_service.invalidate_cache()
    c.renamer_service.watch_new_torrents()
    return row


@router.patch("/rename-rules/{rule_id}")
def update_rename_rule(rule_id: int, payload: dict[str, Any], request: Request) -> dict[str, Any]:
    data = dict(payload)
    src_code = (data.pop("source_code", None) or "").strip()
    dst_code = (data.pop("target_code", None) or "").strip()
    if data.get("mode", "offset") == "offset" and src_code and dst_code:
        try:
            data.update(compute_offset_from_codes(src_code, dst_code))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    c = request.app.state.container
    row = c.renamer_repo.update_rule(rule_id, data)
    if not row:
        raise HTTPException(status_code=404, detail="规则不存在")
    c.renamer_service.invalidate_cache()
    c.renamer_service.watch_new_torrents()
    return row


@router.delete("/rename-rules/{rule_id}")
def delete_rename_rule(rule_id: int, request: Request) -> dict[str, bool]:
    c = request.app.state.container
    if not c.renamer_repo.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="规则不存在")
    c.renamer_service.invalidate_cache()
    return {"ok": True}


@router.get("/rename-rules/{rule_id}/preview")
def preview_rename_rule(rule_id: int, request: Request) -> list[dict[str, Any]]:
    try:
        return request.app.state.container.renamer_service.preview_rule(rule_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/on-torrent-added")
def on_torrent_added(
    request: Request,
    hash: str = "",
    payload: OnTorrentAddedPayload | None = None,
) -> dict[str, Any]:
    th = (hash or (payload.hash if payload else "") or "").strip()
    return request.app.state.container.renamer_service.rename_torrent_by_hash(th)


@router.post("/rename-run")
def run_renamer(request: Request, payload: HookPayload | None = None) -> dict[str, Any]:
    target = payload.path if payload else None
    return request.app.state.container.renamer_service.run_all(target_dir=target)


def _discover_rename_candidate_dirs(c: Any) -> list[str]:
    skip_names = {"incomplete", "send", ".RecycleBin"}
    broad_roots = {"", "/", "/downloads", "/8t", "/mnt", "/media"}
    by_key: dict[str, str] = {}

    def _add(raw_path: str) -> None:
        clean = (raw_path or "").replace("\\", "/").strip().rstrip("/")
        if not clean:
            return
        key = canonical_dir_key(clean)
        if not key or key in broad_roots:
            return
        base = key.rsplit("/", 1)[-1]
        if base.startswith(".") or base in skip_names:
            return
        by_key.setdefault(key, key if key.startswith(("/8t/", "/downloads/")) else clean)

    for root_dir in ("/downloads", "/8t", "/mnt/8t"):
        p_root = Path(root_dir)
        if not p_root.is_dir():
            continue
        try:
            for child in p_root.iterdir():
                if child.is_dir() and not child.name.startswith(".") and child.name not in skip_names:
                    _add(f"{root_dir}/{child.name}")
        except OSError:
            pass

    for tgt in list_chase_targets(c.settings_repo):
        _add(str(tgt.get("save_path") or ""))
    if getattr(c, "rss_rules_repo", None) is not None:
        for rule in c.rss_rules_repo.list():
            _add(str(rule.get("save_path") or ""))
    return sorted(by_key.values())


@router.get("/tmdb-rename")
def get_tmdb_rename_cfg(request: Request) -> dict[str, Any]:
    c = request.app.state.container
    return {
        **c.renamer_service._tmdb_rename_cfg(),
        "candidate_dirs": _discover_rename_candidate_dirs(c),
    }


@router.put("/tmdb-rename")
def update_tmdb_rename_cfg(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    tag_style = str(payload.get("tag_style") or "replace_group")
    if tag_style not in ("replace_group", "hyphen_append"):
        raise HTTPException(status_code=400, detail="无效的编号格式")
    dedup_dirs: list[str] = []
    seen_keys: set[str] = set()
    for raw_d in payload.get("scan_dirs") or []:
        clean_d = str(raw_d).replace("\\", "/").strip().rstrip("/")
        if not clean_d:
            continue
        dk = canonical_dir_key(clean_d)
        if dk not in seen_keys:
            seen_keys.add(dk)
            dedup_dirs.append(clean_d)
    data = {
        "enabled": bool(payload.get("enabled", True)),
        "scan_dirs": dedup_dirs,
        "tag_style": tag_style,
        "rename_folder": bool(payload.get("rename_folder", True)),
        "rename_files": bool(payload.get("rename_files", True)),
        "use_qb_api_first": bool(payload.get("use_qb_api_first", True)),
        "block_unidentified_start": bool(payload.get("block_unidentified_start", True)),
    }
    c = request.app.state.container
    res = c.settings_repo.set("tmdb_rename", data)
    c.renamer_service.invalidate_cache()
    try:
        c.renamer_service.watch_new_torrents()
    except Exception:
        pass
    return res


@router.post("/tmdb-rename/test")
def test_tmdb_rename(payload: TmdbTagTestReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.renamer_service.test_tmdb_tag(
            payload.sample_text,
            sample_folder=payload.sample_folder,
            sample_file=payload.sample_file,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tmdb-rename/preview")
def preview_tmdb_rename(request: Request, target_dir: str | None = None) -> list[dict[str, Any]]:
    return request.app.state.container.renamer_service.preview_tmdb_tag(target_dir=target_dir)


@router.get("/tmdb-mappings")
def list_tmdb_mappings(request: Request) -> list[dict[str, Any]]:
    return request.app.state.container.mappings_repo.list()


@router.delete("/tmdb-mappings/{mapping_id}")
def delete_tmdb_mapping(mapping_id: int, request: Request) -> dict[str, bool]:
    c = request.app.state.container
    if not c.mappings_repo.delete(mapping_id):
        raise HTTPException(status_code=404, detail="映射记录不存在")
    c.tmdb_resolver.refresh_indexes()
    c.renamer_service.invalidate_cache()
    return {"ok": True}


@router.get("/cd2/status")
def get_cd2_status(request: Request, force: bool = False) -> dict[str, Any]:
    return request.app.state.container.cd2_cleanup_service.check_and_cleanup(
        execute=False,
        respect_cooldown=not force,
    )


@router.post("/cd2/cleanup")
def run_cd2_cleanup(request: Request) -> dict[str, Any]:
    return request.app.state.container.cd2_cleanup_service.check_and_cleanup(execute=True)

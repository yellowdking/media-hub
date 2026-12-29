"""Media library management: global proxy, TMDB/Emby/CD2 connections, gap audit, and subscriptions."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.emby import EmbyClient
from app.clients.tmdb import TmdbClient
from app.services.cd2_cleanup_service import normalize_media_library_dir
from app.settings import APP_VERSION

router = APIRouter(prefix="/api/library", tags=["library"])


def _validate_url(url: str, *, allowed_schemes: tuple[str, ...], label: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in allowed_schemes or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"{label} 格式无效")
    return raw


def _require_strict_bool(val: Any, field_name: str) -> bool:
    if not isinstance(val, bool):
        raise HTTPException(status_code=400, detail=f"{field_name} 必须为布尔值")
    return val


def _mask_secret(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 6:
        return "***"
    return f"{val[:3]}***{val[-3:]}"


class ModePatch(BaseModel):
    auto_download_dry_run: bool | None = None
    qb_manager_dry_run: bool | None = None
    renamer_dry_run: bool | None = None
    cd2_cleanup_dry_run: bool | None = None


class LibrarySettingsUpdate(BaseModel):
    proxy: dict[str, Any] | None = None
    tmdb: dict[str, Any] | None = None
    emby: dict[str, Any] | None = None
    clouddrive2: dict[str, Any] | None = None


class TestTmdbReq(BaseModel):
    api_key: str = ""
    proxy_url: str | None = None
    language: str = ""


class TestEmbyReq(BaseModel):
    url: str = ""
    api_key: str = ""


class TestCd2Req(BaseModel):
    url: str = ""
    api_token: str = ""


class GapConfigReq(BaseModel):
    libraries: list[str]
    cache_hours_continuing: int = 12
    cache_hours_ended: int = 720


class ScanTmdbReq(BaseModel):
    library_codes: list[str] | None = None
    status: str = "all"
    force_refresh: bool = False


class GapIgnoreReq(BaseModel):
    show_key: str
    tmdb_id: int | None = None
    emby_series_id: str = ""
    title: str = ""
    season: int = 0
    episode: int = 0
    reason: str = ""


class GapSearchRssReq(BaseModel):
    tmdb_id: int
    title: str = ""


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": APP_VERSION}


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    c = request.app.state.container
    active_cnt = len(c.subs_repo.list(status="active"))
    completed_cnt = len(c.subs_repo.list(status="completed"))
    return {
        "version": APP_VERSION,
        "mode": c.settings_repo.get("mode"),
        "jobs": c.scheduler.status_snapshot(),
        "subscriptions_count": active_cnt + completed_cnt,
        "active_subscriptions_count": active_cnt,
        "completed_subscriptions_count": completed_cnt,
        "feeds_count": len(c.feeds_repo.list(enabled_only=True)),
    }


@router.get("/status-summary")
def status_summary(request: Request) -> dict[str, Any]:
    """Return zero-HTTP-cost unified health status across integrations, feeds, clients, and jobs."""
    c = request.app.state.container
    tmdb_cfg = c.settings_repo.get("tmdb")
    emby_cfg = c.settings_repo.get("emby")
    cd2_cfg = c.settings_repo.get("clouddrive2")
    feeds = c.feeds_repo.list(enabled_only=True)
    clients = c.qb_repo.list_clients(enabled_only=True)
    jobs = c.scheduler.status_snapshot()
    pending_qb = c.pending_ident_repo.list(status="pending")
    emby_series_cnt = len(c.emby_repo.list_series())

    items: list[dict[str, str]] = []
    has_err = False
    has_warn = False
    issue_count = 0

    has_tmdb = bool(tmdb_cfg.get("api_key"))
    if not has_tmdb:
        has_warn = True
        issue_count += 1
    items.append({"key": "tmdb", "label": "TMDB", "status": "ok" if has_tmdb else "warn", "detail": "已配置" if has_tmdb else "未配置 API Key"})

    has_emby = bool(emby_cfg.get("url") and emby_cfg.get("api_key"))
    items.append(
        {
            "key": "emby",
            "label": "Emby",
            "status": "ok" if has_emby else "idle",
            "detail": f"{emby_series_cnt} 部" if has_emby else "未配置",
        }
    )

    err_feeds = [f for f in feeds if f.get("last_status") == "error"]
    if err_feeds:
        has_err = True
        issue_count += len(err_feeds)
        rss_st, rss_det = "err", f"{len(err_feeds)} 个源异常"
    else:
        rss_st, rss_det = ("ok", f"{len(feeds)} 个启用") if feeds else ("idle", "未添加")
    items.append({"key": "rss", "label": "RSS 订阅", "status": rss_st, "detail": rss_det})

    err_qbs = [q for q in clients if q.get("last_status") == "error"]
    if err_qbs:
        has_err = True
        issue_count += len(err_qbs)
        qb_st, qb_det = "err", f"{len(err_qbs)} 台连接失败"
    else:
        qb_st, qb_det = ("ok", f"{len(clients)} 台正常") if clients else ("idle", "未添加")
    items.append({"key": "qb", "label": "qBittorrent", "status": qb_st, "detail": qb_det})

    cd2_en = bool(cd2_cfg.get("enabled"))
    cd2_err = str(getattr(c.cd2_cleanup_service, "last_error", "") or "").strip()
    if cd2_en and cd2_err:
        has_err = True
        issue_count += 1
        cd2_st, cd2_det = "err", cd2_err[:60]
    elif cd2_en:
        cd2_st, cd2_det = "ok", "已启用"
    else:
        cd2_st, cd2_det = "idle", "未启用"
    items.append({"key": "cd2", "label": "CloudDrive2", "status": cd2_st, "detail": cd2_det})

    hl_cfg = c.hotlist_service.get_config()
    hl_en = bool(hl_cfg.get("enabled"))
    hl_err = str(getattr(c.hotlist_service, "last_error", "") or "").strip()
    if hl_en and hl_err:
        has_warn = True
        issue_count += 1
        hl_st, hl_det = "warn", hl_err[:40]
    elif hl_en:
        src_cnt = (1 if hl_cfg.get("lists") else 0) + len(hl_cfg.get("platforms") or [])
        hl_st, hl_det = "ok", (f"已启用 · {src_cnt} 源" if src_cnt else "已启用")
    else:
        hl_st, hl_det = "idle", "未启用"
    items.append({"key": "hotlist", "label": "热播榜", "status": hl_st, "detail": hl_det})

    disk_warn = str(getattr(c.qb_manager_service, "last_disk_warning", "") or "").strip()
    if disk_warn:
        has_warn = True
        issue_count += 1
        items.append({"key": "disk", "label": "磁盘空间", "status": "warn", "detail": disk_warn})

    bad_jobs = [j for j in jobs if j.get("last_status") in ("error", "warn")]
    if bad_jobs:
        if any(j.get("last_status") == "error" for j in bad_jobs):
            has_err = True
        else:
            has_warn = True
        issue_count += len(bad_jobs)
        job_st = "err" if any(j.get("last_status") == "error" for j in bad_jobs) else "warn"
        job_det = f"{len(bad_jobs)} 项异常"
    else:
        job_st, job_det = "ok", "正常"
    items.append({"key": "jobs", "label": "后台调度", "status": job_st, "detail": job_det})

    if pending_qb:
        has_warn = True
        issue_count += len(pending_qb)
        items.append({"key": "ident", "label": "待识别任务", "status": "warn", "detail": f"{len(pending_qb)} 个暂停中"})

    level = "err" if has_err else ("warn" if has_warn else "ok")
    return {"level": level, "issue_count": issue_count, "items": items, "version": APP_VERSION}


@router.put("/mode")
def update_mode(payload: ModePatch, request: Request) -> dict[str, Any]:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    return request.app.state.container.settings_repo.patch("mode", updates)


@router.post("/trigger/{job_name}")
async def trigger_job(job_name: str, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    if job_name == "gap_scan":
        try:
            res = await asyncio.to_thread(c.library_service.scan_missing_episodes)
            return {"ok": True, "result": res}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
    if not c.scheduler.has_job(job_name):
        raise HTTPException(status_code=404, detail="未知任务")
    if not c.scheduler.can_trigger(job_name):
        raise HTTPException(status_code=400, detail="该任务仅支持后台定时执行")
    try:
        if job_name == "hotlist_sync":
            c.hotlist_service.force_next_run = True
        res = await c.scheduler.run_now(job_name)
        return {"ok": True, "result": res}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/settings")
def get_settings_view(request: Request) -> dict[str, Any]:
    sr = request.app.state.container.settings_repo
    proxy = sr.get("proxy")
    tmdb = sr.get("tmdb")
    emby = sr.get("emby")
    cd2 = sr.get("clouddrive2")
    return {
        "mode": sr.get("mode"),
        "proxy": {"url": proxy.get("url", "")},
        "tmdb": {
            "has_api_key": bool(tmdb.get("api_key")),
            "api_key_masked": _mask_secret(tmdb.get("api_key", "")),
            "language": tmdb.get("language", "zh-CN"),
        },
        "emby": {
            "url": emby.get("url", ""),
            "has_api_key": bool(emby.get("api_key")),
            "api_key_masked": _mask_secret(emby.get("api_key", "")),
            "sync_interval_minutes": emby.get("sync_interval_minutes", 15),
        },
        "clouddrive2": {
            "enabled": bool(cd2.get("enabled", False)),
            "url": cd2.get("url", ""),
            "has_api_token": bool(cd2.get("api_token")),
            "api_token_masked": _mask_secret(cd2.get("api_token", "")),
            "path_mappings": list(cd2.get("path_mappings") or []),
            "cleanup_targets": list(cd2.get("cleanup_targets") or []),
            "require_seeding_stopped": bool(cd2.get("require_seeding_stopped", True)),
            "min_completed_minutes": int(cd2.get("min_completed_minutes", 5)),
            "delete_files": bool(cd2.get("delete_files", True)),
            "low_rating_enabled": bool(cd2.get("low_rating_enabled", True)),
            "media_library_dir": normalize_media_library_dir(str(cd2.get("media_library_dir") or "")),
            "low_rating_min_score": (
                round(float(cd2["low_rating_min_score"]), 1)
                if cd2.get("low_rating_min_score") not in (None, "", 0, 0.0)
                else None
            ),
            "low_rating_delete_qb": bool(cd2.get("low_rating_delete_qb", True)),
        },
    }


@router.get("/backup/db")
def download_db_backup(request: Request) -> FileResponse:
    db = request.app.state.container.db
    fd, tmp_path = tempfile.mkstemp(prefix="media_hub_backup_", suffix=".db")
    os.close(fd)
    src = db.connect()
    dst = sqlite3.connect(tmp_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return FileResponse(
        tmp_path,
        media_type="application/octet-stream",
        filename="media_hub.db",
        background=BackgroundTask(lambda p: os.unlink(p) if os.path.exists(p) else None, tmp_path),
    )


@router.put("/settings")
def update_settings(payload: LibrarySettingsUpdate, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    sr = c.settings_repo
    pending_writes: dict[str, dict[str, Any]] = {}
    new_emby_interval_mins: int | None = None

    if payload.proxy is not None:
        if not isinstance(payload.proxy, dict):
            raise HTTPException(status_code=400, detail="proxy 配置格式无效")
        p_url = _validate_url(
            str(payload.proxy.get("url") or ""),
            allowed_schemes=("http", "https", "socks5", "socks5h"),
            label="全局代理地址",
        )
        pending_writes["proxy"] = {"url": p_url}

    if payload.tmdb is not None:
        if not isinstance(payload.tmdb, dict):
            raise HTTPException(status_code=400, detail="tmdb 配置格式无效")
        cur = sr.get("tmdb")
        new_key = (payload.tmdb.get("api_key") or "").strip()
        if new_key and "***" not in new_key:
            cur["api_key"] = new_key
        if "language" in payload.tmdb:
            cur["language"] = (payload.tmdb["language"] or "zh-CN").strip()
        pending_writes["tmdb"] = cur

    if payload.emby is not None:
        if not isinstance(payload.emby, dict):
            raise HTTPException(status_code=400, detail="emby 配置格式无效")
        cur = sr.get("emby")
        new_key = (payload.emby.get("api_key") or "").strip()
        if new_key and "***" not in new_key:
            cur["api_key"] = new_key
        if "url" in payload.emby:
            e_url = _validate_url(
                str(payload.emby["url"] or ""),
                allowed_schemes=("http", "https"),
                label="Emby 地址",
            )
            cur["url"] = e_url.rstrip("/")
        if "sync_interval_minutes" in payload.emby:
            raw_int = payload.emby["sync_interval_minutes"]
            if isinstance(raw_int, bool):
                raise HTTPException(status_code=400, detail="sync_interval_minutes 必须为整数")
            try:
                mins = max(5, int(raw_int))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="sync_interval_minutes 格式无效") from exc
            cur["sync_interval_minutes"] = mins
            new_emby_interval_mins = mins
        pending_writes["emby"] = cur

    if payload.clouddrive2 is not None:
        if not isinstance(payload.clouddrive2, dict):
            raise HTTPException(status_code=400, detail="clouddrive2 配置格式无效")
        cur = sr.get("clouddrive2")
        new_tok = (payload.clouddrive2.get("api_token") or "").strip()
        if new_tok and "***" not in new_tok:
            cur["api_token"] = new_tok
        if "enabled" in payload.clouddrive2:
            cur["enabled"] = _require_strict_bool(payload.clouddrive2["enabled"], "clouddrive2.enabled")
        if "url" in payload.clouddrive2:
            c_url = _validate_url(
                str(payload.clouddrive2["url"] or ""),
                allowed_schemes=("http", "https"),
                label="CloudDrive2 地址",
            )
            cur["url"] = c_url.rstrip("/")
        if "path_mappings" in payload.clouddrive2 and isinstance(payload.clouddrive2["path_mappings"], list):
            cur["path_mappings"] = [
                {
                    "local_prefix": str(m.get("local_prefix") or "").replace("\\", "/").rstrip("/"),
                    "cloud_prefix": "/" + str(m.get("cloud_prefix") or "").replace("\\", "/").strip("/"),
                }
                for m in payload.clouddrive2["path_mappings"]
                if isinstance(m, dict) and m.get("local_prefix") and m.get("cloud_prefix")
            ]
        if "cleanup_targets" in payload.clouddrive2 and isinstance(payload.clouddrive2["cleanup_targets"], list):
            seen_targets: set[tuple[str, str]] = set()
            clean_targets: list[dict[str, str]] = []
            for t in payload.clouddrive2["cleanup_targets"]:
                if not isinstance(t, dict):
                    continue
                cn = str(t.get("client_name") or "").strip()
                cat = str(t.get("category") or "").strip()
                if not cn or not cat:
                    continue
                key = (cn, cat.lower())
                if key not in seen_targets:
                    seen_targets.add(key)
                    clean_targets.append({"client_name": cn, "category": cat})
            cur["cleanup_targets"] = clean_targets
        if "require_seeding_stopped" in payload.clouddrive2:
            cur["require_seeding_stopped"] = _require_strict_bool(
                payload.clouddrive2["require_seeding_stopped"],
                "clouddrive2.require_seeding_stopped",
            )
        if "min_completed_minutes" in payload.clouddrive2:
            raw_min = payload.clouddrive2["min_completed_minutes"]
            if isinstance(raw_min, bool):
                raise HTTPException(status_code=400, detail="clouddrive2.min_completed_minutes 必须为整数")
            try:
                cur["min_completed_minutes"] = max(0, int(raw_min))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="clouddrive2.min_completed_minutes 格式无效") from exc
        if "delete_files" in payload.clouddrive2:
            cur["delete_files"] = _require_strict_bool(
                payload.clouddrive2["delete_files"],
                "clouddrive2.delete_files",
            )
        if "low_rating_enabled" in payload.clouddrive2:
            cur["low_rating_enabled"] = _require_strict_bool(
                payload.clouddrive2["low_rating_enabled"],
                "clouddrive2.low_rating_enabled",
            )
        if "media_library_dir" in payload.clouddrive2:
            raw_dir = str(payload.clouddrive2.get("media_library_dir") or "").strip()
            if not raw_dir:
                cur["media_library_dir"] = ""
            else:
                norm_dir = normalize_media_library_dir(raw_dir)
                if not norm_dir or len([p for p in norm_dir.split("/") if p]) < 2:
                    raise HTTPException(status_code=400, detail="媒体库目录格式无效，如 /115open/embymedia")
                cur["media_library_dir"] = norm_dir
        if "low_rating_min_score" in payload.clouddrive2:
            raw_score = payload.clouddrive2.get("low_rating_min_score")
            if raw_score is None or str(raw_score).strip() == "":
                cur["low_rating_min_score"] = None
            elif isinstance(raw_score, bool):
                raise HTTPException(status_code=400, detail="最低评分格式无效")
            else:
                try:
                    sc = float(raw_score)
                except (TypeError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail="最低评分格式无效") from exc
                cur["low_rating_min_score"] = None if sc <= 0 else round(max(1.0, min(9.5, sc)), 1)
        if "low_rating_delete_qb" in payload.clouddrive2:
            cur["low_rating_delete_qb"] = _require_strict_bool(
                payload.clouddrive2["low_rating_delete_qb"],
                "clouddrive2.low_rating_delete_qb",
            )
        pending_writes["clouddrive2"] = cur

    sr.set_many(pending_writes)
    if new_emby_interval_mins is not None:
        c.scheduler.set_interval("emby_sync", new_emby_interval_mins * 60)

    return get_settings_view(request)


def _pick_secret(candidate: str, saved: str) -> str:
    val = (candidate or "").strip()
    if val and "***" not in val:
        return val
    return (saved or "").strip()


def _list_local_download_dirs(root: str = "/downloads") -> list[str]:
    p_root = Path(root)
    if not p_root.is_dir():
        return [root]
    dirs = [root]
    try:
        children = sorted(
            f"{root}/{p.name}"
            for p in p_root.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name not in ("incomplete", ".RecycleBin")
        )
        dirs.extend(children)
    except OSError:
        pass
    return dirs


@router.post("/test-tmdb")
def test_tmdb(request: Request, payload: TestTmdbReq | None = None) -> dict[str, Any]:
    sr = request.app.state.container.settings_repo
    cfg = sr.get("tmdb")
    proxy_url = (sr.get("proxy").get("url") or "").strip()
    if payload and payload.proxy_url is not None:
        proxy_url = payload.proxy_url.strip()
    api_key = _pick_secret(payload.api_key if payload else "", cfg.get("api_key", ""))
    language = (payload.language if payload and payload.language else cfg.get("language", "zh-CN")).strip()
    client = TmdbClient(api_key=api_key, proxy=proxy_url, language=language)
    ok, ms, msg = client.ping()
    return {"ok": ok, "latency_ms": ms, "message": msg}


@router.post("/test-emby")
def test_emby(request: Request, payload: TestEmbyReq | None = None) -> dict[str, Any]:
    cfg = request.app.state.container.settings_repo.get("emby")
    url = ((payload.url if payload and payload.url else cfg.get("url", "")) or "").strip().rstrip("/")
    api_key = _pick_secret(payload.api_key if payload else "", cfg.get("api_key", ""))
    client = EmbyClient(url=url, api_key=api_key)
    ok, ms, msg = client.ping()
    return {"ok": ok, "latency_ms": ms, "message": msg}


@router.post("/test-cd2")
def test_cd2(request: Request, payload: TestCd2Req | None = None) -> dict[str, Any]:
    cfg = request.app.state.container.settings_repo.get("clouddrive2")
    url = ((payload.url if payload and payload.url else cfg.get("url", "")) or "").strip().rstrip("/")
    api_token = _pick_secret(payload.api_token if payload else "", cfg.get("api_token", ""))
    client = CloudDrive2Client(url=url, api_token=api_token)
    ok, ms, msg = client.ping()
    if ok:
        try:
            disc = client.discover_cloud_folders()
            roots = set(disc.get("cloud_roots") or [])
            all_dirs = list(disc.get("cloud_dirs") or [])
            sub_dirs = [d for d in all_dirs if d not in roots] or all_dirs
            if sub_dirs:
                msg = f"已连通 · 网盘目录 {len(sub_dirs)} 个"
        except Exception:
            pass
    return {"ok": ok, "latency_ms": ms, "message": msg}


@router.post("/cd2/discover")
def discover_cd2_dirs(request: Request, payload: TestCd2Req | None = None) -> dict[str, Any]:
    cfg = request.app.state.container.settings_repo.get("clouddrive2")
    url = ((payload.url if payload and payload.url else cfg.get("url", "")) or "").strip().rstrip("/")
    api_token = _pick_secret(payload.api_token if payload else "", cfg.get("api_token", ""))
    local_dirs = _list_local_download_dirs("/downloads")
    if not url or not api_token:
        return {
            "ok": False,
            "message": "请先填写服务地址与 API Token",
            "cloud_roots": [],
            "cloud_dirs": [],
            "local_dirs": local_dirs,
        }
    try:
        res = CloudDrive2Client(url=url, api_token=api_token).discover_cloud_folders()
        return {
            "ok": True,
            "cloud_roots": res.get("cloud_roots") or [],
            "cloud_dirs": res.get("cloud_dirs") or [],
            "local_dirs": local_dirs,
        }
    except Exception as exc:
        return {
            "ok": False,
            "message": str(exc),
            "cloud_roots": [],
            "cloud_dirs": [],
            "local_dirs": local_dirs,
        }


@router.get("/gaps/config")
def get_gap_config(request: Request) -> dict[str, Any]:
    return request.app.state.container.settings_repo.get("gap_check")


@router.put("/gaps/config")
def update_gap_config(payload: GapConfigReq, request: Request) -> dict[str, Any]:
    return request.app.state.container.settings_repo.patch("gap_check", payload.model_dump())


@router.post("/gaps/sync-emby")
def sync_emby_now(request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.library_service.sync_emby_library()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/gaps/scan-tmdb")
async def trigger_tmdb_scan(payload: ScanTmdbReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    if not c.library_service.prime_scan():
        return {"started": False, "already_running": True, "scan_progress": dict(c.library_service.scan_progress)}

    async def _run_scan_bg() -> None:
        try:
            await asyncio.to_thread(
                c.library_service.scan_missing_episodes,
                library_codes=payload.library_codes,
                status_filter=payload.status,
                force_refresh=payload.force_refresh,
            )
        except Exception as exc:
            c.library_service.scan_progress.update(
                {
                    "running": False,
                    "status": "error",
                    "error": str(exc)[:240],
                    "current": "",
                }
            )

    try:
        asyncio.create_task(_run_scan_bg())
    except Exception as exc:
        c.library_service.scan_progress.update(
            {
                "running": False,
                "status": "error",
                "error": str(exc)[:240],
                "current": "",
            }
        )
        raise
    return {"started": True, "scan_progress": dict(c.library_service.scan_progress)}


@router.get("/gaps/scan-progress")
def get_scan_progress(request: Request) -> dict[str, Any]:
    return dict(request.app.state.container.library_service.scan_progress)


@router.post("/gaps/search-rss")
def search_gaps_via_rss(payload: GapSearchRssReq, request: Request) -> dict[str, Any]:
    return request.app.state.container.wall_service.search_missing_via_rss(
        payload.tmdb_id, payload.title, force=True
    )


@router.get("/gaps/report")
def get_gap_report(
    request: Request,
    library_codes: str | None = None,
    status: str = "all",
    only_missing: bool = True,
    only_in_rss: bool = False,
    include_ignored: bool = False,
    search: str = "",
    limit: int = 300,
    offset: int = 0,
) -> dict[str, Any]:
    c = request.app.state.container
    libs = None if library_codes is None else [x.strip() for x in library_codes.split(",") if x.strip()]
    rss_items = c.rss_items_repo.list(limit=3000)
    return c.library_service.get_gap_report(
        library_codes=libs,
        status_filter=status,
        only_missing=only_missing,
        only_in_rss=only_in_rss,
        include_ignored=include_ignored,
        search=search,
        rss_items=rss_items,
        limit=limit,
        offset=offset,
    )


@router.post("/gaps/ignore")
def ignore_gap(payload: GapIgnoreReq, request: Request) -> dict[str, Any]:
    return request.app.state.container.gap_ignores_repo.ignore(**payload.model_dump())


@router.delete("/gaps/ignore/{ignore_id}")
def unignore_gap(ignore_id: int, request: Request) -> dict[str, bool]:
    if not request.app.state.container.gap_ignores_repo.unignore(ignore_id):
        raise HTTPException(status_code=404, detail="忽略记录不存在")
    return {"ok": True}


@router.get("/subscriptions")
def list_subscriptions(request: Request, include_paused: bool = False) -> list[dict[str, Any]]:
    rows = request.app.state.container.subs_repo.list()
    if include_paused:
        return rows
    return [r for r in rows if r["status"] in ("active", "completed")]

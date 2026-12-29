"""Poster-wall home, spec subscriptions, manual download, TMDB identification, and poster proxy API."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.domain.spec import normalize_chase_policy, tag_to_sub_fields

router = APIRouter(prefix="/api/wall", tags=["wall"])


class SubscribeReq(BaseModel):
    tmdb_id: int
    tmdb_kind: str = "tv"
    category: str = ""
    title: str = ""
    target_spec_key: str = "2160p:HDR"
    target_resolution: str = "2160p"
    target_dr: str = "HDR"
    target_hfr: bool = False
    target_platform: str = ""
    sdr_fallback: bool = True
    allow_dv: bool = False
    min_tag: str | None = None
    exclude_tags: list[str] | None = None
    only_new: bool | None = None
    run_now: bool = True


class ChasePolicyReq(BaseModel):
    min_resolution: str = "2160p"
    min_tag: str = "HDR"
    exclude_tags: list[str] = ["DV"]
    sdr_fallback: bool = True
    anime_min_resolution: str = "1080p"
    anime_min_tag: str = "SDR"
    anime_exclude_tags: list[str] = ["DV"]
    anime_require_cr: bool = True
    auto_ep1_tv_donghua: bool | None = None
    auto_anime: bool | None = None
    apply_to_auto_subs: bool = False


class HotlistConfigReq(BaseModel):
    enabled: bool = True
    platforms: list[str] | None = None
    lists: list[str] = []
    top_n: int = 20
    min_rating: float = 6.5
    unrated_top_n: int = 5
    interval_hours: int = 6
    search_rss_on_subscribe: bool = True


class DownloadReleaseReq(BaseModel):
    guid_key: str


class InspectIdentReq(BaseModel):
    raw_text: str = Field(..., max_length=2000)


class ResolveIdentReq(BaseModel):
    tmdb_id: int
    tmdb_kind: str = "tv"
    category: str = ""
    ident_id: int | None = None
    norm_key: str = ""
    guid_keys: list[str] = []
    old_tmdb_id: int | None = None
    old_tmdb_kind: str = ""
    raw_text: str = ""
    override_existing: bool = False
    resume_now: bool = False


class ClearMappingReq(BaseModel):
    raw_text: str = ""
    norm_keys: list[str] = []


class DropLowRatingReq(BaseModel):
    delete_cloud: bool = True
    delete_qb: bool | None = None
    delete_qb_files: bool = True


@router.get("")
def get_wall(
    request: Request,
    category: str = "all",
    filter: str = "all",
    search: str = "",
    refresh_qb: bool = False,
    limit: int = 240,
    offset: int = 0,
    pending_rss_limit: int = 50,
    pending_rss_offset: int = 0,
) -> dict[str, Any]:
    return request.app.state.container.wall_service.build_wall(
        category=category,
        filter_mode=filter,
        search=search,
        refresh_qb=refresh_qb,
        limit=limit,
        offset=offset,
        pending_rss_limit=pending_rss_limit,
        pending_rss_offset=pending_rss_offset,
    )


@router.get("/following")
def get_following_wall(
    request: Request,
    state: str = "active",
    category: str = "all",
    search: str = "",
    refresh_qb: bool = False,
    limit: int = 240,
    offset: int = 0,
) -> dict[str, Any]:
    return request.app.state.container.wall_service.build_following_wall(
        state=state,
        category=category,
        search=search,
        refresh_qb=refresh_qb,
        limit=limit,
        offset=offset,
    )


@router.post("/sync")
def sync_wall_state(request: Request, refresh_tmdb: bool = False) -> dict[str, Any]:
    return request.app.state.container.wall_service.sync_wall_state(refresh_tmdb=refresh_tmdb)


@router.get("/media/{tmdb_kind}/{tmdb_id}")
def get_media_detail(tmdb_kind: str, tmdb_id: int, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.get_media_detail(tmdb_id, tmdb_kind)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/subscribe")
def subscribe_media(payload: SubscribeReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.subscribe_media(payload.model_dump())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/subscribe/{tmdb_kind}/{tmdb_id}")
def unsubscribe_media(tmdb_kind: str, tmdb_id: int, request: Request, ignore: bool = False) -> dict[str, Any]:
    return request.app.state.container.wall_service.unsubscribe_media(tmdb_id, tmdb_kind, ignore=ignore)


@router.post("/media/{tmdb_kind}/{tmdb_id}/search-rss")
def search_media_rss(tmdb_kind: str, tmdb_id: int, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    cat_row = c.catalog_repo.get(int(tmdb_id), tmdb_kind)
    sub = c.subs_repo.get(int(tmdb_id), tmdb_kind)
    title = (cat_row or {}).get("title") or (sub or {}).get("title") or ""
    orig = (cat_row or {}).get("original_title") or ""
    res = c.wall_service.search_missing_via_rss(
        int(tmdb_id),
        title,
        original_title=orig,
        force=True,
        tmdb_kind=tmdb_kind,
    )
    return res


@router.post("/download")
def download_release(payload: DownloadReleaseReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.push_single_release(payload.guid_key)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/run")
def run_auto_download(request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.run_auto_download()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/tmdb-search")
def search_tmdb(request: Request, q: str = "") -> list[dict[str, Any]]:
    query = q.strip()
    if not query:
        return []
    tmdb = request.app.state.container.tmdb_resolver.get_tmdb_client()
    if tmdb is None:
        raise HTTPException(status_code=400, detail="未配置 TMDB API Key")
    try:
        return tmdb.search_multi(query)[:12]
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TMDB 查询失败: {exc}") from exc


@router.post("/identify/inspect")
def inspect_identification(payload: InspectIdentReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.inspect_filename(payload.raw_text)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/identify/resolve")
def resolve_identification(payload: ResolveIdentReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.resolve_identification(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/identify/clear-mapping")
def clear_identification_mapping(payload: ClearMappingReq, request: Request) -> dict[str, Any]:
    return request.app.state.container.wall_service.clear_identification_mapping(**payload.model_dump())


@router.post("/identify/{ident_id}/dismiss")
def dismiss_pending(ident_id: int, request: Request) -> dict[str, bool]:
    request.app.state.container.pending_ident_repo.dismiss(ident_id)
    return {"ok": True}


@router.get("/chase-policy")
def get_chase_policy(request: Request) -> dict[str, Any]:
    sr = request.app.state.container.settings_repo
    pol = normalize_chase_policy(sr.get("chase_policy"))
    hotlist_enabled = bool((sr.get("hotlist") or {}).get("enabled", False))
    if hotlist_enabled:
        pol["auto_ep1_tv_donghua"] = False
    return {**pol, "hotlist_enabled": hotlist_enabled}


@router.put("/chase-policy")
def update_chase_policy(payload: ChasePolicyReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    existing = normalize_chase_policy(c.settings_repo.get("chase_policy"))
    hotlist_enabled = bool((c.settings_repo.get("hotlist") or {}).get("enabled", False))
    raw = payload.model_dump()
    if raw.get("auto_ep1_tv_donghua") is None:
        raw["auto_ep1_tv_donghua"] = existing["auto_ep1_tv_donghua"]
    if hotlist_enabled:
        raw["auto_ep1_tv_donghua"] = False
    if raw.get("auto_anime") is None:
        raw["auto_anime"] = existing["auto_anime"]
    pol = normalize_chase_policy(raw)
    c.settings_repo.set("chase_policy", pol)
    updated_subs = 0
    if payload.apply_to_auto_subs:
        tv_f = tag_to_sub_fields(pol["min_tag"], pol["exclude_tags"])
        an_f = tag_to_sub_fields(pol["anime_min_tag"], pol["anime_exclude_tags"])
        for sub in c.subs_repo.list():
            if not str(sub.get("source") or "").startswith("auto_"):
                continue
            cat = sub.get("category") or "tv"
            if cat == "anime":
                plat = "CR" if pol["anime_require_cr"] else ""
                dr_part = "HDR:60FPS" if an_f["target_hfr"] else an_f["target_dr"]
                c.subs_repo.upsert(
                    {
                        **sub,
                        "target_resolution": pol["anime_min_resolution"],
                        "target_dr": an_f["target_dr"],
                        "target_hfr": an_f["target_hfr"],
                        "target_platform": plat,
                        "target_spec_key": f"{(plat + ':') if plat else ''}{pol['anime_min_resolution']}:{dr_part}",
                        "sdr_fallback": pol["sdr_fallback"],
                        "exclude_tags": an_f["exclude_tags"],
                        "allow_dv": an_f["allow_dv"],
                    }
                )
            elif cat in ("tv", "donghua", "variety", "doc"):
                dr_part = "HDR:60FPS" if tv_f["target_hfr"] else tv_f["target_dr"]
                c.subs_repo.upsert(
                    {
                        **sub,
                        "target_resolution": pol["min_resolution"],
                        "target_dr": tv_f["target_dr"],
                        "target_hfr": tv_f["target_hfr"],
                        "target_spec_key": f"{pol['min_resolution']}:{dr_part}",
                        "sdr_fallback": pol["sdr_fallback"],
                        "exclude_tags": tv_f["exclude_tags"],
                        "allow_dv": tv_f["allow_dv"],
                    }
                )
            updated_subs += 1
    try:
        c.wall_service.backfill_unresolved_rss_tmdb(max_api_queries=60)
    except Exception:
        pass
    try:
        c.wall_service.sync_wall_state(refresh_tmdb=False)
    except Exception:
        pass
    return {**pol, "hotlist_enabled": hotlist_enabled, "updated_subs": updated_subs}


@router.get("/hotlist")
def get_hotlist(request: Request) -> dict[str, Any]:
    return request.app.state.container.hotlist_service.get_status_view()


@router.put("/hotlist")
def update_hotlist(payload: HotlistConfigReq, request: Request) -> dict[str, Any]:
    svc = request.app.state.container.hotlist_service
    merged = dict(svc.get_config())
    for k, v in payload.model_dump().items():
        if v is not None:
            merged[k] = v
    return svc.update_config(merged)


@router.post("/hotlist/sync")
async def sync_hotlist_now(request: Request) -> dict[str, Any]:
    c = request.app.state.container
    return await asyncio.to_thread(c.hotlist_service.sync_now, force=True)


@router.get("/low-rating")
def list_low_rating(request: Request) -> dict[str, Any]:
    items = request.app.state.container.wall_service.list_low_rating_alerts()
    return {"count": len(items), "items": items}


@router.post("/low-rating/scan")
async def scan_low_rating_now(request: Request) -> dict[str, Any]:
    c = request.app.state.container
    res = await asyncio.to_thread(c.hotlist_service.check_low_rating_subscriptions, force=True)
    items = c.wall_service.list_low_rating_alerts()
    return {**res, "count": len(items), "items": items}


@router.post("/low-rating/{alert_id}/drop")
async def drop_low_rating(alert_id: int, payload: DropLowRatingReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    try:
        return await asyncio.to_thread(
            c.wall_service.drop_low_rating_alert,
            alert_id,
            delete_cloud=payload.delete_cloud,
            delete_qb=payload.delete_qb,
            delete_qb_files=payload.delete_qb_files,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/low-rating/{alert_id}/keep")
def keep_low_rating(alert_id: int, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.wall_service.keep_low_rating_alert(alert_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/poster/tmdb")
def get_tmdb_poster(path: str, request: Request) -> Response:
    res = request.app.state.container.tmdb_resolver.get_cached_poster(path)
    if not res:
        raise HTTPException(status_code=404, detail="无海报")
    data, ct = res
    return Response(content=data, media_type=ct, headers={"Cache-Control": "public, max-age=86400"})


@router.get("/poster/emby/{emby_series_id}")
def get_emby_poster(emby_series_id: str, request: Request) -> Response:
    emby = request.app.state.container.library_service.get_emby_client()
    if emby is None:
        raise HTTPException(status_code=404, detail="Emby 未配置")
    res = emby.fetch_poster_bytes(emby_series_id)
    if not res:
        raise HTTPException(status_code=404, detail="无海报")
    data, ct = res
    return Response(content=data, media_type=ct, headers={"Cache-Control": "public, max-age=86400"})

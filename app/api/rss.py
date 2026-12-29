"""PT RSS feeds, site favicon cache, and 300s rate-limited polling API."""

import hashlib
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.clients.mteam_search import is_mteam_site
from app.clients.nexusphp_search import CookieExpiredError
from app.clients.rss import RssCooldownError, build_fallback_svg_icon, extract_site_origin, redact_rss_secrets
from app.domain.parser import parse_torrent_title
from app.domain.rss_rule_matcher import validate_rss_rule_patterns

router = APIRouter(prefix="/api/rss", tags=["rss"])


class FeedCreateReq(BaseModel):
    name: str = Field(..., max_length=120)
    url: str = Field(..., max_length=2048)
    enabled: bool = True
    interval_seconds: int = 600
    use_proxy: bool = False
    for_chase: bool = True
    for_backfill: bool | None = None
    site_cookie: str = Field(default="", max_length=8192)


class FeedUpdateReq(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    url: str | None = Field(default=None, max_length=2048)
    enabled: bool | None = None
    interval_seconds: int | None = None
    use_proxy: bool | None = None
    for_chase: bool | None = None
    for_backfill: bool | None = None
    site_cookie: str | None = Field(default=None, max_length=8192)


class FeedTestSearchReq(BaseModel):
    keyword: str = Field(default="1080p", max_length=120)


class RssRuleCreateReq(BaseModel):
    name: str = Field(..., max_length=120)
    enabled: bool = True
    feed_ids: list[int] = []
    must_contain: str = ""
    must_not_contain: str = ""
    use_regex: bool = False
    min_size_gb: float = 0.0
    max_size_gb: float = 0.0
    qb_client: str = ""
    category: str = ""
    save_path: str = ""
    add_paused: bool = False
    skip_existing: bool = True


class RssRuleUpdateReq(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None
    feed_ids: list[int] | None = None
    must_contain: str | None = None
    must_not_contain: str | None = None
    use_regex: bool | None = None
    min_size_gb: float | None = None
    max_size_gb: float | None = None
    qb_client: str | None = None
    category: str | None = None
    save_path: str | None = None
    add_paused: bool | None = None
    skip_existing: bool | None = None


class RssRulePreviewReq(BaseModel):
    id: int | None = None
    feed_ids: list[int] = []
    must_contain: str = ""
    must_not_contain: str = ""
    use_regex: bool = False
    min_size_gb: float = 0.0
    max_size_gb: float = 0.0


class ProxyAllReq(BaseModel):
    enabled: bool


class ParseTestReq(BaseModel):
    raw_title: str = Field(..., max_length=2000)
    rss_category: str = ""
    site_name: str = ""


def _validate_feed_inputs(*, name: str | None = None, url: str | None = None) -> None:
    if name is not None and not name.strip():
        raise HTTPException(status_code=400, detail="站点名称不能为空")
    if url is not None:
        raw_u = url.strip()
        p = urlparse(raw_u)
        if p.scheme.lower() not in ("http", "https") or not p.netloc:
            raise HTTPException(status_code=400, detail="RSS 链接必须是有效的 http(s) 地址")


def _public_feed(f: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in f.items() if k not in ("url", "site_cookie")}
    out["has_cookie"] = bool(str(f.get("site_cookie") or "").strip())
    out["site_type"] = "mteam" if is_mteam_site(f.get("site_origin") or f.get("url") or "") else "nexusphp"
    if out.get("last_error"):
        out["last_error"] = redact_rss_secrets(str(out["last_error"]))
    icon_path = (f.get("icon_path") or "").strip()
    p = Path(icon_path) if icon_path else None
    has_icon = bool(p and p.exists())
    out["has_icon"] = has_icon
    if has_icon and p is not None:
        st = p.stat()
        out["icon_ver"] = f"{int(st.st_mtime)}-{st.st_size}"
    else:
        out["icon_ver"] = hashlib.md5(
            f"{f.get('site_origin', '')}:{f.get('name', '')}".encode("utf-8")
        ).hexdigest()[:10]
    return out


@router.get("/feeds")
def list_feeds(request: Request) -> list[dict[str, Any]]:
    c = request.app.state.container
    rules = c.rss_rules_repo.list()
    counts: dict[int, int] = {}
    for r in rules:
        for fid in r.get("feed_ids") or []:
            counts[int(fid)] = counts.get(int(fid), 0) + 1
    out = []
    for f in c.feeds_repo.list():
        item = _public_feed(f)
        item["rule_count"] = counts.get(int(f["id"]), 0)
        out.append(item)
    return out


@router.post("/feeds")
def create_feed(payload: FeedCreateReq, request: Request) -> dict[str, Any]:
    _validate_feed_inputs(name=payload.name, url=payload.url)
    c = request.app.state.container
    try:
        row = c.feeds_repo.create(
            name=payload.name.strip(),
            url=payload.url.strip(),
            site_origin=extract_site_origin(payload.url),
            enabled=payload.enabled,
            interval_seconds=payload.interval_seconds,
            use_proxy=payload.use_proxy,
            for_chase=payload.for_chase,
            for_backfill=payload.for_backfill,
            site_cookie=payload.site_cookie.strip(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="该 RSS 订阅链接已存在") from exc

    try:
        c.wall_service.ensure_feed_icon(row)
    except Exception:
        pass
    fresh = c.feeds_repo.get(int(row["id"])) or row
    return _public_feed(fresh)


@router.patch("/feeds/{feed_id}")
def update_feed(feed_id: int, payload: FeedUpdateReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    _validate_feed_inputs(name=fields.get("name"), url=fields.get("url"))
    if "name" in fields:
        fields["name"] = fields["name"].strip()
    if "url" in fields:
        fields["url"] = fields["url"].strip()
        fields["site_origin"] = extract_site_origin(fields["url"])
    try:
        updated = c.feeds_repo.update(feed_id, fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="RSS 源不存在")
    return _public_feed(updated)


@router.delete("/feeds/{feed_id}")
def delete_feed(feed_id: int, request: Request) -> dict[str, bool]:
    c = request.app.state.container
    feed = c.feeds_repo.get(feed_id)
    if not feed or not c.feeds_repo.delete(feed_id):
        raise HTTPException(status_code=404, detail="RSS 源不存在")
    icon_path = (feed.get("icon_path") or "").strip()
    if icon_path:
        Path(icon_path).unlink(missing_ok=True)
    icons_dir = getattr(getattr(c.wall_service, "rss_ingest", None), "icons_dir", None)
    if isinstance(icons_dir, Path):
        for p in icons_dir.glob(f"feed_{feed_id}.*"):
            p.unlink(missing_ok=True)
    return {"ok": True}


@router.get("/feeds/{feed_id}/icon")
def get_feed_icon(feed_id: int, request: Request) -> Response:
    c = request.app.state.container
    feed = c.feeds_repo.get(feed_id)
    if not feed:
        raise HTTPException(status_code=404, detail="RSS 源不存在")

    icon_path = (feed.get("icon_path") or "").strip()
    if icon_path and Path(icon_path).exists():
        ext = Path(icon_path).suffix.lower()
        ct = {
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".jpg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
        }.get(ext, "image/x-icon")
        content_bytes = Path(icon_path).read_bytes()
    else:
        ct = "image/svg+xml"
        svg = build_fallback_svg_icon(feed["name"])
        content_bytes = svg if isinstance(svg, bytes) else str(svg).encode("utf-8")

    etag = f'"{hashlib.md5(content_bytes).hexdigest()[:16]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(
        content=content_bytes,
        media_type=ct,
        headers={"Cache-Control": "no-cache", "ETag": etag},
    )


@router.post("/feeds/{feed_id}/refresh-icon")
def refresh_feed_icon(feed_id: int, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    feed = c.feeds_repo.get(feed_id)
    if not feed:
        raise HTTPException(status_code=404, detail="RSS 源不存在")
    c.feeds_repo.update(feed_id, {"icon_path": ""})
    fresh = c.feeds_repo.get(feed_id) or feed
    saved = c.wall_service.ensure_feed_icon(fresh)
    return {"ok": bool(saved), "has_icon": bool(saved)}


@router.post("/feeds/{feed_id}/test-search")
def test_feed_cookie_search(
    feed_id: int,
    request: Request,
    payload: FeedTestSearchReq | None = None,
) -> dict[str, Any]:
    c = request.app.state.container
    feed = c.feeds_repo.get(feed_id)
    if not feed:
        raise HTTPException(status_code=404, detail="RSS 源不存在")
    cookie = str(feed.get("site_cookie") or "").strip()
    origin = (feed.get("site_origin") or extract_site_origin(feed.get("url") or "")).strip()
    mteam = is_mteam_site(origin or feed.get("url") or "")
    if not cookie:
        raise HTTPException(status_code=400, detail="未配置 API Key" if mteam else "未配置 Cookie")
    if not origin and not mteam:
        raise HTTPException(status_code=400, detail="站点地址无效")
    kw = (payload.keyword if payload else "1080p").strip() or "1080p"
    proxy = (c.settings_repo.get("proxy").get("url") or "").strip() if feed.get("use_proxy") else ""
    try:
        if mteam:
            items = c.wall_service.rss_ingest.mteam_search.search(
                origin or feed.get("url") or "",
                kw,
                api_key=cookie,
                feed_id=feed_id,
                feed_url=str(feed.get("url") or ""),
                proxy=proxy or None,
                tmdb_kind="",
                limit=10,
            )
        else:
            items = c.wall_service.rss_ingest.nexusphp_search.search(
                origin,
                kw,
                cookie=cookie,
                feed_id=feed_id,
                feed_url=str(feed.get("url") or ""),
                proxy=proxy or None,
                limit=10,
            )
    except CookieExpiredError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"测试失败: {redact_rss_secrets(str(exc))}") from exc
    live_cnt = sum(1 for it in items if int(getattr(it, "seeders", -1)) != 0)
    return {
        "ok": True,
        "count": len(items),
        "live_count": live_cnt,
        "sample": items[0].title[:80] if items else "",
    }


@router.post("/feeds/{feed_id}/poll")
def poll_single_feed(feed_id: int, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    try:
        return c.wall_service.poll_feed(feed_id, force=True, run_after=True)
    except RssCooldownError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"RSS 抓取失败: {redact_rss_secrets(str(exc))}") from exc


@router.post("/poll-all")
def poll_all_feeds(request: Request) -> dict[str, Any]:
    return request.app.state.container.wall_service.poll_all_feeds(force=True)


@router.post("/proxy-all")
def set_all_feeds_proxy(payload: ProxyAllReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    feeds = c.feeds_repo.list()
    for f in feeds:
        c.feeds_repo.update(int(f["id"]), {"use_proxy": payload.enabled})
    return {"updated": len(feeds), "use_proxy": payload.enabled}


@router.post("/parse-test")
def parse_title_test(payload: ParseTestReq) -> dict[str, Any]:
    parsed = parse_torrent_title(
        payload.raw_title,
        site_name=payload.site_name,
        rss_category=payload.rss_category,
    )
    return parsed.__dict__


@router.get("/rules")
def list_rss_rules(request: Request) -> list[dict[str, Any]]:
    return request.app.state.container.rss_rules_repo.list()


@router.post("/rules")
def create_rss_rule(payload: RssRuleCreateReq, request: Request) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="规则名称不能为空")
    if not payload.feed_ids:
        raise HTTPException(status_code=400, detail="请至少选择一个订阅源")
    if not payload.qb_client.strip():
        raise HTTPException(status_code=400, detail="请选择 qBittorrent 客户端")
    try:
        validate_rss_rule_patterns(payload.must_contain, payload.must_not_contain, use_regex=payload.use_regex)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    c = request.app.state.container
    try:
        rule = c.rss_rules_repo.create(payload.model_dump())
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="规则名称已存在") from exc
    return c.rss_rule_service.sync_rule_baselines(rule)


@router.patch("/rules/{rule_id}")
def update_rss_rule(rule_id: int, payload: RssRuleUpdateReq, request: Request) -> dict[str, Any]:
    c = request.app.state.container
    cur = c.rss_rules_repo.get(rule_id)
    if not cur:
        raise HTTPException(status_code=404, detail="下载规则不存在")
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    if "name" in updates and not str(updates["name"]).strip():
        raise HTTPException(status_code=400, detail="规则名称不能为空")
    if "feed_ids" in updates and not updates["feed_ids"]:
        raise HTTPException(status_code=400, detail="请至少选择一个订阅源")
    if "qb_client" in updates and not str(updates["qb_client"]).strip():
        raise HTTPException(status_code=400, detail="请选择 qBittorrent 客户端")
    merged_mc = str(updates.get("must_contain", cur["must_contain"]))
    merged_mnc = str(updates.get("must_not_contain", cur["must_not_contain"]))
    merged_rx = bool(updates.get("use_regex", cur["use_regex"]))
    try:
        validate_rss_rule_patterns(merged_mc, merged_mnc, use_regex=merged_rx)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        updated = c.rss_rules_repo.update(rule_id, updates)
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="规则名称已存在") from exc
    if not updated:
        raise HTTPException(status_code=404, detail="下载规则不存在")
    return c.rss_rule_service.sync_rule_baselines(updated)


@router.delete("/rules/{rule_id}")
def delete_rss_rule(rule_id: int, request: Request) -> dict[str, bool]:
    if not request.app.state.container.rss_rules_repo.delete(rule_id):
        raise HTTPException(status_code=404, detail="下载规则不存在")
    return {"ok": True}


@router.post("/rules/preview")
def preview_rss_rule(payload: RssRulePreviewReq, request: Request) -> dict[str, Any]:
    try:
        return request.app.state.container.rss_rule_service.preview_rule(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/rules/run")
def run_rss_rules(request: Request, rule_id: int | None = None) -> dict[str, Any]:
    return request.app.state.container.rss_rule_service.run_rules(rule_id=rule_id)


@router.get("/rule-history")
def list_rss_rule_history(
    request: Request,
    rule_id: int | None = None,
    status: str | None = None,
    exhausted_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    with_meta: bool = False,
) -> Any:
    repo = request.app.state.container.rss_rules_repo
    eff_limit = min(max(1, limit), 500)
    eff_offset = max(0, offset)
    rows = repo.list_history(
        rule_id=rule_id,
        status=status,
        exhausted_only=exhausted_only,
        limit=eff_limit,
        offset=eff_offset,
    )
    if not with_meta:
        return rows
    total = repo.count_history(
        rule_id=rule_id,
        status=status,
        exhausted_only=exhausted_only,
    )
    return {
        "items": rows,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "has_more": (eff_offset + len(rows)) < total,
    }


@router.post("/rule-history/{history_id}/retry")
def reset_rss_rule_history_retry(history_id: int, request: Request) -> dict[str, Any]:
    row = request.app.state.container.rss_rules_repo.reset_failed_history(history_id)
    if row is None:
        raise HTTPException(status_code=404, detail="未找到可重试的失败记录")
    return {"ok": True, "item": row}

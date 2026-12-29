"""Strictly read-only Emby API client for .strm library gap inspection and poster proxy."""

import os
import re
import threading
import time
from typing import Any

import httpx

_EMBY_POSTER_SEM = threading.BoundedSemaphore(6)

_RES_FROM_PATH_RE = re.compile(r"(?<![A-Za-z0-9])(4320p|2160p|1080p|1080i|720p|8K|4K)(?![A-Za-z0-9])", re.IGNORECASE)
_HDR_FROM_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:HDR10\+?|HDR[\s._-]?Vivid|HDRVi|HLG|HDR|DoVi|DV\d?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SDR_FROM_PATH_RE = re.compile(r"(?<![A-Za-z0-9])SDR(?![A-Za-z0-9])", re.IGNORECASE)
_HFR_FROM_PATH_RE = re.compile(r"(?<![A-Za-z0-9])(?:60|120)\s*FPS(?![A-Za-z0-9])|(?<![A-Za-z0-9])HFR(?![A-Za-z0-9])", re.IGNORECASE)


def infer_resolution_from_path(path: str) -> str:
    base = os.path.basename(path or "")
    m = _RES_FROM_PATH_RE.search(base)
    if not m:
        return ""
    val = m.group(1).lower()
    if val == "4k":
        return "2160p"
    if val == "4320p":
        return "8k"
    return val


def infer_hdr_hfr_from_path(path: str) -> tuple[bool, bool]:
    base = os.path.basename(path or "")
    return bool(_HDR_FROM_PATH_RE.search(base)), bool(_HFR_FROM_PATH_RE.search(base))


def infer_explicit_sdr_from_path(path: str) -> bool:
    base = os.path.basename(path or "")
    return bool(_SDR_FROM_PATH_RE.search(base)) and not bool(_HDR_FROM_PATH_RE.search(base))


def _merge_stream_specs(ep: dict[str, Any], res: str, is_hdr: bool, is_hfr: bool) -> tuple[str, bool, bool]:
    for s in ep.get("MediaStreams") or []:
        if s.get("Type") != "Video":
            continue
        if not res:
            w = int(s.get("Width") or 0)
            h = int(s.get("Height") or 0)
            if w >= 6000 or h >= 3600:
                res = "8k"
            elif w >= 3200 or h >= 1800:
                res = "2160p"
            elif w >= 1800 or h >= 900:
                res = "1080p"
            elif h >= 650:
                res = "720p"
        vr_text = f"{s.get('VideoRange') or ''} {s.get('VideoRangeType') or ''} {s.get('DisplayTitle') or ''}".upper()
        if any(tok in vr_text for tok in ("HDR", "DOVI", "DOLBY", "HLG")):
            is_hdr = True
        fps = float(s.get("RealFrameRate") or s.get("AverageFrameRate") or 0.0)
        if fps >= 50.0:
            is_hfr = True
        break
    return res, is_hdr, is_hfr


class EmbyClient:
    """Read-only Emby HTTP client (never uses proxy for LAN host)."""

    def __init__(self, url: str, api_key: str, timeout: float = 45.0) -> None:
        self.url = url.strip().rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout

    def _request_json(self, client: httpx.Client, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.url or not self.api_key:
            raise ValueError("未配置 Emby 地址或 API Key")
        query = {"api_key": self.api_key}
        if params:
            query.update(params)
        for attempt in range(3):
            try:
                resp = client.get(f"{self.url}{path}", params=query)
                resp.raise_for_status()
                return resp.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code < 500 or attempt >= 2:
                    raise
                time.sleep(1.0 * (attempt + 1))
            except httpx.TransportError:
                if attempt >= 2:
                    raise
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError("Emby 请求失败")

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.url or not self.api_key:
            raise ValueError("未配置 Emby 地址或 API Key")
        with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=10.0), trust_env=False) as client:
            return self._request_json(client, path, params)

    def ping(self) -> tuple[bool, int, str]:
        start = time.monotonic()
        try:
            info = self._get("/emby/System/Info")
            ms = int((time.monotonic() - start) * 1000)
            return True, ms, info.get("ServerName") or "Emby"
        except Exception as exc:
            return False, 0, str(exc)

    def get_libraries(self) -> list[dict[str, Any]]:
        return self._get("/emby/Library/VirtualFolders")

    def list_series(self) -> list[dict[str, Any]]:
        data = self._get(
            "/emby/Items",
            {
                "IncludeItemTypes": "Series",
                "Recursive": "true",
                "Fields": "ProviderIds,Path,Status,ProductionYear",
            },
        )
        return data.get("Items") or []

    def search_movies(self, query: str = "", *, tmdb_id: int | None = None, limit: int = 25) -> list[dict[str, Any]]:
        """Query local Emby server for Movie items by TMDB ID or search term."""
        params: dict[str, Any] = {
            "IncludeItemTypes": "Movie",
            "Recursive": "true",
            "Fields": "ProviderIds,Path,OriginalTitle,ProductionYear",
            "Limit": str(limit),
        }
        if tmdb_id:
            params["AnyProviderIdEquals"] = f"tmdb.{int(tmdb_id)}"
        elif (query or "").strip():
            params["SearchTerm"] = query.strip()
        else:
            return []
        data = self._get("/emby/Items", params)
        return data.get("Items") or []

    def list_all_episodes_paginated(self, page_size: int = 2000) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        seen_item_ids: set[str] = set()
        seen_ep_keys: set[tuple[str, int, int, str]] = set()
        offset = 0
        declared_total = 0
        with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=10.0), trust_env=False) as client:
            while True:
                data = self._request_json(
                    client,
                    "/emby/Items",
                    {
                        "IncludeItemTypes": "Episode",
                        "Recursive": "true",
                        "Fields": "Path,MediaStreams",
                        "Limit": str(page_size),
                        "StartIndex": str(offset),
                    },
                )
                batch = data.get("Items") or []
                total = int(data.get("TotalRecordCount") or 0)
                if total > 0:
                    if declared_total == 0:
                        declared_total = total
                    elif total < offset:
                        raise RuntimeError(f"Emby 分集总数异常矛盾 (total={total} < offset={offset})")
                if not batch:
                    if declared_total > 0 and offset < declared_total:
                        raise RuntimeError(
                            f"Emby 分集分页提前返回空页 (已获取 {offset}/{declared_total})，拒绝覆盖本地快照"
                        )
                    break

                page_new_items = 0
                for ep in batch:
                    item_id = str(ep.get("Id") or "").strip()
                    series_id = str(ep.get("SeriesId") or "").strip()
                    season = ep.get("ParentIndexNumber")
                    episode = ep.get("IndexNumber")
                    path = ep.get("Path") or ""
                    if item_id:
                        if item_id in seen_item_ids:
                            continue
                        seen_item_ids.add(item_id)
                        page_new_items += 1
                    else:
                        dedup_key = (series_id, int(season) if season is not None else -1, int(episode) if episode is not None else -1, path)
                        if dedup_key in seen_ep_keys:
                            continue
                        seen_ep_keys.add(dedup_key)
                        page_new_items += 1

                    if not series_id or season is None or episode is None:
                        continue
                    res = infer_resolution_from_path(path)
                    is_hdr, is_hfr = infer_hdr_hfr_from_path(path)
                    res, is_hdr, is_hfr = _merge_stream_specs(ep, res, is_hdr, is_hfr)
                    results.append(
                        {
                            "emby_series_id": series_id,
                            "season": int(season),
                            "episode": int(episode),
                            "path": path,
                            "resolution": res,
                            "is_hdr": is_hdr,
                            "is_hfr": is_hfr,
                        }
                    )

                if page_new_items == 0:
                    raise RuntimeError(
                        f"Emby 分集分页返回重复页 (offset={offset}, batch={len(batch)})，拒绝覆盖本地快照"
                    )
                offset += len(batch)
                if declared_total > 0:
                    if offset >= declared_total:
                        break
                    if len(batch) < page_size:
                        raise RuntimeError(
                            f"Emby 分集分页提前截断 (已获取 {offset}/{declared_total})，拒绝覆盖本地快照"
                        )
                elif len(batch) < page_size:
                    break
        return results

    def list_series_episodes(self, emby_series_id: str) -> list[dict[str, Any]]:
        """Query local Emby server for a series' episodes & .strm paths on demand (0 cloud calls)."""
        if not emby_series_id:
            return []
        data = self._get(
            f"/emby/Shows/{emby_series_id}/Episodes",
            {"Fields": "Path,DateCreated,MediaStreams"},
        )
        out: list[dict[str, Any]] = []
        for ep in data.get("Items") or []:
            season = ep.get("ParentIndexNumber")
            episode = ep.get("IndexNumber")
            if season is None or episode is None:
                continue
            path = ep.get("Path") or ""
            res = infer_resolution_from_path(path)
            is_hdr, is_hfr = infer_hdr_hfr_from_path(path)
            res, is_hdr, is_hfr = _merge_stream_specs(ep, res, is_hdr, is_hfr)
            out.append(
                {
                    "emby_series_id": str(emby_series_id),
                    "season": int(season),
                    "episode": int(episode),
                    "path": path,
                    "resolution": res,
                    "is_hdr": is_hdr,
                    "is_hfr": is_hfr,
                }
            )
        return out

    def fetch_poster_bytes(self, emby_series_id: str) -> tuple[bytes, str] | None:
        if not self.url or not self.api_key or not emby_series_id:
            return None
        acquired = _EMBY_POSTER_SEM.acquire(timeout=4.0)
        if not acquired:
            return None
        try:
            with httpx.Client(timeout=5.0, trust_env=False) as client:
                resp = client.get(
                    f"{self.url}/emby/Items/{emby_series_id}/Images/Primary",
                    params={"maxHeight": "340", "quality": "85", "api_key": self.api_key},
                )
                if resp.status_code != 200 or not resp.content:
                    return None
                return resp.content, resp.headers.get("content-type") or "image/jpeg"
        finally:
            _EMBY_POSTER_SEM.release()

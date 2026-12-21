"""M-Team API v2 torrent search and deferred genDlToken download client."""

from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx

from app.clients.nexusphp_search import CookieExpiredError, normalize_cookie_header
from app.clients.rss import RssItem

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MOVIE_CATEGORIES = ["401", "419", "439", "404", "405"]
_TV_CATEGORIES = ["402", "403", "435", "439", "404", "405"]
_RAW_DISC_CATEGORIES = frozenset({"420", "421", "438"})
_CATEGORY_NAMES = {
    "401": "电影",
    "419": "电影",
    "420": "电影",
    "421": "电影",
    "439": "电影",
    "402": "剧集",
    "403": "剧集",
    "435": "剧集",
    "438": "剧集",
    "404": "纪录片",
    "405": "动漫",
}
_STRIP_SUBDOMAINS = ("rss.", "api.", "api2.", "kp.", "pt.", "zp.", "next.", "www.")
_CN_SUB_TEXT_RE = re.compile(r"中字|中文字幕|简繁|简体|繁体|双语|国语|粤语|国配|官字", re.IGNORECASE)
_NO_CN_SUB_RE = re.compile(r"无中字|暂无中字|无中文字幕|无字幕", re.IGNORECASE)

ALLOWED_MTEAM_OFFICIAL_GROUPS: frozenset[str] = frozenset(
    {
        "ADWEB",
        "ADE",
        "HHWEB",
        "HHANCLUB",
        "UBWEB",
        "UBITS",
        "UBTIS",
        "CHDWEB",
        "CHD",
        "CHDBITS",
        "MWEB",
        "MTWEB",
        "MTEAM",
    }
)
_GROUP_TAIL_RE = re.compile(r"-([A-Za-z0-9_@.]+)\s*$")
_VIDEO_EXT_RE = re.compile(r"\.(?:mkv|mp4|ts|avi|mov|m2ts|webm)$", re.IGNORECASE)
_HARD_REJECT_SOURCE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:BDMV|BDISO|DVDISO|DVD9|DVD5|ISO|CAM|TS|TC|HDTV)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_REMUX_RE = re.compile(r"(?<![A-Za-z0-9])REMUX(?![A-Za-z0-9])", re.IGNORECASE)
_WEB_SOURCE_RE = re.compile(r"(?<![A-Za-z0-9])(?:WEB-?DL|WEBRip|WEB)(?![A-Za-z0-9])", re.IGNORECASE)
_BLURAY_RE = re.compile(r"(?<![A-Za-z0-9])(?:Blu-?Ray|BDRip)(?![A-Za-z0-9])", re.IGNORECASE)
_ENCODE_CODEC_RE = re.compile(r"(?<![A-Za-z0-9])(?:x264|x265|BDRip)(?![A-Za-z0-9])", re.IGNORECASE)
_DIY_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])DIY(?![A-Za-z0-9])", re.IGNORECASE)


def _strip_trailing_bracket_sub(name: str) -> str:
    s = (name or "").strip()
    if s.endswith("]") and "[" in s:
        s = s[: s.rfind("[")].strip()
    return _VIDEO_EXT_RE.sub("", s).strip()


def is_allowed_mteam_official_group(name: str) -> bool:
    """Return True if torrent name ends with an allowlisted Chinese PT official group (blocking DIY)."""
    clean = _strip_trailing_bracket_sub(name)
    m = _GROUP_TAIL_RE.search(clean)
    if not m:
        return False
    parts = [re.sub(r"[^A-Za-z0-9]", "", p).upper() for p in m.group(1).split("@")]
    parts = [p for p in parts if p]
    if not parts or "DIY" in parts:
        return False
    return any(p in ALLOWED_MTEAM_OFFICIAL_GROUPS for p in parts)


def is_allowed_mteam_source(name: str, small_descr: str = "", category: str = "") -> bool:
    """Allow WEB, REMUX, and official BluRay x264/x265 MKV encodes; strictly block raw Blu-ray/DVD discs."""
    if str(category or "").strip() in _RAW_DISC_CATEGORIES:
        return False
    clean = _strip_trailing_bracket_sub(name)
    if _HARD_REJECT_SOURCE_RE.search(clean):
        return False
    if _REMUX_RE.search(clean):
        return True
    small_s = (small_descr or "").strip()
    if "原盘" in clean or ("原盘" in small_s and "REMUX" not in small_s.upper()):
        return False
    if _WEB_SOURCE_RE.search(clean):
        return True
    if _BLURAY_RE.search(clean) and _ENCODE_CODEC_RE.search(clean) and not _DIY_TOKEN_RE.search(clean):
        return True
    return False


def extract_mteam_search_teams(feed_url: str) -> list[str]:
    """Inherit teams filter parameter(s) from an M-Team RSS URL (e.g. teams=44 -> ['44'])."""
    raw = (feed_url or "").strip()
    if not raw:
        return []
    out: list[str] = []
    for k, v in parse_qsl(urlsplit(raw).query, keep_blank_values=False):
        if k.lower() in ("teams", "team"):
            for part in str(v).split(","):
                tok = part.strip()
                if tok and tok not in out:
                    out.append(tok)
    return out


def _has_mteam_cn_sub(row: dict[str, Any]) -> bool:
    """Return True if an M-Team search item carries a Chinese subtitle tag or explicit CJK subtitle hint."""
    labels_new = row.get("labelsNew")
    if isinstance(labels_new, list):
        for lb in labels_new:
            s = str(lb or "").strip().lower()
            if s in ("c1", "中字", "中文字幕", "cn", "chs", "cht") or "中字" in s or "国语" in s or "国配" in s:
                return True
    try:
        if int(row.get("labels") or 0) & 4:
            return True
    except (TypeError, ValueError):
        pass
    text = f"{row.get('name') or ''} {row.get('smallDescr') or ''}"
    return bool(_CN_SUB_TEXT_RE.search(text))


class MTeamAuthError(CookieExpiredError):
    """Raised when an M-Team API Key is invalid, rejected, or expired."""


def is_mteam_site(url_or_origin: str) -> bool:
    """Return True if the given URL or origin belongs to an M-Team domain."""
    raw = (url_or_origin or "").strip()
    if not raw:
        return False
    host = (urlsplit(raw if "://" in raw else f"https://{raw}").hostname or "").lower()
    return host == "m-team.cc" or host == "m-team.io" or host.endswith(".m-team.cc") or host.endswith(".m-team.io")


def resolve_mteam_api_origin(url_or_origin: str) -> str:
    """Resolve the M-Team API v2 origin (e.g. https://api.m-team.cc) from a site or RSS URL."""
    raw = (url_or_origin or "").strip()
    if not raw:
        return "https://api.m-team.cc"
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    host = (parts.hostname or "").lower()
    if not host:
        return "https://api.m-team.cc"
    if host.startswith("api."):
        return f"https://{host}"
    base = host
    for pref in _STRIP_SUBDOMAINS:
        if base.startswith(pref):
            base = base[len(pref) :]
            break
    return f"https://api.{base}"


def is_mteam_dl_token_url(url: str) -> bool:
    """Return True when url is a deferred M-Team genDlToken endpoint URL."""
    raw = (url or "").strip().lower()
    return "/api/torrent/gendltoken" in raw


def _format_mteam_date(raw: Any) -> str:
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return ""
    s = str(raw).strip()
    if s.isdigit():
        return _format_mteam_date(int(s))
    return s


def parse_mteam_search_payload(
    payload: Any,
    *,
    api_origin: str,
    feed_id: int = 0,
    limit: int = 50,
    require_cn_sub: bool = False,
    official_groups_only: bool = True,
    exclude_raw_disc: bool = True,
) -> list[RssItem]:
    """Parse M-Team /api/torrent/search JSON payload into RssItem entries with live seeders."""
    if not isinstance(payload, dict):
        raise RuntimeError("M-Team 返回非 JSON 对象")
    code = str(payload.get("code", "")).strip()
    msg = str(payload.get("message") or "").strip()
    if code != "0":
        low_msg = msg.lower()
        if code in ("401", "403", "1001", "1002", "1003") or any(
            k in low_msg for k in ("key", "token", "auth", "unauth", "login", "登录", "密钥", "权限")
        ):
            raise MTeamAuthError("M-Team API Key 无效或已过期")
        raise RuntimeError(f"M-Team 搜索失败: {msg or f'code={code}'}")

    data = payload.get("data")
    rows = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    if not isinstance(rows, list):
        return []

    origin = api_origin.rstrip("/")
    items: list[RssItem] = []
    seen_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        tid = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if not tid or not name or tid in seen_ids:
            continue
        small = str(row.get("smallDescr") or "").strip()
        cat_code = str(row.get("category") or "").strip()
        if official_groups_only and not is_allowed_mteam_official_group(name):
            continue
        if exclude_raw_disc and not is_allowed_mteam_source(name, small, cat_code):
            continue
        if _NO_CN_SUB_RE.search(f"{name} {small}"):
            continue
        if require_cn_sub and not official_groups_only and not _has_mteam_cn_sub(row):
            continue
        seen_ids.add(tid)

        full_title = f"{name}[{small}]" if (small and small.lower() not in name.lower()) else name
        cat_label = _CATEGORY_NAMES.get(cat_code, cat_code)
        try:
            size_bytes = int(row.get("size") or 0)
        except (TypeError, ValueError):
            size_bytes = 0

        status = row.get("status") if isinstance(row.get("status"), dict) else {}
        try:
            seeders = int(status.get("seeders") if status.get("seeders") is not None else 0)
        except (TypeError, ValueError):
            seeders = 0

        pub_date = _format_mteam_date(row.get("createdDate"))
        # Deferred download URL without embedding API Key in DB
        download_url = f"{origin}/api/torrent/genDlToken?id={tid}"
        guid_key = hashlib.sha1(f"{feed_id}:mteam:{tid}".encode("utf-8")).hexdigest()
        items.append(
            RssItem(
                guid_key=guid_key,
                title=full_title,
                category=cat_label,
                pub_date=pub_date,
                download_url=download_url,
                enclosure_bytes=size_bytes,
                seeders=seeders,
            )
        )
        if len(items) >= max(1, int(limit)):
            break
    return items


def resolve_mteam_download_url(
    gen_token_url: str,
    *,
    api_key: str,
    proxy: str | None = None,
    timeout: float = 20.0,
) -> str:
    """Exchange a deferred M-Team genDlToken?id=... URL for a temporary direct .torrent URL."""
    clean_key = normalize_cookie_header(api_key)
    if not clean_key:
        raise MTeamAuthError("未配置 M-Team API Key")
    parts = urlsplit(gen_token_url)
    tid = (parse_qs(parts.query).get("id") or [""])[0].strip()
    if not tid:
        raise ValueError("M-Team 下载链接缺少种子 ID")
    endpoint = f"{parts.scheme}://{parts.netloc}{parts.path}"
    headers = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": _DESKTOP_UA,
        "x-api-key": clean_key,
    }
    payload: Any = None
    for attempt in range(3):
        with httpx.Client(timeout=timeout, follow_redirects=True, proxy=proxy or None, trust_env=False) as client:
            resp = client.post(endpoint, params={"id": tid}, headers=headers)
            if resp.status_code in (401, 403):
                raise MTeamAuthError("M-Team API Key 无效或已过期")
            if resp.status_code == 429 and attempt < 2:
                time.sleep(2.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            payload = resp.json()
        if isinstance(payload, dict) and str(payload.get("code", "")) == "0":
            break
        msg = str(payload.get("message") or "") if isinstance(payload, dict) else ""
        low_msg = msg.lower()
        if any(k in low_msg for k in ("key", "token", "auth", "unauth", "login", "登录", "密钥")):
            raise MTeamAuthError("M-Team API Key 无效或已过期")
        if attempt < 2 and any(k in low_msg for k in ("頻繁", "频繁", "too many", "rate", "limit")):
            time.sleep(2.0 * (attempt + 1))
            continue
        raise RuntimeError(f"M-Team 获取下载链接失败: {msg or '未知错误'}")
    if not isinstance(payload, dict) or str(payload.get("code", "")) != "0":
        msg = str(payload.get("message") or "") if isinstance(payload, dict) else ""
        raise RuntimeError(f"M-Team 获取下载链接失败: {msg or '未知错误'}")
    dl_url = str(payload.get("data") or "").strip()
    if not dl_url.lower().startswith(("http://", "https://")):
        raise RuntimeError("M-Team 返回的下载链接无效")
    return dl_url


class MTeamSearchClient:
    """Search M-Team API v2 using per-feed x-api-key."""

    def search(
        self,
        site_origin: str,
        keyword: str,
        *,
        api_key: str,
        feed_id: int = 0,
        feed_url: str = "",
        proxy: str | None = None,
        tmdb_kind: str = "tv",
        limit: int = 50,
        timeout: float = 20.0,
    ) -> list[RssItem]:
        clean_key = normalize_cookie_header(api_key)
        if not clean_key:
            raise MTeamAuthError("未配置 M-Team API Key")
        kw = (keyword or "").strip()
        if not kw:
            return []
        api_origin = resolve_mteam_api_origin(site_origin)
        url = f"{api_origin}/api/torrent/search"
        if tmdb_kind == "movie":
            categories = list(_MOVIE_CATEGORIES)
        elif tmdb_kind == "tv":
            categories = list(_TV_CATEGORIES)
        else:
            categories = []

        body: dict[str, Any] = {
            "keyword": kw,
            "categories": categories,
            "pageNumber": 1,
            "pageSize": min(100, max(50, int(limit))),
            "visible": 1,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": _DESKTOP_UA,
            "x-api-key": clean_key,
            "Referer": f"{site_origin.rstrip('/')}/browse",
        }
        with httpx.Client(timeout=timeout, follow_redirects=True, proxy=proxy or None, trust_env=False) as client:
            resp = client.post(url, json=body, headers=headers)
            if resp.status_code in (401, 403):
                raise MTeamAuthError("M-Team API Key 无效或已过期")
            resp.raise_for_status()
            payload = resp.json()
        return parse_mteam_search_payload(
            payload,
            api_origin=api_origin,
            feed_id=feed_id,
            limit=limit,
            official_groups_only=True,
            exclude_raw_disc=True,
        )

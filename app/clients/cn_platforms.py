"""Lightweight pure-HTTP hotlist client for Chinese streaming platforms (Tencent Video, iQIYI, Youku)."""

from __future__ import annotations

import json
import logging
import re
import ssl
import time
from typing import Any

import httpx

from app.clients.douban import normalize_roman_numerals

logger = logging.getLogger(__name__)

CN_PLATFORMS: tuple[tuple[str, str, bool], ...] = (
    ("tencent", "腾讯视频", True),
    ("iqiyi", "爱奇艺", True),
    ("youku", "优酷", True),
)
VALID_PLATFORM_IDS: tuple[str, ...] = tuple(pid for pid, _, _ in CN_PLATFORMS)
DEFAULT_PLATFORM_IDS: list[str] = [pid for pid, _, default_en in CN_PLATFORMS if default_en]
PLATFORM_LABELS: dict[str, str] = {pid: lbl for pid, lbl, _ in CN_PLATFORMS}

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_TENCENT_RANK_URL = (
    "https://pbaccess.video.qq.com/"
    "trpc.tencentvideohotlistdata.hotlistdata.DoSearchHotListHttp/getSearchHotListHttp"
)
_IQIYI_RANK_URL = "https://pcw-api.iqiyi.com/strategy/pcw/data/topReboBlock"
_YOUKU_TV_URL = "https://www.youku.com/ku/webtv"
_YOUKU_ANIME_URL = "https://www.youku.com/ku/webcomic"

_DROP_META_RE = re.compile(
    r"广告|预告|敬请期待|预约|先导|片花|花絮|策划|看点|解说|速看|混剪|盘点|发布会|晚会|演唱会|短剧|微短剧|短片"
)
_DROP_TITLE_RE = re.compile(
    r"(?:剧场版|电影版|大电影|网络电影|动态漫(?:画)?|漫动画|轻动画|有声漫画|广播剧|沙雕动画"
    r"|合集|总集篇|特别篇|番外(?:篇)?|先导片|精编版?|纯享版?|加更版?|速看版|解说版|花絮|纪录片之)"
    r"|Story\s*[:：]",
    re.IGNORECASE,
)
_BRACKET_DUB_RE = re.compile(
    r"\s*[\[\(（【]\s*(?:日语|国语|粤语|英语|韩语|泰语|普通话|中文|原声|双语|中配|日配|粤配|英配|译制|无修|4K|超清|高清|TV|动画|剧)(?:版|配音|配音版)?\s*[\]\)）】]\s*$",
    re.IGNORECASE,
)
_TRAILING_DUB_RE = re.compile(
    r"(?:[\s·\-_:：]+(?:普通话|日语|国语|粤语|英语|原声|中配|日配|粤配)(?:版|配音|配音版)?|(?:中配版|日配版|粤配版|国语版|粤语版|日语版|普通话版|原声版))\s*$",
    re.IGNORECASE,
)
_NIANFAN_RE = re.compile(r"\s*年番(?:\s*[一二三四五六七八九十\d]+)?\s*$")
_YOUKU_INIT_ASSIGN_RE = re.compile(r"window\.__INITIAL_DATA__\s*=\s*")
_JS_UNDEFINED_RE = re.compile(r"(?<=[:\[,])\s*undefined\b")
_YOUKU_RANK_BADGE_RE = re.compile(r"热度榜[·・]?TOP\s*(\d+)")


def should_drop_platform_item(
    title: str,
    *,
    mark: str = "",
    lb_text: str = "",
    meta: str = "",
) -> bool:
    """Return True if a platform entry is an ad, trailer, movie, dynamic comic, or compilation."""
    t = (title or "").strip()
    if not t:
        return True
    for aux in (mark, lb_text, meta):
        if aux and _DROP_META_RE.search(str(aux)):
            return True
    return bool(_DROP_TITLE_RE.search(t))


def clean_platform_title(title: str) -> tuple[str, bool]:
    """Normalize Roman numerals, strip dub/edition suffixes, and detect/strip 年番."""
    cleaned = normalize_roman_numerals((title or "").strip())
    if not cleaned:
        return "", False

    while cleaned:
        nxt = _BRACKET_DUB_RE.sub("", cleaned).strip()
        nxt = _TRAILING_DUB_RE.sub("", nxt).strip()
        if nxt == cleaned:
            break
        cleaned = nxt

    is_nianfan = False
    if _NIANFAN_RE.search(cleaned):
        stripped = _NIANFAN_RE.sub("", cleaned).strip()
        if len(stripped) >= 2:
            cleaned = stripped
            is_nianfan = True

    return cleaned, is_nianfan


def parse_tencent_hotlist_payload(payload: dict[str, Any], *, is_animation: bool) -> list[dict[str, Any]]:
    """Parse Tencent Video getSearchHotListHttp JSON payload into normalized platform items."""
    if not isinstance(payload, dict):
        return []
    root = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    results = root.get("Results") if isinstance(root, dict) else None
    if not isinstance(results, list) or not results:
        return []
    first = results[0] if isinstance(results[0], dict) else {}
    list_info = (first.get("Result") or {}).get("ListInfo") if isinstance(first.get("Result"), dict) else None
    if not isinstance(list_info, list):
        return []

    channel = "tx_anime" if is_animation else "tx_tv"
    list_label = "腾讯动漫" if is_animation else "腾讯剧集"
    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(list_info, start=1):
        if not isinstance(raw, dict):
            continue
        raw_title = str(raw.get("Query") or "").strip()
        if should_drop_platform_item(raw_title):
            continue
        cleaned, is_nianfan = clean_platform_title(raw_title)
        if not cleaned:
            continue
        try:
            heat = int(raw.get("HotLevel") or 0)
        except (TypeError, ValueError):
            heat = 0
        if is_animation:
            admit_single = idx <= 10 and heat >= 18_000
            in_pool = idx <= 15 and heat >= 12_000
        else:
            admit_single = idx <= 8 and heat >= 30_000
            in_pool = idx <= 15 and heat >= 14_000
        out.append(
            {
                "platform": "tencent",
                "channel": channel,
                "list_label": list_label,
                "title": cleaned,
                "raw_title": raw_title,
                "rank": idx,
                "heat": heat,
                "platform_score": 0.0,
                "is_animation": is_animation,
                "is_nianfan": is_nianfan,
                "is_updating": False,
                "admit_single": admit_single,
                "in_resonance_pool": in_pool,
            }
        )
    return out


def parse_iqiyi_hotlist_payload(payload: dict[str, Any], *, is_animation: bool) -> list[dict[str, Any]]:
    """Parse iQIYI topReboBlock JSON payload into normalized platform items."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    fmt = data.get("formatData") if isinstance(data.get("formatData"), dict) else {}
    raw_list = fmt.get("list")
    if not isinstance(raw_list, list):
        return []

    channel = "iqiyi_anime" if is_animation else "iqiyi_tv"
    list_label = "爱奇艺动漫" if is_animation else "爱奇艺剧集"
    out: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_list, start=1):
        if not isinstance(raw, dict):
            continue
        if raw.get("isSeries") is False:
            continue
        raw_title = str(raw.get("name") or "").strip()
        meta = str(raw.get("meta") or "").strip()
        if should_drop_platform_item(raw_title, meta=meta):
            continue
        cleaned, is_nianfan = clean_platform_title(raw_title)
        if not cleaned:
            continue
        try:
            heat = int(raw.get("hotIndex") or 0)
        except (TypeError, ValueError):
            heat = 0
        try:
            p_score = round(float(raw.get("score") or 0.0), 1)
        except (TypeError, ValueError):
            p_score = 0.0
        if is_animation:
            admit_single = idx <= 5 and heat >= 3_400
            in_pool = idx <= 15 and heat >= 2_500
        else:
            admit_single = idx <= 6 and heat >= 5_600
            in_pool = idx <= 15 and heat >= 3_400
        out.append(
            {
                "platform": "iqiyi",
                "channel": channel,
                "list_label": list_label,
                "title": cleaned,
                "raw_title": raw_title,
                "rank": idx,
                "heat": heat,
                "platform_score": p_score,
                "is_animation": is_animation,
                "is_nianfan": is_nianfan,
                "is_updating": "更新至" in meta,
                "admit_single": admit_single,
                "in_resonance_pool": in_pool,
            }
        )
    return out


def _extract_youku_initial_data(html: str) -> dict[str, Any] | None:
    """Safely extract window.__INITIAL_DATA__ JSON object via raw_decode."""
    m = _YOUKU_INIT_ASSIGN_RE.search(html or "")
    if not m:
        return None
    start = m.end()
    end = html.find("</script>", start)
    chunk = html[start:end] if end != -1 else html[start:]
    brace = chunk.find("{")
    if brace < 0:
        return None
    raw_js = _JS_UNDEFINED_RE.sub("null", chunk[brace:])
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw_js)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def parse_youku_ssr_html(html: str, *, is_animation: bool) -> list[dict[str, Any]]:
    """Parse Youku SSR __INITIAL_DATA__ for official rank-badged and hero premiere items."""
    data = _extract_youku_initial_data(html)
    if not data:
        return []

    channel = "youku_anime" if is_animation else "youku_tv"
    list_label = "优酷动漫" if is_animation else "优酷剧集"
    by_title: dict[str, dict[str, Any]] = {}

    show_comp_idx = 0
    for mod in data.get("moduleList") or []:
        if not isinstance(mod, dict):
            continue
        for comp in mod.get("components") or []:
            if not isinstance(comp, dict):
                continue
            item_list = comp.get("itemList") or []
            if not isinstance(item_list, list) or not item_list:
                continue
            has_show_item = False
            show_slot_idx = 0
            for x in item_list:
                if not isinstance(x, dict):
                    continue
                if x.get("action_type") != "JUMP_TO_SHOW":
                    continue
                has_show_item = True
                raw_title = str(x.get("title") or "").strip()
                mark_obj = x.get("mark") if isinstance(x.get("mark"), dict) else {}
                mark_text = str(mark_obj.get("text") or "").strip()
                lb_raw = x.get("lbTexts")
                if isinstance(lb_raw, list):
                    lb_text = " ".join(str(part).strip() for part in lb_raw if part)
                else:
                    lb_text = str(lb_raw or "").strip()
                if should_drop_platform_item(raw_title, mark=mark_text, lb_text=lb_text):
                    continue
                show_slot_idx += 1

                reason_obj = x.get("reason") if isinstance(x.get("reason"), dict) else {}
                reason_txt_obj = reason_obj.get("text") if isinstance(reason_obj.get("text"), dict) else {}
                reason_title = str(reason_txt_obj.get("title") or "").strip()

                badge_rank: int | None = None
                m_rank = _YOUKU_RANK_BADGE_RE.search(reason_title)
                if m_rank:
                    rn = int(m_rank.group(1))
                    if 1 <= rn <= 10:
                        badge_rank = rn

                is_hero_hot = (
                    show_comp_idx == 0
                    and show_slot_idx <= 6
                    and reason_title in ("新上线", "首播", "热播", "有更新")
                    and bool(lb_text)
                )
                if badge_rank is None and not is_hero_hot:
                    continue

                cleaned, is_nianfan = clean_platform_title(raw_title)
                if not cleaned:
                    continue

                eff_rank = badge_rank if badge_rank is not None else show_slot_idx
                admit_single = (badge_rank is not None and badge_rank <= 5) or (
                    show_comp_idx == 0
                    and show_slot_idx <= 3
                    and reason_title in ("新上线", "首播", "热播")
                    and bool(lb_text)
                )
                is_updating = ("更新至" in lb_text) or (reason_title == "有更新")
                cand = {
                    "platform": "youku",
                    "channel": channel,
                    "list_label": list_label,
                    "title": cleaned,
                    "raw_title": raw_title,
                    "rank": eff_rank,
                    "heat": 0,
                    "platform_score": 0.0,
                    "is_animation": is_animation,
                    "is_nianfan": is_nianfan,
                    "is_updating": is_updating,
                    "admit_single": admit_single,
                    "in_resonance_pool": True,
                }
                prev = by_title.get(cleaned)
                if prev is None:
                    by_title[cleaned] = cand
                else:
                    if cand["admit_single"] and not prev["admit_single"]:
                        prev["admit_single"] = True
                    if cand["rank"] < prev["rank"]:
                        prev["rank"] = cand["rank"]
                    if cand["is_updating"]:
                        prev["is_updating"] = True
                    if cand["is_nianfan"]:
                        prev["is_nianfan"] = True
            if has_show_item:
                show_comp_idx += 1

    return sorted(by_title.values(), key=lambda item: (not item["admit_single"], item["rank"]))


class CnPlatformsClient:
    """Direct-first pure-HTTP client for Tencent Video, iQIYI, and Youku hotlists."""

    def __init__(self, proxy: str = "", timeout: float = 12.0) -> None:
        self.proxy = (proxy or "").strip()
        self.timeout = timeout

    def _get_response(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        referer: str = "",
    ) -> httpx.Response:
        headers = {"User-Agent": _DESKTOP_UA}
        if referer:
            headers["Referer"] = referer
        attempts: list[str | None] = [None, None]
        if self.proxy:
            attempts.append(self.proxy)
        last_exc: Exception | None = None
        for idx, px in enumerate(attempts):
            kwargs: dict[str, Any] = {
                "timeout": self.timeout,
                "trust_env": False,
                "follow_redirects": True,
            }
            if px:
                kwargs["proxy"] = px
            try:
                with httpx.Client(**kwargs) as client:
                    resp = client.get(url, params=params, headers=headers)
                    resp.raise_for_status()
                    return resp
            except (httpx.TransportError, ssl.SSLError) as exc:
                last_exc = exc
                if idx == 0:
                    time.sleep(0.5)
                continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"请求失败: {url}")

    def fetch_tencent(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        succeeded = 0
        for ch_id, is_anim in (("2", False), ("3", True)):
            try:
                resp = self._get_response(
                    _TENCENT_RANK_URL,
                    params={"ChannelID": ch_id, "PageSize": 20, "PageNum": 0, "SceneID": 2},
                    referer="https://v.qq.com/",
                )
                items.extend(parse_tencent_hotlist_payload(resp.json(), is_animation=is_anim))
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning("腾讯视频单频道抓取失败 (ch=%s): %s", ch_id, exc)
        if succeeded == 0 and last_exc is not None:
            raise last_exc
        return items

    def fetch_iqiyi(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        succeeded = 0
        for cid, is_anim in (("2", False), ("4", True)):
            try:
                resp = self._get_response(
                    _IQIYI_RANK_URL,
                    params={"cid": cid, "dim": "hour", "type": "realTime", "len": "20", "pageNumber": "1"},
                    referer="https://www.iqiyi.com/ranks1/",
                )
                items.extend(parse_iqiyi_hotlist_payload(resp.json(), is_animation=is_anim))
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning("爱奇艺单频道抓取失败 (cid=%s): %s", cid, exc)
        if succeeded == 0 and last_exc is not None:
            raise last_exc
        return items

    def fetch_youku(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        last_exc: Exception | None = None
        succeeded = 0
        for url, is_anim in ((_YOUKU_TV_URL, False), (_YOUKU_ANIME_URL, True)):
            try:
                resp = self._get_response(url, referer="https://www.youku.com/")
                items.extend(parse_youku_ssr_html(resp.text, is_animation=is_anim))
                succeeded += 1
            except Exception as exc:
                last_exc = exc
                logger.warning("优酷单频道抓取失败 (%s): %s", url, exc)
        if succeeded == 0 and last_exc is not None:
            raise last_exc
        return items

    def fetch_platform_items(self, platform_id: str) -> list[dict[str, Any]]:
        pid = (platform_id or "").strip().lower()
        if pid == "tencent":
            return self.fetch_tencent()
        if pid == "iqiyi":
            return self.fetch_iqiyi()
        if pid == "youku":
            return self.fetch_youku()
        raise ValueError(f"不支持的视频平台: {platform_id}")

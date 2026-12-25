"""Lightweight Douban mobile Rexxar hotlist client and title/metadata parser."""

from __future__ import annotations

import re
import ssl
import time
from typing import Any

import httpx

DOUBAN_COLLECTIONS: tuple[tuple[str, str, bool], ...] = (
    ("tv_domestic", "国产剧", True),
    ("tv_chinese_best_weekly", "华语口碑", True),
    ("tv_korean", "韩剧", True),
    ("tv_global_best_weekly", "全球口碑", True),
    ("tv_japanese", "日剧", True),
    ("tv_american", "英美剧", True),
    ("tv_animation", "动画", True),
    ("show_domestic", "国内综艺", False),
    ("show_foreign", "国外综艺", False),
)

VALID_COLLECTION_IDS: tuple[str, ...] = tuple(cid for cid, _, _ in DOUBAN_COLLECTIONS)
DEFAULT_HOTLIST_IDS: list[str] = [cid for cid, _, default_en in DOUBAN_COLLECTIONS if default_en]
COLLECTION_LABELS: dict[str, str] = {cid: lbl for cid, lbl, _ in DOUBAN_COLLECTIONS}
WEEKLY_BEST_COLLECTIONS: frozenset[str] = frozenset({"tv_chinese_best_weekly", "tv_global_best_weekly"})
VARIETY_COLLECTIONS: frozenset[str] = frozenset({"show_domestic", "show_foreign"})

COUNTRY_NAME_TO_ISO: dict[str, str] = {
    "中国大陆": "CN",
    "中国": "CN",
    "中国香港": "HK",
    "香港": "HK",
    "中国台湾": "TW",
    "台湾": "TW",
    "韩国": "KR",
    "日本": "JP",
    "美国": "US",
    "英国": "GB",
    "法国": "FR",
    "德国": "DE",
    "泰国": "TH",
    "加拿大": "CA",
    "西班牙": "ES",
    "澳大利亚": "AU",
    "意大利": "IT",
}

_CN_DIGIT_MAP: dict[str, int] = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_EXPLICIT_SEASON_CN_RE = re.compile(
    r"^(?P<base>.+?)\s*第\s*(?P<num>[一二两三四五六七八九十\d]+)\s*[季部]\s*$",
    re.IGNORECASE,
)
_EXPLICIT_SEASON_EN_RE = re.compile(
    r"^(?P<base>.+?)\s*(?:(?:Season|Series|Part)\s*(?P<en>\d{1,2})|(?<![A-Za-z])S(?P<snum>\d{1,2})|시즌\s*(?P<kr>\d{1,2}))\s*$",
    re.IGNORECASE,
)
_TRAILING_CJK_SEASON_RE = re.compile(r"^(?P<alt>.*[\u4e00-\u9fff])\s*(?P<num>[2-9])\s*$")
_FINAL_SEASON_RE = re.compile(r"^(?P<base>.+?)\s*(?:最终季|完结季|完结篇|最终章)\s*$")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_REGION_TAG_RE = re.compile(r"\s*[\(（]\s*(?:港|台|中|大陆|中国大陆|中国香港|中国台湾|日|韩|美|英|原名|豆瓣|剧版|动画版)\s*[\)）]\s*$")
_ROMAN_NUMERAL_TABLE = str.maketrans(
    {
        "\u2160": "1",
        "\u2161": "2",
        "\u2162": "3",
        "\u2163": "4",
        "\u2164": "5",
        "\u2165": "6",
        "\u2166": "7",
        "\u2167": "8",
        "\u2168": "9",
        "\u2169": "10",
        "\u2170": "1",
        "\u2171": "2",
        "\u2172": "3",
        "\u2173": "4",
        "\u2174": "5",
        "\u2175": "6",
        "\u2176": "7",
        "\u2177": "8",
        "\u2178": "9",
        "\u2179": "10",
    }
)


def normalize_roman_numerals(text: str) -> str:
    """Convert Unicode Roman numerals (Ⅰ..Ⅹ, ⅰ..ⅹ) to ASCII digits."""
    return (text or "").translate(_ROMAN_NUMERAL_TABLE)


def _parse_cn_or_int(token: str) -> int | None:
    s = (token or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if 1 <= val <= 99 else None
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = _CN_DIGIT_MAP.get(parts[0], 1) if parts[0] else 1
        ones = _CN_DIGIT_MAP.get(parts[1], 0) if parts[1] else 0
        val = tens * 10 + ones
        return val if 1 <= val <= 99 else None
    val = _CN_DIGIT_MAP.get(s)
    return val if val and val >= 1 else None


def clean_douban_alias(text: str) -> str:
    """Strip region suffixes like '(港)' or '(台)' from Douban aka titles."""
    cleaned = (text or "").strip()
    while cleaned:
        nxt = _REGION_TAG_RE.sub("", cleaned).strip()
        if nxt == cleaned:
            break
        cleaned = nxt
    return cleaned


def split_season_from_title(title: str) -> dict[str, Any]:
    """Extract base series title and season number from Douban/platform Chinese/foreign titles."""
    raw = normalize_roman_numerals((title or "").strip())
    if not raw:
        return {"base_title": "", "season": None, "alt_base": "", "alt_season": None}

    m_cn = _EXPLICIT_SEASON_CN_RE.match(raw)
    if m_cn:
        base = re.sub(r"[\s:：\-–—·]+$", "", m_cn.group("base")).strip()
        s_num = _parse_cn_or_int(m_cn.group("num"))
        if base and s_num is not None:
            return {"base_title": base, "season": s_num, "alt_base": "", "alt_season": None}

    m_en = _EXPLICIT_SEASON_EN_RE.match(raw)
    if m_en:
        base = re.sub(r"[\s:：\-–—·]+$", "", m_en.group("base")).strip()
        num_str = m_en.group("en") or m_en.group("snum") or m_en.group("kr") or ""
        if base and num_str.isdigit() and 1 <= int(num_str) <= 99:
            return {"base_title": base, "season": int(num_str), "alt_base": "", "alt_season": None}

    m_final = _FINAL_SEASON_RE.match(raw)
    if m_final:
        base = re.sub(r"[\s:：\-–—·]+$", "", m_final.group("base")).strip()
        if len(base) >= 2:
            return {"base_title": base, "season": 2, "alt_base": "", "alt_season": None}

    m_cjk_num = _TRAILING_CJK_SEASON_RE.match(raw)
    if m_cjk_num:
        alt = m_cjk_num.group("alt").strip()
        if len(alt) >= 2:
            return {
                "base_title": raw,
                "season": None,
                "alt_base": alt,
                "alt_season": int(m_cjk_num.group("num")),
            }

    return {"base_title": raw, "season": None, "alt_base": "", "alt_season": None}


def _extract_countries_from_text(text: str) -> list[str]:
    out: list[str] = []
    if not text:
        return out
    for name, iso in COUNTRY_NAME_TO_ISO.items():
        if name in text and iso not in out:
            out.append(iso)
    return out


def parse_douban_collection_item(
    raw: dict[str, Any],
    *,
    rank: int,
    collection_id: str,
) -> dict[str, Any] | None:
    """Parse one Douban Rexxar subject_collection item into a normalized dict."""
    if not isinstance(raw, dict):
        return None
    did = str(raw.get("id") or "").strip()
    title = str(raw.get("title") or "").strip()
    if not did or not title:
        return None
    if str(raw.get("type") or "").strip().lower() == "movie":
        return None

    subtitle = str(raw.get("card_subtitle") or "").strip()
    raw_yr = str(raw.get("year") or "").strip()
    year: int | None = int(raw_yr[:4]) if raw_yr[:4].isdigit() else None
    if year is None and subtitle:
        m_yr = _YEAR_RE.search(subtitle)
        if m_yr:
            year = int(m_yr.group(1))

    rating_obj = raw.get("rating") if isinstance(raw.get("rating"), dict) else {}
    try:
        rating_val = float(rating_obj.get("value") or 0.0)
    except (TypeError, ValueError):
        rating_val = 0.0
    try:
        rating_cnt = int(rating_obj.get("count") or 0)
    except (TypeError, ValueError):
        rating_cnt = 0
    if rating_val <= 0 or rating_cnt <= 0:
        rating_val = 0.0

    parts = [p.strip() for p in subtitle.split("/") if p.strip()]
    region_seg = parts[1] if len(parts) >= 2 else subtitle
    genre_seg = parts[2] if len(parts) >= 3 else subtitle
    countries_iso = _extract_countries_from_text(region_seg)
    if not countries_iso:
        countries_iso = _extract_countries_from_text(subtitle)

    is_animation = collection_id == "tv_animation" or ("动画" in genre_seg)
    is_doc = "纪录片" in genre_seg
    has_variety_tag = ("真人秀" in genre_seg) or ("脱口秀" in genre_seg)
    is_variety = (collection_id in VARIETY_COLLECTIONS) or (
        has_variety_tag and not is_animation and not is_doc and ("剧情" not in genre_seg)
    )
    is_short = ("短剧" in genre_seg) or (("短片" in genre_seg) and not is_animation and not is_doc)

    return {
        "douban_id": did,
        "title": title,
        "original_title": str(raw.get("original_title") or "").strip(),
        "year": year,
        "rating": round(rating_val, 1) if rating_val > 0 else 0.0,
        "rating_count": rating_cnt,
        "rank": int(rank),
        "collection_id": collection_id,
        "list_label": COLLECTION_LABELS.get(collection_id, collection_id),
        "card_subtitle": subtitle,
        "countries_iso": countries_iso,
        "is_animation": is_animation,
        "is_variety": is_variety,
        "is_doc": is_doc,
        "is_short": is_short,
    }


class DoubanClient:
    """Read-only Douban mobile Rexxar client (direct-first, optional proxy fallback)."""

    BASE_URL = "https://m.douban.com/rexxar/api/v2"
    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.48"
        ),
        "Referer": "https://m.douban.com/tv/",
        "Accept": "application/json, text/plain, */*",
    }

    def __init__(self, proxy: str = "", timeout: float = 12.0) -> None:
        self.proxy = (proxy or "").strip()
        self.timeout = float(timeout)

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        url = f"{self.BASE_URL}{path}"
        kw: dict[str, Any] = {
            "timeout": self.timeout,
            "headers": self.HEADERS,
            "trust_env": False,
            "follow_redirects": True,
        }
        attempts: list[str | None] = [None, None]
        if self.proxy:
            attempts.append(self.proxy)
        resp: httpx.Response | None = None
        last_exc: Exception | None = None
        for idx, px in enumerate(attempts):
            try:
                client_kw = {**kw, "proxy": px} if px else kw
                with httpx.Client(**client_kw) as client:
                    resp = client.get(url, params=params)
                break
            except (httpx.TransportError, ssl.SSLError) as exc:
                last_exc = exc
                if idx == 0:
                    time.sleep(0.5)
                continue
        if resp is None:
            assert last_exc is not None
            raise last_exc

        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
        if collection_id not in COLLECTION_LABELS:
            raise ValueError(f"不支持的豆瓣榜单: {collection_id}")
        limit = max(1, min(int(count), 50))
        data = self._get_json(
            f"/subject_collection/{collection_id}/items",
            params={"start": 0, "count": limit},
        )
        raw_items = (data or {}).get("subject_collection_items") or []
        parsed: list[dict[str, Any]] = []
        for idx, raw in enumerate(raw_items, start=1):
            item = parse_douban_collection_item(raw, rank=idx, collection_id=collection_id)
            if item is not None:
                parsed.append(item)
        return parsed

    def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
        did = str(douban_id or "").strip()
        if not did:
            return None
        data = self._get_json(f"/tv/{did}")
        if not data:
            return None
        raw_yr = str(data.get("year") or "").strip()
        year = int(raw_yr[:4]) if raw_yr[:4].isdigit() else None
        raw_countries = data.get("countries") or []
        countries_iso: list[str] = []
        for cname in raw_countries:
            for iso in _extract_countries_from_text(str(cname or "")):
                if iso not in countries_iso:
                    countries_iso.append(iso)
        aka_clean: list[str] = []
        for a in data.get("aka") or []:
            ca = clean_douban_alias(str(a or ""))
            if ca and ca not in aka_clean:
                aka_clean.append(ca)
        rating_obj = data.get("rating") if isinstance(data.get("rating"), dict) else {}
        try:
            rating_val = float(rating_obj.get("value") or 0.0)
        except (TypeError, ValueError):
            rating_val = 0.0
        try:
            rating_cnt = int(rating_obj.get("count") or 0)
        except (TypeError, ValueError):
            rating_cnt = 0
        if rating_val <= 0 or rating_cnt <= 0:
            rating_val = 0.0
        return {
            "douban_id": did,
            "title": str(data.get("title") or "").strip(),
            "original_title": str(data.get("original_title") or "").strip(),
            "aka": aka_clean,
            "year": year,
            "countries_iso": countries_iso,
            "rating": round(rating_val, 1) if rating_val > 0 else 0.0,
            "rating_count": rating_cnt,
        }

    def search_tv_rating(self, title: str, *, year: int | None = None) -> dict[str, Any] | None:
        """Search Douban mobile weixin endpoint for an exact TV title match and return its current rating."""
        q = (title or "").strip()
        if not q:
            return None
        data = self._get_json("/search/weixin", params={"q": q, "type": "tv"})
        items = (data or {}).get("items") or []
        if not isinstance(items, list):
            return None

        def _norm_basic(s: str) -> str:
            return re.sub(r"[\s·：:、，！？\-—_()（）\[\]【】《》“”'\"]+", "", (s or "").lower())

        q_sp = split_season_from_title(q)
        q_norms = {n for n in (_norm_basic(q), _norm_basic(q_sp["base_title"]), _norm_basic(q_sp["alt_base"])) if n}
        if not q_norms:
            return None

        best: tuple[int, dict[str, Any]] | None = None
        for row in items[:10]:
            if not isinstance(row, dict) or row.get("layout") != "subject":
                continue
            target_type = str(row.get("target_type") or "").strip().lower()
            if target_type and target_type != "tv":
                continue
            tgt = row.get("target") if isinstance(row.get("target"), dict) else {}
            did = str(tgt.get("id") or "").strip()
            t_title = str(tgt.get("title") or "").strip()
            if not did or not t_title:
                continue
            t_sp = split_season_from_title(t_title)
            t_norms = {n for n in (_norm_basic(t_title), _norm_basic(t_sp["base_title"]), _norm_basic(t_sp["alt_base"])) if n}
            if not (q_norms & t_norms):
                continue

            raw_yr = str(tgt.get("year") or "").strip()
            cand_yr: int | None = int(raw_yr[:4]) if raw_yr[:4].isdigit() else None
            if cand_yr is None:
                m_yr = _YEAR_RE.search(str(tgt.get("card_subtitle") or ""))
                if m_yr:
                    cand_yr = int(m_yr.group(1))
            if year is not None and cand_yr is not None and abs(cand_yr - int(year)) > 1:
                continue

            r_obj = tgt.get("rating") if isinstance(tgt.get("rating"), dict) else {}
            try:
                r_val = float(r_obj.get("value") or 0.0)
            except (TypeError, ValueError):
                r_val = 0.0
            try:
                r_cnt = int(r_obj.get("count") or 0)
            except (TypeError, ValueError):
                r_cnt = 0
            if r_val <= 0 or r_cnt <= 0:
                r_val = 0.0

            score = (10 if _norm_basic(t_title) == _norm_basic(q) else 5) + (3 if (year and cand_yr == int(year)) else 0)
            cand = {
                "douban_id": did,
                "title": t_title,
                "year": cand_yr,
                "rating": round(r_val, 1) if r_val > 0 else 0.0,
                "rating_count": r_cnt,
            }
            if best is None or score > best[0]:
                best = (score, cand)
        return best[1] if best else None

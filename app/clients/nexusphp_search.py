"""Pure-stdlib NexusPHP torrents.php HTML search client with Cookie auth and live seeder extraction."""

from __future__ import annotations

import hashlib
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

import httpx

from app.clients.rss import RssItem

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DETAILS_ID_RE = re.compile(r"details\.php\?(?:[^\"'#]*&)?id=(\d+)", re.IGNORECASE)
_RSS_TEAM_PARAM_RE = re.compile(r"^tea(?:m)?(\d+)$", re.IGNORECASE)
_RSS_TAG_PARAM_RE = re.compile(r"^tag(\d+)$", re.IGNORECASE)
_CAT_HREF_RE = re.compile(r"cat(?:%5B%5D|\[\])?=(\d{3})", re.IGNORECASE)
_CAT_ID_LABELS = {
    "401": "电影",
    "402": "剧集",
    "403": "综艺",
    "404": "纪录片",
    "405": "动漫",
    "406": "MV",
    "407": "体育",
}
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(TB|TiB|GB|GiB|MB|MiB|KB|KiB)\s*$", re.IGNORECASE)
_INT_RE = re.compile(r"^\s*(\d[\d,]*)\s*$")
_DATETIME_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\b")

_SIZE_UNITS: dict[str, int] = {
    "kb": 1024,
    "kib": 1024,
    "mb": 1024**2,
    "mib": 1024**2,
    "gb": 1024**3,
    "gib": 1024**3,
    "tb": 1024**4,
    "tib": 1024**4,
}

_TAG_BADGE_CLASS_TOKENS = {"tag", "tags", "label", "badge", "torrent-tag", "pro_free", "pro_2up", "pro_50pctdown"}
_PROMO_WORDS = {
    "免费",
    "2x",
    "2xfree",
    "2x免费",
    "50%",
    "30%",
    "free",
    "vip",
    "官方",
    "官种",
    "中字",
    "国语",
    "粤语",
    "禁转",
    "限转",
    "首发",
    "热门",
    "置顶",
    "新",
    "h&r",
    "hr",
    "diy",
    "hdr",
    "hdr10",
    "hdr10+",
    "dv",
    "dovi",
    "完结",
    "分集",
    "合集",
    "零魔",
    "零魔力",
    "剩余",
}


class CookieExpiredError(RuntimeError):
    """Raised when a PT site rejects or redirects the configured Cookie to a login page."""


def normalize_cookie_header(raw: str) -> str:
    """Strip accidental leading 'Cookie:' prefix and CR/LF newlines from pasted cookies."""
    c = (raw or "").strip()
    if c.lower().startswith("cookie:"):
        c = c[7:].strip()
    return c.replace("\r", "").replace("\n", "").strip()


def _parse_size_bytes(text: str) -> int:
    clean = re.sub(r"\s+", " ", (text or "").strip())
    m = _SIZE_RE.match(clean)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    return int(val * _SIZE_UNITS.get(unit, 1))


def _clean_subtitle(parts: list[str], main_title: str) -> str:
    kept: list[str] = []
    for raw in parts:
        seg = re.sub(r"\s+", " ", raw).strip()
        if not seg:
            continue
        low = seg.lower().strip("[]()【】")
        if low in _PROMO_WORDS:
            continue
        if re.fullmatch(r"(?:剩余[:：]?\s*)?\d+\s*(?:天|时|小时|分|分钟|日|d|h|m)(?:\s*\d+\s*(?:时|分|h|m))?", low):
            continue
        kept.append(seg)
    sub = re.sub(r"\s+", " ", " ".join(kept)).strip(" -|/")
    if not sub or len(sub) < 2:
        return ""
    if sub.lower() in main_title.lower():
        return ""
    return sub


class _NexusPhpTorrentsParser(HTMLParser):
    """Parse standard NexusPHP <table class='torrents'> markup using stdlib html.parser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found_torrents_table = False
        self.rows: list[dict[str, Any]] = []

        self._in_torrents_table = False
        self._table_depth = 0
        self._in_outer_tr = False
        self._in_outer_td = False
        self._outer_td_idx = -1
        self._cur_row: dict[str, Any] | None = None
        self._cur_cell_texts: list[str] = []
        self._cur_cell_is_colhead = False

        # Anchor / badge tracking inside a torrent row
        self._in_details_a = False
        self._details_a_texts: list[str] = []
        self._details_a_title = ""
        self._details_a_tid = ""
        self._seen_details_in_row = False
        self._title_outer_td_idx = -1
        self._in_title_td_depth = 0
        self._skip_badge_depth = 0

        self._in_seeders_a = False
        self._seeders_a_texts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = {c.lower() for c in attr_map.get("class", "").split() if c}

        if t == "table":
            if not self._in_torrents_table:
                if "torrents" in cls_tokens:
                    self._in_torrents_table = True
                    self.found_torrents_table = True
                    self._table_depth = 1
                return
            self._table_depth += 1
            return

        if not self._in_torrents_table:
            return

        if self._table_depth == 1:
            if t == "tr":
                self._in_outer_tr = True
                self._outer_td_idx = -1
                self._seen_details_in_row = False
                self._title_outer_td_idx = -1
                self._cur_row = {
                    "is_header": False,
                    "tid": "",
                    "main_title": "",
                    "subtitle_parts": [],
                    "download_href": "",
                    "category": "",
                    "pub_date": "",
                    "seeders": -1,
                    "cells": [],
                }
                return
            if t in ("td", "th") and self._in_outer_tr and self._cur_row is not None:
                self._in_outer_td = True
                self._outer_td_idx += 1
                self._cur_cell_texts = []
                self._cur_cell_is_colhead = t == "th" or "colhead" in cls_tokens
                if self._cur_cell_is_colhead:
                    self._cur_row["is_header"] = True
                return

        if not self._in_outer_tr or self._cur_row is None:
            return

        if t == "br":
            if self._in_outer_td and self._table_depth == 1:
                self._cur_cell_texts.append(" ")
                if self._seen_details_in_row and self._outer_td_idx == self._title_outer_td_idx:
                    self._cur_row["subtitle_parts"].append(" ")
            elif self._seen_details_in_row and self._in_title_td_depth > 0:
                self._cur_row["subtitle_parts"].append(" ")
            return

        # Track nested td where details.php link lives so subtitle text after it is captured cleanly
        if t == "td" and self._table_depth >= 2 and self._in_title_td_depth > 0:
            self._in_title_td_depth += 1
            return

        if t in ("span", "div", "font", "b", "strong") and (
            self._in_title_td_depth > 0
            or (self._seen_details_in_row and self._outer_td_idx == self._title_outer_td_idx)
        ):
            if self._skip_badge_depth > 0 or bool(cls_tokens & _TAG_BADGE_CLASS_TOKENS):
                self._skip_badge_depth += 1
            elif t == "span" and not self._cur_row["pub_date"]:
                title_val = attr_map.get("title", "").strip()
                m_dt = _DATETIME_RE.search(title_val)
                if m_dt:
                    self._cur_row["pub_date"] = m_dt.group(1)
            return

        if t == "span" and self._table_depth == 1 and not self._cur_row["pub_date"]:
            title_val = attr_map.get("title", "").strip()
            m_dt = _DATETIME_RE.search(title_val)
            if m_dt:
                self._cur_row["pub_date"] = m_dt.group(1)

        if t == "img" and self._outer_td_idx == 0 and not self._cur_row["category"]:
            cat = (attr_map.get("title") or attr_map.get("alt") or "").strip()
            if cat:
                self._cur_row["category"] = cat

        if t == "a":
            href = attr_map.get("href", "").strip()
            low_href = href.lower()
            if "#seeders" in low_href or "seeders" in low_href.split("#")[-1:]:
                self._in_seeders_a = True
                self._seeders_a_texts = []
                return
            if "download.php" in low_href and not self._cur_row["download_href"]:
                self._cur_row["download_href"] = href
                return
            m_det = _DETAILS_ID_RE.search(href)
            if m_det and "#seeders" not in low_href and "#leechers" not in low_href and "#startcomments" not in low_href:
                if not self._cur_row["tid"]:
                    self._in_details_a = True
                    self._details_a_texts = []
                    self._details_a_title = attr_map.get("title", "").strip()
                    self._details_a_tid = m_det.group(1)
                    self._title_outer_td_idx = self._outer_td_idx
                    if self._table_depth >= 2 and self._in_title_td_depth == 0:
                        self._in_title_td_depth = 1
                return
            if self._outer_td_idx == 0 and not self._cur_row["category"]:
                a_title = attr_map.get("title", "").strip()
                if a_title:
                    self._cur_row["category"] = a_title

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self._in_torrents_table:
            return

        if t == "a":
            if self._in_details_a and self._cur_row is not None:
                self._in_details_a = False
                inner = re.sub(r"\s+", " ", "".join(self._details_a_texts)).strip()
                # Prefer full title attr when present (NexusPHP truncates visible <b> text with "...")
                chosen = self._details_a_title if len(self._details_a_title) >= len(inner.rstrip(".")) else inner
                chosen = chosen or inner or self._details_a_title
                if chosen:
                    self._cur_row["tid"] = self._details_a_tid
                    self._cur_row["main_title"] = chosen
                    self._seen_details_in_row = True
            if self._in_seeders_a and self._cur_row is not None:
                self._in_seeders_a = False
                txt = "".join(self._seeders_a_texts).strip()
                m_int = _INT_RE.match(txt)
                if m_int:
                    self._cur_row["seeders"] = int(m_int.group(1).replace(",", ""))
            return

        if t in ("span", "div", "font", "b", "strong") and self._skip_badge_depth > 0:
            self._skip_badge_depth -= 1
            return

        if t == "td" and self._table_depth >= 2 and self._in_title_td_depth > 0:
            self._in_title_td_depth -= 1
            if self._in_title_td_depth == 0:
                self._skip_badge_depth = 0
            return

        if t in ("td", "th") and self._table_depth == 1 and self._in_outer_td:
            self._in_outer_td = False
            self._skip_badge_depth = 0
            if self._cur_row is not None:
                cell_str = re.sub(r"\s+", " ", "".join(self._cur_cell_texts)).strip()
                self._cur_row["cells"].append(cell_str)
                if not self._cur_row["pub_date"]:
                    m_dt = _DATETIME_RE.search(cell_str)
                    if m_dt:
                        self._cur_row["pub_date"] = m_dt.group(1)
            return

        if t == "tr" and self._table_depth == 1 and self._in_outer_tr:
            self._in_outer_tr = False
            self._in_title_td_depth = 0
            self._skip_badge_depth = 0
            if self._cur_row is not None:
                if not self._cur_row["is_header"] and self._cur_row["tid"] and self._cur_row["main_title"]:
                    self.rows.append(self._cur_row)
                self._cur_row = None
            return

        if t == "table":
            self._table_depth -= 1
            if self._table_depth <= 0:
                self._in_torrents_table = False
                self._table_depth = 0

    def handle_data(self, data: str) -> None:
        if not self._in_torrents_table or not self._in_outer_tr or self._cur_row is None:
            return
        if self._in_details_a:
            self._details_a_texts.append(data)
            return
        if self._in_seeders_a:
            self._seeders_a_texts.append(data)
        if self._table_depth == 1 and self._in_outer_td:
            self._cur_cell_texts.append(data)
            if self._seen_details_in_row and self._outer_td_idx == self._title_outer_td_idx and self._skip_badge_depth == 0:
                self._cur_row["subtitle_parts"].append(data)
            return
        if self._seen_details_in_row and self._in_title_td_depth == 1 and self._skip_badge_depth == 0:
            self._cur_row["subtitle_parts"].append(data)


class _HhanTorrentsParser(HTMLParser):
    """Parse Tailwind-based HHanClub torrents.php <div class='... torrent-table-sub-info'> rows."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found_rows_container = False
        self.rows: list[dict[str, Any]] = []
        self._row_depth = 0
        self._cur_row: dict[str, Any] | None = None
        self._in_title_a = False
        self._title_parts: list[str] = []
        self._in_small_depth = 0
        self._small_parts: list[str] = []
        self._in_size_depth = 0
        self._size_parts: list[str] = []
        self._in_added_depth = 0
        self._added_parts: list[str] = []
        self._in_seeders_depth = 0
        self._seeders_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_tokens = {c.lower() for c in attr_map.get("class", "").split() if c}

        if t == "div":
            if self._row_depth == 0:
                if "torrent-table-sub-info" in cls_tokens:
                    self.found_rows_container = True
                    self._row_depth = 1
                    self._cur_row = {
                        "tid": "",
                        "main_title": "",
                        "subtitle": "",
                        "download_href": "",
                        "category": "",
                        "pub_date": "",
                        "size_bytes": 0,
                        "seeders": -1,
                    }
                return
            self._row_depth += 1
            if self._in_small_depth > 0:
                self._in_small_depth += 1
            elif "torrent-info-text-small_name" in cls_tokens:
                self._in_small_depth = 1
                self._small_parts = []
            if self._in_size_depth > 0:
                self._in_size_depth += 1
            elif "torrent-info-text-size" in cls_tokens:
                self._in_size_depth = 1
                self._size_parts = []
            if self._in_added_depth > 0:
                self._in_added_depth += 1
            elif "torrent-info-text-added" in cls_tokens:
                self._in_added_depth = 1
                self._added_parts = []
            if self._in_seeders_depth > 0:
                self._in_seeders_depth += 1
            elif "torrent-info-text-seeders" in cls_tokens:
                self._in_seeders_depth = 1
                self._seeders_parts = []
            return

        if self._row_depth == 0 or self._cur_row is None:
            return

        if t == "span" and self._in_added_depth > 0 and not self._cur_row["pub_date"]:
            m_dt = _DATETIME_RE.search(attr_map.get("title", "").strip())
            if m_dt:
                self._cur_row["pub_date"] = m_dt.group(1)
            return

        if t == "a":
            href = attr_map.get("href", "").strip()
            low_href = href.lower()
            if "download.php" in low_href and not self._cur_row["download_href"]:
                self._cur_row["download_href"] = href
                return
            if not self._cur_row["category"]:
                m_cat = _CAT_HREF_RE.search(href)
                if m_cat:
                    self._cur_row["category"] = _CAT_ID_LABELS.get(m_cat.group(1), m_cat.group(1))
                    return
            if "torrent-info-text-name" in cls_tokens and not self._cur_row["tid"]:
                m_det = _DETAILS_ID_RE.search(href)
                if m_det:
                    self._cur_row["tid"] = m_det.group(1)
                    self._in_title_a = True
                    self._title_parts = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._row_depth == 0 or self._cur_row is None:
            return
        if t == "a" and self._in_title_a:
            self._in_title_a = False
            self._cur_row["main_title"] = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
            return
        if t == "div":
            if self._in_small_depth > 0:
                self._in_small_depth -= 1
                if self._in_small_depth == 0:
                    self._cur_row["subtitle"] = re.sub(r"\s+", " ", "".join(self._small_parts)).strip()
            if self._in_size_depth > 0:
                self._in_size_depth -= 1
                if self._in_size_depth == 0:
                    self._cur_row["size_bytes"] = _parse_size_bytes("".join(self._size_parts))
            if self._in_added_depth > 0:
                self._in_added_depth -= 1
                if self._in_added_depth == 0 and not self._cur_row["pub_date"]:
                    m_dt = _DATETIME_RE.search("".join(self._added_parts))
                    if m_dt:
                        self._cur_row["pub_date"] = m_dt.group(1)
            if self._in_seeders_depth > 0:
                self._in_seeders_depth -= 1
                if self._in_seeders_depth == 0:
                    m_int = _INT_RE.match("".join(self._seeders_parts).strip())
                    if m_int:
                        self._cur_row["seeders"] = int(m_int.group(1).replace(",", ""))
            self._row_depth -= 1
            if self._row_depth == 0:
                if self._cur_row["tid"] and self._cur_row["main_title"]:
                    self.rows.append(self._cur_row)
                self._cur_row = None

    def handle_data(self, data: str) -> None:
        if self._row_depth == 0 or self._cur_row is None:
            return
        if self._in_title_a:
            self._title_parts.append(data)
        if self._in_small_depth > 0:
            self._small_parts.append(data)
        if self._in_size_depth > 0:
            self._size_parts.append(data)
        if self._in_added_depth > 0:
            self._added_parts.append(data)
        if self._in_seeders_depth > 0:
            self._seeders_parts.append(data)


def parse_nexusphp_torrents_html(
    html_text: str,
    *,
    site_origin: str,
    feed_id: int = 0,
    limit: int = 50,
) -> list[RssItem]:
    """Parse NexusPHP torrents.php HTML (classic table or HHanClub Tailwind rows) into RssItem entries."""
    body = html_text or ""
    low = body[:8192].lower()
    if any(m in low for m in ("cf-challenge", "just a moment...", "attention required! | cloudflare")):
        raise RuntimeError("站点触发人机验证")

    parser = _NexusPhpTorrentsParser()
    parser.feed(body)
    parser.close()

    origin = site_origin.rstrip("/")
    if not parser.found_torrents_table:
        if "torrent-table-sub-info" in body or "torrent-info-text-name" in body:
            hhan = _HhanTorrentsParser()
            hhan.feed(body)
            hhan.close()
            if hhan.found_rows_container:
                items: list[RssItem] = []
                seen_tids: set[str] = set()
                for row in hhan.rows:
                    tid = str(row["tid"]).strip()
                    if not tid or tid in seen_tids:
                        continue
                    seen_tids.add(tid)
                    main_title = str(row["main_title"]).strip()
                    subtitle = str(row["subtitle"]).strip()
                    if subtitle and subtitle.lower() in main_title.lower():
                        subtitle = ""
                    full_title = f"{main_title}[{subtitle}]" if subtitle else main_title
                    dl_href = str(row["download_href"] or "").strip()
                    download_url = urljoin(f"{origin}/", dl_href) if dl_href else f"{origin}/download.php?id={tid}"
                    guid_key = hashlib.sha1(f"{feed_id}:nexusphp:{tid}".encode("utf-8")).hexdigest()
                    items.append(
                        RssItem(
                            guid_key=guid_key,
                            title=full_title,
                            category=str(row.get("category") or "").strip(),
                            pub_date=str(row.get("pub_date") or "").strip(),
                            download_url=download_url,
                            enclosure_bytes=int(row.get("size_bytes") or 0),
                            seeders=int(row.get("seeders", -1)),
                        )
                    )
                    if len(items) >= max(1, int(limit)):
                        break
                return items
        full_low = body.lower()
        if any(m in full_low for m in ("takelogin.php", "action=\"login.php\"", "action='login.php'", "name=\"password\"")):
            raise CookieExpiredError("站点 Cookie 已失效，请重新填写")
        return []
    items: list[RssItem] = []
    seen_tids: set[str] = set()
    for row in parser.rows:
        tid = str(row["tid"]).strip()
        if not tid or tid in seen_tids:
            continue
        seen_tids.add(tid)

        main_title = str(row["main_title"]).strip()
        subtitle = _clean_subtitle(row["subtitle_parts"], main_title)
        full_title = f"{main_title}[{subtitle}]" if subtitle else main_title

        dl_href = str(row["download_href"] or "").strip()
        if dl_href:
            download_url = urljoin(f"{origin}/", dl_href)
        else:
            download_url = f"{origin}/download.php?id={tid}"

        cells: list[str] = row["cells"]
        size_bytes = 0
        size_idx = -1
        for idx, cell in enumerate(cells):
            if idx < 2:
                continue
            sb = _parse_size_bytes(cell)
            if sb > 0:
                size_bytes = sb
                size_idx = idx
                break

        seeders = int(row.get("seeders", -1))
        if seeders < 0 and size_idx >= 0 and (size_idx + 1) < len(cells):
            m_s = _INT_RE.match(cells[size_idx + 1])
            if m_s:
                seeders = int(m_s.group(1).replace(",", ""))

        category = str(row.get("category") or "").strip()
        if not category and cells:
            category = cells[0][:40]

        guid_key = hashlib.sha1(f"{feed_id}:nexusphp:{tid}".encode("utf-8")).hexdigest()
        items.append(
            RssItem(
                guid_key=guid_key,
                title=full_title,
                category=category,
                pub_date=str(row.get("pub_date") or "").strip(),
                download_url=download_url,
                enclosure_bytes=size_bytes,
                seeders=seeders,
            )
        )
        if len(items) >= max(1, int(limit)):
            break
    return items


def extract_nexusphp_search_filters(feed_url: str, *, site_origin: str = "") -> list[tuple[str, str]]:
    """Inherit team/tag filter parameters from a NexusPHP RSS URL (tea20=1 -> team20=1, tag3=1 -> tag3=1).

    For HHanClub (when site_origin is provided), translates team filters to team[]=<N> and defaults
    unscoped feeds to team[]=1 (HHWEB) so backfill only pulls official releases.
    """
    raw = (feed_url or "").strip()
    is_hhan = "hhanclub." in (site_origin or "").lower()
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    has_team = False
    if raw:
        for k, v in parse_qsl(urlsplit(raw).query, keep_blank_values=False):
            if str(v).strip() not in ("1", "true", "True"):
                continue
            m_team = _RSS_TEAM_PARAM_RE.match(k)
            if m_team:
                has_team = True
                pair = ("team[]", m_team.group(1)) if is_hhan else (f"team{m_team.group(1)}", "1")
                if pair not in seen:
                    seen.add(pair)
                    out.append(pair)
                continue
            m_tag = _RSS_TAG_PARAM_RE.match(k)
            if m_tag:
                pair = (f"tag{m_tag.group(1)}", "1")
                if pair not in seen:
                    seen.add(pair)
                    out.append(pair)
    if is_hhan and not has_team:
        out.append(("team[]", "1"))
    return out


class NexusPhpSearchClient:
    """Search NexusPHP torrents.php pages using a per-feed site Cookie."""

    @staticmethod
    def build_search_url(
        site_origin: str,
        keyword: str,
        *,
        incldead: int = 0,
        extra_params: list[tuple[str, str]] | None = None,
    ) -> str:
        origin = (site_origin or "").strip().rstrip("/")
        kw = (keyword or "").strip()
        if not origin or not kw:
            return ""
        extra_qs = f"&{urlencode(extra_params)}" if extra_params else ""
        return (
            f"{origin}/torrents.php?incldead={int(incldead)}&spstate=0"
            f"{extra_qs}&search={quote(kw)}&search_area=0&search_mode=0"
        )

    def search(
        self,
        site_origin: str,
        keyword: str,
        *,
        cookie: str,
        feed_id: int = 0,
        feed_url: str = "",
        proxy: str | None = None,
        limit: int = 50,
        timeout: float = 20.0,
    ) -> list[RssItem]:
        clean_cookie = normalize_cookie_header(cookie)
        if not clean_cookie:
            raise ValueError("未配置站点 Cookie")
        extra_params = extract_nexusphp_search_filters(feed_url, site_origin=site_origin)
        url = self.build_search_url(site_origin, keyword, extra_params=extra_params)
        if not url:
            return []
        origin = site_origin.strip().rstrip("/")
        headers = {
            "User-Agent": _DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": f"{origin}/torrents.php",
            "Cookie": clean_cookie,
        }
        with httpx.Client(timeout=timeout, follow_redirects=True, proxy=proxy or None, trust_env=False) as client:
            resp = client.get(url, headers=headers)
            final_path = (urlsplit(str(resp.url)).path or "").lower()
            if "login.php" in final_path or resp.status_code in (401, 403):
                if resp.status_code == 403 and any(
                    m in (resp.text[:4096] or "").lower() for m in ("cf-challenge", "just a moment", "cloudflare")
                ):
                    raise RuntimeError("站点触发人机验证")
                raise CookieExpiredError("站点 Cookie 已失效，请重新填写")
            resp.raise_for_status()
            html_text = resp.text
        return parse_nexusphp_torrents_html(html_text, site_origin=origin, feed_id=feed_id, limit=limit)

"""PT RSS feed fetcher, XML parser, 300s rate protection, and site favicon helper."""

import hashlib
import html
import re
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlsplit, urlunsplit

import httpx

MIN_RSS_INTERVAL_SECONDS = 300
MAX_RSS_BYTES = 8 * 1024 * 1024
_MAX_COND_CACHE_ENTRIES = 64
_ICON_LINK_RE = re.compile(
    r'<link[^>]+rel=["\'](?:shortcut\s+)?icon["\'][^>]*href=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_SECRET_QS_RE = re.compile(r"([?&](?:passkey|rsskey|sign|token|api_key|key|uid)=)[^&\s\"']+", re.IGNORECASE)


def redact_rss_secrets(text: str) -> str:
    """Mask PT passkeys, RSS keys, and auth tokens inside error strings or URLs."""
    return _SECRET_QS_RE.sub(r"\1***", text or "")


def build_nexusphp_search_url(feed_url: str, keyword: str) -> str | None:
    """Return NexusPHP torrentrss.php URL with &search=keyword appended, or None if unsupported."""
    kw = (keyword or "").strip()
    raw = (feed_url or "").strip()
    if not kw or not raw or "torrentrss.php" not in raw.lower():
        return None
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return None
    qs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "search"]
    has_rows = any(k.lower() == "rows" for k, _ in qs)
    if not has_rows:
        qs.append(("rows", "50"))
    qs.append(("search", kw))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), ""))


@dataclass
class RssItem:
    """Normalized RSS feed entry."""

    guid_key: str
    title: str
    category: str
    pub_date: str
    download_url: str
    enclosure_bytes: int
    seeders: int = -1


def extract_site_origin(url: str) -> str:
    """Extract scheme + netloc from RSS URL (normalizing rss.* subdomains where obvious)."""
    parsed = urlparse((url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return ""
    host = parsed.netloc
    if host.startswith("rss.") and host.count(".") >= 2:
        host = host[4:]
    return f"{parsed.scheme}://{host}"


def parse_rss_xml(xml_bytes: bytes, feed_id: int = 0) -> list[RssItem]:
    """Parse PT RSS XML into normalized RssItem objects."""
    root = ET.fromstring(xml_bytes)
    items: list[RssItem] = []
    for node in root.findall(".//item"):
        title = (node.findtext("title") or "").strip()
        if not title:
            continue
        category = (node.findtext("category") or "").strip()
        pub_date = (node.findtext("pubDate") or "").strip()
        guid = (node.findtext("guid") or "").strip()
        link = (node.findtext("link") or "").strip()
        enc = node.find("enclosure")
        enc_url = (enc.attrib.get("url") or "").strip() if enc is not None else ""
        enc_len_raw = (enc.attrib.get("length") or "0").strip() if enc is not None else "0"
        try:
            enc_bytes = int(enc_len_raw)
        except ValueError:
            enc_bytes = 0

        download_url = enc_url or link
        raw_id = guid or download_url or title
        digest = hashlib.sha1(f"{feed_id}:{raw_id}".encode("utf-8")).hexdigest()
        items.append(
            RssItem(
                guid_key=digest,
                title=title,
                category=category,
                pub_date=pub_date,
                download_url=download_url,
                enclosure_bytes=enc_bytes,
            )
        )
    return items


def build_fallback_svg_icon(name: str) -> bytes:
    """Generate a crisp monogram SVG icon when a PT site blocks favicon scraping."""
    raw_ch = ((name or "?").strip()[:1] or "?").upper()
    ch = html.escape(raw_ch, quote=True)
    palette = ("#2563eb", "#7c3aed", "#059669", "#d97706", "#0891b2", "#4f46e5", "#db2777")
    color = palette[sum(ord(c) for c in (name or "PT")) % len(palette)]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<rect width="64" height="64" rx="14" fill="{color}"/>'
        f'<text x="32" y="42" text-anchor="middle" font-family="system-ui,sans-serif" '
        f'font-size="30" font-weight="700" fill="#ffffff">{ch}</text></svg>'
    )
    return svg.encode("utf-8")


def _looks_like_image(content: bytes, content_type: str) -> str | None:
    ct = (content_type or "").lower()
    if len(content) < 32 or len(content) > 512_000:
        return None
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if content.startswith(b"\x00\x00\x01\x00") or content.startswith(b"\x00\x00\x02\x00"):
        return ".ico"
    if content.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if content.startswith(b"GIF8"):
        return ".gif"
    if b"<svg" in content[:200].lower():
        return ".svg"
    if "image/" in ct and b"<html" not in content[:200].lower():
        if "png" in ct:
            return ".png"
        if "svg" in ct:
            return ".svg"
        if "jpeg" in ct or "jpg" in ct:
            return ".jpg"
        return ".ico"
    return None


class RssCooldownError(RuntimeError):
    """Raised when attempting to fetch a feed faster than its cooldown allows."""


class RssClient:
    """HTTP RSS fetcher with global proxy support, conditional ETag/304 cache, and 300s cooldown."""

    def __init__(self) -> None:
        self._cond_lock = threading.Lock()
        self._cond_cache: dict[tuple[int, str, bool], tuple[str, str, list[RssItem]]] = {}

    def check_cooldown(self, last_fetched_at: str | None, interval_seconds: int) -> None:
        effective_interval = max(int(interval_seconds), MIN_RSS_INTERVAL_SECONDS)
        if not last_fetched_at:
            return
        try:
            last_dt = datetime.fromisoformat(last_fetched_at)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return
        elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
        if elapsed < MIN_RSS_INTERVAL_SECONDS:
            remain = int(MIN_RSS_INTERVAL_SECONDS - elapsed)
            raise RssCooldownError(f"距上次刷新不足 300 秒，请 {remain} 秒后再试")
        if elapsed < effective_interval:
            remain = int(effective_interval - elapsed)
            raise RssCooldownError(f"未到刷新周期，请 {remain} 秒后再试")

    def fetch_feed(
        self,
        url: str,
        *,
        feed_id: int = 0,
        proxy: str | None = None,
        timeout: float = 20.0,
    ) -> list[RssItem]:
        """Fetch and parse RSS XML with conditional ETag/304 caching and HTML wind-control guard."""
        cache_key = (int(feed_id), url, bool(proxy))
        with self._cond_lock:
            cached = self._cond_cache.get(cache_key)
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; media-hub/1.0)",
            "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        }
        if cached is not None:
            etag_val, last_mod_val, _ = cached
            if etag_val:
                headers["If-None-Match"] = etag_val
            if last_mod_val:
                headers["If-Modified-Since"] = last_mod_val

        client_kwargs: dict = {"timeout": timeout, "follow_redirects": True, "trust_env": False}
        if proxy:
            client_kwargs["proxy"] = proxy
        with httpx.Client(**client_kwargs) as client:
            resp = client.get(url, headers=headers)
            if resp.status_code == 304 and cached is not None:
                return list(cached[2])
            resp.raise_for_status()
            cl_raw = (resp.headers.get("content-length") or "").strip()
            if (cl_raw.isdigit() and int(cl_raw) > MAX_RSS_BYTES) or len(resp.content) > MAX_RSS_BYTES:
                raise ValueError("RSS 响应体积超过 8MB 限制")
            head_snip = resp.content[:512].decode("utf-8", errors="ignore").lstrip().lower()
            if ("<!doctype html" in head_snip or "<html" in head_snip) and "<rss" not in head_snip and "<feed" not in head_snip:
                raise ValueError("RSS 返回 HTML 页面（可能触发站点风控或密钥失效）")
            items = parse_rss_xml(resp.content, feed_id=feed_id)
            etag_new = (resp.headers.get("etag") or "").strip()
            last_mod_new = (resp.headers.get("last-modified") or "").strip()
            if etag_new or last_mod_new:
                with self._cond_lock:
                    if cache_key not in self._cond_cache and len(self._cond_cache) >= _MAX_COND_CACHE_ENTRIES:
                        oldest = next(iter(self._cond_cache))
                        self._cond_cache.pop(oldest, None)
                    self._cond_cache[cache_key] = (etag_new, last_mod_new, list(items))
            return items

    def fetch_site_favicon(
        self,
        url: str,
        dest_dir: Path,
        feed_id: int,
        *,
        proxy: str | None = None,
        timeout: float = 6.0,
    ) -> str:
        """Best-effort fetch site favicon to disk; returns saved file path or empty string."""
        origin = extract_site_origin(url)
        if not origin:
            return ""
        dest_dir.mkdir(parents=True, exist_ok=True)
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
        client_kwargs: dict = {"timeout": timeout, "follow_redirects": True, "trust_env": False}
        if proxy:
            client_kwargs["proxy"] = proxy

        candidates = [
            urljoin(origin, "/favicon.ico"),
            urljoin(origin, "/favicon.png"),
            urljoin(origin, "/assets/favicon.ico"),
        ]
        try:
            with httpx.Client(**client_kwargs) as client:
                try:
                    home = client.get(origin, headers=headers)
                    if home.status_code == 200 and home.text:
                        m = _ICON_LINK_RE.search(home.text[:25000])
                        if m:
                            candidates.insert(0, urljoin(origin, m.group(1).strip()))
                except Exception:
                    pass

                for icon_url in dict.fromkeys(candidates):
                    try:
                        r = client.get(icon_url, headers=headers)
                        if r.status_code != 200:
                            continue
                        ext = _looks_like_image(r.content, r.headers.get("content-type", ""))
                        if not ext:
                            continue
                        out_path = dest_dir / f"feed_{feed_id}{ext}"
                        tmp_path = dest_dir / f".feed_{feed_id}{ext}.tmp"
                        tmp_path.write_bytes(r.content)
                        tmp_path.replace(out_path)
                        return str(out_path)
                    except Exception:
                        continue
        except Exception:
            return ""
        return ""

"""PT RSS ingestion, favicon fetching, passkey error redaction, and on-demand gap backfill search."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from app.clients.mteam_search import MTeamSearchClient, is_mteam_site
from app.clients.nexusphp_search import CookieExpiredError, NexusPhpSearchClient
from app.clients.rss import (
    MIN_RSS_INTERVAL_SECONDS,
    RssClient,
    RssCooldownError,
    build_fallback_svg_icon,
    build_nexusphp_search_url,
    extract_site_origin,
    redact_rss_secrets,
)
from app.db.repositories import (
    FeedsRepo,
    RssItemsRepo,
    RssRulesRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
)
from app.domain.models import norm_title
from app.domain.parser import is_non_video_title, parse_torrent_title
from app.domain.spec import build_spec_profile, is_item_eligible_untracked
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
DOMAIN_STAGGER_SECONDS = 60
BACKFILL_STALE_EPISODE_DAYS = 14


def _is_stale_backfill_non_pack(
    parsed: Any,
    pub_date: str | None,
    *,
    seeders: int = -1,
    max_age_days: int = BACKFILL_STALE_EPISODE_DAYS,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if a backfill-searched torrent is dead (0 seeders) or stale non-pack without healthy seeders."""
    if seeders == 0:
        return True
    if getattr(parsed, "is_complete_pack", False):
        return False
    if seeders >= 2:
        return False
    raw = str(pub_date or "").strip()
    if not raw:
        return False
    pub_dt: datetime | None = None
    try:
        pub_dt = parsedate_to_datetime(raw)
    except Exception:
        try:
            pub_dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            try:
                pub_dt = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            except Exception:
                return False
    if pub_dt is None:
        return False
    if pub_dt.tzinfo is None:
        pub_dt = pub_dt.replace(tzinfo=timezone.utc)
    ref = now_utc or datetime.now(timezone.utc)
    return (ref - pub_dt).total_seconds() > max_age_days * 86400.0


def _filter_rss_search_items_by_query(items: list[Any], query: str) -> list[Any]:
    """Keep only RSS search items relevant to query, guarding against feeds that ignore &search=."""
    q_norm = norm_title(query)
    if not q_norm:
        return list(items)
    latin_tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9]{3,}", query or "")]
    matched: list[Any] = []
    for it in items:
        raw_t = str(getattr(it, "title", "") or "")
        t_norm = norm_title(raw_t)
        if q_norm in t_norm:
            matched.append(it)
            continue
        if latin_tokens:
            low_t = raw_t.lower()
            if all(tok in low_t for tok in latin_tokens):
                matched.append(it)
    return matched


def _domain_key(url: str) -> str:
    try:
        host = (urlparse(url or "").netloc or "").split(":")[0].lower()
    except Exception:
        return ""
    for prefix in ("rss.", "www."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host


def _parse_utc_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


class RssIngestService:
    """Handle RSS feed polling, icon caching, TMDB batch resolution, and gap backfill search."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        feeds_repo: FeedsRepo,
        rss_items_repo: RssItemsRepo,
        catalog_repo: TmdbCatalogRepo,
        subs_repo: SubscriptionsRepo,
        rss_client: RssClient,
        tmdb_resolver: TmdbResolver,
        icons_dir: Path,
        run_auto_download_cb: Callable[..., dict[str, Any]],
        run_rss_rules_cb: Callable[..., dict[str, Any]] | None = None,
        rss_rules_repo: RssRulesRepo | None = None,
        nexusphp_search: NexusPhpSearchClient | None = None,
        mteam_search: MTeamSearchClient | None = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.feeds_repo = feeds_repo
        self.rss_items_repo = rss_items_repo
        self.catalog_repo = catalog_repo
        self.subs_repo = subs_repo
        self.rss_client = rss_client
        self.nexusphp_search = nexusphp_search or NexusPhpSearchClient()
        self.mteam_search = mteam_search or MTeamSearchClient()
        self.tmdb_resolver = tmdb_resolver
        self.icons_dir = icons_dir
        self._run_auto_download_cb = run_auto_download_cb
        self._run_rss_rules_cb = run_rss_rules_cb
        self.rss_rules_repo = rss_rules_repo
        self._poll_lock = threading.Lock()
        self._backfill_lock = threading.Lock()
        self._search_cooldown: dict[int, float] = {}
        self._feed_backoff: dict[int, tuple[int, float]] = {}
        self._domain_last_fetch: dict[str, float] = {}
        self._last_prune_ts: float = 0.0

    def _global_proxy(self) -> str:
        return (self.settings_repo.get("proxy").get("url") or "").strip()

    def ensure_feed_icon(self, feed: dict[str, Any]) -> str:
        existing = (feed.get("icon_path") or "").strip()
        if existing and Path(existing).exists():
            return existing
        fid = int(feed["id"])
        origin = extract_site_origin(feed["url"])

        def _prune_old_icons(keep_path: Path | None = None) -> None:
            for old in self.icons_dir.glob(f"feed_{fid}.*"):
                if keep_path is not None and old == keep_path:
                    continue
                old.unlink(missing_ok=True)

        if origin:
            for sib in self.feeds_repo.list():
                if int(sib["id"]) == fid:
                    continue
                sib_origin = (sib.get("site_origin") or extract_site_origin(sib.get("url") or "")).strip()
                sib_icon = (sib.get("icon_path") or "").strip()
                if sib_origin == origin and sib_icon and not sib_icon.lower().endswith(".svg"):
                    sib_path = Path(sib_icon)
                    if sib_path.exists():
                        self.icons_dir.mkdir(parents=True, exist_ok=True)
                        ext = sib_path.suffix.lower() or ".ico"
                        dst_path = self.icons_dir / f"feed_{fid}{ext}"
                        _prune_old_icons(keep_path=dst_path)
                        dst_path.write_bytes(sib_path.read_bytes())
                        saved = str(dst_path)
                        self.feeds_repo.update(fid, {"icon_path": saved, "site_origin": origin})
                        return saved

        proxy = self._global_proxy() if feed.get("use_proxy") else None
        _prune_old_icons()
        saved = self.rss_client.fetch_site_favicon(
            feed["url"],
            self.icons_dir,
            fid,
            proxy=proxy or None,
        )
        if not saved:
            # Persist a local SVG fallback so CF-protected sites are not re-crawled every 5 minutes
            self.icons_dir.mkdir(parents=True, exist_ok=True)
            svg_path = self.icons_dir / f"feed_{fid}.svg"
            _prune_old_icons(keep_path=svg_path)
            svg_data = build_fallback_svg_icon(feed.get("name") or "PT")
            if isinstance(svg_data, bytes):
                svg_path.write_bytes(svg_data)
            else:
                svg_path.write_text(str(svg_data), encoding="utf-8")
            saved = str(svg_path)
        self.feeds_repo.update(fid, {"icon_path": saved, "site_origin": origin})
        return saved

    def _resolve_and_store_items(
        self,
        feed: dict[str, Any],
        items: list[Any],
        *,
        allow_api_all: bool = False,
        drop_stale_non_packs: bool = False,
        force_resolve: bool = False,
    ) -> int:
        if not force_resolve and not bool(feed.get("for_chase", True)):
            entries = [
                {
                    "guid_key": it.guid_key,
                    "raw_title": it.title,
                    "rss_category": it.category,
                    "pub_date": it.pub_date,
                    "download_url": it.download_url,
                    "enclosure_bytes": it.enclosure_bytes,
                    "seeders": int(getattr(it, "seeders", -1)),
                    "parsed": {},
                    "tmdb_id": None,
                    "tmdb_kind": "",
                }
                for it in items
            ]
            return self.rss_items_repo.upsert_items(int(feed["id"]), feed["name"], entries)

        batch_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        known_by_guid = self.rss_items_repo.get_tmdb_by_guid_keys([it.guid_key for it in items if getattr(it, "guid_key", "")])
        entries: list[dict[str, Any]] = []
        for it in items:
            if is_non_video_title(it.title, it.category):
                continue
            parsed = parse_torrent_title(
                it.title,
                site_name=feed["name"],
                rss_category=it.category,
                enclosure_bytes=it.enclosure_bytes,
            )
            if parsed.media_type == "short_drama":
                continue
            it_seeders = int(getattr(it, "seeders", -1))
            if drop_stale_non_packs and _is_stale_backfill_non_pack(
                parsed,
                getattr(it, "pub_date", ""),
                seeders=it_seeders,
            ):
                continue
            existing_pair = known_by_guid.get(it.guid_key)
            if existing_pair is not None:
                tid, tkind = existing_pair
            else:
                cache_k = (
                    norm_title(parsed.title_cn),
                    norm_title(parsed.title_en or parsed.main_title),
                    parsed.year,
                    int(parsed.season or 1),
                    "movie" if parsed.media_type == "movie" else "tv",
                )
                resolved = batch_cache.get(cache_k)
                if resolved is None:
                    resolved = self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
                    if not resolved.get("confident"):
                        est_cat = parsed.media_type if parsed.media_type != "unknown" else "tv"
                        sp_chk = build_spec_profile(parsed, est_cat)
                        chase_policy = self.settings_repo.get("chase_policy")
                        if allow_api_all or is_item_eligible_untracked(est_cat, parsed, sp_chk, chase_policy=chase_policy):
                            resolved = self.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
                    if (cache_k[0] or cache_k[1]) and resolved.get("confident"):
                        batch_cache[cache_k] = resolved
                tid = int(resolved["tmdb_id"]) if resolved.get("confident") and resolved.get("tmdb_id") else None
                tkind = str(resolved.get("tmdb_kind") or ("movie" if parsed.media_type == "movie" else "tv")) if tid else ""
            entries.append(
                {
                    "guid_key": it.guid_key,
                    "raw_title": it.title,
                    "rss_category": it.category,
                    "pub_date": it.pub_date,
                    "download_url": it.download_url,
                    "enclosure_bytes": it.enclosure_bytes,
                    "seeders": it_seeders,
                    "parsed": asdict(parsed),
                    "tmdb_id": tid,
                    "tmdb_kind": tkind,
                }
            )
        return self.rss_items_repo.upsert_items(int(feed["id"]), feed["name"], entries)

    def poll_feed(self, feed_id: int, *, force: bool = False, run_after: bool = True) -> dict[str, Any]:
        with self._poll_lock:
            res = self._poll_feed_locked(feed_id, force=force)
        if run_after:
            res["auto_download"] = self._run_auto_download_cb()
            if self._run_rss_rules_cb is not None:
                res["rss_rules"] = self._run_rss_rules_cb()
        return res

    def _poll_feed_locked(
        self,
        feed_id: int,
        *,
        force: bool = False,
        enforce_domain_stagger: bool = False,
        enabled_feeds: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        feed = self.feeds_repo.get(feed_id)
        if not feed:
            raise ValueError("RSS 源不存在")

        interval = MIN_RSS_INTERVAL_SECONDS if force else max(int(feed["interval_seconds"]), MIN_RSS_INTERVAL_SECONDS)
        self.rss_client.check_cooldown(feed.get("last_fetched_at"), interval)

        now_m = time.monotonic()
        now_w = time.time()
        if not force:
            bo = self._feed_backoff.get(feed_id)
            if bo and now_m < bo[1]:
                raise RssCooldownError(f"退避冷却中（连续失败 {bo[0]} 次）")

        dom = _domain_key(feed.get("url") or "")
        if dom:
            all_en = enabled_feeds if enabled_feeds is not None else self.feeds_repo.list(enabled_only=True)
            same_site = [f for f in all_en if _domain_key(f.get("url") or "") == dom]
            if enforce_domain_stagger:
                if force:
                    req_gap = float(DOMAIN_STAGGER_SECONDS)
                elif len(same_site) >= 2:
                    min_int = min(max(int(x.get("interval_seconds") or 600), MIN_RSS_INTERVAL_SECONDS) for x in same_site)
                    req_gap = float(max(120, min(300, min_int // len(same_site))))
                else:
                    req_gap = float(DOMAIN_STAGGER_SECONDS)
            elif len(same_site) >= 2:
                req_gap = 30.0
            else:
                req_gap = 0.0

            if req_gap > 0:
                last_dom_m = self._domain_last_fetch.get(dom, 0.0)
                if last_dom_m > 0 and (now_m - last_dom_m) < req_gap:
                    raise RssCooldownError(f"同站点错峰等待 ({dom})")
                for other in same_site:
                    if int(other["id"]) == int(feed_id):
                        continue
                    other_ts = _parse_utc_ts(other.get("last_fetched_at"))
                    if other_ts > 0 and 0 <= (now_w - other_ts) < req_gap:
                        raise RssCooldownError(f"同站点持久化错峰等待 ({dom})")

        if dom:
            self._domain_last_fetch[dom] = now_m

        proxy = self._global_proxy() if feed.get("use_proxy") else ""
        try:
            items = self.rss_client.fetch_feed(feed["url"], feed_id=feed_id, proxy=proxy or None)
        except Exception as exc:
            prev_errs = self._feed_backoff.get(feed_id, (0, 0.0))[0] + 1
            delay = min(interval * (2 ** min(prev_errs, 5)), 21600)
            self._feed_backoff[feed_id] = (prev_errs, time.monotonic() + delay)
            self.feeds_repo.record_fetch(feed_id, status="error", error=redact_rss_secrets(str(exc)), item_count=0)
            raise

        self._feed_backoff.pop(feed_id, None)
        if not (feed.get("icon_path") and Path(feed["icon_path"]).exists()):
            try:
                self.ensure_feed_icon(feed)
            except Exception:
                pass

        self._resolve_and_store_items(feed, items)
        self.feeds_repo.record_fetch(feed_id, status="ok", error="", item_count=len(items))
        return {"feed": feed["name"], "fetched": len(items)}

    def poll_all_feeds(self, *, force: bool = False) -> dict[str, Any]:
        with self._poll_lock:
            feeds = self.feeds_repo.list(enabled_only=True)
            now_w = time.time()

            def _sort_key(f: dict[str, Any]) -> tuple[int, float, int]:
                ts = _parse_utc_ts(f.get("last_fetched_at"))
                if ts <= 0:
                    return (0, 0.0, int(f["id"]))
                eff_int = max(int(f.get("interval_seconds") or 600), MIN_RSS_INTERVAL_SECONDS)
                overdue = (now_w - ts) - eff_int
                return (1, -overdue, int(f["id"]))

            ordered_feeds = sorted(feeds, key=_sort_key)
            fetched_total = 0
            skipped_cooldown = 0
            errors: list[str] = []

            for feed in ordered_feeds:
                try:
                    res = self._poll_feed_locked(
                        int(feed["id"]),
                        force=force,
                        enforce_domain_stagger=True,
                        enabled_feeds=feeds,
                    )
                    fetched_total += int(res.get("fetched", 0))
                except RssCooldownError:
                    skipped_cooldown += 1
                except Exception as exc:
                    errors.append(f"{feed['name']}: {redact_rss_secrets(str(exc))}")

            now_m = time.monotonic()
            if (now_m - self._last_prune_ts) >= 86400.0:
                self._last_prune_ts = now_m
                try:
                    self.rss_items_repo.prune_old(days=30, keep_per_feed=200)
                except Exception as exc:
                    logger.debug("清理旧 RSS 缓存失败: %s", exc)
                if self.rss_rules_repo is not None:
                    try:
                        self.rss_rules_repo.prune_history(days=90, keep_per_rule=2000)
                    except Exception as exc:
                        logger.debug("清理旧 RSS 规则历史失败: %s", exc)

        feeds_polled = len(feeds) - skipped_cooldown - len(errors)
        backfill_res = self.backfill_unresolved_tmdb(max_api_queries=25)
        if feeds_polled > 0 or force or int(backfill_res.get("bound_items") or 0) > 0:
            dl_res = self._run_auto_download_cb()
            rules_res = self._run_rss_rules_cb() if self._run_rss_rules_cb is not None else {"status": "skipped"}
        else:
            dl_res = {"status": "idle", "reason": "no_new_feed_polled", "pushed": 0}
            rules_res = {"status": "idle", "reason": "no_new_feed_polled", "pushed": 0}
        return {
            "feeds_polled": feeds_polled,
            "skipped_cooldown": skipped_cooldown,
            "fetched_total": fetched_total,
            "backfill": backfill_res,
            "errors": errors,
            "auto_download": dl_res,
            "rss_rules": rules_res,
        }

    def backfill_unresolved_tmdb(self, *, max_api_queries: int = 50) -> dict[str, int]:
        """Resolve cached chase-feed RSS items missing tmdb_id that now pass untracked eligibility."""
        if not self._backfill_lock.acquire(blocking=False):
            return {"checked_groups": 0, "resolved_groups": 0, "bound_items": 0, "api_queries": 0, "skipped": 1}
        try:
            self.tmdb_resolver.ensure_loaded()
            chase_feeds = [
                int(f["id"])
                for f in self.feeds_repo.list(enabled_only=True)
                if bool(f.get("for_chase", True))
            ]
            if not chase_feeds:
                return {"checked_groups": 0, "resolved_groups": 0, "bound_items": 0, "api_queries": 0}

            rows = self.rss_items_repo.list_unresolved(feed_ids=chase_feeds, limit=2000)
            if not rows:
                return {"checked_groups": 0, "resolved_groups": 0, "bound_items": 0, "api_queries": 0}

            chase_policy = self.settings_repo.get("chase_policy")
            groups: dict[tuple[Any, ...], tuple[Any, list[str]]] = {}
            for row in rows:
                raw_title = str(row.get("raw_title") or "")
                rss_cat = str(row.get("rss_category") or "")
                if is_non_video_title(raw_title, rss_cat):
                    continue
                parsed = parse_torrent_title(
                    raw_title,
                    site_name=str(row.get("feed_name") or ""),
                    rss_category=rss_cat,
                    enclosure_bytes=int(row.get("enclosure_bytes") or 0),
                )
                if parsed.media_type == "short_drama":
                    continue
                est_cat = parsed.media_type if parsed.media_type != "unknown" else "tv"
                sp = build_spec_profile(parsed, est_cat)
                if not is_item_eligible_untracked(est_cat, parsed, sp, chase_policy=chase_policy):
                    continue
                cache_k = (
                    norm_title(parsed.title_cn),
                    norm_title(parsed.title_en or parsed.main_title),
                    parsed.year,
                    int(parsed.season or 1),
                    "movie" if parsed.media_type == "movie" else "tv",
                )
                if not (cache_k[0] or cache_k[1]):
                    continue
                entry = groups.get(cache_k)
                if entry is None:
                    groups[cache_k] = (parsed, [str(row["guid_key"])])
                else:
                    entry[1].append(str(row["guid_key"]))

            if not groups:
                return {"checked_groups": 0, "resolved_groups": 0, "bound_items": 0, "api_queries": 0}

            has_tmdb = self.tmdb_resolver.get_tmdb_client() is not None
            api_queries = 0
            resolved_groups = 0
            bound_items = 0
            for parsed, gks in groups.values():
                res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
                if not res.get("confident") and has_tmdb and api_queries < max_api_queries:
                    res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
                    api_queries += 1
                if res.get("confident") and res.get("tmdb_id"):
                    tid = int(res["tmdb_id"])
                    tkind = str(res.get("tmdb_kind") or ("movie" if parsed.media_type == "movie" else "tv"))
                    self.rss_items_repo.bind_tmdb_for_guid_keys(gks, tid, tkind)
                    resolved_groups += 1
                    bound_items += len(gks)

            if bound_items > 0:
                logger.info(
                    "历史 RSS TMDB 补识别完成: 检查 %d 组, 命中 %d 组 (%d 条), API 查询 %d 次",
                    len(groups),
                    resolved_groups,
                    bound_items,
                    api_queries,
                )
            return {
                "checked_groups": len(groups),
                "resolved_groups": resolved_groups,
                "bound_items": bound_items,
                "api_queries": api_queries,
            }
        finally:
            self._backfill_lock.release()

    def search_missing_via_rss(
        self,
        tmdb_id: int,
        title: str = "",
        *,
        original_title: str = "",
        force: bool = False,
        tmdb_kind: str = "tv",
        exclude_feeds: set[str] | None = None,
        run_auto_download: bool = True,
    ) -> dict[str, Any]:
        """Search chase feeds (NexusPHP Cookie HTML search when configured, else RSS &search=) to backfill episodes."""
        tid = int(tmdb_id)
        now = time.monotonic()
        excluded_low = {str(x).strip().lower() for x in (exclude_feeds or set()) if str(x).strip()}
        if not excluded_low:
            min_cd = 60.0 if force else 86400.0
            last_ts = self._search_cooldown.get(tid)
            if last_ts is not None and (now - last_ts) < min_cd:
                return {"tmdb_id": tid, "skipped_cooldown": True, "fetched": 0}

        cat_row = self.catalog_repo.get(tid, tmdb_kind) or self.catalog_repo.get(tid, "tv")
        kw = (title or (cat_row or {}).get("title") or (cat_row or {}).get("original_title") or "").strip()
        alt_kw = (original_title or (cat_row or {}).get("original_title") or "").strip()
        if not kw:
            return {"tmdb_id": tid, "skipped_cooldown": False, "fetched": 0, "reason": "缺少片名"}

        queries: list[str] = []
        seen_q: set[str] = set()

        def _add_q(val: str) -> None:
            clean = (val or "").strip()
            if not clean or len(clean) < 2:
                return
            k = clean.lower()
            if k not in seen_q:
                seen_q.add(k)
                queries.append(clean)

        _add_q(kw)
        _add_q(alt_kw)
        for alias in (cat_row or {}).get("aliases") or []:
            if len(queries) >= 3:
                break
            _add_q(str(alias))

        feeds = self.feeds_repo.list(enabled_only=True)
        fetched_total = 0
        searched_feeds = 0
        failed_feeds: list[dict[str, str]] = []

        searchable_feeds: list[dict[str, Any]] = []
        for f in feeds:
            if not bool(f.get("for_backfill", f.get("for_chase", True))):
                continue
            if str(f.get("name") or "").strip().lower() in excluded_low:
                continue
            has_cred = bool(str(f.get("site_cookie") or "").strip())
            origin = (f.get("site_origin") or extract_site_origin(f.get("url") or "")).strip()
            if is_mteam_site(origin or f.get("url") or ""):
                if has_cred:
                    searchable_feeds.append(f)
            elif (has_cred and origin) or build_nexusphp_search_url(f["url"], kw):
                searchable_feeds.append(f)

        for idx, feed in enumerate(searchable_feeds):
            if idx > 0:
                time.sleep(0.8)
            proxy = self._global_proxy() if feed.get("use_proxy") else ""
            cookie = str(feed.get("site_cookie") or "").strip()
            origin = (feed.get("site_origin") or extract_site_origin(feed.get("url") or "")).strip()
            mteam = is_mteam_site(origin or feed.get("url") or "")
            feed_ok = False

            if mteam and cookie:
                fid_int = int(feed["id"])
                matched_before = sum(
                    1 for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind) if int(r.get("feed_id") or 0) == fid_int
                )
                for q_word in queries:
                    try:
                        items = self.mteam_search.search(
                            origin or feed.get("url") or "",
                            q_word,
                            api_key=cookie,
                            feed_id=fid_int,
                            feed_url=str(feed.get("url") or ""),
                            proxy=proxy or None,
                            tmdb_kind=tmdb_kind,
                        )
                        feed_ok = True
                        if items:
                            stored = self._resolve_and_store_items(
                                feed,
                                items,
                                allow_api_all=True,
                                drop_stale_non_packs=True,
                                force_resolve=True,
                            )
                            fetched_total += stored
                            matched_after = sum(
                                1
                                for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind)
                                if int(r.get("feed_id") or 0) == fid_int
                            )
                            if matched_after > matched_before:
                                break
                    except CookieExpiredError as exc:
                        failed_feeds.append({"feed": feed["name"], "error": str(exc)})
                        logger.warning("M-Team 补搜鉴权失效 (%s): %s", feed["name"], exc)
                        break
                    except Exception as exc:
                        err_s = redact_rss_secrets(str(exc))
                        failed_feeds.append({"feed": feed["name"], "error": err_s})
                        logger.debug("M-Team 补搜失败 (%s / %s): %s", feed["name"], q_word, err_s)
                        break
            elif cookie and origin:
                fid_int = int(feed["id"])
                matched_before = sum(
                    1 for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind) if int(r.get("feed_id") or 0) == fid_int
                )
                for q_word in queries:
                    try:
                        items = self.nexusphp_search.search(
                            origin,
                            q_word,
                            cookie=cookie,
                            feed_id=fid_int,
                            feed_url=str(feed.get("url") or ""),
                            proxy=proxy or None,
                        )
                        feed_ok = True
                        if items:
                            stored = self._resolve_and_store_items(
                                feed,
                                items,
                                allow_api_all=True,
                                drop_stale_non_packs=True,
                                force_resolve=True,
                            )
                            fetched_total += stored
                            matched_after = sum(
                                1
                                for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind)
                                if int(r.get("feed_id") or 0) == fid_int
                            )
                            if matched_after > matched_before:
                                break
                    except CookieExpiredError as exc:
                        failed_feeds.append({"feed": feed["name"], "error": str(exc)})
                        logger.warning("站点 Cookie 补搜失效 (%s): %s", feed["name"], exc)
                        break
                    except Exception as exc:
                        err_s = redact_rss_secrets(str(exc))
                        failed_feeds.append({"feed": feed["name"], "error": err_s})
                        logger.debug("站点 Cookie 补搜失败 (%s / %s): %s", feed["name"], q_word, err_s)
                        break
            else:
                fid_int = int(feed["id"])
                matched_before = sum(
                    1 for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind) if int(r.get("feed_id") or 0) == fid_int
                )
                for q_word in queries:
                    search_url = build_nexusphp_search_url(feed["url"], q_word)
                    if not search_url:
                        continue
                    try:
                        raw_items = self.rss_client.fetch_feed(search_url, feed_id=fid_int, proxy=proxy or None)
                        feed_ok = True
                        items = _filter_rss_search_items_by_query(raw_items, q_word)
                        if items:
                            stored = self._resolve_and_store_items(
                                feed,
                                items,
                                allow_api_all=True,
                                drop_stale_non_packs=True,
                                force_resolve=True,
                            )
                            fetched_total += stored
                            matched_after = sum(
                                1
                                for r in self.rss_items_repo.list_for_tmdb(tid, tmdb_kind)
                                if int(r.get("feed_id") or 0) == fid_int
                            )
                            if matched_after > matched_before:
                                break
                    except Exception as exc:
                        err_s = redact_rss_secrets(str(exc))
                        failed_feeds.append({"feed": feed["name"], "error": err_s})
                        logger.debug("RSS 缺集补搜失败 (%s / %s): %s", feed["name"], q_word, err_s)
                        break

            if feed_ok:
                searched_feeds += 1

        if not excluded_low:
            # 0-result runs use a shorter 1h cooldown so retries aren't blocked for 24h
            self._search_cooldown[tid] = now if fetched_total > 0 else (now - (86400.0 - 3600.0))

        dl_res = None
        sub = self.subs_repo.get(tid, tmdb_kind) or self.subs_repo.get(tid, "tv")
        if run_auto_download and fetched_total > 0 and sub and sub["status"] in ("active", "completed"):
            try:
                dl_res = self._run_auto_download_cb(only_tmdb=(tid, sub["tmdb_kind"]), immediate_start=True)
            except TypeError:
                dl_res = self._run_auto_download_cb(only_tmdb=(tid, sub["tmdb_kind"]))

        return {
            "tmdb_id": tid,
            "keyword": kw,
            "searched_feeds": searched_feeds,
            "failed_feeds": failed_feeds,
            "fetched": fetched_total,
            "skipped_cooldown": False,
            "auto_download": dl_res,
        }

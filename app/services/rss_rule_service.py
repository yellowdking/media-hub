"""Execute qBittorrent-compatible RSS auto-download rules with dual-state baseline and disk protection."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse

from app.clients.qbittorrent import PermanentTorrentError, QbClientPool
from app.clients.rss import redact_rss_secrets
from app.db.repositories import (
    DownloadsRepo,
    FeedsRepo,
    QbRepo,
    RssItemsRepo,
    RssRulesRepo,
    SettingsRepo,
)
from app.domain.rss_rule_matcher import matches_rss_rule, validate_rss_rule_patterns
from app.domain.target_scope import list_chase_targets, logical_mount_root, measure_target_free_bytes

logger = logging.getLogger(__name__)
MAX_PUSH_PER_RULE_CYCLE = 15
FAILED_RETRY_COOLDOWN_SEC = 900.0
MAX_FAILED_RETRIES = 3


def _site_key(url: str) -> str:
    try:
        host = (urlparse(url or "").netloc or "").split(":")[0].lower()
    except Exception:
        return ""
    for prefix in ("rss.", "www."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    return host


def _parse_iso_ts(val: str | None) -> float:
    if not val:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


class RssRuleService:
    """Evaluate user RSS rules against cached items and push direct downloads into qBittorrent."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        feeds_repo: FeedsRepo,
        rss_items_repo: RssItemsRepo,
        rss_rules_repo: RssRulesRepo,
        downloads_repo: DownloadsRepo,
        qb_repo: QbRepo,
        qb_pool: QbClientPool,
    ) -> None:
        self.settings_repo = settings_repo
        self.feeds_repo = feeds_repo
        self.rss_items_repo = rss_items_repo
        self.rss_rules_repo = rss_rules_repo
        self.downloads_repo = downloads_repo
        self.qb_repo = qb_repo
        self.qb_pool = qb_pool
        self._run_lock = threading.Lock()
        self.same_site_push_delay: float = 1.2
        self.renamer_service: Any = None

    def sync_rule_baselines(self, rule: dict[str, Any]) -> dict[str, Any]:
        """Mark already-fetched feed items as baseline when skip_existing is enabled."""
        rid = int(rule["id"])
        feed_ids = [int(x) for x in (rule.get("feed_ids") or [])]
        baseline_feeds = [int(x) for x in (rule.get("baseline_feeds") or [])]
        missing = [fid for fid in feed_ids if fid not in baseline_feeds]
        if not missing:
            return rule

        if not bool(rule.get("skip_existing", True)):
            updated_bl = [*baseline_feeds, *missing]
            return self.rss_rules_repo.update(rid, {"baseline_feeds": updated_bl}) or rule

        new_bl = list(baseline_feeds)
        changed = False
        for fid in missing:
            feed = self.feeds_repo.get(fid)
            if feed and feed.get("last_fetched_at"):
                cached = self.rss_items_repo.list(feed_ids=[fid], limit=500)
                self.rss_rules_repo.mark_baseline(rid, cached)
                new_bl.append(fid)
                changed = True
        if changed:
            return self.rss_rules_repo.update(rid, {"baseline_feeds": new_bl}) or rule
        return rule

    def preview_rule(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Match rule draft against cached rss_items without downloading or touching qB."""
        validate_rss_rule_patterns(
            str(draft.get("must_contain") or ""),
            str(draft.get("must_not_contain") or ""),
            use_regex=bool(draft.get("use_regex", False)),
        )
        feed_ids = [int(x) for x in (draft.get("feed_ids") or []) if int(x) > 0]
        if not feed_ids:
            return {"total_cached": 0, "matched_count": 0, "items": []}

        rows = self.rss_items_repo.list(feed_ids=feed_ids, limit=1000)
        rid = draft.get("id")
        hist = (
            self.rss_rules_repo.get_history_by_guids(int(rid), [r["guid_key"] for r in rows])
            if rid
            else {}
        )
        matched = [
            r
            for r in rows
            if matches_rss_rule(r["raw_title"], int(r.get("enclosure_bytes") or 0), draft)
        ]
        items = []
        for r in matched[:50]:
            eb = int(r.get("enclosure_bytes") or 0)
            h_row = hist.get(r["guid_key"])
            h_st = str((h_row or {}).get("status") or "")
            items.append(
                {
                    "guid_key": r["guid_key"],
                    "feed_id": r["feed_id"],
                    "feed_name": r.get("feed_name") or "",
                    "raw_title": r["raw_title"],
                    "size_gb": round(eb / (1024**3), 2) if eb > 0 else 0.0,
                    "pub_date": r.get("pub_date") or "",
                    "handled": h_st in ("baseline", "pushed", "skipped_dup"),
                    "status": h_st,
                }
            )
        return {
            "total_cached": len(rows),
            "matched_count": len(matched),
            "items": items,
        }

    def run_rules(self, *, rule_id: int | None = None) -> dict[str, Any]:
        """Evaluate active RSS download rules against newly fetched feeds and push to qBittorrent."""
        with self._run_lock:
            mode_cfg = self.settings_repo.get("mode")
            dry_run = bool(mode_cfg.get("auto_download_dry_run", True))
            proxy_url = (self.settings_repo.get("proxy").get("url") or "").strip()
            dt_cfg = self.settings_repo.get("download_target")
            min_free_gb = float(dt_cfg.get("min_free_disk_gb", 50) or 0) if isinstance(dt_cfg, dict) else 50.0

            if rule_id is not None:
                one = self.rss_rules_repo.get(int(rule_id))
                rules = [one] if one else []
            else:
                rules = self.rss_rules_repo.list(enabled_only=True)

            feeds_by_id = {int(f["id"]): f for f in self.feeds_repo.list(enabled_only=False)}
            clients_by_name = {c["name"]: c for c in self.qb_repo.list_clients(enabled_only=True)}
            qb_rules_cache: dict[str, dict[str, dict[str, Any]]] = {}
            pending_bytes_cache: dict[tuple[str, str], int] = {}
            raw_free_cache: dict[tuple[str, str], int | None] = {}
            site_last_push: dict[str, float] = {}
            pushed = 0
            dry_hits = 0
            failed = 0
            skipped = 0
            errors: list[str] = []

            def _get_qb_cat_rules(cname: str) -> dict[str, dict[str, Any]]:
                if cname not in qb_rules_cache:
                    qb_rules_cache[cname] = {
                        str(r.get("category") or "").strip().lower(): r
                        for r in self.qb_repo.list_rules(client_name=cname, enabled_only=True)
                    }
                return qb_rules_cache[cname]

            def _check_and_reserve_disk(qb_cfg: dict[str, Any], save_path: str, req_bytes: int) -> bool:
                cname = qb_cfg["name"]
                mroot = logical_mount_root(save_path)
                ckey = (cname, mroot)
                if ckey not in raw_free_cache:
                    fb, _ = measure_target_free_bytes(save_path, qb_pool=self.qb_pool, qb_cfg=qb_cfg)
                    raw_free_cache[ckey] = fb
                    pend = 0
                    try:
                        for t in self.qb_pool.list_torrents(qb_cfg):
                            prog = float(getattr(t, "progress", 0.0) or 0.0)
                            st = str(getattr(t, "state", "") or "")
                            if prog >= 1.0 or st in ("error", "missingFiles"):
                                continue
                            amt = int(getattr(t, "amount_left", 0) or 0)
                            if amt <= 0:
                                continue
                            t_root = logical_mount_root(str(getattr(t, "save_path", "") or ""))
                            if not mroot or not t_root or t_root == mroot:
                                pend += amt
                    except Exception:
                        pass
                    pending_bytes_cache[ckey] = pend

                free_b = raw_free_cache[ckey]
                if free_b is None:
                    return True
                eff_free = max(0, int(free_b) - pending_bytes_cache.get(ckey, 0))
                need = (
                    float(req_bytes or 0) * 1.1
                    if float(min_free_gb or 0) <= 0
                    else max(float(min_free_gb) * (1024**3) + float(req_bytes or 0), float(req_bytes or 0) * 1.1)
                )
                return eff_free >= need

            now_wall = time.time()
            for rule in rules:
                if not rule or not rule.get("enabled"):
                    continue
                rid = int(rule["id"])
                rule = self.sync_rule_baselines(rule)
                qb_name = (rule.get("qb_client") or "").strip()
                qb_cfg = clients_by_name.get(qb_name)
                if not qb_name or qb_cfg is None:
                    continue

                feed_ids = [int(x) for x in (rule.get("feed_ids") or [])]
                if bool(rule.get("skip_existing", True)):
                    bl_set = set(int(x) for x in (rule.get("baseline_feeds") or []))
                    active_fids = [fid for fid in feed_ids if fid in bl_set]
                else:
                    active_fids = feed_ids
                active_fids = [
                    fid for fid in active_fids if feeds_by_id.get(fid, {}).get("enabled", False)
                ]
                if not active_fids:
                    continue

                rows = list(reversed(self.rss_items_repo.list(feed_ids=active_fids, limit=1000)))
                if not rows:
                    continue
                hist_map = self.rss_rules_repo.get_history_by_guids(rid, [r["guid_key"] for r in rows])

                cat = (rule.get("category") or "").strip()
                save_path = (rule.get("save_path") or "").strip()
                cat_rule = _get_qb_cat_rules(qb_name).get(cat.lower()) or {}
                cat_delay_h = float(cat_rule.get("delay_start_hours") or 0)
                rule_pushed = 0

                for row in rows:
                    if rule_pushed >= MAX_PUSH_PER_RULE_CYCLE:
                        break
                    eb = int(row.get("enclosure_bytes") or 0)
                    if not matches_rss_rule(row["raw_title"], eb, rule):
                        continue

                    gk = str(row["guid_key"])
                    prev = hist_map.get(gk)
                    if prev:
                        pst = str(prev.get("status") or "")
                        if pst in ("baseline", "pushed", "skipped_dup"):
                            continue
                        if dry_run and pst == "dry_run":
                            continue
                        if pst == "failed":
                            if int(prev.get("retry_count") or 0) >= MAX_FAILED_RETRIES:
                                continue
                            if (now_wall - _parse_iso_ts(prev.get("updated_at"))) < FAILED_RETRY_COOLDOWN_SEC:
                                continue

                    dl_url = str(row.get("download_url") or "").strip()
                    if not dl_url:
                        skipped += 1
                        continue

                    fid = int(row["feed_id"])
                    already_pushed = self.downloads_repo.has_title_pushed(
                        row["raw_title"], include_dry_run=dry_run
                    ) or self.rss_rules_repo.has_pushed(
                        guid_key=gk,
                        raw_title=row["raw_title"],
                        include_dry_run=dry_run,
                    )
                    if already_pushed:
                        self.rss_rules_repo.upsert_history(
                            rule_id=rid,
                            feed_id=fid,
                            guid_key=gk,
                            raw_title=row["raw_title"],
                            enclosure_bytes=eb,
                            qb_client=qb_name,
                            category=cat,
                            save_path=save_path,
                            status="skipped_dup",
                        )
                        skipped += 1
                        continue

                    feed = feeds_by_id.get(fid) or {}
                    dl_proxy = proxy_url if feed.get("use_proxy") else ""

                    if dry_run:
                        self.rss_rules_repo.upsert_history(
                            rule_id=rid,
                            feed_id=fid,
                            guid_key=gk,
                            raw_title=row["raw_title"],
                            enclosure_bytes=eb,
                            qb_client=qb_name,
                            category=cat,
                            save_path=save_path,
                            status="dry_run",
                        )
                        self.rss_rules_repo.update(rid, {"last_matched_at": row.get("fetched_at") or ""})
                        dry_hits += 1
                        rule_pushed += 1
                        continue

                    dom = _site_key(feed.get("url") or dl_url)
                    if dom and self.same_site_push_delay > 0:
                        last_p = site_last_push.get(dom, 0.0)
                        wait_s = self.same_site_push_delay - (time.monotonic() - last_p)
                        if wait_s > 0:
                            time.sleep(min(wait_s, 2.0))

                    disk_ok = _check_and_reserve_disk(qb_cfg, save_path, eb)
                    is_paused = bool(rule.get("add_paused")) or (cat_delay_h > 0) or (not disk_ok)
                    try:
                        if dom:
                            site_last_push[dom] = time.monotonic()
                        th = self.qb_pool.add_torrent(
                            qb_cfg,
                            urls=dl_url,
                            proxy=dl_proxy,
                            category=cat,
                            save_path=save_path,
                            is_paused=is_paused,
                        )
                        if not th:
                            raise RuntimeError("qBittorrent 未返回 Hash")
                        ckey = (qb_name, logical_mount_root(save_path))
                        pending_bytes_cache[ckey] = pending_bytes_cache.get(ckey, 0) + max(0, eb)
                        self.rss_rules_repo.upsert_history(
                            rule_id=rid,
                            feed_id=fid,
                            guid_key=gk,
                            torrent_hash=th,
                            raw_title=row["raw_title"],
                            enclosure_bytes=eb,
                            qb_client=qb_name,
                            category=cat,
                            save_path=save_path,
                            status="pushed",
                        )
                        self.rss_rules_repo.update(rid, {"last_matched_at": row.get("fetched_at") or ""})
                        if self.renamer_service is not None:
                            try:
                                if self.renamer_service.is_torrent_in_rename_scope(
                                    list_chase_targets(self.settings_repo),
                                    qb_name,
                                    SimpleNamespace(category=cat, save_path=save_path),
                                ):
                                    t_obj = None
                                    try:
                                        t_obj = next(
                                            (
                                                item
                                                for item in self.qb_pool.list_torrents(qb_cfg)
                                                if str(getattr(item, "hash", "") or "").lower() == th.lower()
                                            ),
                                            None,
                                        )
                                    except Exception:
                                        t_obj = None
                                    if t_obj is None:
                                        t_obj = SimpleNamespace(
                                            hash=th,
                                            name=row["raw_title"],
                                            category=cat,
                                            save_path=save_path,
                                            state="stoppedDL" if is_paused else "downloading",
                                            progress=0.0,
                                        )
                                    self.renamer_service.rename_torrent_pre_download(
                                        qb_cfg,
                                        t_obj,
                                        known_tmdb_id=row.get("tmdb_id"),
                                    )
                            except Exception as exc:
                                logger.debug("RSS 规则推种预重命名未完成 (%s): %s", th, exc)
                        pushed += 1
                        rule_pushed += 1
                    except PermanentTorrentError as exc:
                        err_msg = redact_rss_secrets(str(exc))
                        failed += 1
                        errors.append(f"{rule['name']}: {err_msg}")
                        if gk:
                            self.rss_items_repo.delete_by_guid_keys([gk])
                        self.rss_rules_repo.upsert_history(
                            rule_id=rid,
                            feed_id=fid,
                            guid_key=gk,
                            raw_title=row["raw_title"],
                            enclosure_bytes=eb,
                            qb_client=qb_name,
                            category=cat,
                            save_path=save_path,
                            status="failed",
                            error_msg=err_msg[:300],
                            retry_delta=MAX_FAILED_RETRIES,
                        )
                    except Exception as exc:
                        err_msg = redact_rss_secrets(str(exc))
                        failed += 1
                        errors.append(f"{rule['name']}: {err_msg}")
                        self.rss_rules_repo.upsert_history(
                            rule_id=rid,
                            feed_id=fid,
                            guid_key=gk,
                            raw_title=row["raw_title"],
                            enclosure_bytes=eb,
                            qb_client=qb_name,
                            category=cat,
                            save_path=save_path,
                            status="failed",
                            error_msg=err_msg[:300],
                        )

            return {
                "dry_run": dry_run,
                "pushed": pushed,
                "dry_hits": dry_hits,
                "failed": failed,
                "skipped": skipped,
                "errors": errors[:20],
            }

"""Douban low-rating subscription monitor and alert queue updater."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from app.clients.douban import DoubanClient, split_season_from_title
from app.db.connection import utc_now_iso
from app.domain.models import norm_title
from app.services.hotlist_rules import parse_iso_dt

logger = logging.getLogger(__name__)
MAX_RATING_CHECK_ENTRIES = 500


def _build_douban_snapshot_index(
    douban_snapshot: list[dict[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    snap_by_did: dict[str, dict[str, Any]] = {}
    snap_by_norm: dict[str, dict[str, Any]] = {}
    for item in douban_snapshot or []:
        did_s = str(item.get("douban_id") or "").strip()
        r_val = float(item.get("rating") or 0.0)
        if did_s and (did_s not in snap_by_did or r_val > float(snap_by_did[did_s].get("rating") or 0.0)):
            snap_by_did[did_s] = item
        title_s = str(item.get("title") or "").strip()
        if title_s:
            sp = split_season_from_title(title_s)
            for cand_t in (title_s, sp["base_title"], sp["alt_base"]):
                nk = norm_title(cand_t or "")
                if nk and (nk not in snap_by_norm or r_val > float(snap_by_norm[nk].get("rating") or 0.0)):
                    snap_by_norm[nk] = item
    return snap_by_did, snap_by_norm


def _lookup_sub_douban_rating(
    service: Any,
    *,
    sub: dict[str, Any],
    tid: int,
    title: str,
    cat_row: dict[str, Any] | None,
    did: str,
    chk_rec: dict[str, Any],
    snap_by_did: dict[str, dict[str, Any]],
    snap_by_norm: dict[str, dict[str, Any]],
    douban: DoubanClient,
    rating_checks: dict[str, dict[str, Any]],
    http_budget: list[int],
    max_http: int,
    force: bool,
    now_dt: datetime,
    now_iso: str,
) -> tuple[str, float, int, str]:
    rating = 0.0
    rating_count = 0
    found_source = ""

    snap_hit = snap_by_did.get(did) if did else None
    if snap_hit is None:
        for cand_t in (title, (cat_row or {}).get("original_title") or ""):
            nk = norm_title(cand_t)
            if nk and nk in snap_by_norm:
                snap_hit = snap_by_norm[nk]
                break
    if snap_hit is not None:
        if not did and snap_hit.get("douban_id"):
            did = str(snap_hit["douban_id"])
        return did, float(snap_hit.get("rating") or 0.0), int(snap_hit.get("rating_count") or 0), "snapshot"

    if http_budget[0] < max_http:
        last_chk_dt = parse_iso_dt(chk_rec.get("checked_at"))
        in_cooldown = last_chk_dt is not None and (now_dt - last_chk_dt).total_seconds() < 86400
        created_dt = parse_iso_dt(sub.get("created_at"))
        is_recent = created_dt is None or (now_dt - created_dt).days <= 180
        eligible_poll = force or (not in_cooldown and (is_recent or str(sub.get("source") or "") == "auto_hotlist" or bool(did)))
        if eligible_poll:
            if http_budget[0] > 0 and service.request_delay > 0:
                time.sleep(service.request_delay)
            http_budget[0] += 1
            try:
                if did and hasattr(douban, "fetch_tv_detail"):
                    det = douban.fetch_tv_detail(did)
                    if det:
                        rating = float(det.get("rating") or 0.0)
                        rating_count = int(det.get("rating_count") or 0)
                        found_source = "detail"
                elif hasattr(douban, "search_tv_rating"):
                    hit = douban.search_tv_rating(title, year=(cat_row or {}).get("year"))
                    if hit:
                        did = str(hit.get("douban_id") or did)
                        rating = float(hit.get("rating") or 0.0)
                        rating_count = int(hit.get("rating_count") or 0)
                        found_source = "search"
            except Exception as exc:
                logger.debug("查询豆瓣评分失败 (%s / tmdb=%s): %s", title, tid, exc)
            rating_checks[str(tid)] = {"checked_at": now_iso, "douban_id": did, "rating": round(rating, 1)}
    return did, rating, rating_count, found_source


def check_low_rating_subscriptions(
    service: Any,
    *,
    douban_snapshot: list[dict[str, Any]] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Scan active TV subscriptions for Douban ratings below threshold and queue pending alerts."""
    cd2_cfg = service.settings_repo.get("clouddrive2")
    hl_cfg = service.get_config()
    if not force and not bool(cd2_cfg.get("low_rating_enabled", True)):
        return {"status": "disabled", "checked": 0, "flagged": 0}

    raw_min = cd2_cfg.get("low_rating_min_score")
    min_score = float(hl_cfg.get("min_rating", 6.5))
    if raw_min is not None and str(raw_min).strip() != "":
        try:
            val = float(raw_min)
            if val > 0:
                min_score = round(val, 1)
        except (TypeError, ValueError):
            pass
    if min_score <= 0:
        return {"status": "skipped_no_threshold", "checked": 0, "flagged": 0}

    active_subs = [s for s in service.subs_repo.list(status="active") if str(s.get("tmdb_kind") or "tv") == "tv"]
    active_keys = {(int(s["tmdb_id"]), "tv") for s in active_subs}

    existing_map: dict[tuple[int, str], dict[str, Any]] = {}
    for row in service.low_rating_alerts_repo.list(status="all"):
        key = (int(row["tmdb_id"]), str(row.get("tmdb_kind") or "tv"))
        existing_map[key] = row
        if row["status"] == "pending" and key not in active_keys:
            sub_chk = service.subs_repo.get(key[0], key[1])
            if sub_chk is None or sub_chk.get("status") == "ignored":
                service.low_rating_alerts_repo.delete_pending_by_tmdb(key[0], key[1])

    if not active_subs:
        return {"status": "ok", "checked": 0, "flagged": 0, "min_rating": min_score}

    state_cur = service.settings_repo.get("hotlist_state") or {}
    resolved_cache: dict[str, dict[str, Any]] = dict(state_cur.get("resolved") or {})
    rating_checks: dict[str, dict[str, Any]] = dict(state_cur.get("rating_checks") or {})
    tmdb_to_did = {
        int(cv["tmdb_id"]): str(ck)
        for ck, cv in resolved_cache.items()
        if str(ck).isdigit() and isinstance(cv, dict) and cv.get("tmdb_id")
    }
    snap_by_did, snap_by_norm = _build_douban_snapshot_index(douban_snapshot)

    douban = service.get_douban_client()
    now_dt, now_iso = datetime.now(timezone.utc), utc_now_iso()
    max_http, http_budget = (20 if force else 8), [0]
    checked, flagged = 0, 0

    ordered_subs = sorted(
        active_subs,
        key=lambda s: (str(s.get("source") or "") == "auto_hotlist", int(s.get("id") or 0)),
        reverse=True,
    )
    for sub in ordered_subs:
        tid = int(sub["tmdb_id"])
        prev_alert = existing_map.get((tid, "tv"))
        if prev_alert is not None and prev_alert["status"] in ("kept", "dropped"):
            continue
        cat_row = service.catalog_repo.get(tid, "tv")
        title = str(sub.get("title") or (cat_row or {}).get("title") or "").strip()
        if not title:
            continue
        chk_rec = rating_checks.get(str(tid)) or {}
        did_init = (
            tmdb_to_did.get(tid)
            or str(chk_rec.get("douban_id") or "").strip()
            or str((prev_alert or {}).get("douban_id") or "").strip()
        )
        did, rating, rating_count, found_source = _lookup_sub_douban_rating(
            service,
            sub=sub,
            tid=tid,
            title=title,
            cat_row=cat_row,
            did=did_init,
            chk_rec=chk_rec,
            snap_by_did=snap_by_did,
            snap_by_norm=snap_by_norm,
            douban=douban,
            rating_checks=rating_checks,
            http_budget=http_budget,
            max_http=max_http,
            force=force,
            now_dt=now_dt,
            now_iso=now_iso,
        )
        if found_source:
            checked += 1
        if rating > 0.0 and rating < min_score:
            emby_path, cloud_path = "", ""
            if service.cd2_cleanup_service is not None:
                _, emby_path, cloud_path = service.cd2_cleanup_service.resolve_media_cloud_path(tid, tmdb_kind="tv")
            service.low_rating_alerts_repo.upsert_pending(
                {
                    "tmdb_id": tid,
                    "tmdb_kind": "tv",
                    "title": title,
                    "douban_id": did,
                    "douban_rating": rating,
                    "douban_rating_count": rating_count,
                    "min_rating": min_score,
                    "emby_path": emby_path,
                    "cloud_path": cloud_path,
                }
            )
            flagged += 1
        elif rating >= min_score and prev_alert is not None and prev_alert["status"] == "pending":
            service.low_rating_alerts_repo.delete_pending_by_tmdb(tid, "tv")

    if len(rating_checks) > MAX_RATING_CHECK_ENTRIES:
        ordered_rc = sorted(
            rating_checks.keys(),
            key=lambda k: str((rating_checks.get(k) or {}).get("checked_at") or ""),
            reverse=True,
        )[:MAX_RATING_CHECK_ENTRIES]
        rating_checks = {k: rating_checks[k] for k in ordered_rc}

    state_cur["rating_checks"] = rating_checks
    service.settings_repo.set("hotlist_state", state_cur)
    return {"status": "ok", "checked": checked, "http_queries": http_budget[0], "flagged": flagged, "min_rating": min_score}

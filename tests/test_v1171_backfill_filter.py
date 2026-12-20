"""Tests for v1.17.1 backfill stale non-pack filtering."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

from app.clients.rss import RssItem
from app.domain.parser import parse_torrent_title
from app.main import create_app
from app.services.rss_ingest_service import _is_stale_backfill_non_pack


def test_is_stale_backfill_non_pack_rules() -> None:
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    old_pub = format_datetime(now - timedelta(days=45))
    very_old_pub = format_datetime(now - timedelta(days=300))
    recent_pub = format_datetime(now - timedelta(days=3))

    ep_single = parse_torrent_title(
        "[动漫]The Ramparts of Ice S01 2026 1080p NF WEB-DL AAC2.0 H264-HHWEB[冰之城墙 | 第07集]",
        site_name="hhanclub",
    )
    assert ep_single.is_complete_pack is False
    assert _is_stale_backfill_non_pack(ep_single, old_pub, now_utc=now) is True
    assert _is_stale_backfill_non_pack(ep_single, recent_pub, now_utc=now) is False
    assert _is_stale_backfill_non_pack(ep_single, "", now_utc=now) is False

    partial_range = parse_torrent_title(
        "[电视剧]The Gilded Age S03 2022 1080p Max WEB-DL DDP5.1 Atmos H264-HHWEB[镀金时代 第三季 | 第01-03集]",
        site_name="hhanclub",
    )
    assert partial_range.is_complete_pack is False
    assert _is_stale_backfill_non_pack(partial_range, very_old_pub, now_utc=now) is True

    full_pack = parse_torrent_title(
        "[电视剧]The Gilded Age S02 2022 2160p Max WEB-DL DDP5.1 Atmos HDR H.265-HHWEB[镀金时代 第二季 | 全8集]",
        site_name="hhanclub",
    )
    assert full_pack.is_complete_pack is True
    assert _is_stale_backfill_non_pack(full_pack, very_old_pub, now_utc=now) is False


def test_search_missing_via_rss_drops_stale_non_packs_keeps_packs_and_recent(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    feed = c.feeds_repo.create(
        name="hhanclub",
        url="https://hhanclub.net/torrentrss.php?passkey=testkey&rows=50&linktype=dl",
        for_chase=True,
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 81723,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "镀金时代",
            "original_title": "The Gilded Age",
            "aliases": ["镀金时代", "The Gilded Age"],
        }
    )
    c.tmdb_resolver.refresh_indexes()

    now = datetime.now(timezone.utc)
    old_pub = format_datetime(now - timedelta(days=120))
    recent_pub = format_datetime(now - timedelta(days=2))
    fake_items = [
        RssItem(
            guid_key="old-partial",
            title="[电视剧]The Gilded Age S03 2022 1080p Max WEB-DL DDP5.1 H264-HHWEB[镀金时代 第三季 | 第01-03集]",
            download_url="https://hhanclub.net/download.php?id=1",
            category="电视剧",
            pub_date=old_pub,
            enclosure_bytes=3_000_000_000,
        ),
        RssItem(
            guid_key="old-complete-pack",
            title="[电视剧]The Gilded Age S02 2022 2160p Max WEB-DL DDP5.1 HDR H.265-HHWEB[镀金时代 第二季 | 全8集]",
            download_url="https://hhanclub.net/download.php?id=2",
            category="电视剧",
            pub_date=old_pub,
            enclosure_bytes=40_000_000_000,
        ),
        RssItem(
            guid_key="recent-ep",
            title="[电视剧]The Gilded Age S04 2026 2160p Max WEB-DL DDP5.1 HDR H.265-HHWEB[镀金时代 第四季 | 第07集]",
            download_url="https://hhanclub.net/download.php?id=3",
            category="电视剧",
            pub_date=recent_pub,
            enclosure_bytes=5_000_000_000,
        ),
    ]

    monkeypatch.setattr(c.rss_client, "fetch_feed", lambda url, **kw: fake_items)
    c.wall_service.rss_ingest._run_auto_download_cb = lambda **kw: {"pushed": 0}

    res = c.wall_service.search_missing_via_rss(81723, "镀金时代", force=True)
    assert res["fetched"] == 2

    stored = {r["guid_key"] for r in c.rss_items_repo.list(feed_ids=[int(feed["id"])], limit=50)}
    assert stored == {"old-complete-pack", "recent-ep"}
    assert "old-partial" not in stored

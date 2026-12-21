"""Tests for v1.18.0 NexusPHP Cookie search, seeder-aware selection, and slow-torrent cross-site failover."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.clients.nexusphp_search import CookieExpiredError, parse_nexusphp_torrents_html
from app.clients.rss import RssItem
from app.domain.parser import parse_torrent_title
from app.main import create_app
from app.services.qb_manager_service import SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS, SLOW_FAILOVER_SECONDS
from app.services.rss_ingest_service import _filter_rss_search_items_by_query, _is_stale_backfill_non_pack

_SAMPLE_AUDIENCES_HTML = """
<html><body>
<table class="torrents" cellspacing="0" cellpadding="5" width="100%">
  <tr>
    <td class="colhead">类型</td>
    <td class="colhead">标题</td>
    <td class="colhead">评论</td>
    <td class="colhead">存活时间</td>
    <td class="colhead">大小</td>
    <td class="colhead">做种数</td>
    <td class="colhead">下载数</td>
    <td class="colhead">完成数</td>
  </tr>
  <tr>
    <td class="rowfollow nowrap"><a href="?cat=405"><img alt="动漫" title="动漫" /></a></td>
    <td class="rowfollow" width="100%" align="left">
      <table class="torrentname" width="100%">
        <tr>
          <td class="embedded">
            <a title="The Ramparts of Ice 2026 S01E02 1080p CR WEB-DL AVC AAC-ADWeb" href="details.php?id=500002&amp;hit=1">
              <b>The Ramparts of Ice 2026 S01E02 1080p CR...</b>
            </a>
            <br />
            <span class="tags">官方</span><span class="tags">中字</span>
            冰之城墙 第02集
          </td>
          <td width="80" class="embedded">
            <a href="download.php?id=500002"><img class="download" alt="download" /></a>
          </td>
        </tr>
      </table>
    </td>
    <td class="rowfollow">0</td>
    <td class="rowfollow nowrap"><span title="2026-04-12 20:15:00">2月前</span></td>
    <td class="rowfollow">910.65<br />MB</td>
    <td class="rowfollow" align="center"><b><a href="details.php?id=500002&amp;dllist=1#seeders">18</a></b></td>
    <td class="rowfollow">1</td>
    <td class="rowfollow">120</td>
  </tr>
  <tr>
    <td class="rowfollow nowrap"><a href="?cat=405"><img alt="动漫" title="动漫" /></a></td>
    <td class="rowfollow" width="100%" align="left">
      <table class="torrentname" width="100%">
        <tr>
          <td class="embedded">
            <a title="The Ramparts of Ice 2026 S01E07 1080p CR WEB-DL AVC AAC-ADWeb" href="details.php?id=500007&amp;hit=1">
              <b>The Ramparts of Ice 2026 S01E07 1080p CR WEB-DL AVC AAC-ADWeb</b>
            </a>
            <br />
            冰之城墙 第07集
          </td>
          <td width="80" class="embedded"></td>
        </tr>
      </table>
    </td>
    <td class="rowfollow">0</td>
    <td class="rowfollow nowrap"><span title="2026-05-17 20:15:00">1月前</span></td>
    <td class="rowfollow">1.05 GB</td>
    <td class="rowfollow" align="center"><span class="red">0</span></td>
    <td class="rowfollow">0</td>
    <td class="rowfollow">3</td>
  </tr>
</table>
</body></html>
"""


def test_parse_nexusphp_torrents_html_extracts_titles_seeders_and_urls() -> None:
    items = parse_nexusphp_torrents_html(_SAMPLE_AUDIENCES_HTML, site_origin="https://audiences.me", feed_id=1)
    assert len(items) == 2

    first = items[0]
    assert first.title == "The Ramparts of Ice 2026 S01E02 1080p CR WEB-DL AVC AAC-ADWeb[冰之城墙 第02集]"
    assert first.download_url == "https://audiences.me/download.php?id=500002"
    assert first.category == "动漫"
    assert first.pub_date == "2026-04-12 20:15:00"
    assert first.seeders == 18
    assert first.enclosure_bytes == int(910.65 * 1024 * 1024)

    second = items[1]
    assert second.download_url == "https://audiences.me/download.php?id=500007"
    assert second.seeders == 0
    assert second.enclosure_bytes == int(1.05 * 1024**3)


def test_parse_nexusphp_detects_expired_cookie_and_cf_challenge() -> None:
    login_html = '<html><body><form action="takelogin.php" method="post"><input name="password"></form></body></html>'
    with pytest.raises(CookieExpiredError):
        parse_nexusphp_torrents_html(login_html, site_origin="https://audiences.me")

    cf_html = "<html><head><title>Just a moment...</title></head><body>cf-challenge</body></html>"
    with pytest.raises(RuntimeError, match="人机验证"):
        parse_nexusphp_torrents_html(cf_html, site_origin="https://audiences.me")


def test_stale_backfill_filter_respects_live_seeders() -> None:
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    old_pub = "2026-04-12 20:15:00"
    ep = parse_torrent_title(
        "The Ramparts of Ice 2026 S01E02 1080p CR WEB-DL AVC AAC-ADWeb[冰之城墙 第02集]",
        site_name="audiences",
    )
    # Blind RSS (-1) drops >14d non-pack
    assert _is_stale_backfill_non_pack(ep, old_pub, seeders=-1, now_utc=now) is True
    # Known 0 seeders always dropped
    assert _is_stale_backfill_non_pack(ep, format_datetime(now - timedelta(hours=2)), seeders=0, now_utc=now) is True
    # Known >=2 seeders kept even if >14d old
    assert _is_stale_backfill_non_pack(ep, old_pub, seeders=18, now_utc=now) is False


def test_rss_search_relevance_guard_blocks_ubits_unrelated_pollution() -> None:
    unrelated = [
        RssItem("g1", "Some.Random.Movie.2026.2160p.WEB-DL-UBWEB[无关电影]", "电影", "", "https://ubits.club/d=1", 1000),
        RssItem("g2", "Another.Show.S01E01.1080p-UBWEB[无关剧集]", "剧集", "", "https://ubits.club/d=2", 1000),
    ]
    assert _filter_rss_search_items_by_query(unrelated, "冰之城墙") == []
    relevant = [
        *unrelated,
        RssItem("g3", "The.Ramparts.of.Ice.2026.S01E02.1080p-UBWEB[冰之城墙 第02集]", "动漫", "", "https://ubits.club/d=3", 1000),
    ]
    kept = _filter_rss_search_items_by_query(relevant, "冰之城墙")
    assert [it.guid_key for it in kept] == ["g3"]


def test_feed_cookie_api_masks_secret_and_supports_test_search(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container
    client = TestClient(app)

    r_create = client.post(
        "/api/rss/feeds",
        json={
            "name": "audiences",
            "url": "https://audiences.me/torrentrss.php?rows=50&rsskey=secret123",
            "site_cookie": "c_secure_uid=abc; c_secure_pass=xyz",
        },
    )
    assert r_create.status_code == 200
    body = r_create.json()
    assert body["has_cookie"] is True
    assert "site_cookie" not in body
    assert "c_secure_pass" not in r_create.text
    fid = body["id"]

    monkeypatch.setattr(
        c.wall_service.rss_ingest.nexusphp_search,
        "search",
        lambda origin, kw, **kw_args: parse_nexusphp_torrents_html(
            _SAMPLE_AUDIENCES_HTML, site_origin=origin, feed_id=fid
        ),
    )
    r_test = client.post(f"/api/rss/feeds/{fid}/test-search", json={"keyword": "冰之城墙"})
    assert r_test.status_code == 200
    assert r_test.json()["count"] == 2
    assert r_test.json()["live_count"] == 1

    # Clear cookie
    r_clear = client.patch(f"/api/rss/feeds/{fid}", json={"site_cookie": ""})
    assert r_clear.status_code == 200
    assert r_clear.json()["has_cookie"] is False

    r_test_missing = client.post(f"/api/rss/feeds/{fid}/test-search", json={})
    assert r_test_missing.status_code == 400


def test_seeder_ranking_cookie_download_and_slow_cross_site_failover(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    # Enable live mode for auto-download & qb-manager
    c.settings_repo.set(
        "mode",
        {
            "auto_download_dry_run": False,
            "qb_manager_dry_run": False,
            "renamer_dry_run": True,
            "cd2_cleanup_dry_run": True,
        },
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", username="u", password="p", enabled=True)
    c.settings_repo.set(
        "download_target",
        {
            "qb_client": "qb1",
            "category": "anime",
            "save_path": "/downloads/anime",
            "add_paused": False,
            "min_free_disk_gb": 0,
            "targets": [
                {
                    "id": "t1",
                    "qb_client": "qb1",
                    "category": "anime",
                    "save_path": "/downloads/anime",
                    "categories": ["anime"],
                    "add_paused": False,
                    "enabled": True,
                }
            ],
        },
    )

    f_hh = c.feeds_repo.create(
        name="hhanclub",
        url="https://hhanclub.net/torrentrss.php?passkey=hh1&rows=50&linktype=dl",
        site_origin="https://hhanclub.net",
        for_chase=True,
    )
    f_ad = c.feeds_repo.create(
        name="audiences",
        url="https://audiences.me/torrentrss.php?rsskey=ad1&rows=50&linktype=dl",
        site_origin="https://audiences.me",
        for_chase=True,
        site_cookie="c_secure_uid=ad_cookie_secret",
    )

    c.catalog_repo.upsert(
        {
            "tmdb_id": 283428,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "冰之城墙",
            "original_title": "氷の城壁",
            "aliases": ["冰之城墙", "氷の城壁", "The Ramparts of Ice"],
            "aired_episodes": [{"season": 1, "episode": i} for i in range(1, 27)],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 283428,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "冰之城墙",
            "target_spec_key": "CR:1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "sdr_fallback": True,
            "status": "active",
        }
    )
    c.tmdb_resolver.refresh_indexes()

    # 1) Seeder-aware ranking: E08 has hhanclub (seeders=1) vs audiences (seeders=22) -> audiences wins & passes cookie
    ep8_hh = "[动漫]The Ramparts of Ice 2026 S01E08 1080p CR WEB-DL AAC H264-HHWEB[冰之城墙 第08集]"
    ep8_ad = "The Ramparts of Ice 2026 S01E08 1080p CR WEB-DL AVC AAC-ADWeb[冰之城墙 第08集]"
    c.rss_items_repo.upsert_items(
        int(f_hh["id"]),
        "hhanclub",
        [
            {
                "guid_key": "hh-e08",
                "raw_title": ep8_hh,
                "rss_category": "动漫",
                "pub_date": "",
                "download_url": "https://hhanclub.net/download.php?id=801",
                "enclosure_bytes": 950_000_000,
                "seeders": 1,
                "tmdb_id": 283428,
                "tmdb_kind": "tv",
            }
        ],
    )
    c.rss_items_repo.upsert_items(
        int(f_ad["id"]),
        "audiences",
        [
            {
                "guid_key": "ad-e08",
                "raw_title": ep8_ad,
                "rss_category": "动漫",
                "pub_date": "",
                "download_url": "https://audiences.me/download.php?id=802",
                "enclosure_bytes": 940_000_000,
                "seeders": 22,
                "tmdb_id": 283428,
                "tmdb_kind": "tv",
            }
        ],
    )

    pushed_calls: list[dict[str, Any]] = []
    deleted_hashes: list[str] = []
    live_torrents: list[Any] = []

    def _fake_add_torrent(cfg: dict[str, Any], **kwargs: Any) -> str:
        pushed_calls.append(kwargs)
        h = f"hash_{len(pushed_calls):040x}"[:40]
        live_torrents.append(
            SimpleNamespace(
                hash=h,
                name=kwargs.get("urls", ""),
                category="anime",
                save_path="/downloads/anime",
                state="downloading",
                progress=0.0,
                dlspeed=500_000,
                num_seeds=10,
                added_on=1_700_000_000,
                completion_on=0,
                amount_left=900_000_000,
                total_size=900_000_000,
                size=900_000_000,
                tags="",
            )
        )
        return h

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, **kw: list(live_torrents))
    monkeypatch.setattr(c.qb_pool, "list_torrent_trackers", lambda cfg, h: [])
    monkeypatch.setattr(c.qb_pool, "add_torrent", _fake_add_torrent)
    monkeypatch.setattr(
        c.qb_pool,
        "delete_torrent",
        lambda cfg, h, delete_files=True: (
            deleted_hashes.append(h),
            live_torrents[:] if False else None,
        ),
    )
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))

    res_dl = c.wall_service.run_auto_download(only_tmdb=(283428, "tv"))
    assert res_dl["pushed"] == 1
    assert pushed_calls[0]["urls"] == "https://audiences.me/download.php?id=802"
    assert pushed_calls[0]["cookie"] == "c_secure_uid=ad_cookie_secret"

    # 2) Slow-torrent cross-site failover: E02 stuck on hhanclub -> keep if no alt, switch to audiences once alt exists
    slow_hash = "a" * 40
    ep2_hh = "[动漫]The Ramparts of Ice 2026 S01E02 1080p CR WEB-DL AAC H264-HHWEB[冰之城墙 第02集]"
    dl_e02 = c.downloads_repo.create(
        {
            "tmdb_id": 283428,
            "tmdb_kind": "tv",
            "title": "冰之城墙",
            "season": 1,
            "episodes": [2],
            "spec_key": "CR:1080p:SDR",
            "match_level": 2,
            "torrent_hash": slow_hash,
            "qb_client": "qb1",
            "category": "anime",
            "save_path": "/downloads/anime",
            "raw_title": ep2_hh,
            "site_name": "hhanclub",
            "download_url": "https://hhanclub.net/download.php?id=201",
            "resolution": "1080p",
            "quality_tier": 3,
            "quality_score": 50,
            "status": "pushed",
        }
    )
    slow_torrent = SimpleNamespace(
        hash=slow_hash,
        name=ep2_hh,
        category="anime",
        save_path="/downloads/anime",
        state="stalledDL",
        progress=0.04,
        dlspeed=4 * 1024,
        num_seeds=0,
        added_on=1_700_000_000,
        completion_on=0,
        amount_left=850_000_000,
        total_size=900_000_000,
        size=900_000_000,
        tags="",
    )
    live_torrents.append(slow_torrent)

    # First check: records slow start time, does not delete yet
    fake_clock = [2_000_000.0]
    monkeypatch.setattr("app.services.qb_manager_service.time.time", lambda: fake_clock[0])
    # Mock search_missing_via_rss returning 0 on first pass (no alt available yet)
    monkeypatch.setattr(
        c.wall_service.rss_ingest.nexusphp_search,
        "search",
        lambda origin, kw, **kw_args: [],
    )
    r1 = c.qb_manager_service.run_cycle()
    assert r1["clients"]["qb1"]["failover"] == 0
    assert slow_hash not in deleted_hashes

    # Advance 35 minutes with still NO alternative -> must NOT delete slow torrent
    fake_clock[0] += SLOW_FAILOVER_SECONDS + 300
    r2 = c.qb_manager_service.run_cycle()
    assert r2["clients"]["qb1"]["failover"] == 0
    assert slow_hash not in deleted_hashes

    # Now audiences ADWeb E02 appears via Cookie search (past search cooldown)
    fake_clock[0] += SLOW_FAILOVER_SEARCH_COOLDOWN_SECONDS + 300
    monkeypatch.setattr(
        c.wall_service.rss_ingest.nexusphp_search,
        "search",
        lambda origin, kw, **kw_args: parse_nexusphp_torrents_html(
            _SAMPLE_AUDIENCES_HTML, site_origin=origin, feed_id=int(f_ad["id"])
        ),
    )

    def _delete_and_drop(cfg: dict[str, Any], h: str, delete_files: bool = True) -> None:
        deleted_hashes.append(h)
        live_torrents[:] = [x for x in live_torrents if x.hash != h]

    monkeypatch.setattr(c.qb_pool, "delete_torrent", _delete_and_drop)

    r3 = c.qb_manager_service.run_cycle()
    assert r3["clients"]["qb1"]["failover"] == 1
    assert slow_hash in deleted_hashes
    old_row = c.downloads_repo.get(int(dl_e02["id"]))
    assert old_row is not None and old_row["status"] == "failed"
    # Verify audiences ADWeb E02 was immediately pushed with cookie
    ad_e02_push = [p for p in pushed_calls if p["urls"] == "https://audiences.me/download.php?id=500002"]
    assert len(ad_e02_push) == 1
    assert ad_e02_push[0]["cookie"] == "c_secure_uid=ad_cookie_secret"

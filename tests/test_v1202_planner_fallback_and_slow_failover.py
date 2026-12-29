"""Regression tests for v1.20.2: candidate shadowing fallback and hardened slow-torrent failover."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.container import build_container
from app.db.connection import Database
from app.services.qb_manager_service import SLOW_FAILOVER_SECONDS


def _setup_env(tmp_path: Path):
    db = Database(tmp_path / "media_hub.db")
    c = build_container(db, data_dir=tmp_path)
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
            "category": "web",
            "save_path": "/downloads/web",
            "add_paused": False,
            "min_free_disk_gb": 50,
        },
    )
    return db, c


def test_ep_bucket_falls_back_past_cleaned_top_candidate(tmp_path: Path, monkeypatch) -> None:
    """An already-pushed 'cleaned' top candidate must not shadow healthy unpushed alternatives."""
    _, c = _setup_env(tmp_path)
    f_hh = c.feeds_repo.create(
        name="hhanclub",
        url="https://hhanclub.net/torrentrss.php?passkey=hh",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )
    f_mt = c.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?dl=1",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )

    c.catalog_repo.upsert(
        {
            "tmdb_id": 207347,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "青之箱",
            "original_title": "アオのハコ",
            "year": 2024,
            "number_of_seasons": 1,
            "seasons_meta": {
                "counts": {"1": 37},
                "last_aired": {"season": 1, "episode": 36},
                "s1_episodes": [
                    {"episode_number": i, "air_date": f"2024-10-{min(i, 28):02d}"} for i in range(1, 26)
                ]
                + [{"episode_number": i, "air_date": f"2026-10-{min(i - 25, 28):02d}"} for i in range(26, 37)],
            },
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 207347,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "青之箱",
            "target_spec_key": "CR:1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "target_platform": "CR",
            "status": "active",
        }
    )
    c.renamer_repo.create_rule(
        {
            "name": "青之箱 S02",
            "enabled": True,
            "mode": "offset",
            "source_season": 2,
            "target_season": 1,
            "episode_offset": 25,
            "tmdb_id": 207347,
        }
    )

    hh_title = "Blue Box S02 2024 1080p NF WEB-DL H.264 DDP5.1-HHWEB[青之箱 第二季 | 第05集]"
    mt_title = "Blue Box S02E30 1080p NF WEB-DL DDP5.1 H.264-MWeb[青之箱 第二季 | 第2季第30集]"

    # Historical cleaned download for hh_title (missing from Emby and qB)
    c.downloads_repo.create(
        {
            "tmdb_id": 207347,
            "tmdb_kind": "tv",
            "title": "青之箱",
            "season": 1,
            "episodes": [30],
            "spec_key": "NF:1080p:SDR",
            "match_level": 1,
            "torrent_hash": "1" * 40,
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": hh_title,
            "site_name": "hhanclub",
            "download_url": "https://hhanclub.net/download.php?id=101",
            "resolution": "1080p",
            "quality_tier": 0,
            "quality_score": 87,
            "status": "cleaned",
            "cleanup_status": "cleaned",
        }
    )

    c.rss_items_repo.upsert_items(
        int(f_hh["id"]),
        "hhanclub",
        [
            {
                "guid_key": "gk_hh_e30",
                "raw_title": hh_title,
                "rss_category": "动漫",
                "pub_date": "2026-11-16 09:02:32",
                "download_url": "https://hhanclub.net/download.php?id=101",
                "enclosure_bytes": 1_160_000_000,
                "seeders": 6,
                "tmdb_id": 207347,
                "tmdb_kind": "tv",
            }
        ],
    )
    c.rss_items_repo.upsert_items(
        int(f_mt["id"]),
        "mteam",
        [
            {
                "guid_key": "gk_mt_e30",
                "raw_title": mt_title,
                "rss_category": "动漫",
                "pub_date": "2026-11-08 16:01:04",
                "download_url": "https://m-team.cc/dl/mt_e30.torrent",
                "enclosure_bytes": 1_030_000_000,
                "seeders": 19,
                "tmdb_id": 207347,
                "tmdb_kind": "tv",
            }
        ],
    )

    pushed_urls: list[str] = []
    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, **kw: [])
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(
        c.qb_pool,
        "add_torrent",
        lambda cfg, **kw: (pushed_urls.append(kw["urls"]), "2" * 40)[1],
    )

    res = c.wall_service.run_auto_download(only_tmdb=(207347, "tv"))
    assert res["pushed"] == 1
    assert pushed_urls == ["https://m-team.cc/dl/mt_e30.torrent"]

    # Second run: now mt_title is active ('pushed'), so neither candidate should be pushed again
    res2 = c.wall_service.run_auto_download(only_tmdb=(207347, "tv"))
    assert res2["pushed"] == 0


def test_pack_bucket_falls_back_past_cleaned_top_pack(tmp_path: Path, monkeypatch) -> None:
    """An already-pushed 'cleaned' season pack must not shadow an unpushed pack when episodes are missing."""
    _, c = _setup_env(tmp_path)
    f_hh = c.feeds_repo.create(
        name="hhanclub",
        url="https://hhanclub.net/torrentrss.php?passkey=hh",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )
    f_mt = c.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?dl=1",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )

    c.catalog_repo.upsert(
        {
            "tmdb_id": 900101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "测试剧",
            "year": 2026,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 6}, "last_aired": {"season": 1, "episode": 6}},
            "aired_episodes": [{"season": 1, "episode": i} for i in range(1, 7)],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 900101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "测试剧",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "status": "active",
        }
    )

    p1 = "Test Show S01 2026 Complete 2160p NF WEB-DL HDR H.265-HHWEB"
    p2 = "Test Show S01 2026 Complete 2160p NF WEB-DL HDR H.265-MWeb"
    c.downloads_repo.create(
        {
            "tmdb_id": 900101,
            "tmdb_kind": "tv",
            "title": "测试剧",
            "season": 1,
            "episodes": [1, 2, 3, 4, 5, 6],
            "spec_key": "2160p:HDR",
            "match_level": 2,
            "torrent_hash": "3" * 40,
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": p1,
            "site_name": "hhanclub",
            "download_url": "https://hhanclub.net/download.php?id=901",
            "resolution": "2160p",
            "quality_tier": 5,
            "quality_score": 90,
            "status": "cleaned",
            "cleanup_status": "cleaned",
        }
    )

    c.rss_items_repo.upsert_items(
        int(f_hh["id"]),
        "hhanclub",
        [
            {
                "guid_key": "gk_p1",
                "raw_title": p1,
                "rss_category": "剧集",
                "pub_date": "2026-12-20 00:00:00",
                "download_url": "https://hhanclub.net/download.php?id=901",
                "enclosure_bytes": 24 * 1024**3,
                "seeders": 10,
                "tmdb_id": 900101,
                "tmdb_kind": "tv",
            }
        ],
    )
    c.rss_items_repo.upsert_items(
        int(f_mt["id"]),
        "mteam",
        [
            {
                "guid_key": "gk_p2",
                "raw_title": p2,
                "rss_category": "剧集",
                "pub_date": "2026-12-20 00:00:00",
                "download_url": "https://m-team.cc/dl/p2.torrent",
                "enclosure_bytes": 22 * 1024**3,
                "seeders": 12,
                "tmdb_id": 900101,
                "tmdb_kind": "tv",
            }
        ],
    )

    pushed_urls: list[str] = []
    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, **kw: [])
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(
        c.qb_pool,
        "add_torrent",
        lambda cfg, **kw: (pushed_urls.append(kw["urls"]), "4" * 40)[1],
    )

    res = c.wall_service.run_auto_download(only_tmdb=(900101, "tv"))
    assert res["pushed"] == 1
    assert pushed_urls == ["https://m-team.cc/dl/p2.torrent"]


def test_recent_failed_candidate_persists_across_restart(tmp_path: Path, monkeypatch) -> None:
    """A torrent marked 'failed' in DB must stay excluded across restarts so it isn't re-pushed."""
    db, c1 = _setup_env(tmp_path)
    f_mt = c1.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?dl=1",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )

    c1.catalog_repo.upsert(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "野生的大魔王出现了！",
            "year": 2025,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 24}, "last_aired": {"season": 1, "episode": 24}},
        }
    )
    c1.subs_repo.upsert(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "野生的大魔王出现了！",
            "target_spec_key": "CR:1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "target_platform": "CR",
            "status": "active",
        }
    )
    c1.renamer_repo.create_rule(
        {
            "name": "野生的大魔王出现了！ S02",
            "enabled": True,
            "mode": "offset",
            "source_season": 2,
            "target_season": 1,
            "episode_offset": 12,
            "tmdb_id": 280042,
        }
    )

    slow_cr = "Yasei no Last Boss ga Arawareta S02E03 2026 1080p CR WEB-DL H264 AAC-AnimeS@ADWeb"
    fast_alt = "A Wild Last Boss Appeared S01E15 1080p friDay WEB-DL AAC2.0 H.264-MWeb"

    c1.downloads_repo.create(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "title": "野生的大魔王出现了！",
            "season": 1,
            "episodes": [15],
            "spec_key": "CR:1080p:SDR",
            "match_level": 2,
            "torrent_hash": "5" * 40,
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": slow_cr,
            "site_name": "mteam",
            "download_url": "https://m-team.cc/dl/slow_cr.torrent",
            "resolution": "1080p",
            "quality_tier": 3,
            "quality_score": 80,
            "status": "failed",
            "cleanup_status": "cleaned",
        }
    )
    c1.rss_items_repo.upsert_items(
        int(f_mt["id"]),
        "mteam",
        [
            {
                "guid_key": "gk_slow_cr",
                "raw_title": slow_cr,
                "rss_category": "动漫",
                "pub_date": "2026-11-01 00:00:00",
                "download_url": "https://m-team.cc/dl/slow_cr.torrent",
                "enclosure_bytes": 900_000_000,
                "seeders": 6,
                "tmdb_id": 280042,
                "tmdb_kind": "tv",
            },
            {
                "guid_key": "gk_fast_alt",
                "raw_title": fast_alt,
                "rss_category": "动漫",
                "pub_date": "2026-11-01 00:00:00",
                "download_url": "https://m-team.cc/dl/fast_alt.torrent",
                "enclosure_bytes": 900_000_000,
                "seeders": 17,
                "tmdb_id": 280042,
                "tmdb_kind": "tv",
            },
        ],
    )

    # Simulate container restart with a fresh ServiceContainer (empty in-memory _slow_titles)
    c2 = build_container(db, data_dir=tmp_path)
    assert c2.downloads_repo.has_recent_failed_title(slow_cr) is True

    pushed_urls: list[str] = []
    monkeypatch.setattr(c2.qb_pool, "list_torrents", lambda cfg, **kw: [])
    monkeypatch.setattr(c2.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(
        c2.qb_pool,
        "add_torrent",
        lambda cfg, **kw: (pushed_urls.append(kw["urls"]), "6" * 40)[1],
    )

    res = c2.wall_service.run_auto_download(only_tmdb=(280042, "tv"))
    assert res["pushed"] == 1
    assert pushed_urls == ["https://m-team.cc/dl/fast_alt.torrent"]

    # Expired failure (>24h ago) should no longer block
    old_iso = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    with db.transaction() as conn:
        conn.execute("UPDATE download_records SET updated_at = ?, created_at = ? WHERE raw_title = ?", (old_iso, old_iso, slow_cr))
    assert c2.downloads_repo.has_recent_failed_title(slow_cr) is False


def test_slow_failover_triggers_on_trickle_progress_and_spares_bursty_healthy(tmp_path: Path, monkeypatch) -> None:
    """Trickling >1% at ~10KB/s over 35m must trigger failover; averaging >=50KB/s must not."""
    _, c = _setup_env(tmp_path)
    f_mt = c.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?dl=1",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )

    c.catalog_repo.upsert(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "野生的大魔王出现了！",
            "year": 2025,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 24}, "last_aired": {"season": 1, "episode": 24}},
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "野生的大魔王出现了！",
            "target_spec_key": "CR:1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "target_platform": "CR",
            "status": "active",
        }
    )
    c.renamer_repo.create_rule(
        {
            "name": "野生的大魔王出现了！ S02",
            "enabled": True,
            "mode": "offset",
            "source_season": 2,
            "target_season": 1,
            "episode_offset": 12,
            "tmdb_id": 280042,
        }
    )

    slow_cr = "Yasei no Last Boss ga Arawareta S02E03 2026 1080p CR WEB-DL H264 AAC-AnimeS@ADWeb"
    fast_alt = "A Wild Last Boss Appeared S01E15 1080p friDay WEB-DL AAC2.0 H.264-MWeb"
    c.rss_items_repo.upsert_items(
        int(f_mt["id"]),
        "mteam",
        [
            {
                "guid_key": "gk_alt15",
                "raw_title": fast_alt,
                "rss_category": "动漫",
                "pub_date": "2026-11-01 00:00:00",
                "download_url": "https://m-team.cc/dl/fast_alt.torrent",
                "enclosure_bytes": 900_000_000,
                "seeders": 17,
                "tmdb_id": 280042,
                "tmdb_kind": "tv",
            }
        ],
    )

    slow_hash = "b" * 40
    c.downloads_repo.create(
        {
            "tmdb_id": 280042,
            "tmdb_kind": "tv",
            "title": "野生的大魔王出现了！",
            "season": 1,
            "episodes": [15],
            "spec_key": "CR:1080p:SDR",
            "match_level": 2,
            "torrent_hash": slow_hash,
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": slow_cr,
            "site_name": "mteam",
            "download_url": "https://m-team.cc/dl/slow_cr.torrent",
            "resolution": "1080p",
            "quality_tier": 3,
            "quality_score": 80,
            "status": "pushed",
        }
    )

    t_obj = SimpleNamespace(
        hash=slow_hash,
        name=slow_cr,
        category="web",
        save_path="/downloads/web",
        state="downloading",
        progress=0.10,
        dlspeed=10 * 1024,
        num_seeds=1,
        added_on=1_700_000_000,
        completion_on=0,
        amount_left=810_000_000,
        total_size=900_000_000,
        size=900_000_000,
        tags="",
    )
    live_torrents: list[Any] = [t_obj]
    deleted_hashes: list[str] = []
    pushed_urls: list[str] = []

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, **kw: list(live_torrents))
    monkeypatch.setattr(c.qb_pool, "list_torrent_trackers", lambda cfg, h: [])
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(
        c.qb_pool,
        "delete_torrent",
        lambda cfg, h, delete_files=True: (deleted_hashes.append(h), live_torrents.clear()),
    )
    monkeypatch.setattr(
        c.qb_pool,
        "add_torrent",
        lambda cfg, **kw: (pushed_urls.append(kw["urls"]), "c" * 40)[1],
    )

    fake_clock = [2_000_000.0]
    monkeypatch.setattr("app.services.qb_manager_service.time.time", lambda: fake_clock[0])

    # T=0: record start (prog=0.10)
    r0 = c.qb_manager_service.run_cycle()
    assert r0["clients"]["qb1"]["failover"] == 0

    # T=35m with bursty healthy average speed: prog 0.10 -> 0.30 (180MB in 2100s = 85KB/s >= 50KB/s)
    fake_clock[0] += SLOW_FAILOVER_SECONDS + 300
    t_obj.progress = 0.30
    r_burst = c.qb_manager_service.run_cycle()
    assert r_burst["clients"]["qb1"]["failover"] == 0
    assert slow_hash not in deleted_hashes

    # Next 15m: creeps 0.30 -> 0.315 (+1.5% trickle — previously reset timer!)
    fake_clock[0] += 900
    t_obj.progress = 0.315
    r_mid = c.qb_manager_service.run_cycle()
    assert r_mid["clients"]["qb1"]["failover"] == 0

    # Next 20m (total 35m since 0.30): prog 0.315 -> 0.325 (22.5MB in 2100s = 10.7KB/s < 50KB/s) -> MUST failover
    fake_clock[0] += 1200
    t_obj.progress = 0.325
    r_fail = c.qb_manager_service.run_cycle()
    assert r_fail["clients"]["qb1"]["failover"] == 1
    assert slow_hash in deleted_hashes
    assert pushed_urls == ["https://m-team.cc/dl/fast_alt.torrent"]



def test_slow_failover_preserves_original_on_push_failure_or_disk_full(tmp_path: Path, monkeypatch) -> None:
    """When replacement push fails or disk space is insufficient, keep the original torrent & files intact."""
    _, c = _setup_env(tmp_path)
    f_mt = c.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?dl=1",
        enabled=True,
        interval_seconds=600,
        use_proxy=False,
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 280099,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "保留进度剧",
            "year": 2026,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 12}, "last_aired": {"season": 1, "episode": 12}},
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 280099,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "保留进度剧",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "status": "active",
        }
    )
    slow_raw = "Keep.Progress.S01E03.2026.2160p.WEB-DL.HDR-SiteA"
    alt_raw = "Keep.Progress.S01E03.2026.2160p.WEB-DL.HDR-SiteB"
    c.rss_items_repo.upsert_items(
        int(f_mt["id"]),
        "mteam",
        [
            {
                "guid_key": "gk_alt_keep",
                "raw_title": alt_raw,
                "rss_category": "TV",
                "pub_date": "2026-11-01 00:00:00",
                "download_url": "https://m-team.cc/dl/alt_keep.torrent",
                "enclosure_bytes": 4_000_000_000,
                "seeders": 25,
                "tmdb_id": 280099,
                "tmdb_kind": "tv",
            }
        ],
    )
    slow_hash = "d" * 40
    dl = c.downloads_repo.create(
        {
            "tmdb_id": 280099,
            "tmdb_kind": "tv",
            "title": "保留进度剧",
            "season": 1,
            "episodes": [3],
            "spec_key": "2160p:HDR",
            "match_level": 2,
            "torrent_hash": slow_hash,
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": slow_raw,
            "site_name": "sitea",
            "download_url": "https://sitea.example/slow.torrent",
            "resolution": "2160p",
            "is_hdr": True,
            "quality_tier": 4,
            "quality_score": 4000,
            "status": "pushed",
        }
    )
    t_obj = SimpleNamespace(
        hash=slow_hash,
        name=slow_raw,
        category="web",
        save_path="/downloads/web",
        state="downloading",
        progress=0.80,
        dlspeed=0,
        num_seeds=0,
        added_on=1_700_000_000,
        completion_on=0,
        amount_left=800_000_000,
        total_size=4_000_000_000,
        size=4_000_000_000,
        tags="",
    )
    deleted_hashes: list[str] = []
    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, **kw: [t_obj])
    monkeypatch.setattr(c.qb_pool, "list_torrent_trackers", lambda cfg, h: [])
    monkeypatch.setattr(c.qb_pool, "delete_torrent", lambda cfg, h, delete_files=True: deleted_hashes.append(h))

    fake_clock = [3_000_000.0]
    monkeypatch.setattr("app.services.qb_manager_service.time.time", lambda: fake_clock[0])

    # Case 1: qB rejects replacement add_torrent
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(
        c.qb_pool,
        "add_torrent",
        lambda cfg, **kw: (_ for _ in ()).throw(RuntimeError("qBittorrent 拒绝添加")),
    )

    c.qb_manager_service.run_cycle()
    fake_clock[0] += SLOW_FAILOVER_SECONDS + 10
    r_rej = c.qb_manager_service.run_cycle()
    assert r_rej["clients"]["qb1"]["failover"] == 0
    assert r_rej["clients"]["qb1"]["failover_failed"] == 1
    assert deleted_hashes == []
    assert c.downloads_repo.get(int(dl["id"]))["status"] == "pushed"

    # Case 2: Disk space insufficient -> also preserves original
    c.wall_service.planner._failed_guids.clear()
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, **kw: 1 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (False, 1.0))
    monkeypatch.setattr(c.qb_pool, "add_torrent", lambda cfg, **kw: "e" * 40)
    fake_clock[0] += SLOW_FAILOVER_SECONDS + 10
    r_disk = c.qb_manager_service.run_cycle()
    assert r_disk["clients"]["qb1"]["failover"] == 0
    assert r_disk["clients"]["qb1"]["failover_failed"] == 1
    assert deleted_hashes == []
    assert c.downloads_repo.get(int(dl["id"]))["status"] == "pushed"

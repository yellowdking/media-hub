"""Tests for v1.21.8 hotlist duplicate-Emby and long-running catalog show guardrails."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from app.clients.douban import parse_douban_collection_item
from app.main import create_app
from app.services.hotlist_service import (
    find_same_title_emby_duplicate,
    is_long_running_catalog_show,
    latest_aired_anchor,
    strip_edition_suffix,
)


def test_strip_edition_suffix_and_emby_duplicate_detection() -> None:
    assert strip_edition_suffix("名侦探柯南（中配）") == "名侦探柯南"
    assert strip_edition_suffix("蜡笔小新 (国语版)") == "蜡笔小新"
    assert strip_edition_suffix("海贼王 普通话版") == "海贼王"

    emby_rows = [
        {"tmdb_id": 320594, "title": "名侦探柯南（中配）", "original_title": "", "year": 1996},
        {"tmdb_id": 999999, "title": "新剧重制", "original_title": "", "year": 2024},
    ]
    # Matches dub split entry with same base title and same year
    dup = find_same_title_emby_duplicate(
        {"tmdb_id": 30983, "title": "名侦探柯南", "original_title": "名探偵コナン", "year": 1996},
        emby_rows,
    )
    assert dup is not None and dup["tmdb_id"] == 320594

    # Does NOT match a remake from a completely different year
    no_dup = find_same_title_emby_duplicate(
        {"tmdb_id": 888888, "title": "新剧重制", "original_title": "", "year": 1998},
        emby_rows,
    )
    assert no_dup is None


def test_long_running_catalog_detection_and_anchor() -> None:
    ref = date(2026, 12, 27)

    # Classic 1000+ ep anime
    conan = {
        "year": 1996,
        "number_of_seasons": 1,
        "seasons_meta": {
            "first_air_date": "1996-01-08",
            "counts": {"1": 1284},
            "last_aired": {"season": 1, "episode": 1284},
        },
        "aired_episodes": [],
    }
    assert is_long_running_catalog_show(conan, today=ref) is True
    assert latest_aired_anchor(conan) == (1, 1284)

    # Multi-season long-running drama (8+ seasons, started >= 2 years ago)
    long_drama = {
        "year": 2015,
        "number_of_seasons": 9,
        "seasons_meta": {"first_air_date": "2015-05-01", "counts": {str(i): 12 for i in range(1, 10)}},
        "aired_episodes": [],
    }
    assert is_long_running_catalog_show(long_drama, today=ref) is True
    assert latest_aired_anchor(long_drama) == (9, 12)

    # Short prestige multi-season drama (e.g. Slow Horses: 6 seasons x 6 eps = 36 eps) is NOT gated
    short_prestige = {
        "year": 2022,
        "number_of_seasons": 6,
        "seasons_meta": {"first_air_date": "2022-04-01", "counts": {str(i): 6 for i in range(1, 7)}},
        "aired_episodes": [],
    }
    assert is_long_running_catalog_show(short_prestige, today=ref) is False

    # Brand new 2026 drama is NOT long-running
    new_show = {
        "year": 2026,
        "number_of_seasons": 1,
        "seasons_meta": {"first_air_date": "2026-10-01", "counts": {"1": 24}, "last_aired": {"season": 1, "episode": 12}},
        "aired_episodes": [],
    }
    assert is_long_running_catalog_show(new_show, today=ref) is False

    # 2025 short drama with 16 eps is NOT long-running
    recent_show = {
        "year": 2025,
        "number_of_seasons": 1,
        "seasons_meta": {"first_air_date": "2025-06-01", "counts": {"1": 16}},
        "aired_episodes": [],
    }
    assert is_long_running_catalog_show(recent_show, today=ref) is False


def test_hotlist_sync_guards_emby_duplicate_and_long_running_backfill(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "hl_guard.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
    c.settings_repo.set(
        "hotlist",
        {
            "enabled": True,
            "platforms": ["tencent"],
            "lists": ["tv_animation"],
            "top_n": 20,
            "min_rating": 6.5,
            "search_rss_on_subscribe": True,
        },
    )

    # Emby already has Conan (Chinese Dub) under tmdb=320594
    c.emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "emb-conan",
                "tmdb_id": 320594,
                "title": "名侦探柯南（中配）",
                "original_title": "",
                "year": 1996,
                "library_name": "日漫",
                "library_code": "anime",
                "category": "anime",
                "status": "Continuing",
                "path": "/media/名侦探柯南（中配）",
                "episode_count": 1284,
            }
        ],
        [],
    )

    class _FakeDouban:
        def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
            # Normal brand-new 2026 anime via Douban -> must subscribe only_new=False & run RSS backfill
            it = parse_douban_collection_item(
                {
                    "id": "39990001",
                    "title": "全新番剧测试",
                    "year": "2026",
                    "type": "tv",
                    "card_subtitle": "2026 / 日本 / 动画 奇幻",
                    "rating": {"count": 5000, "value": 8.4},
                },
                rank=1,
                collection_id=collection_id,
            )
            return [it] if it else []

        def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
            return None

    class _FakeCnPlatforms:
        def fetch_platform_items(self, platform_id: str) -> list[dict[str, Any]]:
            return [
                # 1) Conan -> resolves to 30983, duplicates Emby 320594
                {
                    "platform": platform_id,
                    "title": "名侦探柯南",
                    "raw_title": "名侦探柯南",
                    "is_animation": True,
                    "is_updating": True,
                    "is_nianfan": True,
                    "admit_single": True,
                    "in_resonance_pool": True,
                    "list_label": "腾讯动漫",
                    "rank": 2,
                },
                # 2) Long-running anime NOT in Emby -> must subscribe only_new=True & skip RSS backfill
                {
                    "platform": platform_id,
                    "title": "航海王",
                    "raw_title": "航海王",
                    "is_animation": True,
                    "is_updating": True,
                    "is_nianfan": True,
                    "admit_single": True,
                    "in_resonance_pool": True,
                    "list_label": "腾讯动漫",
                    "rank": 3,
                },
            ]

    class _FakeTmdb:
        def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
            if "柯南" in query:
                return [{"id": 30983, "name": "名侦探柯南", "original_name": "名探偵コナン", "first_air_date": "1996-01-08", "genre_ids": [16], "origin_country": ["JP"], "original_language": "ja", "popularity": 100.0}]
            if "航海王" in query:
                return [{"id": 37854, "name": "航海王", "original_name": "ワンピース", "first_air_date": "1999-10-20", "genre_ids": [16], "origin_country": ["JP"], "original_language": "ja", "popularity": 100.0}]
            if "全新番剧测试" in query:
                return [{"id": 900001, "name": "全新番剧测试", "original_name": "New Anime Test", "first_air_date": "2026-10-01", "genre_ids": [16], "origin_country": ["JP"], "original_language": "ja", "popularity": 50.0}]
            return []

        def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
            today_iso = date.today().isoformat()
            if tmdb_id == 30983:
                return {
                    "id": 30983,
                    "name": "名侦探柯南",
                    "original_name": "名探偵コナン",
                    "first_air_date": "1996-01-08",
                    "last_air_date": today_iso,
                    "status": "Returning Series",
                    "genres": [{"id": 16}],
                    "origin_country": ["JP"],
                    "original_language": "ja",
                    "number_of_seasons": 1,
                    "seasons": [{"season_number": 1, "episode_count": 1284, "air_date": "1996-01-08"}],
                    "last_episode_to_air": {"season_number": 1, "episode_number": 1284, "air_date": today_iso, "runtime": 24},
                }
            if tmdb_id == 37854:
                return {
                    "id": 37854,
                    "name": "航海王",
                    "original_name": "ワンピース",
                    "first_air_date": "1999-10-20",
                    "last_air_date": today_iso,
                    "status": "Returning Series",
                    "genres": [{"id": 16}],
                    "origin_country": ["JP"],
                    "original_language": "ja",
                    "number_of_seasons": 1,
                    "seasons": [{"season_number": 1, "episode_count": 1120, "air_date": "1999-10-20"}],
                    "last_episode_to_air": {"season_number": 1, "episode_number": 1120, "air_date": today_iso, "runtime": 24},
                }
            return {
                "id": 900001,
                "name": "全新番剧测试",
                "original_name": "New Anime Test",
                "first_air_date": today_iso,
                "last_air_date": today_iso,
                "status": "Returning Series",
                "genres": [{"id": 16}],
                "origin_country": ["JP"],
                "original_language": "ja",
                "number_of_seasons": 1,
                "seasons": [{"season_number": 1, "episode_count": 12, "air_date": today_iso}],
                "last_episode_to_air": {"season_number": 1, "episode_number": 4, "air_date": today_iso, "runtime": 24},
            }

    backfilled_tids: list[int] = []

    def _fake_search_missing(tid: int, title: str, **kw: Any) -> dict[str, Any]:
        backfilled_tids.append(int(tid))
        return {"fetched": 0, "skipped_cooldown": False}

    c.hotlist_service._injected_douban = _FakeDouban()
    c.hotlist_service._injected_cn_platforms = _FakeCnPlatforms()
    c.hotlist_service.request_delay = 0.0
    c.hotlist_service.backfill_delay = 0.0
    c.tmdb_resolver.get_tmdb_client = lambda: _FakeTmdb()
    c.wall_service.search_missing_via_rss = _fake_search_missing
    c.wall_service.run_auto_download = lambda **kw: {"pushed": 0, "upgraded": 0}

    # Ensure long-running items pass pre-TMDB old_year gate just like cn_platforms updating feed
    res = c.hotlist_service.sync_now(force=True)

    # 1) 30983 must NOT be subscribed because Emby already has 320594 名侦探柯南（中配） (1996)
    assert c.subs_repo.get(30983, "tv") is None
    items_by_tid = {it["tmdb_id"]: it for it in res["state"]["items"]}
    assert items_by_tid[30983]["action"] == "in_library"

    # 2) 37854 (One Piece, 1999, 1120 eps) subscribed with only_new=True anchored at S01E1120, and NOT backfilled
    sub_op = c.subs_repo.get(37854, "tv")
    assert sub_op is not None
    assert sub_op["only_new"] is True
    assert sub_op["anchor_season"] == 1
    assert sub_op["anchor_episode"] == 1120

    # 3) 900001 (new 2026 anime) subscribed normally with only_new=False and WAS backfilled
    sub_new = c.subs_repo.get(900001, "tv")
    assert sub_new is not None
    assert sub_new["only_new"] is False
    assert sub_new["anchor_season"] == 0
    assert sub_new["anchor_episode"] == 0

    assert 30983 not in backfilled_tids
    assert 37854 not in backfilled_tids
    assert 900001 in backfilled_tids

"""Tests for v1.20.6 hotlist TMDB disambiguation: alternative_titles, colon prefixes, and sequel tie-breaking."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.clients.douban import parse_douban_collection_item
from app.main import create_app
from app.services.hotlist_service import _extract_colon_prefix


class _FakeDouban:
    def __init__(self, collections: dict[str, list[dict[str, Any]]], details: dict[str, dict[str, Any]]) -> None:
        self.collections = collections
        self.details = details

    def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
        out = []
        for idx, raw in enumerate((self.collections.get(collection_id) or [])[:count], start=1):
            parsed = parse_douban_collection_item(raw, rank=idx, collection_id=collection_id)
            if parsed is not None:
                out.append(parsed)
        return out

    def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
        return self.details.get(douban_id)


class _FakeTmdb:
    def __init__(self, search_db: dict[str, list[dict[str, Any]]], details_db: dict[int, dict[str, Any]]) -> None:
        self._search_db = search_db
        self._details_db = details_db
        self.detail_calls: list[int] = []

    def search_tv(self, query: str, year: int | None = None, *, language: str | None = None) -> list[dict[str, Any]]:
        rows = self._search_db.get(query, [])
        if year is not None:
            filtered = [r for r in rows if str(r.get("first_air_date") or "").startswith(str(year))]
            if filtered:
                return filtered
        return rows

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        self.detail_calls.append(tmdb_id)
        return self._details_db[tmdb_id]


def test_extract_colon_prefix_specificity_guards() -> None:
    assert _extract_colon_prefix("Strike: The Running Grave") == "Strike"
    assert _extract_colon_prefix("斯特莱克探案集：奔跑的坟墓") == "斯特莱克探案集"
    # Too short ASCII prefix like "Re:" must not be extracted
    assert _extract_colon_prefix("Re:从零开始的异世界生活") == ""
    assert _extract_colon_prefix("没有冒号的标题") == ""


def test_hotlist_sequel_tiebreaker_beats_duplicate_stub_entry(tmp_path: Path) -> None:
    """《第二个信号》 must pick canonical Signal (64840, S2 in 2026) over duplicate stub (345097)."""
    app = create_app(db_path=tmp_path / "hl1.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
    c.settings_repo.set(
        "hotlist",
        {"enabled": True, "platforms": [], "lists": ["tv_korean"], "top_n": 20, "min_rating": 6.5, "search_rss_on_subscribe": False},
    )

    douban = _FakeDouban(
        collections={
            "tv_korean": [
                {
                    "id": "34607563",
                    "title": "第二个信号",
                    "year": "2026",
                    "type": "tv",
                    "card_subtitle": "2026 / 韩国 / 剧情 悬疑 犯罪 / 安泰镇 / 李帝勋",
                    "rating": {"count": 12000, "value": 9.1},
                }
            ]
        },
        details={
            "34607563": {
                "douban_id": "34607563",
                "title": "第二个信号",
                "original_title": "두번째 시그널",
                "aka": ["信号2", "信号 第二季", "Second Signal", "시그널 시즌 2"],
                "year": 2026,
                "countries_iso": ["KR"],
            }
        },
    )
    tmdb = _FakeTmdb(
        search_db={
            "두번째 시그널": [
                {"id": 345097, "name": "두번째 시그널", "original_name": "두번째 시그널", "first_air_date": "2026-12-07", "origin_country": ["KR"], "genre_ids": [], "popularity": 3.7},
                {"id": 64840, "name": "信号", "original_name": "시그널", "first_air_date": "2016-01-22", "origin_country": ["KR"], "genre_ids": [80, 18], "popularity": 36.4},
            ],
            "信号": [
                {"id": 64840, "name": "信号", "original_name": "시그널", "first_air_date": "2016-01-22", "origin_country": ["KR"], "genre_ids": [80, 18], "popularity": 36.4},
            ],
        },
        details_db={
            345097: {
                "id": 345097,
                "name": "두번째 시그널",
                "original_name": "두번째 시그널",
                "first_air_date": "2026-12-07",
                "status": "Returning Series",
                "number_of_seasons": 1,
                "number_of_episodes": 1,
                "vote_count": 0,
                "seasons": [{"season_number": 1, "air_date": "2026-12-07", "episode_count": 1}],
                "alternative_titles": {"results": []},
            },
            64840: {
                "id": 64840,
                "name": "信号",
                "original_name": "시그널",
                "first_air_date": "2016-01-22",
                "last_air_date": "2026-12-20",
                "status": "Returning Series",
                "origin_country": ["KR"],
                "genres": [{"id": 80, "name": "Crime"}, {"id": 18, "name": "Drama"}],
                "number_of_seasons": 2,
                "number_of_episodes": 24,
                "vote_count": 219,
                "seasons": [
                    {"season_number": 1, "air_date": "2016-01-22", "episode_count": 16},
                    {"season_number": 2, "air_date": "2026-12-07", "episode_count": 8},
                ],
                "alternative_titles": {"results": [{"title": "第二个信号"}, {"title": "Signal"}]},
            },
        },
    )

    c.hotlist_service._injected_douban = douban
    c.hotlist_service.request_delay = 0.0
    c.tmdb_resolver.get_tmdb_client = lambda: tmdb
    c.wall_service.run_auto_download = lambda **kw: {"pushed": 0, "upgraded": 0}

    res = c.hotlist_service.sync_now(force=True)
    assert res["subscribed_count"] == 1
    subs = c.subs_repo.list(status="active")
    assert len(subs) == 1
    assert subs[0]["tmdb_id"] == 64840


def test_hotlist_colon_subtitle_and_alternative_titles_matching(tmp_path: Path) -> None:
    """《斯特莱克探案集：奔跑的坟墓》 must resolve to Strike (72748) via colon prefix / alternative_titles."""
    app = create_app(db_path=tmp_path / "hl1.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
    c.settings_repo.set(
        "hotlist",
        {"enabled": True, "platforms": [], "lists": ["tv_american"], "top_n": 20, "min_rating": 6.5, "search_rss_on_subscribe": False},
    )

    douban = _FakeDouban(
        collections={
            "tv_american": [
                {
                    "id": "37110833",
                    "title": "斯特莱克探案集：奔跑的坟墓",
                    "year": "2026",
                    "type": "tv",
                    "card_subtitle": "2026 / 英国 / 剧情 悬疑 惊悚 犯罪 / 苏珊·塔利 / 汤姆·伯克",
                    "rating": {"count": 4500, "value": 8.2},
                }
            ]
        },
        details={
            "37110833": {
                "douban_id": "37110833",
                "title": "斯特莱克探案集：奔跑的坟墓",
                "original_title": "Strike: The Running Grave",
                "aka": ["伦敦神探：奔流之塚", "斯特莱克探案集第七季", "斯特莱克探案集7", "C.B. Strike"],
                "year": 2026,
                "countries_iso": ["GB"],
            }
        },
    )
    tmdb = _FakeTmdb(
        search_db={
            "Strike: The Running Grave": [
                {"id": 72748, "name": "神探科莫兰", "original_name": "Strike", "first_air_date": "2017-08-27", "origin_country": ["GB"], "genre_ids": [80, 18, 9648], "popularity": 32.3},
            ],
            "斯特莱克探案集": [
                {"id": 72748, "name": "神探科莫兰", "original_name": "Strike", "first_air_date": "2017-08-27", "origin_country": ["GB"], "genre_ids": [80, 18, 9648], "popularity": 32.3},
            ],
        },
        details_db={
            72748: {
                "id": 72748,
                "name": "神探科莫兰",
                "original_name": "Strike",
                "first_air_date": "2017-08-27",
                "last_air_date": "2026-12-20",
                "status": "Returning Series",
                "origin_country": ["GB"],
                "genres": [{"id": 80, "name": "Crime"}, {"id": 18, "name": "Drama"}],
                "number_of_seasons": 7,
                "number_of_episodes": 24,
                "vote_count": 300,
                "seasons": [{"season_number": 7, "air_date": "2026-12-06", "episode_count": 5}],
                "alternative_titles": {
                    "results": [
                        {"title": "斯特莱克探案集"},
                        {"title": "Strike: The Running Grave"},
                        {"title": "C.B. Strike"},
                    ]
                },
            }
        },
    )

    c.hotlist_service._injected_douban = douban
    c.hotlist_service.request_delay = 0.0
    c.tmdb_resolver.get_tmdb_client = lambda: tmdb
    c.wall_service.run_auto_download = lambda **kw: {"pushed": 0, "upgraded": 0}

    res = c.hotlist_service.sync_now(force=True)
    assert res["subscribed_count"] == 1
    subs = c.subs_repo.list(status="active")
    assert len(subs) == 1
    assert subs[0]["tmdb_id"] == 72748


def test_hotlist_alternative_titles_fallback_without_colon_prefix(tmp_path: Path) -> None:
    """Pure localized alias mismatch (no season suffix) must still resolve via TMDB alternative_titles."""
    app = create_app(db_path=tmp_path / "hl1.db", start_scheduler=False)
    c = app.state.container
    tmdb = _FakeTmdb(
        search_db={
            "伦敦神探": [
                {"id": 72748, "name": "神探科莫兰", "original_name": "Strike", "first_air_date": "2026-01-10", "origin_country": ["GB"], "genre_ids": [80, 18], "popularity": 30.0},
            ]
        },
        details_db={
            72748: {
                "id": 72748,
                "name": "神探科莫兰",
                "original_name": "Strike",
                "alternative_titles": {"results": [{"title": "伦敦神探"}]},
            }
        },
    )
    ok, raw = c.hotlist_service._score_tmdb_candidates(
        tmdb,
        queries=["伦敦神探"],
        season=1,
        douban_year=2026,
        countries_iso=["GB"],
        is_animation=False,
        current_year=2026,
    )
    assert ok is True
    assert raw is not None and raw["id"] == 72748
    assert 72748 in tmdb.detail_calls


def test_hotlist_season1_spinoff_does_not_misbind_to_parent_via_colon_prefix(tmp_path: Path) -> None:
    """A Season 1 spinoff titled 'Parent: Spinoff' must not extract colon prefix to bind to an old parent series."""
    app = create_app(db_path=tmp_path / "hl1.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
    c.settings_repo.set(
        "hotlist",
        {"enabled": True, "platforms": [], "lists": ["tv_american"], "top_n": 20, "min_rating": 6.5, "search_rss_on_subscribe": False},
    )

    douban = _FakeDouban(
        collections={
            "tv_american": [
                {
                    "id": "99999999",
                    "title": "权力的游戏：新衍生剧",
                    "year": "2026",
                    "type": "tv",
                    "card_subtitle": "2026 / 美国 / 剧情 奇幻 / 某导演",
                    "rating": {"count": 5000, "value": 8.5},
                }
            ]
        },
        details={
            "99999999": {
                "douban_id": "99999999",
                "title": "权力的游戏：新衍生剧",
                "original_title": "Game of Thrones: Brand New Spinoff",
                "aka": [],
                "year": 2026,
                "countries_iso": ["US"],
            }
        },
    )
    tmdb = _FakeTmdb(
        search_db={
            "Game of Thrones": [
                {"id": 1399, "name": "权力的游戏", "original_name": "Game of Thrones", "first_air_date": "2011-04-17", "origin_country": ["US"], "genre_ids": [18], "popularity": 500.0},
            ]
        },
        details_db={},
    )

    c.hotlist_service._injected_douban = douban
    c.hotlist_service.request_delay = 0.0
    c.tmdb_resolver.get_tmdb_client = lambda: tmdb
    c.wall_service.run_auto_download = lambda **kw: {"pushed": 0, "upgraded": 0}

    res = c.hotlist_service.sync_now(force=True)
    assert res["subscribed_count"] == 0
    assert c.subs_repo.list(status="active") == []

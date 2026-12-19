"""Tests for v1.16.0 Douban hotlist tracking, two-stage TMDB resolution, and chase policy switches."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.clients.douban import (
    clean_douban_alias,
    parse_douban_collection_item,
    split_season_from_title,
)
from app.domain.parser import parse_torrent_title
from app.domain.spec import build_spec_profile, check_auto_subscribe_eligibility
from app.main import create_app
from app.services.hotlist_service import (
    DEFAULT_HOTLIST_CONFIG,
    evaluate_hotlist_item,
    normalize_hotlist_config,
)


def test_douban_title_season_and_item_parsing() -> None:
    assert split_season_from_title("药屋少女的呢喃 第三季") == {
        "base_title": "药屋少女的呢喃",
        "season": 3,
        "alt_base": "",
        "alt_season": None,
    }
    assert split_season_from_title("持械入宋：第一季") == {
        "base_title": "持械入宋",
        "season": 1,
        "alt_base": "",
        "alt_season": None,
    }
    assert split_season_from_title("Slow Horses Season 6") == {
        "base_title": "Slow Horses",
        "season": 6,
        "alt_base": "",
        "alt_season": None,
    }
    assert split_season_from_title("喜人奇妙夜3") == {
        "base_title": "喜人奇妙夜3",
        "season": None,
        "alt_base": "喜人奇妙夜",
        "alt_season": 3,
    }
    # ASCII trailing digits like LOST10 must not be treated as season suffix
    assert split_season_from_title("LOST10") == {
        "base_title": "LOST10",
        "season": None,
        "alt_base": "",
        "alt_season": None,
    }
    assert clean_douban_alias("翻盘特工队(港)") == "翻盘特工队"
    assert clean_douban_alias("外放特务组（台）") == "外放特务组"

    # Year missing from top-level field must be extracted from card_subtitle
    raw = {
        "id": "36155236",
        "title": "伟大的长征",
        "year": None,
        "type": "tv",
        "card_subtitle": "2026 / 中国大陆 / 剧情 历史 战争 / 张永新 / 于和伟",
        "rating": {"count": 35735, "value": 8.8},
    }
    parsed = parse_douban_collection_item(raw, rank=1, collection_id="tv_chinese_best_weekly")
    assert parsed is not None
    assert parsed["year"] == 2026
    assert parsed["rating"] == 8.8
    assert parsed["countries_iso"] == ["CN"]
    assert parsed["is_animation"] is False
    assert parsed["is_variety"] is False

    # Movie entries are skipped
    assert parse_douban_collection_item({"id": "1", "title": "电影", "type": "movie"}, rank=1, collection_id="tv_domestic") is None


def test_hotlist_item_rating_unrated_variety_and_year_gates() -> None:
    cfg = normalize_hotlist_config(DEFAULT_HOTLIST_CONFIG)

    # High-rated Korean drama passes
    ok, _ = evaluate_hotlist_item(
        {"collection_id": "tv_korean", "rank": 2, "year": 2026, "rating": 9.2, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok is True

    # Low-rated Japanese / Chinese hot dramas are blocked (< 6.5)
    ok_jp, reason_jp = evaluate_hotlist_item(
        {"collection_id": "tv_japanese", "rank": 2, "year": 2026, "rating": 5.4, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_jp is False and "low_rating" in reason_jp

    ok_cn, _ = evaluate_hotlist_item(
        {"collection_id": "tv_domestic", "rank": 2, "year": 2026, "rating": 5.9, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_cn is False

    # Unrated new show passes only within top 5
    ok_u5, _ = evaluate_hotlist_item(
        {"collection_id": "tv_domestic", "rank": 5, "year": 2026, "rating": 0.0, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_u5 is True

    ok_u6, reason_u6 = evaluate_hotlist_item(
        {"collection_id": "tv_domestic", "rank": 6, "year": 2026, "rating": 0.0, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_u6 is False and reason_u6 == "unrated_beyond_top_n"

    # Variety blocked when variety lists are not enabled, allowed when enabled
    ok_var_no, _ = evaluate_hotlist_item(
        {"collection_id": "tv_global_best_weekly", "rank": 3, "year": 2026, "rating": 8.4, "is_variety": True},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_var_no is False
    ok_var_yes, _ = evaluate_hotlist_item(
        {"collection_id": "show_domestic", "rank": 1, "year": 2026, "rating": 8.4, "is_variety": True},
        cfg,
        allow_variety=True,
        current_year=2026,
    )
    assert ok_var_yes is True

    # Old classic reruns (>1 year older) are blocked
    ok_old, reason_old = evaluate_hotlist_item(
        {"collection_id": "tv_korean", "rank": 4, "year": 2015, "rating": 9.7, "is_variety": False},
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_old is False and reason_old == "old_year"


class _FakeDoubanClient:
    def __init__(self, collections: dict[str, list[dict[str, Any]]], details: dict[str, dict[str, Any]]) -> None:
        self.collections = collections
        self.details = details
        self.detail_calls: list[str] = []

    def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
        raw = self.collections.get(collection_id) or []
        out = []
        for idx, item in enumerate(raw[:count], start=1):
            p = parse_douban_collection_item(item, rank=idx, collection_id=collection_id)
            if p is not None:
                out.append(p)
        return out

    def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
        self.detail_calls.append(douban_id)
        return self.details.get(douban_id)


class _FakeTmdbClient:
    def __init__(self) -> None:
        self._search_db: dict[str, list[dict[str, Any]]] = {
            "云初令": [
                {"id": 310818, "name": "云初令", "original_name": "云初令", "first_air_date": "2026-12-01", "origin_country": ["CN"], "genre_ids": [18], "popularity": 95.0}
            ],
            "第二个信号": [
                {"id": 64840, "name": "信号", "original_name": "시그널", "first_air_date": "2016-01-22", "origin_country": ["KR"], "genre_ids": [18, 80], "popularity": 88.0}
            ],
            "信号": [
                {"id": 64840, "name": "信号", "original_name": "시그널", "first_air_date": "2016-01-22", "origin_country": ["KR"], "genre_ids": [18, 80], "popularity": 88.0}
            ],
            "流人": [
                {"id": 38597, "name": "流星洛克人", "original_name": "流星のロックマン", "first_air_date": "2006-10-07", "origin_country": ["JP"], "genre_ids": [16], "popularity": 12.0},
                {"id": 100289, "name": "潮流合伙人", "original_name": "潮流合伙人", "first_air_date": "2019-12-06", "origin_country": ["CN"], "genre_ids": [10764], "popularity": 15.0},
            ],
            "Slow Horses": [
                {"id": 113988, "name": "慢马", "original_name": "Slow Horses", "first_air_date": "2022-04-01", "origin_country": ["GB"], "genre_ids": [18, 80], "popularity": 120.0}
            ],
            "慢马": [
                {"id": 113988, "name": "慢马", "original_name": "Slow Horses", "first_air_date": "2022-04-01", "origin_country": ["GB"], "genre_ids": [18, 80], "popularity": 120.0}
            ],
            "第一序列": [
                {"id": 230246, "name": "第一序列", "original_name": "第一序列", "first_air_date": "2023-07-19", "origin_country": ["CN"], "genre_ids": [16, 10759], "popularity": 60.0},
                {"id": 338645, "name": "第一序列", "original_name": "第一序列", "first_air_date": "2026-01-01", "origin_country": ["CN"], "genre_ids": [18], "popularity": 10.0},
            ],
            "雪中悍刀行": [
                {"id": 89614, "name": "雪中悍刀行", "original_name": "雪中悍刀行", "first_air_date": "2021-12-15", "origin_country": ["CN"], "genre_ids": [18, 10759], "popularity": 75.0}
            ],
        }
        self._details: dict[int, dict[str, Any]] = {
            310818: {"id": 310818, "name": "云初令", "original_name": "云初令", "first_air_date": "2026-12-01", "origin_country": ["CN"], "original_language": "zh", "genres": [{"id": 18}], "status": "Returning Series", "number_of_seasons": 1},
            64840: {"id": 64840, "name": "信号", "original_name": "시그널", "first_air_date": "2016-01-22", "origin_country": ["KR"], "original_language": "ko", "genres": [{"id": 18}, {"id": 80}], "status": "Returning Series", "number_of_seasons": 2},
            113988: {"id": 113988, "name": "慢马", "original_name": "Slow Horses", "first_air_date": "2022-04-01", "origin_country": ["GB"], "original_language": "en", "genres": [{"id": 18}, {"id": 80}], "status": "Returning Series", "number_of_seasons": 6},
            230246: {"id": 230246, "name": "第一序列", "original_name": "第一序列", "first_air_date": "2023-07-19", "origin_country": ["CN"], "original_language": "zh", "genres": [{"id": 16}], "status": "Returning Series", "number_of_seasons": 2},
        }

    def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        return list(self._search_db.get(query, []))

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return dict(self._details[tmdb_id])


def test_hotlist_two_stage_resolution_and_api_end_to_end(tmp_path: Path, monkeypatch: Any) -> None:
    app = create_app(db_path=tmp_path / "hl.db", start_scheduler=False)
    c = app.state.container

    fake_douban = _FakeDoubanClient(
        collections={
            "tv_domestic": [
                {"id": "37069655", "title": "云初令", "year": "2026", "type": "tv", "card_subtitle": "2026 / 中国大陆 / 古装", "rating": {"count": 0, "value": 0}},
                {"id": "37000002", "title": "此刻的生活", "year": "2026", "type": "tv", "card_subtitle": "2026 / 中国大陆 / 剧情", "rating": {"count": 8000, "value": 5.9}},
            ],
            "tv_korean": [
                {"id": "34607563", "title": "第二个信号", "year": "2026", "type": "tv", "card_subtitle": "2026 / 韩国 / 剧情 悬疑", "rating": {"count": 20000, "value": 9.2}},
            ],
            "tv_japanese": [
                {"id": "37000003", "title": "国民Quiz", "year": "2026", "type": "tv", "card_subtitle": "2026 / 日本 / 剧情 科幻", "rating": {"count": 3000, "value": 5.4}},
            ],
            "tv_american": [
                {"id": "36689816", "title": "流人 第六季", "year": "2026", "type": "tv", "card_subtitle": "2026 / 英国 美国 / 剧情 惊悚", "rating": {"count": 12000, "value": 7.1}},
            ],
            "tv_animation": [
                {"id": "37000004", "title": "第一序列 第二季", "year": "2026", "type": "tv", "card_subtitle": "2026 / 中国大陆 / 动画", "rating": {"count": 4000, "value": 8.0}},
                # Animated 雪中悍刀行 must NOT mis-match live-action TMDB 89614
                {"id": "37000005", "title": "雪中悍刀行", "year": "2026", "type": "tv", "card_subtitle": "2026 / 中国大陆 / 剧情 动作 动画", "rating": {"count": 0, "value": 0}},
            ],
        },
        details={
            "34607563": {
                "douban_id": "34607563",
                "title": "第二个信号",
                "original_title": "두번째 시그널",
                "aka": ["信号2", "信号 第二季", "Second Signal"],
                "year": 2026,
                "countries_iso": ["KR"],
            },
            "36689816": {
                "douban_id": "36689816",
                "title": "流人 第六季",
                "original_title": "Slow Horses Season 6",
                "aka": ["翻盘特工队", "慢马", "外放特务组"],
                "year": 2026,
                "countries_iso": ["GB", "US"],
            },
        },
    )
    fake_tmdb = _FakeTmdbClient()

    c.hotlist_service._injected_douban = fake_douban
    c.hotlist_service.request_delay = 0.0
    c.hotlist_service.backfill_delay = 0.0
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: fake_tmdb)

    searched_tids: list[int] = []
    monkeypatch.setattr(
        c.wall_service,
        "search_missing_via_rss",
        lambda tid, title="", **kw: (searched_tids.append(int(tid)) or {"tmdb_id": tid, "fetched": 0, "skipped_cooldown": False}),
    )
    monkeypatch.setattr(c.wall_service, "run_auto_download", lambda **kw: {"pushed": 0, "upgraded": 0})

    # Pre-mark 云初令 as ignored by user -> hotlist sync MUST respect user ignore and NOT re-subscribe
    c.subs_repo.upsert(
        {
            "tmdb_id": 310818,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "云初令",
            "status": "ignored",
            "source": "manual",
        }
    )

    with TestClient(app) as client:
        # Verify default chase policy turns off blind TV Ep1 while keeping CR anime
        pol = client.get("/api/wall/chase-policy").json()
        assert pol["auto_ep1_tv_donghua"] is False
        assert pol["auto_anime"] is True

        ep1_tv = parse_torrent_title("Junk Drama S01E01 2026 2160p WEB-DL H265 HDR-TeamWeb [烂剧]")
        cr_anime = parse_torrent_title("Cool Anime S01E01 2026 1080p CR WEB-DL-TeamWeb [新番]")
        assert check_auto_subscribe_eligibility("tv", [(ep1_tv, build_spec_profile(ep1_tv, "tv"))], pol) is None
        assert check_auto_subscribe_eligibility("anime", [(cr_anime, build_spec_profile(cr_anime, "anime"))], pol) is not None

        # Verify GET/PUT hotlist config & trigger sync
        hl_get = client.get("/api/wall/hotlist")
        assert hl_get.status_code == 200
        assert hl_get.json()["config"]["min_rating"] == 6.5
        assert hl_get.json()["config"]["unrated_top_n"] == 5

        sync_resp = client.post("/api/wall/hotlist/sync")
        assert sync_resp.status_code == 200
        sdata = sync_resp.json()
        assert sdata["status"] == "ok"
        # 5 qualified items: 云初令(ignored), 第二个信号(subscribed), 流人(subscribed), 第一序列(subscribed), 雪中悍刀行动画(unmatched)
        # 此刻的生活(5.9) and 国民Quiz(5.4) were filtered out before TMDB lookup!
        assert sdata["qualified_count"] == 5
        assert sdata["subscribed_count"] == 3

        # Verify ignored show stayed ignored
        assert c.subs_repo.get(310818, "tv")["status"] == "ignored"

        # Verify Stage 2 resolved 第二个信号 -> 64840 and 流人 第六季 -> 113988 with target 2160p:HDR + fallback
        sub_sig = c.subs_repo.get(64840, "tv")
        assert sub_sig is not None
        assert sub_sig["source"] == "auto_hotlist"
        assert sub_sig["target_spec_key"] == "2160p:HDR"
        assert sub_sig["sdr_fallback"] is True

        sub_sh = c.subs_repo.get(113988, "tv")
        assert sub_sh is not None
        assert sub_sh["title"] == "慢马"
        assert sub_sh["source"] == "auto_hotlist"

        # Verify animation disambiguation chose donghua 230246 (not live-action 338645) and did NOT bind live-action 89614
        sub_d1 = c.subs_repo.get(230246, "tv")
        assert sub_d1 is not None and sub_d1["category"] == "donghua"
        assert c.subs_repo.get(338645, "tv") is None
        assert c.subs_repo.get(89614, "tv") is None

        # Verify Douban aliases were learned into TmdbResolver ("流人" now resolves locally without API!)
        p_sh = parse_torrent_title("Slow.Horses.S06E01.2026.2160p.ATVP.WEB-DL.HDR [流人 第六季]")
        local_hit = c.tmdb_resolver.resolve_parsed(p_sh, allow_api=False)
        assert local_hit["confident"] is True and local_hit["tmdb_id"] == 113988

        # Verify throttled RSS backfill ran for the 3 newly subscribed active shows
        assert set(searched_tids) == {64840, 113988, 230246}

        # Second sync with force=False must skip due to interval_hours freshness
        skip_res = c.hotlist_service.sync_now(force=False)
        assert skip_res["status"] == "skipped_fresh"

        # Verify status-summary includes hotlist item
        st_sum = client.get("/api/library/status-summary").json()
        hl_item = next((x for x in st_sum["items"] if x["key"] == "hotlist"), None)
        assert hl_item is not None and hl_item["status"] == "ok"

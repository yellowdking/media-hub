"""Tests for v1.17.0 multi-platform hotlist fusion (Douban + Tencent Video + iQIYI + Youku)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.clients.cn_platforms import (
    clean_platform_title,
    parse_iqiyi_hotlist_payload,
    parse_tencent_hotlist_payload,
    parse_youku_ssr_html,
    should_drop_platform_item,
)
from app.clients.douban import parse_douban_collection_item, split_season_from_title
from app.main import create_app
from app.services.hotlist_service import (
    DEFAULT_HOTLIST_CONFIG,
    check_post_tmdb_gates,
    evaluate_fused_candidate,
    normalize_hotlist_config,
)


def test_cn_platform_title_cleaning_and_noise_dropping() -> None:
    assert should_drop_platform_item("斗破苍穹剧场版 双帝之战") is True
    assert should_drop_platform_item("憨豆先生动画版合集") is True
    assert should_drop_platform_item("开心锤锤Story：御兽之巅") is True
    assert should_drop_platform_item("逆天邪神 动态漫画") is True
    assert should_drop_platform_item("一人鬼服", mark="广告") is True
    assert should_drop_platform_item("紫色大丽花", mark="预告", lb_text="敬请期待") is True
    assert should_drop_platform_item("隐瞒之事", mark="独播", lb_text="更新至8集") is False

    assert clean_platform_title("火影忍者疾风传[日语版]") == ("火影忍者疾风传", False)
    assert clean_platform_title("一拳超人 第三季 中配版") == ("一拳超人 第三季", False)
    assert clean_platform_title("名侦探柯南 普通话") == ("名侦探柯南", False)
    assert clean_platform_title("斗罗大陆Ⅱ绝世唐门") == ("斗罗大陆2绝世唐门", False)
    assert clean_platform_title("大主宰年番") == ("大主宰", True)
    assert clean_platform_title("神墓 年番") == ("神墓", True)

    sp_final = split_season_from_title("诛仙 最终季")
    assert sp_final["base_title"] == "诛仙"
    assert sp_final["season"] == 2

    sp_dub = split_season_from_title(clean_platform_title("一拳超人 第三季 中配版")[0])
    assert sp_dub["base_title"] == "一拳超人"
    assert sp_dub["season"] == 3

    # English word ending in s + digit must not split as Season N
    sp_chaos = split_season_from_title("Chaos2")
    assert sp_chaos["base_title"] == "Chaos2"
    assert sp_chaos["season"] is None


def test_tencent_iqiyi_youku_parsers() -> None:
    tx_payload = {
        "data": {
            "Results": [
                {
                    "Result": {
                        "ListInfo": [
                            {"Query": "新聊斋", "HotLevel": 83972},
                            {"Query": "斗破苍穹剧场版 双帝之战", "HotLevel": 40000},
                            {"Query": "逐玉", "HotLevel": 15979},
                        ]
                    }
                }
            ]
        }
    }
    tx_items = parse_tencent_hotlist_payload(tx_payload, is_animation=False)
    assert [x["title"] for x in tx_items] == ["新聊斋", "逐玉"]
    assert tx_items[0]["admit_single"] is True
    assert tx_items[0]["in_resonance_pool"] is True
    assert tx_items[1]["admit_single"] is False
    assert tx_items[1]["in_resonance_pool"] is True

    iqy_payload = {
        "data": {
            "formatData": {
                "list": [
                    {"name": "云初令", "hotIndex": 8530, "meta": "24集全", "score": 8.6, "isSeries": True},
                    {"name": "大事件", "hotIndex": 5167, "meta": "更新至第12集", "score": 7.1, "isSeries": True},
                    {"name": "逐玉", "hotIndex": 3599, "meta": "更新至第8集", "score": 7.8, "isSeries": True},
                    {"name": "某电影", "hotIndex": 9999, "meta": "正片", "score": 8.0, "isSeries": False},
                ]
            }
        }
    }
    iqy_items = parse_iqiyi_hotlist_payload(iqy_payload, is_animation=False)
    assert [x["title"] for x in iqy_items] == ["云初令", "大事件", "逐玉"]
    assert iqy_items[0]["admit_single"] is True
    assert iqy_items[1]["admit_single"] is False  # 5167 < 5600
    assert iqy_items[1]["in_resonance_pool"] is True
    assert iqy_items[2]["admit_single"] is False
    assert iqy_items[2]["in_resonance_pool"] is True

    yk_state = {
        "moduleList": [
            {
                "components": [
                    {
                        "title": "nav_tabs",
                        "itemList": [{"title": "全部", "action_type": "NAV_TAB"}],
                    },
                    {
                        "title": "307198",
                        "itemList": [
                            {
                                "title": "一人鬼服",
                                "action_type": None,
                                "mark": {"text": "广告"},
                                "reason": {},
                                "lbTexts": None,
                            },
                            {
                                "title": "隐瞒之事",
                                "action_type": "JUMP_TO_SHOW",
                                "mark": {"text": "独播"},
                                "reason": {"text": {"title": "新上线"}},
                                "lbTexts": "更新至8集",
                            },
                            {
                                "title": "疾风劲草",
                                "action_type": "JUMP_TO_SHOW",
                                "mark": {"text": "独播"},
                                "reason": {"text": {"title": "电视剧热度榜·TOP2"}},
                                "lbTexts": "12集全",
                            },
                            {
                                "title": "紫色大丽花",
                                "action_type": "JUMP_TO_SHOW",
                                "mark": {"text": "预告"},
                                "reason": {},
                                "lbTexts": "敬请期待",
                            },
                        ],
                    },
                    {
                        "title": "热播好剧",
                        "itemList": [
                            {
                                "title": "谷雨",
                                "action_type": "JUMP_TO_SHOW",
                                "mark": {"text": "独播"},
                                "reason": {"text": {"title": "电视剧热度榜·TOP4"}},
                                "lbTexts": "30集全",
                            },
                            {
                                "title": "西游记",
                                "action_type": "JUMP_TO_SHOW",
                                "mark": {"text": "高清经典"},
                                "reason": {"text": {"title": "豆瓣评分® 9.7"}},
                                "lbTexts": "25集全",
                            },
                        ],
                    },
                ]
            }
        ]
    }
    yk_html = f"<script>window.__INITIAL_DATA__ = {json.dumps(yk_state, ensure_ascii=False)}; console.log(1);</script>"
    yk_items = parse_youku_ssr_html(yk_html, is_animation=False)
    assert [x["title"] for x in yk_items] == ["隐瞒之事", "疾风劲草", "谷雨"]
    assert all(x["admit_single"] for x in yk_items)
    assert yk_items[0]["is_updating"] is True


def test_post_tmdb_gates_and_fused_veto() -> None:
    cfg = normalize_hotlist_config({"min_rating": 6.5})
    assert cfg["platforms"] == ["tencent", "iqiyi", "youku"]

    # Douban < 6.5 vetoes even when single_admitted + multi-platform
    ok, reason = evaluate_fused_candidate(
        {
            "rating": 5.8,
            "iqiyi_score": 8.9,
            "single_admitted": True,
            "platforms_in_pool": {"douban", "tencent", "iqiyi"},
            "is_variety": False,
            "year": 2026,
            "is_animation": False,
        },
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert not ok and reason == "low_rating:5.8"

    # Multi-platform resonance admits co-broadcast even when single_admitted=False
    ok_res, reason_res = evaluate_fused_candidate(
        {
            "rating": 0.0,
            "iqiyi_score": 7.8,
            "single_admitted": False,
            "platforms_in_pool": {"tencent", "iqiyi"},
            "is_variety": False,
            "year": None,
            "is_animation": False,
        },
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_res and reason_res == "multi_platform_resonance"

    ref_today = date(2026, 12, 20)

    # Micro-short CN drama (< 24 min) rejected
    ok_micro, r_micro = check_post_tmdb_gates(
        {
            "category": "tv",
            "genres": [18],
            "status": "Returning Series",
            "is_ended": False,
            "seasons_meta": {
                "runtime_min": 14,
                "first_air_date": "2026-12-10",
                "last_air_date": "2026-12-18",
                "origin_country": ["CN"],
            },
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": True},
        today=ref_today,
    )
    assert not ok_micro and r_micro == "micro_drama_runtime"

    # Kids short (genre 10762) rejected for CN platform
    ok_kids, r_kids = check_post_tmdb_gates(
        {
            "category": "donghua",
            "genres": [10762, 16],
            "status": "Returning Series",
            "is_ended": False,
            "seasons_meta": {"runtime_min": 3, "first_air_date": "2020-05-02", "origin_country": ["CN"]},
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": True},
        today=ref_today,
    )
    assert not ok_kids and r_kids == "kids_short"

    # Unreleased future drama rejected
    ok_fut, r_fut = check_post_tmdb_gates(
        {
            "category": "tv",
            "genres": [18],
            "status": "Planned",
            "is_ended": False,
            "seasons_meta": {"runtime_min": 45, "first_air_date": "2027-02-01", "origin_country": ["CN"]},
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": False},
        today=ref_today,
    )
    assert not ok_fut and r_fut == "unreleased_future"

    # Unreleased sequel S2 on Returning Series (e.g. 雪中悍刀行第二季) rejected
    ok_seq, r_seq = check_post_tmdb_gates(
        {
            "category": "tv",
            "genres": [18],
            "status": "Returning Series",
            "is_ended": False,
            "seasons_meta": {
                "runtime_min": 45,
                "first_air_date": "2021-12-15",
                "last_air_date": "2022-01-11",
                "counts": {"1": 38},
                "air_dates": {"1": "2021-12-15"},
                "origin_country": ["CN"],
            },
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": False},
        inferred_season=2,
        today=ref_today,
    )
    assert not ok_seq and r_seq == "unreleased_sequel"

    # Stale ended rerun (2023 莲花楼) rejected
    ok_ended, r_ended = check_post_tmdb_gates(
        {
            "category": "tv",
            "genres": [18],
            "status": "Ended",
            "is_ended": True,
            "seasons_meta": {
                "runtime_min": 45,
                "first_air_date": "2023-07-23",
                "last_air_date": "2023-08-19",
                "origin_country": ["CN"],
            },
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": False},
        today=ref_today,
    )
    assert not ok_ended and r_ended == "stale_ended"

    # Past next_air_date (2025-05-01) must NOT bypass stale_hiatus
    ok_stale_next, r_stale_next = check_post_tmdb_gates(
        {
            "category": "tv",
            "genres": [18],
            "status": "Returning Series",
            "is_ended": False,
            "seasons_meta": {
                "runtime_min": 45,
                "first_air_date": "2024-05-01",
                "last_air_date": "2024-06-01",
                "next_air_date": "2025-05-01",
                "origin_country": ["CN"],
            },
        },
        {"douban_id": "", "is_nianfan": False, "is_updating": False},
        today=ref_today,
    )
    assert not ok_stale_next and r_stale_next == "stale_hiatus"

    # Ongoing multi-year 年番 (仙逆 2023 -> 2026) allowed!
    ok_nf, r_nf = check_post_tmdb_gates(
        {
            "category": "donghua",
            "genres": [16, 10759],
            "status": "Returning Series",
            "is_ended": False,
            "seasons_meta": {
                "runtime_min": 18,
                "first_air_date": "2023-09-25",
                "last_air_date": "2026-12-14",
                "origin_country": ["CN"],
            },
        },
        {"douban_id": "", "is_nianfan": True, "is_updating": True},
        today=ref_today,
    )
    assert ok_nf and r_nf == "ok"


class _FakeDouban:
    def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
        if collection_id == "tv_domestic":
            raw = [
                # Low-rated show on Douban (5.6) that will also appear at #1 on Tencent -> must be VETOED!
                {
                    "id": "9001",
                    "title": "假热烂剧",
                    "year": "2026",
                    "rating": {"value": 5.6, "count": 5000},
                    "card_subtitle": "2026 / 中国大陆 / 剧情",
                }
            ]
            return [x for i, r in enumerate(raw, 1) if (x := parse_douban_collection_item(r, rank=i, collection_id=collection_id))]
        return []

    def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
        return None


class _FakeCnPlatforms:
    def fetch_platform_items(self, platform_id: str) -> list[dict[str, Any]]:
        if platform_id == "tencent":
            return [
                # Vetoed by Douban 5.6
                {
                    "platform": "tencent",
                    "channel": "tx_tv",
                    "list_label": "腾讯剧集",
                    "title": "假热烂剧",
                    "raw_title": "假热烂剧",
                    "rank": 1,
                    "heat": 90000,
                    "platform_score": 0.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": False,
                    "admit_single": True,
                    "in_resonance_pool": True,
                },
                # Live-action 雪中悍刀行 (2021 hiatus -> blocked by Gate 3)
                {
                    "platform": "tencent",
                    "channel": "tx_tv",
                    "list_label": "腾讯剧集",
                    "title": "雪中悍刀行",
                    "raw_title": "雪中悍刀行",
                    "rank": 5,
                    "heat": 47646,
                    "platform_score": 0.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": False,
                    "admit_single": True,
                    "in_resonance_pool": True,
                },
                # 3D Donghua 雪中悍刀行 (2026-12-17 -> ADMITTED, isolated by is_animation=True!)
                {
                    "platform": "tencent",
                    "channel": "tx_anime",
                    "list_label": "腾讯动漫",
                    "title": "雪中悍刀行",
                    "raw_title": "雪中悍刀行",
                    "rank": 1,
                    "heat": 77382,
                    "platform_score": 0.0,
                    "is_animation": True,
                    "is_nianfan": False,
                    "is_updating": True,
                    "admit_single": True,
                    "in_resonance_pool": True,
                },
                # Co-broadcast drama #11 on Tencent (single=False, pool=True)
                {
                    "platform": "tencent",
                    "channel": "tx_tv",
                    "list_label": "腾讯剧集",
                    "title": "联播新剧",
                    "raw_title": "联播新剧",
                    "rank": 11,
                    "heat": 16000,
                    "platform_score": 0.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": False,
                    "admit_single": False,
                    "in_resonance_pool": True,
                },
            ]
        if platform_id == "iqiyi":
            return [
                # Co-broadcast drama #10 on iQIYI -> triggers 2-platform resonance!
                {
                    "platform": "iqiyi",
                    "channel": "iqiyi_tv",
                    "list_label": "爱奇艺剧集",
                    "title": "联播新剧",
                    "raw_title": "联播新剧",
                    "rank": 10,
                    "heat": 3800,
                    "platform_score": 8.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": True,
                    "admit_single": False,
                    "in_resonance_pool": True,
                },
                # Single-platform mid-tier web drama (#5, 5167 < 5600) -> rejected
                {
                    "platform": "iqiyi",
                    "channel": "iqiyi_tv",
                    "list_label": "爱奇艺剧集",
                    "title": "大事件",
                    "raw_title": "大事件",
                    "rank": 5,
                    "heat": 5167,
                    "platform_score": 7.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": True,
                    "admit_single": False,
                    "in_resonance_pool": True,
                },
            ]
        if platform_id == "youku":
            return [
                # Premiere drama on Youku -> ADMITTED on day 1 without Douban!
                {
                    "platform": "youku",
                    "channel": "youku_tv",
                    "list_label": "优酷剧集",
                    "title": "隐瞒之事",
                    "raw_title": "隐瞒之事",
                    "rank": 1,
                    "heat": 0,
                    "platform_score": 0.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": True,
                    "admit_single": True,
                    "in_resonance_pool": True,
                },
                # 2026 micro-short drama -> resolves to TMDB, then blocked by Gate 1 (<24m)
                {
                    "platform": "youku",
                    "channel": "youku_tv",
                    "list_label": "优酷剧集",
                    "title": "霸总微短剧",
                    "raw_title": "霸总微短剧",
                    "rank": 2,
                    "heat": 0,
                    "platform_score": 0.0,
                    "is_animation": False,
                    "is_nianfan": False,
                    "is_updating": True,
                    "admit_single": True,
                    "in_resonance_pool": True,
                },
            ]
        return []


class _FakeTmdbMulti:
    def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        data: dict[str, list[dict[str, Any]]] = {
            "雪中悍刀行": [
                {
                    "id": 297921,
                    "name": "雪中悍刀行",
                    "original_name": "雪中悍刀行",
                    "first_air_date": "2026-12-17",
                    "origin_country": ["CN"],
                    "genre_ids": [16, 10759, 18],
                    "popularity": 80.0,
                },
                {
                    "id": 89614,
                    "name": "雪中悍刀行",
                    "original_name": "雪中悍刀行",
                    "first_air_date": "2021-12-15",
                    "origin_country": ["CN"],
                    "genre_ids": [18],
                    "popularity": 70.0,
                },
            ],
            "联播新剧": [
                {
                    "id": 400001,
                    "name": "联播新剧",
                    "original_name": "联播新剧",
                    "first_air_date": "2026-12-15",
                    "origin_country": ["CN"],
                    "genre_ids": [18],
                    "popularity": 60.0,
                }
            ],
            "隐瞒之事": [
                {
                    "id": 254364,
                    "name": "隐瞒之事",
                    "original_name": "隐瞒之事",
                    "first_air_date": "2026-12-17",
                    "origin_country": ["CN"],
                    "genre_ids": [18, 9648],
                    "popularity": 75.0,
                }
            ],
            "霸总微短剧": [
                {
                    "id": 400002,
                    "name": "霸总微短剧",
                    "original_name": "霸总微短剧",
                    "first_air_date": "2026-12-18",
                    "origin_country": ["CN"],
                    "genre_ids": [18],
                    "popularity": 50.0,
                }
            ],
        }
        return list(data.get(query, []))

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        details = {
            297921: {
                "id": 297921,
                "name": "雪中悍刀行",
                "original_name": "雪中悍刀行",
                "first_air_date": "2026-12-17",
                "last_air_date": "2026-12-19",
                "origin_country": ["CN"],
                "original_language": "zh",
                "genres": [{"id": 16}, {"id": 10759}],
                "status": "Returning Series",
                "number_of_seasons": 1,
                "episode_run_time": [],
                "last_episode_to_air": {"season_number": 1, "episode_number": 3, "air_date": "2026-12-19", "runtime": 20},
            },
            89614: {
                "id": 89614,
                "name": "雪中悍刀行",
                "original_name": "雪中悍刀行",
                "first_air_date": "2021-12-15",
                "last_air_date": "2022-01-11",
                "origin_country": ["CN"],
                "original_language": "zh",
                "genres": [{"id": 18}],
                "status": "Returning Series",
                "number_of_seasons": 1,
                "episode_run_time": [45],
                "last_episode_to_air": {"season_number": 1, "episode_number": 38, "air_date": "2022-01-11", "runtime": 45},
            },
            400001: {
                "id": 400001,
                "name": "联播新剧",
                "original_name": "联播新剧",
                "first_air_date": "2026-12-15",
                "last_air_date": "2026-12-19",
                "origin_country": ["CN"],
                "original_language": "zh",
                "genres": [{"id": 18}],
                "status": "Returning Series",
                "number_of_seasons": 1,
                "episode_run_time": [45],
            },
            254364: {
                "id": 254364,
                "name": "隐瞒之事",
                "original_name": "隐瞒之事",
                "first_air_date": "2026-12-17",
                "last_air_date": "2026-12-19",
                "origin_country": ["CN"],
                "original_language": "zh",
                "genres": [{"id": 18}, {"id": 9648}],
                "status": "Returning Series",
                "number_of_seasons": 1,
                "episode_run_time": [45],
            },
            400002: {
                "id": 400002,
                "name": "霸总微短剧",
                "original_name": "霸总微短剧",
                "first_air_date": "2026-12-18",
                "last_air_date": "2026-12-19",
                "origin_country": ["CN"],
                "original_language": "zh",
                "genres": [{"id": 18}],
                "status": "Returning Series",
                "number_of_seasons": 1,
                "episode_run_time": [],
                "last_episode_to_air": {"season_number": 1, "episode_number": 5, "air_date": "2026-12-19", "runtime": 12},
            },
        }
        return details[tmdb_id]


def test_multi_platform_fusion_end_to_end(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)

    with TestClient(app) as client:
        c = app.state.container
        c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
        c.tmdb_resolver.get_tmdb_client = lambda: _FakeTmdbMulti()
        c.hotlist_service._injected_douban = _FakeDouban()
        c.hotlist_service._injected_cn_platforms = _FakeCnPlatforms()
        c.hotlist_service.request_delay = 0.0
        c.hotlist_service.backfill_delay = 0.0
        c.wall_service.search_missing_via_rss = lambda *a, **kw: {"fetched": 0, "skipped_cooldown": True}
        c.wall_service.run_auto_download = lambda: {"pushed": 0}

        # Verify GET returns available_platforms + default 3 platforms enabled
        g = client.get("/api/wall/hotlist")
        assert g.status_code == 200
        gdata = g.json()
        assert gdata["config"]["platforms"] == DEFAULT_HOTLIST_CONFIG["platforms"]
        assert [p["id"] for p in gdata["available_platforms"]] == ["tencent", "iqiyi", "youku"]

        # Verify legacy PUT omitting `platforms` preserves existing platforms
        p_legacy = client.put(
            "/api/wall/hotlist",
            json={"enabled": True, "lists": ["tv_domestic"], "top_n": 20, "min_rating": 6.5, "unrated_top_n": 5},
        )
        assert p_legacy.status_code == 200
        assert p_legacy.json()["config"]["platforms"] == ["tencent", "iqiyi", "youku"]

        # Sync multi-platform hotlists
        s = client.post("/api/wall/hotlist/sync")
        assert s.status_code == 200
        sdata = s.json()
        assert sdata["status"] == "ok"
        # Subscribed: 297921 (雪中悍刀行 donghua), 400001 (联播新剧 resonance), 254364 (隐瞒之事 Youku)
        # Blocked: 假热烂剧 (Douban 5.6 veto), 大事件 (below iQIYI threshold), 400002 霸总微短剧 (<24m Gate 1), 89614 (2021 unmatched)
        assert sdata["subscribed_count"] == 3
        assert sdata["qualified_count"] == len(sdata["state"]["items"])
        assert all(it.get("tmdb_id") != 400002 for it in sdata["state"]["items"])

        subs = {int(x["tmdb_id"]): x for x in c.subs_repo.list()}
        assert set(subs.keys()) == {297921, 400001, 254364}
        assert subs[297921]["category"] == "donghua"
        assert subs[400001]["source"] == "auto_hotlist"
        assert subs[254364]["source"] == "auto_hotlist"

        # Status summary shows 4 sources (Douban + Tencent + iQIYI + Youku)
        ss = client.get("/api/library/status-summary").json()
        hl_item = next(x for x in ss["items"] if x["key"] == "hotlist")
        assert hl_item["status"] == "ok"
        assert "4 源" in hl_item["detail"]

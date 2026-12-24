"""Tests for v1.20.7 hotlist short-drama / short-film filtering."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.clients.cn_platforms import should_drop_platform_item
from app.clients.douban import parse_douban_collection_item
from app.main import create_app
from app.services.hotlist_service import (
    DEFAULT_HOTLIST_CONFIG,
    evaluate_fused_candidate,
    evaluate_hotlist_item,
    normalize_hotlist_config,
)


def test_douban_short_drama_detection_and_gates() -> None:
    cfg = normalize_hotlist_config(DEFAULT_HOTLIST_CONFIG)

    # Live-action micro-drama tagged as 短片 on Douban (e.g. 持械入宋：第一季)
    short_item = parse_douban_collection_item(
        {
            "id": "38903411",
            "title": "持械入宋：第一季",
            "year": "2026",
            "type": "tv",
            "card_subtitle": "2026 / 中国大陆 / 短片",
            "rating": {"count": 3000, "value": 8.2},
        },
        rank=7,
        collection_id="tv_chinese_best_weekly",
    )
    assert short_item is not None
    assert short_item["is_short"] is True
    ok, reason = evaluate_hotlist_item(short_item, cfg, allow_variety=False, current_year=2026)
    assert ok is False and reason == "short_drama_filtered"

    # Explicit 短剧 / 微短剧 tag is always filtered
    short_drama = parse_douban_collection_item(
        {
            "id": "39999901",
            "title": "某古装微短剧",
            "year": "2026",
            "type": "tv",
            "card_subtitle": "2026 / 中国大陆 / 剧情 古装 短剧",
            "rating": {"count": 1500, "value": 7.8},
        },
        rank=3,
        collection_id="tv_domestic",
    )
    assert short_drama is not None
    assert short_drama["is_short"] is True

    # Animated anthology shorts (e.g. Love, Death & Robots) must NOT be filtered by 短片 alone
    anim_anthology = parse_douban_collection_item(
        {
            "id": "39999902",
            "title": "爱，死亡和机器人 第五季",
            "year": "2026",
            "type": "tv",
            "card_subtitle": "2026 / 美国 / 动画 科幻 短片",
            "rating": {"count": 20000, "value": 8.6},
        },
        rank=2,
        collection_id="tv_global_best_weekly",
    )
    assert anim_anthology is not None
    assert anim_anthology["is_animation"] is True
    assert anim_anthology["is_short"] is False
    ok_anim, _ = evaluate_hotlist_item(anim_anthology, cfg, allow_variety=False, current_year=2026)
    assert ok_anim is True

    # Fused candidate veto blocks short drama even if single_admitted/multi-platform
    ok_fused, reason_fused = evaluate_fused_candidate(
        {
            "rating": 8.2,
            "is_short": True,
            "single_admitted": True,
            "platforms_in_pool": {"douban", "tencent"},
        },
        cfg,
        allow_variety=False,
        current_year=2026,
    )
    assert ok_fused is False and reason_fused == "short_drama_filtered"


def test_cn_platform_drops_short_drama_metadata() -> None:
    assert should_drop_platform_item("某热播剧", mark="微短剧") is True
    assert should_drop_platform_item("某热播剧", meta="古装 · 短剧 · 全80集") is True
    assert should_drop_platform_item("某热播剧", lb_text="短片") is True
    assert should_drop_platform_item("正常长剧", mark="独播", meta="2026 · 悬疑 · 更新至12集") is False


def test_hotlist_sync_skips_short_drama_before_tmdb_lookup(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "hl_short.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake-key", "language": "zh-CN"})
    c.settings_repo.set(
        "hotlist",
        {"enabled": True, "platforms": [], "lists": ["tv_chinese_best_weekly"], "top_n": 20, "min_rating": 6.5, "search_rss_on_subscribe": False},
    )

    class _FakeDouban:
        def fetch_collection_items(self, collection_id: str, count: int = 25) -> list[dict[str, Any]]:
            p = parse_douban_collection_item(
                {
                    "id": "38903411",
                    "title": "持械入宋：第一季",
                    "year": "2026",
                    "type": "tv",
                    "card_subtitle": "2026 / 中国大陆 / 短片",
                    "rating": {"count": 3000, "value": 8.2},
                },
                rank=7,
                collection_id=collection_id,
            )
            return [p] if p else []

        def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
            raise AssertionError("Short drama should be gated before Douban detail lookup")

    class _FakeTmdb:
        def search_tv(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            raise AssertionError("Short drama should be gated before TMDB search")

    c.hotlist_service._injected_douban = _FakeDouban()
    c.hotlist_service.request_delay = 0.0
    c.tmdb_resolver.get_tmdb_client = lambda: _FakeTmdb()
    c.wall_service.run_auto_download = lambda **kw: {"pushed": 0, "upgraded": 0}

    res = c.hotlist_service.sync_now(force=True)
    assert res["qualified_count"] == 0
    assert res["subscribed_count"] == 0
    assert res["state"]["items"] == []

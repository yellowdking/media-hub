"""Tests for v1.15.5: parser hardening, RSS 304/HTML/non-video/ReDoS guards, and PURE_DV exclusion."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.clients.rss import RssClient
from app.domain.parser import is_non_video_title, is_valid_title_alias, parse_torrent_title
from app.domain.rss_rule_matcher import validate_rss_rule_patterns
from app.domain.spec import (
    build_spec_profile,
    check_auto_subscribe_eligibility,
    match_candidate_to_subscription,
    normalize_exclude_tags,
)
from app.main import create_app


def test_negated_dv_hdr_and_tight_dvhdr_combo() -> None:
    neg = parse_torrent_title(
        "Show.S01E01.2026.2160p.WEB-DL.H265.HDR10.AAC-Group [剧名 第01集 | HDR10 不含杜比视界 非DIY]"
    )
    assert neg.is_hdr is True
    assert neg.is_dv is False

    combo = parse_torrent_title("Show.S01E01.2026.2160p.WEB-DL.H265.DVHDR.AAC-Group")
    assert combo.is_dv is True
    assert combo.is_hdr is True
    sp = build_spec_profile(combo, "tv")
    assert sp.dynamic_range == "DV_HDR"


def test_narrative_plot_tail_cutoff_and_structured_meta_rescue() -> None:
    plot_leak = parse_torrent_title(
        "The.Last.of.Us.S01E03.2023.2160p.MAX.WEB-DL.DoVi.HDR10.HEVC-Group "
        "[最后生还者 第一季 第03集 | 剧情简介：第二季将于2025年回归，前作全9集口碑炸裂]"
    )
    assert plot_leak.season == 1
    assert plot_leak.episodes == [3]
    assert plot_leak.is_complete_pack is False
    assert plot_leak.title_cn == "最后生还者"

    meta_pack = parse_torrent_title(
        "Frieren.2023.1080p.BluRay.x265.FLAC-Group "
        "[葬送的芙莉莲 | 导演: 斋藤圭一郎 | 主演: 种崎敦美 | 类型: 动画 / 奇幻 / 第1季 完结 全24集]"
    )
    assert meta_pack.title_cn == "葬送的芙莉莲"
    assert meta_pack.season == 1
    assert meta_pack.is_complete_pack is True


def test_remux_spec_tail_stripping_and_stopword_immunity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thelma = parse_torrent_title(
        "Thelma.2024.1080p.BluRay.REMUX.AVC.DTS-HD.MA.5.1-Group "
        "[末路老奶 蓝光原盘 REMUX 简体/繁体/简英双语/繁英双语]"
    )
    assert thelma.cn_aliases == ["末路老奶"]
    assert is_valid_title_alias("繁体") is False
    assert is_valid_title_alias("简英双语") is False
    assert is_valid_title_alias("末路老奶 蓝光原盘 REMUX 简体") is False

    anime_sub = parse_torrent_title(
        "Restaurant.to.Another.World.S01.2017.1080p.BluRay.REMUX.AVC.FLAC.2.0-Group "
        "[[动漫]异世界食堂 第一季 内封中字]"
    )
    assert anime_sub.title_cn == "异世界食堂"

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        # Simulate historical polluted auto-mappings & catalog aliases from older builds.
        c.mappings_repo.upsert(
            norm_key="繁体",
            tmdb_id=1051891,
            tmdb_kind="movie",
            category="movie",
            tmdb_name="末路老奶",
            title_cn="末路老奶",
            title_en="Thelma",
            source="auto",
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1051891,
                "tmdb_kind": "movie",
                "category": "movie",
                "title": "末路老奶",
                "original_title": "Thelma",
                "aliases": ["末路老奶", "繁体", "简英双语"],
                "year": 2024,
            }
        )
        c.tmdb_resolver.refresh_indexes()

        fmj = parse_torrent_title(
            "Full.Metal.Jacket.1987.2160p.UHD.BluRay.REMUX.HEVC.DTS-HD.MA.5.1-Group "
            "[全金属外壳 美版UHD原盘 DIY简繁双语特效字幕]"
        )
        assert fmj.cn_aliases == ["全金属外壳"]
        res = c.tmdb_resolver.resolve_parsed(fmj, allow_api=False)
        assert res.get("tmdb_id") != 1051891


def test_animated_movie_falls_back_to_tmdb_movie_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container

        class _StubTmdb:
            def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
                return []

            def search_movie(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
                return [
                    {
                        "id": 10340,
                        "title": "小姐与流浪汉",
                        "original_title": "Lady and the Tramp",
                        "release_date": "1955-06-22",
                        "genre_ids": [16, 10751],
                        "popularity": 80.0,
                    }
                ]

            def get_movie_details(self, tmdb_id: int) -> dict[str, Any]:
                return {
                    "id": 10340,
                    "title": "小姐与流浪汉",
                    "original_title": "Lady and the Tramp",
                    "release_date": "1955-06-22",
                    "genres": [{"id": 16}, {"id": 10751}],
                }

        monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: _StubTmdb())
        parsed = parse_torrent_title(
            "Lady.And.The.Tramp.1955.2160p.UHD.BluRay.REMUX.DV.HDR10-Group "
            "[小姐与流浪汉 动画电影 简体/繁体]",
            rss_category="动漫(Animations)",
        )
        assert parsed.media_type == "anime"
        assert parsed.season is None and not parsed.episodes
        resolved = c.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
        assert resolved["confident"] is True
        assert resolved["tmdb_id"] == 10340
        assert resolved["tmdb_kind"] == "movie"


def test_non_video_filter_and_redos_validation() -> None:
    assert is_non_video_title("Genshin.Impact.OST.2024.FLAC+CUE-Group [原神 原声大碟 无损音乐]") is True
    assert is_non_video_title("Novel.Collection.EPUB+MOBI-Group", rss_category="电子书") is True
    assert (
        is_non_video_title("Frieren.S01.2023.1080p.BluRay.REMUX.AVC.FLAC.2.0-Group [葬送的芙莉莲]")
        is False
    )

    with pytest.raises(ValueError, match="嵌套量词"):
        validate_rss_rule_patterns("(a+)+$", "", use_regex=True)
    with pytest.raises(ValueError, match="长度"):
        validate_rss_rule_patterns("x" * 600, "", use_regex=True)


def test_rss_conditional_304_cache_and_html_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    rss_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        b"<item><title>Demo.Show.S01E01.2160p.WEB-DL-Group</title><link>https://pt.example.test/dl/1</link>"
        b'<enclosure url="https://pt.example.test/dl/1" length="1073741824"/></item>'
        b"</channel></rss>"
    )
    calls: list[dict[str, str]] = []
    real_client = httpx.Client

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.headers))
        if len(calls) == 1:
            return httpx.Response(200, content=rss_xml, headers={"ETag": '"v1"', "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT"})
        if "login" in str(request.url):
            return httpx.Response(200, content=b"<!DOCTYPE html><html><body>Login Required</body></html>")
        assert request.headers.get("if-none-match") == '"v1"'
        return httpx.Response(304)

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=transport))

    cli = RssClient()
    first = cli.fetch_feed("https://pt.example.test/rss.xml", feed_id=7)
    second = cli.fetch_feed("https://pt.example.test/rss.xml", feed_id=7)
    assert len(first) == 1 and len(second) == 1
    assert second[0].guid_key == first[0].guid_key

    with pytest.raises(ValueError, match="HTML"):
        cli.fetch_feed("https://pt.example.test/login.xml", feed_id=8)


def test_pure_dv_exclusion_switch_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_exclude_tags(["PURE_DV"]) == ["PURE_DV"]
    assert normalize_exclude_tags(["DV", "PURE_DV"]) == ["DV"]

    p_pure_dv = parse_torrent_title("Show.S01E01.2026.2160p.WEB-DL.H265.DoVi.AAC-Group")
    p_dual_dv = parse_torrent_title("Show.S01E01.2026.2160p.WEB-DL.H265.DoVi.HDR10.AAC-Group")
    sp_pure = build_spec_profile(p_pure_dv, "tv")
    sp_dual = build_spec_profile(p_dual_dv, "tv")
    assert sp_pure.dynamic_range == "DV"
    assert sp_dual.dynamic_range == "DV_HDR"

    sub_excl_all = {"target_resolution": "2160p", "target_dr": "HDR", "exclude_tags": ["DV"], "sdr_fallback": True}
    assert match_candidate_to_subscription(sp_pure, sub_excl_all) == 0
    assert match_candidate_to_subscription(sp_dual, sub_excl_all) == 0

    sub_excl_pure = {"target_resolution": "2160p", "target_dr": "HDR", "exclude_tags": ["PURE_DV"], "sdr_fallback": True}
    assert match_candidate_to_subscription(sp_pure, sub_excl_pure) == 0
    assert match_candidate_to_subscription(sp_dual, sub_excl_pure) == 2

    sub_allow_all = {"target_resolution": "2160p", "target_dr": "HDR", "exclude_tags": [], "allow_dv": True, "sdr_fallback": True}
    assert match_candidate_to_subscription(sp_pure, sub_allow_all) == 2
    assert match_candidate_to_subscription(sp_dual, sub_allow_all) == 2

    pol = {"min_resolution": "2160p", "min_tag": "HDR", "exclude_tags": ["PURE_DV"], "sdr_fallback": True, "auto_ep1_tv_donghua": True}
    assert check_auto_subscribe_eligibility("tv", [(p_pure_dv, sp_pure)], pol) is None
    auto_res = check_auto_subscribe_eligibility("tv", [(p_dual_dv, sp_dual)], pol)
    assert auto_res is not None
    assert auto_res["exclude_tags"] == ["PURE_DV"]
    assert auto_res["allow_dv"] is True

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app) as client:
        r_pol = client.put(
            "/api/wall/chase-policy",
            json={
                "min_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": ["PURE_DV"],
                "anime_min_resolution": "1080p",
                "anime_min_tag": "SDR",
                "anime_exclude_tags": ["PURE_DV"],
                "anime_require_cr": True,
                "sdr_fallback": True,
                "apply_to_auto_subs": False,
            },
        )
        assert r_pol.status_code == 200
        assert r_pol.json()["exclude_tags"] == ["PURE_DV"]

        r_sub = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 99001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "Test Show",
                "target_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": ["PURE_DV"],
                "allow_dv": True,
                "run_now": False,
            },
        )
        assert r_sub.status_code == 200
        sub_body = r_sub.json()["subscription"]
        assert sub_body["exclude_tags"] == ["PURE_DV"]
        assert sub_body["allow_dv"] is True

        r_sub_dv = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 99001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "Test Show",
                "target_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": ["DV"],
                "allow_dv": False,
                "run_now": False,
            },
        )
        assert r_sub_dv.status_code == 200
        assert r_sub_dv.json()["subscription"]["exclude_tags"] == ["DV"]
        assert r_sub_dv.json()["subscription"]["allow_dv"] is False

        r_sub_none = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 99001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "Test Show",
                "target_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": [],
                "allow_dv": True,
                "run_now": False,
            },
        )
        assert r_sub_none.status_code == 200
        assert r_sub_none.json()["subscription"]["exclude_tags"] == []
        assert r_sub_none.json()["subscription"]["allow_dv"] is True

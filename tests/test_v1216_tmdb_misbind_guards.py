"""Regression tests for TMDB misbind guards (v1.21.6)."""

from pathlib import Path

from app.db.connection import Database
from app.db.repositories import EmbyRepo, SettingsRepo, TmdbCatalogRepo, TmdbMappingsRepo
from app.domain.parser import is_valid_title_alias, parse_torrent_title
from app.services.tmdb_resolver import TmdbResolver


def _make_resolver(tmp_path: Path) -> TmdbResolver:
    db = Database(tmp_path / "test.db")
    return TmdbResolver(
        settings_repo=SettingsRepo(db),
        catalog_repo=TmdbCatalogRepo(db),
        mappings_repo=TmdbMappingsRepo(db),
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )


def test_region_movie_prefix_stripped_and_rejected_as_alias() -> None:
    p1 = parse_torrent_title(
        "[电影]Ghost Blowing Lamp of the Popeye Man 2022 1080p friDay WEB-DL H264 AAC-ADWeb"
        "[中国电影 牧野诡事之卸岭力士 / 牧野詭事之卸嶺力士 / Ghost Blowing Lamp of the Popeye Man *内嵌繁体字幕*]"
    )
    assert p1.title_cn == "牧野诡事之卸岭力士"
    assert "中国电影" not in p1.cn_aliases
    assert all(not a.startswith("中国电影") for a in p1.cn_aliases)

    p2 = parse_torrent_title(
        "[电影]DEAD END 2026 1080p friDay WEB-DL H264 AAC-ADWeb"
        "[台湾电影 死亡赌局 / 死亡賭局 / DEAD END *内嵌繁体字幕*]"
    )
    assert p2.title_cn == "死亡赌局"
    assert "台湾电影" not in p2.cn_aliases

    for bad in ("中国电影", "台湾电影", "美国电影", "韩国电影", "香港电影", "其他电影", "电影", "德剧", "纪录片"):
        assert is_valid_title_alias(bad) is False
    assert is_valid_title_alias("牧神记动画") is True


def test_tv_torrent_never_matches_movie_mapping_or_catalog(tmp_path: Path) -> None:
    resolver = _make_resolver(tmp_path)
    resolver.catalog_repo.upsert(
        {
            "tmdb_id": 1171462,
            "tmdb_kind": "movie",
            "category": "movie",
            "title": "黄金神威",
            "original_title": "ゴールデンカムイ",
            "aliases": ["黄金神威", "Golden Kamuy"],
            "year": 2024,
            "number_of_seasons": 1,
        }
    )
    resolver.mappings_repo.upsert(
        norm_key="goldenkamuy",
        tmdb_id=1171462,
        tmdb_kind="movie",
        category="movie",
        tmdb_name="黄金神威",
        title_cn="黄金神威",
        title_en="Golden Kamuy",
        source="auto",
    )
    resolver.mappings_repo.upsert(
        norm_key="黄金神威",
        tmdb_id=1171462,
        tmdb_kind="movie",
        category="movie",
        tmdb_name="黄金神威",
        title_cn="黄金神威",
        title_en="Golden Kamuy",
        source="auto",
    )
    resolver.refresh_indexes()

    p = parse_torrent_title(
        "Golden Kamuy S04 2022 1080p BluRay x265 10bit FLAC 2.0-ADE"
        "[黄金神威 第四季 / Golden Kamuy Season 4 / ゴールデンカムイ 4期 [01-13Fin]]"
    )
    res = resolver.resolve_parsed(p, allow_api=False)
    assert res["confident"] is False
    assert res["tmdb_id"] is None


def test_older_year_multi_season_torrent_rejected_against_newer_catalog(tmp_path: Path) -> None:
    resolver = _make_resolver(tmp_path)
    resolver.catalog_repo.upsert(
        {
            "tmdb_id": 239038,
            "tmdb_kind": "tv",
            "category": "variety",
            "title": "爱的修学旅行",
            "original_title": "爱的修学旅行",
            "aliases": ["爱的修学旅行", "Viva La Romance"],
            "year": 2023,
            "number_of_seasons": 2,
        }
    )
    resolver.refresh_indexes()

    p = parse_torrent_title(
        "[综艺]Viva La Romance S09 2018 2160p WEB-DL H.265 AAC2.0-HHWEB"
        "[妻子的浪漫旅行2026 | 全14集 | 4K | 类型:家庭/真人秀]"
    )
    res = resolver.resolve_parsed(p, allow_api=False)
    assert res["confident"] is False
    assert res["tmdb_id"] is None


def test_yearless_higher_season_drama_rejected_against_single_season_homonym(tmp_path: Path) -> None:
    resolver = _make_resolver(tmp_path)
    resolver.catalog_repo.upsert(
        {
            "tmdb_id": 312585,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "乌鸦俱乐部",
            "original_title": "อีกาสมาคม",
            "aliases": ["乌鸦俱乐部", "อีกาสมาคม", "The Crow Club อีกาสมาคม"],
            "year": 2026,
            "number_of_seasons": 1,
        }
    )
    resolver.refresh_indexes()

    p = parse_torrent_title(
        "Club De Cuervos S04 1080p NF WEB-DL DDP5.1 H264-HHWEB"
        "[乌鸦俱乐部 第四季 | 全12集 | 类型:剧情/喜剧]"
    )
    res = resolver.resolve_parsed(p, allow_api=False)
    assert res["confident"] is False
    assert res["tmdb_id"] is None

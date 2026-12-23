"""Tests for v1.20.3 movie sequel alias preservation, Latin prefix conflict guard, and renamer year check."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.domain.parser import parse_torrent_title
from app.main import create_app


def test_movie_sequel_does_not_strip_trailing_number_but_tv_does() -> None:
    p_mv = parse_torrent_title(
        "[Movies]Die Hard with a Vengeance 1995 GBR V2 BluRay Remux UHD HDR10 2160p DTS-HDMA5.1-CHD"
        "[虎胆龙威3 / 终极警探3(台)  英版原盘REMUX][72.01 GB][anonymous]"
    )
    assert p_mv.media_type == "movie"
    assert "虎胆龙威3" in p_mv.cn_aliases
    assert "虎胆龙威" not in p_mv.cn_aliases
    assert p_mv.year == 1995

    p_tv = parse_torrent_title(
        "[剧集]Taxi Driver S03 2025 1080p Viu WEB-DL H264 AAC-ADWeb[模范出租车3 / 全16集]"
    )
    assert p_tv.media_type == "tv"
    assert "模范出租车3" in p_tv.cn_aliases
    assert "模范出租车" in p_tv.cn_aliases


def test_movie_sequel_never_matches_earlier_movie_even_with_cached_mapping(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    c.catalog_repo.upsert(
        {
            "tmdb_id": 562,
            "tmdb_kind": "movie",
            "category": "movie",
            "title": "虎胆龙威",
            "original_title": "Die Hard",
            "aliases": ["虎胆龙威", "Die Hard"],
            "year": 1988,
        }
    )
    for nk in ("虎胆龙威", "diehard"):
        c.mappings_repo.upsert(
            norm_key=nk,
            tmdb_id=562,
            tmdb_kind="movie",
            category="movie",
            tmdb_name="虎胆龙威",
            title_cn="虎胆龙威",
            title_en="Die Hard",
            source="manual",
        )
    c.tmdb_resolver.refresh_indexes()

    # Latin conflict guard must reject Die Hard vs Die Hard with a Vengeance
    assert c.tmdb_resolver._latin_title_conflicts(
        "diehardwithavengeance",
        {"original_title": "Die Hard", "title": "虎胆龙威", "aliases": ["虎胆龙威", "Die Hard"]},
    )

    # Full CHD RSS title for 1995 sequel must NOT locally resolve to 1988 movie (562)
    p_dh3 = parse_torrent_title(
        "[Movies]Die Hard with a Vengeance 1995 GBR V2 BluRay Remux UHD HDR10 2160p DTS-HDMA5.1-CHD"
        "[虎胆龙威3 / 终极警探3(台)  英版原盘REMUX][72.01 GB][anonymous]"
    )
    res_dh3 = c.tmdb_resolver.resolve_parsed(p_dh3, allow_api=False)
    assert res_dh3["confident"] is False
    assert res_dh3["tmdb_id"] is None

    # Same Chinese title remake with different year (even with manual bare mapping) must NOT match 1988
    p_remake = parse_torrent_title("[Movies]Die Hard 2026 2160p BluRay Remux-CHD[虎胆龙威]")
    res_remake = c.tmdb_resolver.resolve_parsed(p_remake, allow_api=False)
    assert res_remake["confident"] is False
    assert res_remake["tmdb_id"] is None

    # Original 1988 movie still matches 562 cleanly
    p_dh1 = parse_torrent_title(
        "[Movies]Die Hard 1988 EUR V2 BluRay Remux UHD HDR10 2160p DTS-HDMA5.1-CHD[虎胆龙威]"
    )
    res_dh1 = c.tmdb_resolver.resolve_parsed(p_dh1, allow_api=False)
    assert res_dh1["confident"] is True
    assert res_dh1["tmdb_id"] == 562


def test_renamer_resolve_media_entry_enforces_year_on_downloads_and_rss(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    all_downloads = [
        {
            "tmdb_id": 562,
            "title": "虎胆龙威",
            "raw_title": "[Movies]Die Hard 1988 EUR V2 BluRay Remux-CHD[虎胆龙威]",
        }
    ]
    all_rss = [
        {
            "tmdb_id": 562,
            "feed_name": "chd",
            "rss_category": "Movies",
            "raw_title": "[Movies]Die Hard 1988 EUR V2 BluRay Remux-CHD[虎胆龙威]",
        }
    ]

    # Disable API fallback to isolate step 2 (downloads) and step 3 (rss)
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: None)

    # 1995 movie must NOT match 1988 movie via downloads/rss fallback
    assert (
        c.renamer_service._resolve_media_entry(
            "Die Hard 1995 BluRay Remux-CHD", all_downloads, all_rss
        )
        is None
    )

    # 1988 movie matches 562 cleanly
    hit = c.renamer_service._resolve_media_entry(
        "Die Hard 1988 BluRay Remux-CHD", all_downloads, all_rss
    )
    assert hit is not None
    assert hit[0] == 562

"""Tests for v1.21.9 CN-dub / bilingual dynamic TMDB routing without polluting base mappings."""

from __future__ import annotations

from pathlib import Path

from app.domain.parser import parse_torrent_title
from app.main import create_app


def _seed_conan_fixture(app) -> None:
    c = app.state.container
    c.catalog_repo.upsert(
        {
            "tmdb_id": 30983,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "名侦探柯南",
            "original_title": "名探偵コナン",
            "aliases": ["Detective Conan", "Case Closed", "Meitantei Conan"],
            "year": 1996,
            "status": "Returning Series",
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 1225}, "last_aired": {"season": 1, "episode": 1225}},
        }
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 320594,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "名侦探柯南（中配）",
            "original_title": "名侦探柯南（中配）",
            "aliases": ["名侦探柯南（中配）"],
            "year": 1996,
            "status": "Returning Series",
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 1284}, "last_aired": {"season": 1, "episode": 1284}},
        }
    )
    c.emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "emb-conan-dub",
                "tmdb_id": 320594,
                "title": "名侦探柯南（中配）",
                "original_title": "",
                "year": 1996,
                "library_name": "国语剧",
                "library_code": "cnshow",
                "category": "tv",
                "status": "Continuing",
                "path": "/media/cnshow/名侦探柯南（中配） (1996) [tmdb=320594]",
                "episode_count": 1284,
            }
        ],
        [],
    )
    c.tmdb_resolver.refresh_indexes()


def test_cn_dub_and_bilingual_releases_route_to_emby_dub_while_jp_stays_main(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "dub_route.db", start_scheduler=False)
    _seed_conan_fixture(app)
    resolver = app.state.container.tmdb_resolver

    # 1. ADWeb bilingual CN split release (S01E1285, 中日双语 [bilibili大陆]) -> 320594
    p_bili = parse_torrent_title(
        "Detective Conan S01E1285 1996 1080p Bilibili WEB-DL H264 AAC-ADWeb"
        "[[日漫] 名侦探柯南 / 名探偵コナン / Detective Conan 第1285集 中日双语 [bilibili大陆]]"
    )
    r_bili = resolver.resolve_parsed(p_bili, allow_api=False)
    assert r_bili["confident"] is True
    assert r_bili["tmdb_id"] == 320594
    assert r_bili["source"].endswith(":cn_dub")

    # 2. Explicit 中配 release (even at lower episode number) -> 320594
    p_dub = parse_torrent_title(
        "Detective Conan S01E1000 1996 1080p WEB-DL H264 AAC-Team[名侦探柯南 第1000集 中配]"
    )
    r_dub = resolver.resolve_parsed(p_dub, allow_api=False)
    assert r_dub["confident"] is True
    assert r_dub["tmdb_id"] == 320594

    # 3. Disk filename without Chinese subtitle, but episode 1285 > JP 1225 -> 320594 via overflow
    p_disk = parse_torrent_title("Detective.Conan.S01E1285.1996.1080p.Bilibili.WEB-DL.H264.AAC-ADWeb.mp4")
    r_disk = resolver.resolve_parsed(p_disk, allow_api=False)
    assert r_disk["confident"] is True
    assert r_disk["tmdb_id"] == 320594

    # 4. Pure Japanese release at JP episode 1225 (no CN dub keywords) -> stays on 30983!
    p_jp = parse_torrent_title("Detective.Conan.S01E1225.1996.1080p.CR.WEB-DL.H264.AAC-SubsPlease")
    r_jp = resolver.resolve_parsed(p_jp, allow_api=False)
    assert r_jp["confident"] is True
    assert r_jp["tmdb_id"] == 30983
    assert not r_jp["source"].endswith(":cn_dub")

    # 5. Another anime with 中日双语 but NO Emby （中配） variant stays on its own TMDB ID
    c = app.state.container
    c.catalog_repo.upsert(
        {
            "tmdb_id": 37854,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "航海王",
            "original_title": "ワンピース",
            "aliases": ["One Piece"],
            "year": 1999,
            "status": "Returning Series",
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 1120}},
        }
    )
    resolver.refresh_indexes()
    p_op = parse_torrent_title("One Piece S01E1120 1999 1080p WEB-DL[航海王 第1120集 中日双语]")
    r_op = resolver.resolve_parsed(p_op, allow_api=False)
    assert r_op["confident"] is True
    assert r_op["tmdb_id"] == 37854

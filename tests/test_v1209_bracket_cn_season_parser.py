"""Tests for v1.20.9 leading multi-word Chinese title parsing (e.g. [碰撞搜查线 第一季].Crash) and watch_new_torrents auto-heal."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.domain.parser import parse_torrent_title
from app.main import create_app


def test_parse_leading_bracketed_cn_with_season_space() -> None:
    p1 = parse_torrent_title("[碰撞搜查线 第一季].Crash.2024.S01.1080p.DSNP.WEB-DL.H264.AAC-UBWEB")
    assert p1.title_cn == "碰撞搜查线"
    assert p1.title_en == "Crash"
    assert p1.year == 2024
    assert p1.season == 1

    p2 = parse_torrent_title("[航拍中国 第四季].Aerial.China.2022.S04.Complete.2160p.WEB-DL.50Fps.HDR10.H265.10bit.AAC-UBWEB")
    assert p2.title_cn == "航拍中国"
    assert p2.title_en == "Aerial China"
    assert p2.year == 2022
    assert p2.season == 4

    p3 = parse_torrent_title("[隐瞒之事].True.Love.in.Disguise.2026.S01.2160p.WEB-DL.60Fps.HQ.HDR10.H265.10bit.AAC-UBWEB")
    assert p3.title_cn == "隐瞒之事"
    assert p3.title_en == "True Love in Disguise"
    assert p3.year == 2026

    # Pure ASCII/numeric titles must not be broken
    p4 = parse_torrent_title("2024.The.Movie.2024.1080p.WEB-DL-Group")
    assert p4.title_cn == ""
    assert p4.title_en == "2024 The Movie"


def test_watch_new_torrents_auto_heals_held_torrent_when_local_mapping_matches(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "heal.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"renamer_dry_run": False, "qb_manager_dry_run": False})
    c.settings_repo.patch(
        "tmdb_rename",
        {"enabled": True, "scan_dirs": ["/downloads/web"], "tag_style": "hyphen_append", "rename_folder": True, "rename_files": True},
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080")
    c.settings_repo.set(
        "download_targets",
        {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web", "save_path": "/downloads/web"}]},
    )
    # Seed catalog entry for 碰撞搜查线 (226102)
    c.catalog_repo.upsert(
        {
            "tmdb_id": 226102,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "碰撞搜查线",
            "original_title": "크래시",
            "aliases": ["Crash", "碰撞搜查线"],
            "year": 2024,
        }
    )
    c.tmdb_resolver.refresh_indexes()

    h = "9" * 40
    t_name = "[碰撞搜查线 第一季].Crash.2024.S01.1080p.DSNP.WEB-DL.H264.AAC-UBWEB"
    # Simulate old pending record created before parser fix
    c.pending_ident_repo.upsert_pending(
        {
            "norm_key": "碰撞搜查线第一季crash:2024",
            "torrent_hash": h,
            "qb_client": "qb1",
            "raw_title": t_name,
            "title_guess": "碰撞搜查线 第一季 Crash",
            "title_en": "碰撞搜查线 第一季 Crash",
            "year": 2024,
            "category": "tv",
            "candidates": [],
            "reason": "TMDB 无匹配结果",
        }
    )
    assert c.pending_ident_repo.is_hash_held(h) is True

    torrents = [
        SimpleNamespace(
            hash=h,
            name=t_name,
            category="web",
            save_path="/downloads/web",
            content_path=f"/downloads/web/{t_name}",
            state="downloading",
            progress=0.7,
        )
    ]
    renamed: list[tuple[str, str]] = []

    class _FakePool:
        def list_torrents(self, cfg: dict[str, Any]) -> list[Any]:
            return list(torrents)

        def list_torrent_files(self, cfg: dict[str, Any], th: str) -> list[Any]:
            return [SimpleNamespace(name=f"{t_name}/{t_name}.S01E01.mkv")]

        def rename_file(self, cfg: dict[str, Any], th: str, old_p: str, new_p: str) -> None:
            renamed.append(("file", new_p))

        def rename_folder(self, cfg: dict[str, Any], th: str, old_p: str, new_p: str) -> None:
            renamed.append(("folder", new_p))

    c.renamer_service.qb_pool = _FakePool()
    res = c.renamer_service.watch_new_torrents()
    assert res["executed"] == 2
    assert any(k == "folder" and "-[tmdb=226102]" in p for k, p in renamed)
    assert c.pending_ident_repo.list(status="pending") == []

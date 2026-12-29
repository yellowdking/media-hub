"""Tests for v1.21.1 hot-path performance optimizations and cache isolation."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.container import build_container
from app.db.connection import Database
from app.db.repos import EmbyRepo, SettingsRepo
from app.domain.episode_mapping import map_episode_with_offset_rules, matches_offset_pattern
from app.domain.parser import parse_torrent_title


def test_offset_rules_correctness_and_speed() -> None:
    rules = [
        {
            "enabled": True,
            "mode": "offset",
            "match_pattern": f"测试剧{i} | Test.Show.{i}",
            "source_season": 2 if i % 2 == 0 else 3,
            "target_season": 1,
            "episode_offset": 12,
            "max_source_ep": 24,
            "tmdb_id": 10000 + i,
        }
        for i in range(30)
    ]
    rules.append(
        {
            "enabled": True,
            "mode": "offset",
            "match_pattern": "遮天 Baha | Shrouding.the.Heavens Baha",
            "source_season": 2,
            "target_season": 1,
            "episode_offset": 52,
            "max_source_ep": 52,
            "tmdb_id": 223344,
        }
    )

    # Pattern + CJK whitespace + qualifier match
    assert matches_offset_pattern("遮天 Baha | Shrouding.the.Heavens Baha", "遮 天 S02E05 1080p Baha WEB-DL")
    assert not matches_offset_pattern("遮天 Baha", "遮天 S02E05 1080p CR WEB-DL")

    # TMDB match respects qualifier
    assert map_episode_with_offset_rules(["遮天 S02E05 Baha"], 2, 5, rules, tmdb_id=223344) == (1, 57)
    assert map_episode_with_offset_rules(["遮天 S02E05 CR"], 2, 5, rules, tmdb_id=223344) == (2, 5)
    # Season & max_source_ep guard
    assert map_episode_with_offset_rules(["遮天 S01E05 Baha"], 1, 5, rules, tmdb_id=223344) == (1, 5)
    assert map_episode_with_offset_rules(["遮天 S02E60 Baha"], 2, 60, rules, tmdb_id=223344) == (2, 60)

    t0 = time.perf_counter()
    for ep in range(1, 2001):
        map_episode_with_offset_rules(["剑来", "Jian.Lai.S01E01.2160p.HDR"], 1, ep % 24 + 1, rules, tmdb_id=999999)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 250, f"offset matching too slow: {elapsed_ms:.1f}ms"


def test_parse_torrent_title_fast_copy_isolation() -> None:
    p1 = parse_torrent_title("剑来.Sword.of.Coming.S01E05.2160p.WEB-DL.H265.HDR-Group")
    orig_eps = list(p1.episodes)
    orig_hdr = list(p1.hdr_types)
    orig_aliases = list(p1.cn_aliases)

    p1.episodes.append(999)
    p1.hdr_types.append("FAKE")
    p1.cn_aliases.append("MUTATED")

    p2 = parse_torrent_title("剑来.Sword.of.Coming.S01E05.2160p.WEB-DL.H265.HDR-Group")
    assert p2.episodes == orig_eps
    assert p2.hdr_types == orig_hdr
    assert p2.cn_aliases == orig_aliases


def test_emby_episodes_map_cache_isolation_and_invalidation(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    repo = EmbyRepo(db)

    repo.replace_snapshot(
        [
            {
                "emby_series_id": "s1",
                "tmdb_id": 101,
                "title": "Show One",
                "library_code": "cnshow",
                "category": "tv",
                "status": "Continuing",
                "path": "/media/embymedia/cnshow/Show One [tmdb=101]",
                "episode_count": 1,
            }
        ],
        [{"emby_series_id": "s1", "season": 1, "episode": 1, "resolution": "2160p", "is_hdr": True, "path": "/a.strm"}],
    )

    by_sid1, by_tmdb1 = repo.get_all_episodes_map()
    assert (1, 1) in by_sid1["s1"]
    assert (1, 1) in by_tmdb1[101]

    # Mutate returned dicts and verify cache stays clean
    by_sid1["s1"][(1, 99)] = {"season": 1, "episode": 99}
    by_tmdb1[101][(1, 99)] = {"season": 1, "episode": 99}
    by_sid2, by_tmdb2 = repo.get_all_episodes_map()
    assert (1, 99) not in by_sid2["s1"]
    assert (1, 99) not in by_tmdb2[101]

    # replace_snapshot invalidates cache
    repo.replace_snapshot(
        [
            {
                "emby_series_id": "s1",
                "tmdb_id": 101,
                "title": "Show One",
                "library_code": "cnshow",
                "category": "tv",
                "status": "Continuing",
                "path": "/media/embymedia/cnshow/Show One [tmdb=101]",
                "episode_count": 2,
            }
        ],
        [
            {"emby_series_id": "s1", "season": 1, "episode": 1, "resolution": "2160p", "is_hdr": True, "path": "/a.strm"},
            {"emby_series_id": "s1", "season": 1, "episode": 2, "resolution": "2160p", "is_hdr": True, "path": "/b.strm"},
        ],
    )
    _, by_tmdb3 = repo.get_all_episodes_map()
    assert set(by_tmdb3[101].keys()) == {(1, 1), (1, 2)}

    # delete_series invalidates cache
    assert repo.delete_series("s1") is True
    by_sid4, by_tmdb4 = repo.get_all_episodes_map()
    assert by_sid4 == {}
    assert by_tmdb4 == {}


def test_settings_repo_cache_isolation_and_updates(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    sr = SettingsRepo(db)

    sr.set("custom_cfg", {"nested": ["a"], "flag": True})
    v1 = sr.get("custom_cfg")
    v1["nested"].append("mutated")
    v1["flag"] = False

    v2 = sr.get("custom_cfg")
    assert v2 == {"nested": ["a"], "flag": True}

    sr.patch("custom_cfg", {"flag": False})
    assert sr.get("custom_cfg") == {"nested": ["a"], "flag": False}


def test_get_media_detail_uses_single_show_query_not_full_rss_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "hub.db")
    c = build_container(db, data_dir=tmp_path)
    feed = c.feeds_repo.create(name="PT1", url="https://pt.local/rss", enabled=True, for_chase=True)
    c.catalog_repo.upsert(
        {"tmdb_id": 55501, "tmdb_kind": "tv", "category": "tv", "title": "测试剧", "year": 2026}
    )
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "PT1",
        [
            {
                "guid_key": "gk-55501-1",
                "raw_title": "测试剧.Test.Show.S01E01.2160p.WEB-DL.H265.HDR-Group",
                "rss_category": "TV",
                "pub_date": "",
                "download_url": "https://pt.local/dl/1",
                "enclosure_bytes": 4 * (1024**3),
                "tmdb_id": 55501,
                "tmdb_kind": "tv",
            }
        ],
    )

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("get_media_detail must not scan full _collect_media_groups")

    monkeypatch.setattr(c.wall_service, "_collect_media_groups", _boom)
    detail = c.wall_service.get_media_detail(55501, "tv")
    assert detail["tmdb_id"] == 55501
    assert detail["title"] == "测试剧"
    assert len(detail["episodes"]) == 1
    assert detail["episodes"][0]["code"] == "S01E01"


def test_renamer_run_all_skips_verified_clean_hashes_and_reuses_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "hub.db")
    c = build_container(db, data_dir=tmp_path)
    c.settings_repo.patch("mode", {"renamer_dry_run": False})
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", enabled=True)
    c.settings_repo.set(
        "download_targets",
        {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web", "save_path": str(tmp_path)}]},
    )

    scan_dir = tmp_path / "scan"
    scan_dir.mkdir()
    for i in range(3):
        c.renamer_repo.create_rule(
            {
                "name": f"rule_{i}",
                "scan_dir": str(scan_dir),
                "match_pattern": f"Show{i}",
                "mode": "offset",
                "source_season": 2,
                "target_season": 1,
                "episode_offset": 12,
                "enabled": True,
            }
        )

    fake_torrent = SimpleNamespace(
        hash="a" * 40,
        name="Already.Tagged.S01E01-[tmdb=12345]",
        category="web",
        save_path=str(tmp_path),
        content_path=str(tmp_path / "Already.Tagged.S01E01-[tmdb=12345]"),
        state="uploading",
        progress=1.0,
    )
    list_files_calls = 0
    guard_calls = 0
    orig_guard = c.renamer_service._non_chase_guard

    def _counting_guard(*args: object, **kwargs: object) -> object:
        nonlocal guard_calls
        guard_calls += 1
        return orig_guard(*args, **kwargs)

    def _counting_list_files(cfg: object, h: str) -> list[object]:
        nonlocal list_files_calls
        list_files_calls += 1
        return [SimpleNamespace(name="Already.Tagged.S01E01-[tmdb=12345].mkv")]

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg: [fake_torrent])
    monkeypatch.setattr(c.qb_pool, "list_torrent_files", _counting_list_files)
    monkeypatch.setattr(c.renamer_service, "_non_chase_guard", _counting_guard)

    # First run inspects the torrent once and calls _non_chase_guard once for all 3 rules
    c.renamer_service.run_all()
    assert list_files_calls == 1
    assert guard_calls == 1

    # Second run skips already-verified torrent completely (0 list_torrent_files calls!)
    c.renamer_service.run_all()
    assert list_files_calls == 1
    assert guard_calls == 2



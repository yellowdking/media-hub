"""Tests for v1.21.1 hot-path performance optimizations and cache isolation."""

from __future__ import annotations

import time
from pathlib import Path

from app.db.connection import Database
from app.db.repositories import EmbyRepo, SettingsRepo
from app.domain.parser import parse_torrent_title
from app.domain.spec import map_episode_with_offset_rules, matches_offset_pattern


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


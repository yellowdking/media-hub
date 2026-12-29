"""Tests for v1.15.6: cross-season cumulative episode normalization, CR early-fallback guard, and delete rules."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain.delete_rule_matcher import validate_delete_rule_payload
from app.domain.episode_mapping import map_and_normalize_episode, normalize_tmdb_season_episode
from app.main import create_app


def test_normalize_tmdb_season_episode_boundaries_and_manual_priority() -> None:
    meta_12_12 = {
        "counts": {"1": 12, "2": 12},
        "last_aired": {"season": 2, "episode": 10},
        "next_aired": {"season": 2, "episode": 11},
    }
    assert normalize_tmdb_season_episode(2, 11, meta_12_12, show_status="Returning Series") == (2, 11)
    assert normalize_tmdb_season_episode(2, 23, meta_12_12, show_status="Returning Series") == (2, 11)
    assert normalize_tmdb_season_episode(1, 23, meta_12_12, show_status="Returning Series") == (2, 11)

    # 24-ep Season 2 early airing (ep 14 is cumulative ep 2 <= next_aired+1, while SVIP ep 13 on next_aired=10 is NOT shifted)
    meta_12_24 = {
        "counts": {"1": 12, "2": 24},
        "last_aired": {"season": 2, "episode": 1},
        "next_aired": {"season": 2, "episode": 2},
    }
    assert normalize_tmdb_season_episode(2, 14, meta_12_24, show_status="Returning Series") == (2, 2)

    meta_12_24_svip = {
        "counts": {"1": 12, "2": 24},
        "last_aired": {"season": 2, "episode": 9},
        "next_aired": {"season": 2, "episode": 10},
    }
    assert normalize_tmdb_season_episode(2, 13, meta_12_24_svip, show_status="Returning Series") == (2, 13)

    # Explicit user offset rule takes top priority without double shifting
    manual_rules = [
        {
            "enabled": True,
            "mode": "offset",
            "tmdb_id": 230050,
            "match_pattern": "Demo.Anime Baha",
            "source_season": 2,
            "target_season": 2,
            "episode_offset": -10,
            "max_source_ep": 0,
        }
    ]
    cat_row = {"seasons_meta": meta_12_12, "status": "Returning Series"}
    assert (
        map_and_normalize_episode(
            ["Demo.Anime.S02E23.Baha"],
            2,
            23,
            manual_rules,
            tmdb_id=230050,
            cat_row=cat_row,
        )
        == (2, 13)
    )
    assert (
        map_and_normalize_episode(
            ["Demo.Anime.S02E23.CR"],
            2,
            23,
            manual_rules,
            tmdb_id=230050,
            cat_row=cat_row,
        )
        == (2, 11)
    )


def test_cr_vs_cumulative_baha_dedup_early_guard_and_prerename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        pushed_torrents: list[dict[str, Any]] = []
        renamed_ops: list[tuple[str, str, str]] = []

        class _FakePool:
            def list_torrents(self, cfg: dict) -> list[Any]:
                return []

            def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
                if t_hash == "hash_baha_24":
                    return [
                        SimpleNamespace(
                            name="Demo.Anime.S02.2026.1080p.Baha.WEB-DL.x264.AAC-Group/"
                            "Demo.Anime.S02E24.2026.1080p.Baha.WEB-DL.x264.AAC-Group.mp4",
                            index=0,
                        )
                    ]
                return []

            def rename_file(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("file", old_path, new_path))

            def rename_folder(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("folder", old_path, new_path))

            def get_free_space_bytes(self, cfg: dict) -> int:
                return 500 * (1024**3)

            def add_torrent(self, cfg: dict, **kw: Any) -> str:
                pushed_torrents.append(kw)
                title_hint = str(kw.get("urls") or "")
                return "hash_cr_11" if "759908" in title_hint else "hash_baha_x"

        c.qb_pool = _FakePool()
        c.wall_service.planner.qb_pool = _FakePool()
        c.renamer_service.qb_pool = _FakePool()

        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        c.settings_repo.set(
            "download_target",
            {"qb_client": "QBMain", "category": "web", "save_path": "/downloads/web", "add_paused": True},
        )
        c.settings_repo.set(
            "mode",
            {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
        )
        feed = c.feeds_repo.create(name="FeedA", url="https://pt.example.test/rss.xml", interval_seconds=600)

        c.catalog_repo.upsert(
            {
                "tmdb_id": 230050,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "归还者的魔法要特别",
                "original_title": "Returners Magic",
                "status": "Returning Series",
                "number_of_seasons": 2,
                "seasons_meta": {
                    "counts": {"1": 12, "2": 12},
                    "last_aired": {"season": 2, "episode": 10},
                    "next_aired": {"season": 2, "episode": 11},
                },
            }
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 230050,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "归还者的魔法要特别",
                "target_spec_key": "CR:1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "target_platform": "CR",
                "sdr_fallback": True,
                "status": "active",
            }
        )

        # Case 1: Both CR S02E11 and Baha S02E23 present -> only CR pushed (no duplicate S02E23!)
        now_pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=3))
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "g_baha_23",
                    "raw_title": "[动漫]Returners Magic S02E23 2026 1080p Baha WEB-DL x264 AAC-Group[第二季 第23集]",
                    "enclosure_bytes": 450_000_000,
                    "pub_date": now_pub,
                    "download_url": "https://pt.example.test/download.php?id=759907",
                    "tmdb_id": 230050,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "g_cr_11",
                    "raw_title": "[动漫]Returners Magic S02E11 2026 1080p CR WEB-DL H264 AAC-Group[第二季 第11集]",
                    "enclosure_bytes": 900_000_000,
                    "pub_date": now_pub,
                    "download_url": "https://pt.example.test/download.php?id=759908",
                    "tmdb_id": 230050,
                    "tmdb_kind": "tv",
                },
            ],
        )
        res1 = c.wall_service.run_auto_download()
        assert res1["pushed"] == 1
        assert len(pushed_torrents) == 1
        assert "759908" in pushed_torrents[0]["urls"]

        # Case 2: Fresh Baha S02E24 arrives 5 min before CR on an active CR season -> early guard holds fallback
        fresh_pub = format_datetime(datetime.now(timezone.utc) - timedelta(minutes=5))
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "g_baha_24",
                    "raw_title": "[动漫]Returners Magic S02E24 2026 1080p Baha WEB-DL x264 AAC-Group[第二季 第24集]",
                    "enclosure_bytes": 450_000_000,
                    "pub_date": fresh_pub,
                    "download_url": "https://pt.example.test/download.php?id=759999",
                    "tmdb_id": 230050,
                    "tmdb_kind": "tv",
                }
            ],
        )
        res2 = c.wall_service.run_auto_download()
        assert res2["pushed"] == 0

        # Case 3: Pre-download rename auto-normalizes Baha S02E24 -> S02E12 + -[tmdb=230050]
        fake_t = SimpleNamespace(
            hash="hash_baha_24",
            name="Demo.Anime.S02.2026.1080p.Baha.WEB-DL.x264.AAC-Group",
            category="web",
            save_path="/downloads/web",
            state="stoppedDL",
            progress=0.0,
        )
        ren = c.renamer_service.rename_torrent_pre_download(
            {"name": "QBMain"},
            fake_t,
            known_tmdb_id=230050,
            dry_run=False,
        )
        assert ren["matched"] >= 1
        file_renames = [new_p for kind, _, new_p in renamed_ops if kind == "file"]
        assert any("S02E12" in fp and "[tmdb=230050]" in fp for fp in file_renames)


def test_vertex_delete_rules_timeout_duration_and_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="分类"):
        validate_delete_rule_payload(
            {
                "name": "bad",
                "categories": "",
                "conditions": [{"field": "progress", "op": "<", "value": 100}],
            }
        )

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app) as client:
        c = app.state.container
        now_ts = time.time()

        live_torrents = [
            SimpleNamespace(
                hash="h_old_slow",
                name="Old.Slow.Remux.1999.2160p-Group",
                category="remux_cat",
                state="downloading",
                progress=0.18,
                size=50 * (1024**3),
                total_size=50 * (1024**3),
                amount_left=41 * (1024**3),
                added_on=int(now_ts - 13 * 3600),
                completion_on=0,
                time_active=13 * 3600,
                dlspeed=12 * 1024,
                upspeed=0,
                ratio=0.0,
                save_path="/downloads/remux",
                tags="",
            ),
            SimpleNamespace(
                hash="h_done_old",
                name="Done.Remux.2001.2160p-Group",
                category="remux_cat",
                state="uploading",
                progress=1.0,
                size=40 * (1024**3),
                total_size=40 * (1024**3),
                amount_left=0,
                added_on=int(now_ts - 20 * 3600),
                completion_on=int(now_ts - 18 * 3600),
                time_active=20 * 3600,
                dlspeed=0,
                upspeed=2048 * 1024,
                ratio=1.5,
                save_path="/downloads/remux",
                tags="",
            ),
            SimpleNamespace(
                hash="h_keep_protected",
                name="Keep.Show.2020.2160p-Group",
                category="keep",
                state="downloading",
                progress=0.1,
                size=30 * (1024**3),
                total_size=30 * (1024**3),
                amount_left=27 * (1024**3),
                added_on=int(now_ts - 48 * 3600),
                completion_on=0,
                time_active=48 * 3600,
                dlspeed=0,
                upspeed=0,
                ratio=0.0,
                save_path="/downloads/keep",
                tags="",
            ),
            SimpleNamespace(
                hash="h_sustained_slow",
                name="New.Stalled.Web.2026-Group",
                category="web_slow",
                state="downloading",
                progress=0.05,
                size=10 * (1024**3),
                total_size=10 * (1024**3),
                amount_left=9 * (1024**3),
                added_on=int(now_ts - 3600),
                completion_on=0,
                time_active=3600,
                dlspeed=10 * 1024,
                upspeed=0,
                ratio=0.0,
                save_path="/downloads/web",
                tags="",
            ),
        ]
        deleted_calls: list[tuple[str, bool]] = []

        class _FakeDelPool:
            def list_torrents(self, cfg: dict) -> list[SimpleNamespace]:
                return list(live_torrents)

            def list_torrent_trackers(self, cfg: dict, t_hash: str) -> list[dict]:
                return [{"tier": 0, "status": 2, "url": "https://pt.example.test/ann", "msg": ""}]

            def delete_torrent(self, cfg: dict, t_hash: str, *, delete_files: bool = True) -> None:
                deleted_calls.append((t_hash, delete_files))
                live_torrents[:] = [t for t in live_torrents if t.hash != t_hash]

        c.qb_pool = _FakeDelPool()
        c.qb_manager_service.qb_pool = _FakeDelPool()
        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        c.settings_repo.set(
            "mode",
            {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
        )
        c.downloads_repo.create(
            {
                "tmdb_id": None,
                "tmdb_kind": "movie",
                "title": "Old.Slow.Remux",
                "season": 1,
                "episodes": [0],
                "spec_key": "2160p:HDR:REMUX",
                "torrent_hash": "h_old_slow",
                "qb_client": "QBMain",
                "category": "remux_cat",
                "raw_title": "Old.Slow.Remux.1999.2160p-Group",
                "status": "pushed",
            }
        )

        # Draft preview works without rule name, whereas create still requires rule name
        draft_rule = {
            "name": "",
            "client_name": "QBMain",
            "categories": "remux_cat",
            "duration_seconds": 0,
            "delete_files": True,
            "max_delete_count": 0,
            "sort_by": "added_asc",
            "conditions": [
                {"field": "progress", "op": "<", "value": 100},
                {"field": "added_hours", "op": ">=", "value": 12},
            ],
            "enabled": True,
        }
        r_draft_prev = client.post("/api/downloader/delete-rules/preview", json=draft_rule)
        assert r_draft_prev.status_code == 200
        assert r_draft_prev.json()["matched_count"] == 1
        assert client.post("/api/downloader/delete-rules", json=draft_rule).status_code == 400

        # Create 12h unfinished rule via API and verify preview + execution
        r_create = client.post(
            "/api/downloader/delete-rules",
            json={
                "name": "12h未完删种",
                "client_name": "QBMain",
                "categories": "remux_cat",
                "duration_seconds": 0,
                "delete_files": True,
                "max_delete_count": 0,
                "sort_by": "added_asc",
                "conditions": [
                    {"field": "progress", "op": "<", "value": 100},
                    {"field": "added_hours", "op": ">=", "value": 12},
                ],
                "enabled": True,
            },
        )
        assert r_create.status_code == 200
        rule_12h = r_create.json()

        r_prev = client.post("/api/downloader/delete-rules/preview", json=rule_12h)
        assert r_prev.status_code == 200
        assert r_prev.json()["matched_count"] == 1
        assert r_prev.json()["items"][0]["hash"] == "h_old_slow"

        cyc1 = c.qb_manager_service.run_cycle()
        assert any(a["action"] == "delete_by_rule" and "Old.Slow.Remux" in a["name"] for a in cyc1["actions"])
        assert ("h_old_slow", True) in deleted_calls
        remaining_hashes = {t.hash for t in live_torrents}
        assert "h_done_old" in remaining_hashes
        assert "h_keep_protected" in remaining_hashes
        assert c.downloads_repo.has_title_pushed("Old.Slow.Remux.1999.2160p-Group") is True

        # Create sustained-duration slow rule (600s) and verify duration timer behavior
        r_slow = client.post(
            "/api/downloader/delete-rules",
            json={
                "name": "慢速清理",
                "client_name": "",
                "categories": "web_slow",
                "duration_seconds": 600,
                "delete_files": True,
                "conditions": [
                    {"field": "state", "op": "==", "value": "downloading"},
                    {"field": "dlspeed_kb", "op": "<", "value": 50},
                ],
                "enabled": True,
            },
        )
        assert r_slow.status_code == 200
        slow_id = int(r_slow.json()["id"])

        cyc2 = c.qb_manager_service.run_cycle()
        assert not any(a["action"] == "delete_by_rule" for a in cyc2["actions"])
        assert ("h_sustained_slow", True) not in deleted_calls

        # Backdate match timer past 600s -> now deleted
        c.qb_manager_service._delete_match_since[(slow_id, "QBMain", "h_sustained_slow")] = time.time() - 650
        cyc3 = c.qb_manager_service.run_cycle()
        assert any(a["action"] == "delete_by_rule" and a["rule_name"] == "慢速清理" for a in cyc3["actions"])
        assert ("h_sustained_slow", True) in deleted_calls

        assert client.get("/api/downloader/delete-rules").status_code == 200
        assert client.delete(f"/api/downloader/delete-rules/{rule_12h['id']}").status_code == 200

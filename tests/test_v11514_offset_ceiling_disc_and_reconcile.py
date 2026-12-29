"""Tests for v1.15.14: dynamic episode ceiling, cumulative S02+ fold, disc guard, and pushed reconciliation."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain.episode_mapping import (
    infer_single_season_offset,
    map_and_normalize_episode,
    normalize_tmdb_season_episode,
)
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def _make_weekly_eps(start_ep: int, count: int, start_date: str) -> list[dict[str, Any]]:
    base = date.fromisoformat(start_date)
    return [
        {"episode_number": start_ep + i, "air_date": (base + timedelta(days=7 * i)).isoformat()}
        for i in range(count)
    ]


def _apothecary_data() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    s1_eps = [
        *_make_weekly_eps(1, 24, "2023-10-22"),
        *_make_weekly_eps(25, 24, "2025-01-10"),
        *_make_weekly_eps(49, 12, "2026-10-02"),
        *_make_weekly_eps(61, 12, "2027-04-02"),
    ]
    meta = {
        "counts": {"1": 72},
        "last_aired": {"season": 1, "episode": 59},
        "next_aired": {"season": 1, "episode": 60},
        "s1_episodes": s1_eps,
        "s1_episodes_fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    return meta, s1_eps


def test_infer_single_season_offset_sets_smart_max_source_ep() -> None:
    # 1. Closed mid-series cour (药屋少女 S03: [49..60] followed by [61..72]) -> max_source_ep == 12
    apo_meta, apo_eps = _apothecary_data()
    res_apo = infer_single_season_offset(
        raw_season=3,
        raw_episodes=list(range(1, 13)),
        seasons_meta=apo_meta,
        s1_episodes=apo_eps,
        source_year=2026,
        show_year=2023,
        is_complete_pack=True,
        pack_episode_count=12,
        show_status="Returning Series",
    )
    assert res_apo is not None
    assert res_apo["episode_offset"] == 48
    assert res_apo["max_source_ep"] == 12

    # 2. Ended show (转生为第七王子 S02: [13..24], status=Ended) -> max_source_ep == 12
    seventh_eps = [
        *_make_weekly_eps(1, 12, "2024-04-02"),
        *_make_weekly_eps(13, 12, "2025-07-10"),
    ]
    seventh_meta = {"counts": {"1": 24}, "last_aired": {"season": 1, "episode": 24}}
    res_7th = infer_single_season_offset(
        raw_season=2,
        raw_episodes=list(range(1, 13)),
        seasons_meta=seventh_meta,
        s1_episodes=seventh_eps,
        source_year=2025,
        show_year=2024,
        is_complete_pack=True,
        pack_episode_count=12,
        show_status="Ended",
    )
    assert res_7th is not None
    assert res_7th["episode_offset"] == 12
    assert res_7th["max_source_ep"] == 12

    # 3. Open long-running donghua (凡人修仙传 S05: offset=176, seg_cnt=35) -> max_source_ep == 176
    rm_eps = [
        *_make_weekly_eps(1, 21, "2020-07-25"),
        *_make_weekly_eps(22, 51, "2021-11-14"),
        *_make_weekly_eps(73, 4, "2023-07-30"),
        *_make_weekly_eps(77, 48, "2023-11-25"),
        *_make_weekly_eps(125, 52, "2025-01-18"),
        *_make_weekly_eps(177, 35, "2026-06-13"),
    ]
    rm_meta = {"counts": {"1": 211}, "last_aired": {"season": 1, "episode": 204}, "next_aired": {"season": 1, "episode": 205}}
    res_rm = infer_single_season_offset(
        raw_season=5,
        raw_episodes=[28],
        seasons_meta=rm_meta,
        s1_episodes=rm_eps,
        pub_date="2026-12-12T10:00:00+00:00",
        source_year=2026,
        show_year=2020,
        show_status="Returning Series",
    )
    assert res_rm is not None
    assert res_rm["episode_offset"] == 176
    assert res_rm["max_source_ep"] == 176

    # 4. Short-offset ongoing S02 (offset=12, Returning Series) -> max_source_ep == 0 (S02 may run 24 eps)
    short_eps = [
        *_make_weekly_eps(1, 12, "2025-01-01"),
        *_make_weekly_eps(13, 6, "2026-11-01"),
    ]
    short_meta = {"counts": {"1": 18}, "last_aired": {"season": 1, "episode": 17}, "next_aired": {"season": 1, "episode": 18}}
    res_short = infer_single_season_offset(
        raw_season=2,
        raw_episodes=[5],
        seasons_meta=short_meta,
        s1_episodes=short_eps,
        pub_date="2026-11-29T10:00:00+00:00",
        source_year=2026,
        show_year=2025,
        show_status="Returning Series",
    )
    assert res_short is not None
    assert res_short["episode_offset"] == 12
    assert res_short["max_source_ep"] == 0


def test_single_season_cumulative_fold_and_legacy_zero_cap_guard() -> None:
    apo_meta, _ = _apothecary_data()
    cat_row = {"seasons_meta": apo_meta, "status": "Returning Series"}

    # Direct single-season cumulative fold: S03E60 -> (1, 60), while S03E12 stays (3, 12) for offset rule
    assert normalize_tmdb_season_episode(3, 60, apo_meta, show_status="Returning Series") == (1, 60)
    assert normalize_tmdb_season_episode(3, 12, apo_meta, show_status="Returning Series") == (3, 12)

    # Even with a legacy manual rule having max_source_ep=0, map_and_normalize_episode blocks 60+48=108 -> (1, 60)
    legacy_rule = [
        {
            "enabled": True,
            "mode": "offset",
            "tmdb_id": 220542,
            "match_pattern": "The Apothecary Diaries",
            "source_season": 3,
            "target_season": 1,
            "episode_offset": 48,
            "max_source_ep": 0,
        }
    ]
    assert (
        map_and_normalize_episode(
            ["The Apothecary Diaries S03E60 2026 1080p NF WEB-DL"],
            3,
            60,
            legacy_rule,
            tmdb_id=220542,
            cat_row=cat_row,
        )
        == (1, 60)
    )
    # Normal season-relative S03E12 still maps cleanly to (1, 60)
    assert (
        map_and_normalize_episode(
            ["The Apothecary Diaries 2026 S03E12 1080p NF WEB-DL"],
            3,
            12,
            legacy_rule,
            tmdb_id=220542,
            cat_row=cat_row,
        )
        == (1, 60)
    )


def test_apothecary_s03_pack_and_cumulative_s03e60_dedup_and_prerename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        apo_meta, apo_eps = _apothecary_data()
        pushed: list[dict[str, Any]] = []
        renamed_ops: list[tuple[str, str, str]] = []

        class _FakeTmdb:
            def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
                return apo_eps

            def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
                return {
                    "id": 220542,
                    "name": "药屋少女的呢喃",
                    "original_name": "The Apothecary Diaries",
                    "first_air_date": "2023-10-22",
                    "status": "Returning Series",
                    "number_of_seasons": 1,
                    "seasons": [{"season_number": 1, "episode_count": 72, "air_date": "2023-10-22"}],
                    "last_episode_to_air": {"season_number": 1, "episode_number": 59},
                    "next_episode_to_air": {"season_number": 1, "episode_number": 60},
                }

        monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: _FakeTmdb())

        class _FakePool:
            def list_torrents(self, cfg: dict) -> list[Any]:
                return []

            def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
                if t_hash == "hash_s03_pack":
                    return [
                        SimpleNamespace(
                            name=f"The.Apothecary.Diaries.2026.S03.Complete.1080p.NF-UBWEB/"
                            f"The.Apothecary.Diaries.2026.S03E{i:02d}.1080p.NF-UBWEB.mkv",
                            index=i - 1,
                        )
                        for i in range(1, 13)
                    ]
                if t_hash == "hash_s03e60":
                    return [
                        SimpleNamespace(
                            name="The.Apothecary.Diaries.S03.2026.1080p.NF-ADWeb/"
                            "The.Apothecary.Diaries.S03E60.2026.1080p.NF-ADWeb.mkv",
                            index=0,
                        )
                    ]
                return []

            def rename_file(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("file", old_path, new_path))

            def rename_folder(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("folder", old_path, new_path))

            def set_file_priority(self, cfg: dict, t_hash: str, file_ids: list[int], priority: int) -> None:
                pass

            def get_free_space_bytes(self, cfg: dict) -> int:
                return 500 * (1024**3)

            def add_torrent(self, cfg: dict, **kw: Any) -> str:
                pushed.append(kw)
                return "hash_s03_pack" if "pack" in str(kw.get("urls") or "") else "hash_s03e60"

        c.qb_pool = _FakePool()
        c.wall_service.planner.qb_pool = _FakePool()
        c.renamer_service.qb_pool = _FakePool()
        c.wall_service.planner.same_site_push_delay = 0.0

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
                "tmdb_id": 220542,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "药屋少女的呢喃",
                "original_title": "The Apothecary Diaries",
                "year": 2023,
                "status": "Returning Series",
                "number_of_seasons": 1,
                "seasons_meta": apo_meta,
            }
        )
        c.emby_repo.replace_snapshot(
            [
                {
                    "emby_series_id": "sid_220542",
                    "tmdb_id": 220542,
                    "title": "药屋少女的呢喃",
                    "library_code": "anime",
                    "category": "anime",
                    "status": "Continuing",
                    "path": "/media/embymedia/anime/药屋少女的呢喃 (2023) [tmdb=220542]",
                    "episode_count": 1,
                }
            ],
            [
                {
                    "emby_series_id": "sid_220542",
                    "season": 1,
                    "episode": 60,
                    "resolution": "1080p",
                    "is_hdr": 0,
                    "is_hfr": 0,
                    "path": "/media/embymedia/anime/药屋少女的呢喃 (2023) [tmdb=220542]/Season 01/S01E60.strm",
                }
            ],
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 220542,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "药屋少女的呢喃",
                "target_spec_key": "CR:1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "target_platform": "CR",
                "sdr_fallback": True,
                "status": "active",
            }
        )
        old_pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=3))
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "gk_apo_pack",
                    "raw_title": "[动漫]The Apothecary Diaries 2026 S03 Complete 1080p NF WEB-DL H264 AAC-UBWEB[药屋少女的呢喃 第三季 | 全12集][10.41 GB]",
                    "download_url": "https://pt.example.test/dl/pack",
                    "enclosure_bytes": int(10.41 * 1024**3),
                    "pub_date": old_pub,
                    "tmdb_id": 220542,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_apo_s03e60",
                    "raw_title": "[剧集]The Apothecary Diaries S03E60 2026 1080p NF WEB-DL x264 AAC-ADWeb[药屋少女的呢喃 第三季 第60集][862.59 MB]",
                    "download_url": "https://pt.example.test/dl/s03e60",
                    "enclosure_bytes": int(862.59 * 1024**2),
                    "pub_date": old_pub,
                    "tmdb_id": 220542,
                    "tmdb_kind": "tv",
                },
            ],
        )

        grouped, _ = c.wall_service._collect_media_groups()
        res = c.wall_service.planner.run_auto_download(grouped=grouped, only_tmdb=(220542, "tv"))
        # Only S03 Complete pack pushed (fills E49..59); S03E60 folded to S01E60 and skipped (NOT pushed as E108!)
        assert res["pushed"] == 1
        dls = c.downloads_repo.list_by_tmdb(220542, "tv")
        assert len(dls) == 1
        assert dls[0]["episodes"] == list(range(49, 61))

        # Auto-created rule has max_source_ep == 12
        rules = c.renamer_repo.list_rules()
        assert len(rules) == 1
        assert rules[0]["max_source_ep"] == 12

        # If S03E60 torrent IS pre-renamed (e.g. manual add), both folder AND file rename to S01 / S01E60 (NEVER S01E108!)
        renamed_ops.clear()
        fake_s03e60 = SimpleNamespace(
            hash="hash_s03e60",
            name="The.Apothecary.Diaries.S03.2026.1080p.NF-ADWeb",
            category="web",
            save_path="/downloads/web",
            state="stoppedDL",
            progress=0.0,
        )
        c.renamer_service.rename_torrent_pre_download(
            {"name": "QBMain"},
            fake_s03e60,
            known_tmdb_id=220542,
            dry_run=False,
        )
        assert any("S01E60.2023." in new_p and "[tmdb=220542]" in new_p for k, _, new_p in renamed_ops if k == "file")
        assert all("E108" not in new_p for _, _, new_p in renamed_ops)
        assert any("S01.2023." in new_p and "[tmdb=220542]" in new_p for k, _, new_p in renamed_ops if k == "folder")


def test_dynamic_episode_ceiling_allows_donghua_svip_and_blocks_recap_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        pushed_urls: list[str] = []

        class _FakePool:
            def list_torrents(self, cfg: dict) -> list[Any]:
                return []

            def get_free_space_bytes(self, cfg: dict) -> int:
                return 500 * (1024**3)

            def add_torrent(self, cfg: dict, **kw: Any) -> str:
                pushed_urls.append(str(kw.get("urls") or ""))
                return f"hash_{len(pushed_urls)}"

        c.qb_pool = _FakePool()
        c.wall_service.planner.qb_pool = _FakePool()
        c.wall_service.planner.same_site_push_delay = 0.0
        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        c.settings_repo.set(
            "download_target",
            {"qb_client": "QBMain", "category": "web", "save_path": "/downloads/web", "add_paused": True},
        )
        c.settings_repo.set(
            "mode",
            {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": True, "cd2_cleanup_dry_run": True},
        )
        feed = c.feeds_repo.create(name="FeedA", url="https://pt.example.test/rss.xml", interval_seconds=600)

        # Case A: 200+ ep ongoing donghua with TMDB lagging at counts=200 -> S01E205 allowed (+10 buffer), S01E380 blocked
        c.catalog_repo.upsert(
            {
                "tmdb_id": 106449,
                "tmdb_kind": "tv",
                "category": "donghua",
                "title": "凡人修仙传",
                "original_title": "A Record Of Mortals Journey To Immortality",
                "year": 2020,
                "status": "Returning Series",
                "number_of_seasons": 1,
                "seasons_meta": {"counts": {"1": 200}, "last_aired": {"season": 1, "episode": 200}},
            }
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 106449,
                "tmdb_kind": "tv",
                "category": "donghua",
                "title": "凡人修仙传",
                "target_spec_key": "2160p:HDR",
                "target_resolution": "2160p",
                "target_dr": "HDR",
                "sdr_fallback": True,
                "status": "active",
            }
        )

        # Case B: 24-ep CR anime -> LINETV fallback S01E25 blocked (margin=0 for platform fallback)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 307585,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "我家的弟弟们真是让您费心了",
                "original_title": "Uchi no Otouto-domo ga Sumimasen",
                "year": 2026,
                "status": "Returning Series",
                "number_of_seasons": 1,
                "seasons_meta": {
                    "counts": {"1": 24},
                    "last_aired": {"season": 1, "episode": 23},
                    "next_aired": {"season": 1, "episode": 24},
                },
            }
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 307585,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "我家的弟弟们真是让您费心了",
                "target_spec_key": "CR:1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "target_platform": "CR",
                "sdr_fallback": True,
                "status": "active",
            }
        )

        old_pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=3))
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "gk_donghua_205",
                    "raw_title": "[动漫]A Record Of Mortals Journey To Immortality S01E205 2020 2160p Bilibili WEB-DL HDR H265-ADWeb[凡人修仙传 第205集][1.4 GB]",
                    "download_url": "https://pt.example.test/dl/donghua205",
                    "enclosure_bytes": int(1.4 * 1024**3),
                    "pub_date": old_pub,
                    "tmdb_id": 106449,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_donghua_380",
                    "raw_title": "[动漫]A Record Of Mortals Journey To Immortality S01E380 2020 2160p Bilibili WEB-DL HDR H265-ADWeb[凡人修仙传 第380集][1.4 GB]",
                    "download_url": "https://pt.example.test/dl/donghua380",
                    "enclosure_bytes": int(1.4 * 1024**3),
                    "pub_date": old_pub,
                    "tmdb_id": 106449,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_linetv_25",
                    "raw_title": "[剧集]Uchi no Otouto domo ga Sumimasen S01E25 2026 1080p LINETV WEB-DL H264 AAC-ADWeb[我家的弟弟们 第25集][550 MB]",
                    "download_url": "https://pt.example.test/dl/linetv25",
                    "enclosure_bytes": 550 * 1024**2,
                    "pub_date": old_pub,
                    "tmdb_id": 307585,
                    "tmdb_kind": "tv",
                },
            ],
        )

        grouped, _ = c.wall_service._collect_media_groups()
        res = c.wall_service.planner.run_auto_download(grouped=grouped)
        assert res["pushed"] == 1
        assert pushed_urls == ["https://pt.example.test/dl/donghua205"]


def test_in_emby_bluray_remux_disc_guard_blocks_webdl_but_allows_uhd_disc() -> None:
    sub = {
        "status": "completed",
        "target_resolution": "1080p",
        "target_dr": "SDR",
        "target_platform": "CR",
        "sdr_fallback": True,
        "allow_dv": False,
    }
    emby_remux_1080p = {
        "resolution": "1080p",
        "is_hdr": False,
        "is_hfr": False,
        "path": "/media/embymedia/anime/转生为第七王子 [tmdb=213830]/Season 01/S01E13 - 1080p - BluRay - REMUX - FLAC.strm",
    }

    # Upscaled 2160p IQ WEB-DL must NOT wash 1080p BluRay REMUX
    act_webdl, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=2,
        cand_score=2050,
        cand_gb=0.52,
        cand_res="2160p",
        cand_label="IQ 2160p SDR",
        qb_entry=None,
        in_emby=True,
        emby_ep=emby_remux_1080p,
        dl_rec=None,
        sub=sub,
        cand_is_hfr=False,
        cand_source="WEB-DL",
        cand_is_hdr=False,
    )
    assert act_webdl == "in_emby"

    # Real 2160p BluRay REMUX HDR still upgrades 1080p BluRay REMUX
    act_uhd_remux, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=4,
        cand_score=4600,
        cand_gb=12.0,
        cand_res="2160p",
        cand_label="2160p HDR",
        qb_entry=None,
        in_emby=True,
        emby_ep=emby_remux_1080p,
        dl_rec=None,
        sub=sub,
        cand_is_hfr=False,
        cand_source="REMUX",
        cand_is_hdr=True,
    )
    assert act_uhd_remux == "upgrade"


def test_qb_manager_reconciles_orphan_missing_pushed_records(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "reconcile.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
    c.settings_repo.set(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": True, "cd2_cleanup_dry_run": True},
    )

    c.emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "sid_100",
                "tmdb_id": 100,
                "title": "已入库剧",
                "library_code": "cnshow",
                "category": "tv",
                "status": "Continuing",
                "path": "/media/embymedia/cnshow/Show",
                "episode_count": 1,
            }
        ],
        [
            {
                "emby_series_id": "sid_100",
                "season": 1,
                "episode": 5,
                "resolution": "2160p",
                "is_hdr": 1,
                "is_hfr": 0,
                "path": "/media/embymedia/cnshow/Show/Season 01/S01E05.strm",
            }
        ],
    )

    rec_in_emby = c.downloads_repo.create(
        {
            "tmdb_id": 100,
            "tmdb_kind": "tv",
            "title": "已入库剧",
            "season": 1,
            "episodes": [5],
            "torrent_hash": "hash_old_emby",
            "qb_client": "QBMain",
            "raw_title": "Show S01E05",
            "status": "pushed",
        }
    )
    rec_deleted_manual = c.downloads_repo.create(
        {
            "tmdb_id": 200,
            "tmdb_kind": "tv",
            "title": "手动删种剧",
            "season": 4,
            "episodes": [1, 2],
            "torrent_hash": "hash_old_deleted",
            "qb_client": "QBMain",
            "raw_title": "Deleted S04E01-E02",
            "status": "pushed",
        }
    )
    rec_fresh = c.downloads_repo.create(
        {
            "tmdb_id": 300,
            "tmdb_kind": "tv",
            "title": "刚推送剧",
            "season": 1,
            "episodes": [1],
            "torrent_hash": "hash_fresh_not_indexed",
            "qb_client": "QBMain",
            "raw_title": "Fresh S01E01",
            "status": "pushed",
        }
    )
    rec_live = c.downloads_repo.create(
        {
            "tmdb_id": 400,
            "tmdb_kind": "tv",
            "title": "在线暂停剧",
            "season": 1,
            "episodes": [1],
            "torrent_hash": "hash_live_qb",
            "qb_client": "QBMain",
            "raw_title": "Live S01E01",
            "status": "pushed",
        }
    )

    # Backdate first two records + live record by 30 minutes; keep rec_fresh brand new
    old_iso = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(timespec="seconds")
    with c.db.transaction() as conn:
        conn.execute(
            "UPDATE download_records SET created_at = ?, updated_at = ? WHERE id IN (?, ?, ?)",
            (old_iso, old_iso, rec_in_emby["id"], rec_deleted_manual["id"], rec_live["id"]),
        )

    class _FakePool:
        def list_torrents(self, cfg: dict) -> list[Any]:
            return [
                SimpleNamespace(
                    hash="hash_live_qb",
                    name="Live S01E01",
                    category="web",
                    save_path="/downloads/web",
                    state="stoppedDL",
                    progress=0.0,
                    added_on=int(datetime.now(timezone.utc).timestamp()),
                    completion_on=0,
                    size=1024,
                    total_size=1024,
                    amount_left=1024,
                    tags="",
                )
            ]

    c.qb_pool = _FakePool()
    c.qb_manager_service.qb_pool = _FakePool()
    c.qb_manager_service.run_cycle()

    after_emby = c.downloads_repo.get(int(rec_in_emby["id"]))
    after_del = c.downloads_repo.get(int(rec_deleted_manual["id"]))
    after_fresh = c.downloads_repo.get(int(rec_fresh["id"]))
    after_live = c.downloads_repo.get(int(rec_live["id"]))

    assert after_emby["status"] == "completed" and after_emby["cleanup_status"] == "cleaned"
    assert after_del["status"] == "cleaned" and after_del["cleanup_status"] == "cleaned"
    assert after_fresh["status"] == "pushed"
    assert after_live["status"] == "pushed"
    # Dead title remains in pushed-title ledger so same dead release won't re-push, while episode is freed for other releases
    assert c.downloads_repo.has_title_pushed("Deleted S04E01-E02") is True
    assert (200, "tv", 4, 1) not in c.downloads_repo.list_best_by_episode()

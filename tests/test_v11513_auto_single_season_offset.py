"""Tests for v1.15.13: automatic single-season (S02+ -> S01) episode offset inference and persistence."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.domain.episode_mapping import extract_s1_hiatus_segments, infer_single_season_offset
from app.main import create_app


def _make_weekly_eps(start_ep: int, count: int, start_date: str) -> list[dict[str, Any]]:
    base = date.fromisoformat(start_date)
    return [
        {"episode_number": start_ep + i, "air_date": (base + timedelta(days=7 * i)).isoformat()}
        for i in range(count)
    ]


def _tokyo_revengers_data() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ep62_air = date.today() - timedelta(days=2)
    cour4_start = (ep62_air - timedelta(days=7 * 11)).isoformat()
    s1_eps = [
        *_make_weekly_eps(1, 24, "2021-04-11"),
        *_make_weekly_eps(25, 13, "2023-01-08"),
        *_make_weekly_eps(38, 13, "2023-10-04"),
        *_make_weekly_eps(51, 13, cour4_start),
    ]
    meta = {
        "counts": {"1": 63},
        "last_aired": {"season": 1, "episode": 61},
        "next_aired": {"season": 1, "episode": 62},
    }
    return meta, s1_eps


def _a_will_eternal_data() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    s1_eps = [
        *_make_weekly_eps(1, 52, "2020-08-12"),
        *_make_weekly_eps(53, 54, "2022-07-20"),
        *_make_weekly_eps(107, 59, "2024-07-03"),
        *_make_weekly_eps(166, 35, "2026-07-08"),
    ]
    meta = {
        "counts": {"1": 200},
        "last_aired": {"season": 1, "episode": 189},
        "next_aired": {"season": 1, "episode": 190},
    }
    return meta, s1_eps


def _renegade_immortal_or_rmji_data() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # 凡人修仙传-style hiatus boundaries: last gap 176 -> 177 (161 days)
    s1_eps = [
        *_make_weekly_eps(1, 21, "2020-07-25"),
        *_make_weekly_eps(22, 51, "2021-11-14"),
        *_make_weekly_eps(73, 4, "2023-07-30"),
        *_make_weekly_eps(77, 48, "2023-11-25"),
        *_make_weekly_eps(125, 52, "2025-01-18"),
        *_make_weekly_eps(177, 35, "2026-06-13"),
    ]
    meta = {
        "counts": {"1": 211},
        "last_aired": {"season": 1, "episode": 204},
        "next_aired": {"season": 1, "episode": 205},
    }
    return meta, s1_eps


def test_infer_single_season_offset_real_world_shapes() -> None:
    tr_meta, tr_eps = _tokyo_revengers_data()
    segs = extract_s1_hiatus_segments(tr_eps)
    assert [s["offset"] for s in segs] == [0, 24, 37, 50]

    # 东京复仇者: S03E12 -> S01E62 (+50, pad 2) even though there are 4 broadcast cours
    tr_pub_iso = f"{(date.today() - timedelta(days=1)).isoformat()}T12:00:00+00:00"
    res_tr = infer_single_season_offset(
        raw_season=3,
        raw_episodes=[12],
        seasons_meta=tr_meta,
        s1_episodes=tr_eps,
        pub_date=tr_pub_iso,
        source_year=2026,
        show_year=2021,
    )
    assert res_tr is not None
    assert res_tr["target_season"] == 1
    assert res_tr["episode_offset"] == 50
    assert res_tr["episode_pad_width"] == 2
    assert res_tr["reason"] == "frontier"

    # 一念永恒: S04E24 -> S01E189 (+165, pad 3)
    awe_meta, awe_eps = _a_will_eternal_data()
    res_awe = infer_single_season_offset(
        raw_season=4,
        raw_episodes=[24],
        seasons_meta=awe_meta,
        s1_episodes=awe_eps,
        pub_date="2026-12-16T08:00:00+00:00",
        source_year=2026,
        show_year=2020,
    )
    assert res_awe is not None
    assert res_awe["episode_offset"] == 165
    assert res_awe["episode_pad_width"] == 3
    assert res_awe["reason"] == "frontier"

    # 凡人修仙传: S04E28 -> S01E204 (+176, pad 3)
    rm_meta, rm_eps = _renegade_immortal_or_rmji_data()
    res_rm = infer_single_season_offset(
        raw_season=4,
        raw_episodes=[28],
        seasons_meta=rm_meta,
        s1_episodes=rm_eps,
        pub_date="2026-12-12T10:00:00+00:00",
        source_year=2026,
        show_year=2020,
    )
    assert res_rm is not None
    assert res_rm["episode_offset"] == 176
    assert res_rm["episode_pad_width"] == 3
    assert res_rm["reason"] == "frontier"


def test_infer_single_season_offset_historical_year_pack_and_guards() -> None:
    tr_meta, tr_eps = _tokyo_revengers_data()
    ep36_air = next(e["air_date"] for e in tr_eps if e["episode_number"] == 36)

    # Historical episode matched via air_date + pub_date -> +24 (NOT +50)
    res_hist = infer_single_season_offset(
        raw_season=2,
        raw_episodes=[12],
        seasons_meta=tr_meta,
        s1_episodes=tr_eps,
        pub_date=ep36_air,
        source_year=2023,
        show_year=2021,
    )
    assert res_hist is not None
    assert res_hist["episode_offset"] == 24
    assert res_hist["reason"] == "air_date"

    # Year-mismatch guard: S02E12.2023 added today (2026-12-19) must NOT mis-trigger +50
    assert (
        infer_single_season_offset(
            raw_season=2,
            raw_episodes=[12],
            seasons_meta=tr_meta,
            s1_episodes=tr_eps,
            pub_date="2026-12-19T00:00:00+00:00",
            source_year=2023,
            show_year=2021,
        )
        is None
    )

    # Complete season pack: ambiguous 13-ep segments return None
    assert (
        infer_single_season_offset(
            raw_season=2,
            raw_episodes=list(range(1, 14)),
            seasons_meta=tr_meta,
            s1_episodes=tr_eps,
            is_complete_pack=True,
            pack_episode_count=13,
        )
        is None
    )

    # Complete season pack: unique length (15 eps) matches cleanly
    uniq_eps = [
        *_make_weekly_eps(1, 12, "2021-01-01"),
        *_make_weekly_eps(13, 15, "2022-01-01"),
        *_make_weekly_eps(28, 12, "2023-01-01"),
    ]
    uniq_meta = {"counts": {"1": 39}}
    res_pack = infer_single_season_offset(
        raw_season=2,
        raw_episodes=list(range(1, 16)),
        seasons_meta=uniq_meta,
        s1_episodes=uniq_eps,
        is_complete_pack=True,
        pack_episode_count=15,
    )
    assert res_pack is not None
    assert res_pack["episode_offset"] == 12
    assert res_pack["reason"] == "pack_count"

    # Multi-season TMDB show returns None
    multi_meta = {"counts": {"1": 24, "2": 13}, "last_aired": {"season": 2, "episode": 12}}
    assert (
        infer_single_season_offset(
            raw_season=2,
            raw_episodes=[12],
            seasons_meta=multi_meta,
            s1_episodes=tr_eps,
        )
        is None
    )


def test_auto_offset_respects_disabled_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        tr_meta, tr_eps = _tokyo_revengers_data()
        c.catalog_repo.upsert(
            {
                "tmdb_id": 105009,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "东京复仇者",
                "original_title": "Tokyo Revengers",
                "year": 2021,
                "status": "Returning Series",
                "number_of_seasons": 1,
                "seasons_meta": {
                    **tr_meta,
                    "s1_episodes": tr_eps,
                    "s1_episodes_fetched_at": datetime.now(timezone.utc).isoformat(),
                },
            }
        )
        c.renamer_repo.create_rule(
            {
                "name": "东京复仇者 S03",
                "enabled": False,
                "tmdb_id": 105009,
                "source_season": 3,
                "target_season": 1,
                "episode_offset": 50,
            }
        )
        from app.services.auto_offset import ensure_auto_single_season_offset_rule

        rule, created = ensure_auto_single_season_offset_rule(
            renamer_repo=c.renamer_repo,
            tmdb_resolver=c.tmdb_resolver,
            tmdb_id=105009,
            tmdb_kind="tv",
            raw_season=3,
            raw_episodes=[12],
            pub_date=f"{(date.today() - timedelta(days=1)).isoformat()}T12:00:00+00:00",
            source_year=2026,
            persist=True,
        )
        assert rule is None
        assert created is False
        assert len(c.renamer_repo.list_rules(enabled_only=False)) == 1


def test_auto_download_planner_creates_offset_rule_bypasses_season_guard_and_prerenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        tr_meta, tr_eps = _tokyo_revengers_data()
        pushed: list[dict[str, Any]] = []
        renamed_ops: list[tuple[str, str, str]] = []

        class _FakeTmdb:
            def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
                assert tmdb_id == 105009 and season_number == 1
                return tr_eps

            def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
                return {
                    "id": 105009,
                    "name": "东京复仇者",
                    "original_name": "Tokyo Revengers",
                    "first_air_date": "2021-04-11",
                    "status": "Returning Series",
                    "number_of_seasons": 1,
                    "seasons": [{"season_number": 1, "episode_count": 63, "air_date": "2021-04-11"}],
                    "last_episode_to_air": {"season_number": 1, "episode_number": 61},
                    "next_episode_to_air": {"season_number": 1, "episode_number": 62},
                }

        monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: _FakeTmdb())

        class _FakePool:
            def list_torrents(self, cfg: dict) -> list[Any]:
                return []

            def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
                if t_hash == "hash_tr_s03e12":
                    return [
                        SimpleNamespace(
                            name="Tokyo.Revengers.S03.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb/"
                            "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb.mkv",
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
                pushed.append(kw)
                return "hash_tr_s03e12"

        c.qb_pool = _FakePool()
        c.wall_service.planner.qb_pool = _FakePool()
        c.renamer_service.qb_pool = _FakePool()

        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        c.settings_repo.set(
            "download_target",
            {"qb_client": "QBMain", "category": "anime", "save_path": "/downloads/anime", "add_paused": True},
        )
        c.settings_repo.set(
            "mode",
            {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
        )
        feed = c.feeds_repo.create(name="FeedA", url="https://pt.example.test/rss.xml", interval_seconds=600)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 105009,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "东京复仇者",
                "original_title": "Tokyo Revengers",
                "year": 2021,
                "status": "Returning Series",
                "number_of_seasons": 1,
                "seasons_meta": tr_meta,
            }
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 105009,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "东京复仇者",
                "target_spec_key": "DSNP:1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "target_platform": "DSNP",
                "status": "active",
            }
        )
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "tr-s03e12",
                    "raw_title": "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb 东京复仇者 第3季 第12集",
                    "download_url": "https://pt.example.test/dl/tr12",
                    "enclosure_bytes": 1_200_000_000,
                    "pub_date": format_datetime(datetime.now(timezone.utc) - timedelta(days=1)),
                    "tmdb_id": 105009,
                    "tmdb_kind": "tv",
                }
            ],
        )

        grouped, _ = c.wall_service._collect_media_groups()
        res = c.wall_service.planner.run_auto_download(grouped=grouped, only_tmdb=(105009, "tv"))
        assert res["pushed"] == 1
        assert len(pushed) == 1

        rules = c.renamer_repo.list_rules()
        assert len(rules) == 1
        r = rules[0]
        assert r["tmdb_id"] == 105009
        assert r["source_season"] == 3
        assert r["target_season"] == 1
        assert r["episode_offset"] == 50
        assert r["episode_pad_width"] == 2
        assert r["source_year"] == "2026"
        assert r["target_year"] == "2021"

        dls = c.downloads_repo.list_by_tmdb(105009, "tv")
        assert len(dls) == 1
        assert dls[0]["season"] == 1
        assert dls[0]["episodes"] == [62]

        # Pre-download rename executed S03E12 -> S01E62 and 2026 -> 2021
        assert any("S01E62" in new_p and "[tmdb=105009]" in new_p for kind, _, new_p in renamed_ops if kind == "file")
        assert any("S01.2021" in new_p and "[tmdb=105009]" in new_p for kind, _, new_p in renamed_ops if kind == "folder")


def test_identification_service_auto_creates_offset_for_rss_pending_and_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        tr_meta, tr_eps = _tokyo_revengers_data()
        renamed_ops: list[tuple[str, str, str, str]] = []
        resumed_hashes: list[str] = []

        class _FakeTmdb:
            def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
                return {
                    "id": 105009,
                    "name": "东京复仇者",
                    "original_name": "Tokyo Revengers",
                    "first_air_date": "2021-04-11",
                    "genres": [{"id": 16}],
                    "origin_country": ["JP"],
                    "original_language": "ja",
                    "status": "Returning Series",
                    "number_of_seasons": 1,
                    "seasons": [{"season_number": 1, "episode_count": 63, "air_date": "2021-04-11"}],
                    "last_episode_to_air": {"season_number": 1, "episode_number": 61},
                    "next_episode_to_air": {"season_number": 1, "episode_number": 62},
                }

            def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
                return tr_eps if tmdb_id == 105009 and season_number == 1 else []

        monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: _FakeTmdb())

        t_pending = SimpleNamespace(
            hash="pending_hash_001",
            name="Tokyo.Revengers.S03.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb",
            save_path="/downloads/anime",
            state="stoppedDL",
            progress=0.0,
        )
        t_rebind = SimpleNamespace(
            hash="rebind_hash_002",
            name="Tokyo.Revengers.S03.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb-[tmdb=302682]",
            save_path="/downloads/anime",
            state="stoppedDL",
            progress=0.0,
        )

        class _FakePool:
            def list_torrents(self, cfg: dict) -> list[Any]:
                return [t_pending, t_rebind]

            def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
                if t_hash == "pending_hash_001":
                    return [
                        SimpleNamespace(
                            name="Tokyo.Revengers.S03.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb/"
                            "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb.mkv",
                            index=0,
                        )
                    ]
                if t_hash == "rebind_hash_002":
                    return [
                        SimpleNamespace(
                            name="Tokyo.Revengers.S03.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb-[tmdb=302682]/"
                            "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb-[tmdb=302682].mkv",
                            index=0,
                        )
                    ]
                return []

            def rename_file(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("file", t_hash, old_path, new_path))

            def rename_folder(self, cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
                renamed_ops.append(("folder", t_hash, old_path, new_path))

            def resume_torrent(self, cfg: dict, t_hash: str) -> None:
                resumed_hashes.append(t_hash)

        c.qb_pool = _FakePool()
        c.wall_service.ident_service.qb_pool = _FakePool()
        c.renamer_service.qb_pool = _FakePool()
        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        c.settings_repo.set(
            "mode",
            {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
        )
        c.settings_repo.set(
            "download_target",
            {"qb_client": "QBMain", "category": "anime", "save_path": "/downloads/anime", "add_paused": True},
        )
        feed = c.feeds_repo.create(name="FeedA", url="https://pt.example.test/rss.xml", interval_seconds=600)

        # (a) Unrecognized RSS item manual bind -> auto creates rename rule
        c.rss_items_repo.upsert_items(
            feed["id"],
            "FeedA",
            [
                {
                    "guid_key": "unrec-tr-1",
                    "raw_title": "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb",
                    "download_url": "https://pt.example.test/dl/1",
                    "enclosure_bytes": 1_000_000_000,
                    "pub_date": f"{(date.today() - timedelta(days=1)).isoformat()}T12:00:00+00:00",
                }
            ],
        )
        res_rss = c.wall_service.resolve_identification(
            tmdb_id=105009,
            tmdb_kind="tv",
            guid_keys=["unrec-tr-1"],
        )
        assert len(res_rss["auto_offset_rules"]) == 1
        assert res_rss["auto_offset_rules"][0]["episode_offset"] == 50

        # Clear rules to test pending hold path independently
        c.renamer_repo.delete_rule(res_rss["auto_offset_rules"][0]["id"])

        # (b) Pending held qB torrent manual bind with resume_now=True
        dl_pending = c.downloads_repo.create(
            {
                "tmdb_id": None,
                "tmdb_kind": "tv",
                "title": "Tokyo Revengers",
                "season": 3,
                "episodes": [12],
                "torrent_hash": "pending_hash_001",
                "qb_client": "QBMain",
                "raw_title": "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb",
                "status": "pushed",
            }
        )
        ident = c.pending_ident_repo.upsert_pending(
            {
                "norm_key": "tokyorevengers",
                "torrent_hash": "pending_hash_001",
                "qb_client": "QBMain",
                "download_id": dl_pending["id"],
                "raw_title": "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb",
                "title_guess": "东京复仇者",
                "title_en": "Tokyo Revengers",
                "year": 2026,
            }
        )
        res_pend = c.wall_service.resolve_identification(
            tmdb_id=105009,
            tmdb_kind="tv",
            ident_id=ident["id"],
            resume_now=True,
        )
        assert len(res_pend["auto_offset_rules"]) == 1
        assert resumed_hashes == ["pending_hash_001"]
        updated_pending = c.downloads_repo.get(dl_pending["id"])
        assert updated_pending is not None
        assert updated_pending["tmdb_id"] == 105009
        assert updated_pending["season"] == 1
        assert updated_pending["episodes"] == [62]
        assert any(
            h == "pending_hash_001" and "S01E62" in new_p and "[tmdb=105009]" in new_p
            for kind, h, _, new_p in renamed_ops
            if kind == "file"
        )

        # Clear rules to test rebind path independently
        c.renamer_repo.delete_rule(res_pend["auto_offset_rules"][0]["id"])

        # (c) Rebind old_tmdb_id -> new_tmdb_id
        dl_rebind = c.downloads_repo.create(
            {
                "tmdb_id": 302682,
                "tmdb_kind": "tv",
                "title": "东京复仇者 错误条目",
                "season": 3,
                "episodes": [12],
                "torrent_hash": "rebind_hash_002",
                "qb_client": "QBMain",
                "raw_title": "Tokyo.Revengers.S03E12.2026.1080p.DSNP.WEB-DL.H.264.AAC-ADWeb",
                "status": "pushed",
            }
        )
        res_rebind = c.wall_service.resolve_identification(
            tmdb_id=105009,
            tmdb_kind="tv",
            old_tmdb_id=302682,
            old_tmdb_kind="tv",
        )
        assert len(res_rebind["auto_offset_rules"]) == 1
        updated_rebind = c.downloads_repo.get(dl_rebind["id"])
        assert updated_rebind is not None
        assert updated_rebind["tmdb_id"] == 105009
        assert updated_rebind["season"] == 1
        assert updated_rebind["episodes"] == [62]
        assert any(
            h == "rebind_hash_002" and "S01E62" in new_p
            for kind, h, _, new_p in renamed_ops
            if kind == "file"
        )
        assert tr_meta["counts"]["1"] == 63


def test_renamer_tmdb_bound_rule_does_not_leak_to_other_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app):
        c = app.state.container
        # Rule bound strictly to 105009 with EMPTY match_pattern
        c.renamer_repo.create_rule(
            {
                "name": "TR Only",
                "enabled": True,
                "tmdb_id": 105009,
                "match_pattern": "",
                "source_season": 3,
                "target_season": 1,
                "episode_offset": 50,
            }
        )

        class _FakePool:
            def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
                return [
                    SimpleNamespace(
                        name="Other.Show.S03.2026.1080p.WEB-DL/"
                        "Other.Show.S03E02.2026.1080p.WEB-DL.mkv",
                        index=0,
                    )
                ]

        c.renamer_service.qb_pool = _FakePool()
        c.qb_repo.upsert_client(name="QBMain", host="http://127.0.0.1:8080")
        t_other = SimpleNamespace(
            hash="other_hash_999",
            name="Other.Show.S03.2026.1080p.WEB-DL",
            save_path="/downloads/anime",
            state="stoppedDL",
            progress=0.0,
        )
        _, ops, applied = c.renamer_service._plan_qb_torrent_ops(
            {"name": "QBMain"},
            t_other,
            known_tmdb_id=999999,
            manual_override=True,
            persist_auto_rules=False,
        )
        assert applied == []
        # Ensure episode remained S03E02 and was NOT shifted to S01E52
        assert all("S01E52" not in op["new_path"] for op in ops)
        assert any("S03E02" in op["new_path"] and "[tmdb=999999]" in op["new_path"] for op in ops)

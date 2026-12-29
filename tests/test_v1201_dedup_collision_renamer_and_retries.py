"""Tests for v1.20.1 Emby upgrade floor, collision guards, cross-season renamer reliability, multi-ep selective priority, and transient retries."""

from __future__ import annotations

import ssl
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from app.clients.douban import DoubanClient
from app.clients.mteam_search import resolve_mteam_download_url
from app.domain.parser import parse_torrent_title
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def test_evaluate_episode_action_blocks_duplicate_upgrade_when_emby_already_satisfies() -> None:
    sub = {
        "status": "active",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "sdr_fallback": True,
    }
    emby_2160p = {
        "season": 1,
        "episode": 2,
        "resolution": "2160p",
        "is_hdr": False,
        "is_hfr": False,
        "path": "/media/embymedia/jkshow/W-乌鸦俱乐部 (2026) [tmdb=312585]/Season 01/乌鸦俱乐部 (2026) - S01E02 - 2160p - WEB-DL - H265 - AAC.strm",
    }
    stale_1080p_qb = {
        "tier": 1,
        "score": 400,
        "per_episode_gb": 1.2,
        "match_level": 1,
        "label": "1080p SDR",
        "progress": 0.1,
    }
    stale_1080p_dl = {
        "quality_tier": 1,
        "quality_score": 400,
        "per_episode_gb": 1.2,
        "match_level": 1,
        "resolution": "1080p",
    }

    # Case 1: qb_entry is 1080p, but Emby already has 2160p SDR -> must NOT re-download 2160p SDR!
    act_qb, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=2,
        cand_score=600,
        cand_gb=3.9,
        cand_res="2160p",
        cand_label="2160p SDR",
        qb_entry=stale_1080p_qb,
        in_emby=True,
        emby_ep=emby_2160p,
        dl_rec=None,
        sub=sub,
    )
    assert act_qb == "in_emby"

    # Case 2: dl_rec is 1080p, but Emby already has 2160p SDR -> must NOT re-download 2160p SDR!
    act_dl, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=2,
        cand_score=600,
        cand_gb=3.9,
        cand_res="2160p",
        cand_label="2160p SDR",
        qb_entry=None,
        in_emby=True,
        emby_ep=emby_2160p,
        dl_rec=stale_1080p_dl,
        sub=sub,
    )
    assert act_dl == "in_emby"

    # Case 3: Emby has 1080p SDR and candidate is 2160p SDR -> genuine upgrade still allowed!
    emby_1080p = {**emby_2160p, "resolution": "1080p"}
    act_upg, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=2,
        cand_score=600,
        cand_gb=3.9,
        cand_res="2160p",
        cand_label="2160p SDR",
        qb_entry=stale_1080p_qb,
        in_emby=True,
        emby_ep=emby_1080p,
        dl_rec=None,
        sub=sub,
    )
    assert act_upg == "upgrade"


def test_parser_does_not_strip_spinoff_colon_subtitle_but_keeps_season_colon() -> None:
    p_spinoff = parse_torrent_title("遮天知星河 S01 1080p WEB-DL H.265 AAC2.0-HHWEB[遮天：知星河 | 全278集 | 1080p]")
    assert "遮天：知星河" in p_spinoff.cn_aliases
    assert "遮天" not in p_spinoff.cn_aliases

    p_dexter = parse_torrent_title("Dexter Resurrection S01E01 2025 2160p ATVP WEB-DL-HHWEB[嗜血法医：杀魔复生 | 第01集]")
    assert "嗜血法医：杀魔复生" in p_dexter.cn_aliases
    assert "嗜血法医" not in p_dexter.cn_aliases

    p_season = parse_torrent_title("Jian Lai S02E01 2026 2160p WEB-DL-ADWeb[剑来：第二季 | 第01集]")
    assert "剑来" in p_season.cn_aliases


def test_tmdb_resolver_rejects_western_latin_title_and_year_collisions(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    c.catalog_repo.upsert(
        {
            "tmdb_id": 312585,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "乌鸦俱乐部",
            "original_title": "The Crow Club",
            "aliases": ["乌鸦俱乐部", "The Crow Club"],
            "year": 2026,
        }
    )
    c.mappings_repo.upsert(
        norm_key="乌鸦俱乐部",
        tmdb_id=312585,
        tmdb_kind="tv",
        category="tv",
        tmdb_name="乌鸦俱乐部",
        title_cn="乌鸦俱乐部",
        title_en="The Crow Club",
        source="auto",
    )
    c.tmdb_resolver.refresh_indexes()

    # Wrong Western show sharing Chinese title "乌鸦俱乐部": Club De Cuervos (2015) must NOT match 312585!
    p_wrong = parse_torrent_title(
        "Club De Cuervos S01 1080p NF WEB-DL DDP5.1 H264-HHWEB[乌鸦俱乐部 第一季 | 全13集]"
    )
    res_wrong = c.tmdb_resolver.resolve_parsed(p_wrong, allow_api=False)
    assert res_wrong["confident"] is False
    assert res_wrong["tmdb_id"] is None

    # Correct show "The Crow Club" matches 312585 cleanly
    p_right = parse_torrent_title(
        "The Crow Club S01 2026 2160p NF WEB-DL H.265 AAC2.0-HHWEB[乌鸦俱乐部 | 第08集]"
    )
    res_right = c.tmdb_resolver.resolve_parsed(p_right, allow_api=False)
    assert res_right["confident"] is True
    assert res_right["tmdb_id"] == 312585


def test_renamer_cross_season_idempotent_retry_and_cumulative_double_offset_guard(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"renamer_dry_run": False})

    c.catalog_repo.upsert(
        {
            "tmdb_id": 207347,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "青之箱",
            "original_title": "アオのハコ",
            "aliases": ["青之箱", "Blue Box", "Ao no Hako"],
            "year": 2024,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 36}, "last_aired": {"season": 1, "episode": 36}},
        }
    )
    rule = c.renamer_repo.create_rule(
        {
            "name": "青之箱 S02",
            "tmdb_id": 207347,
            "match_pattern": "Ao no Hako",
            "mode": "offset",
            "source_season": 2,
            "target_season": 1,
            "episode_offset": 25,
            "episode_pad_width": 2,
            "max_source_ep": 0,
            "enabled": True,
        }
    )
    c.tmdb_resolver.refresh_indexes()

    # Simulate previous qB async drop: rule #6 already marked applied for hash h_drop, yet file still says S02E07!
    c.renamer_repo.mark_applied(int(rule["id"]), "qb:h_drop")

    qb_cfg = {"name": "qb1", "host": "http://127.0.0.1:8080"}
    monkeypatch.setattr("app.services.renamer_service.time.sleep", lambda *_: None)

    renamed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        c.qb_pool,
        "list_torrent_files",
        lambda cfg, h: [
            SimpleNamespace(name="Blue.Box.S02.2024.1080p.NF.WEB-DL-HHWEB/Blue.Box.S02E07.2024.1080p.NF.WEB-DL-HHWEB.mkv")
        ]
        if h == "h_drop"
        else [
            SimpleNamespace(name="Blue.Box.S02.1080p.NF.WEB-DL-MWeb/Blue.Box.S02E34.1080p.NF.WEB-DL-MWeb.mkv")
        ],
    )
    monkeypatch.setattr(c.qb_pool, "rename_file", lambda cfg, h, old, new: renamed.append((old, new)))
    monkeypatch.setattr(c.qb_pool, "rename_folder", lambda cfg, h, old, new: renamed.append((old, new)))

    # 1) Cross-season rule must NOT be locked out by is_qb_applied when file still has S02E07!
    t1 = SimpleNamespace(hash="h_drop", name="Blue.Box.S02.2024.1080p.NF.WEB-DL-HHWEB", save_path="/downloads/web")
    c.renamer_service.rename_torrent_pre_download(qb_cfg, t1, known_tmdb_id=207347, dry_run=False)
    assert any("S01E32" in new for _, new in renamed), renamed
    assert "h_drop" not in c.renamer_service._verified_clean_hashes

    # 2) Cumulative S02E34 must NOT be double-offset to S01E59 — must normalize to S01E34!
    renamed.clear()
    t2 = SimpleNamespace(hash="h_cum", name="Blue.Box.S02.1080p.NF.WEB-DL-MWeb", save_path="/downloads/web")
    c.renamer_service.rename_torrent_pre_download(qb_cfg, t2, known_tmdb_id=207347, dry_run=False)
    assert any("S01E34" in new for _, new in renamed), renamed
    assert not any("S01E59" in new for _, new in renamed), renamed


def test_multi_episode_non_complete_pack_applies_selective_priority(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    c.settings_repo.patch(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False},
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", username="admin", password="pw", enabled=True)
    c.settings_repo.set(
        "download_target",
        {"qb_client": "qb1", "category": "web", "save_path": "/downloads/web", "add_paused": True, "min_free_disk_gb": 10},
    )
    feed = c.feeds_repo.create(
        name="hhanclub",
        url="https://hhanclub.net/torrentrss.php?passkey=k",
        site_origin="https://hhanclub.net",
        for_chase=True,
        for_backfill=True,
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 261305,
            "tmdb_kind": "tv",
            "category": "donghua",
            "title": "火旺",
            "original_title": "火旺",
            "aliases": ["火旺", "Dao of the Bizarre Immortal"],
            "year": 2026,
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 261305,
            "tmdb_kind": "tv",
            "category": "donghua",
            "title": "火旺",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "sdr_fallback": True,
            "status": "active",
        }
    )
    # Emby already owns E02 and E03 at 2160p; only E01 is missing!
    c.emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "s1",
                "tmdb_id": 261305,
                "title": "火旺",
                "original_title": "火旺",
                "category": "donghua",
            }
        ],
        [
            {
                "emby_series_id": "s1",
                "tmdb_id": 261305,
                "season": 1,
                "episode": 2,
                "resolution": "2160p",
                "is_hdr": False,
                "is_hfr": False,
                "path": "/media/火旺 - S01E02 - 2160p.strm",
            },
            {
                "emby_series_id": "s1",
                "tmdb_id": 261305,
                "season": 1,
                "episode": 3,
                "resolution": "2160p",
                "is_hdr": False,
                "is_hfr": False,
                "path": "/media/火旺 - S01E03 - 2160p.strm",
            },
        ],
    )
    c.tmdb_resolver.refresh_indexes()

    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "hhanclub",
        [
            {
                "guid_key": "hw-e1-3",
                "raw_title": "Dao of the Bizarre Immortal S01 2026 2160p TX WEB-DL H.265 DDP2.0-HHWEB[火旺 | 第01-03集]",
                "rss_category": "动漫",
                "pub_date": "2026-12-20 10:00:00",
                "download_url": "https://hhanclub.net/download.php?id=123",
                "enclosure_bytes": 4_500_000_000,
                "seeders": 30,
                "tmdb_id": 261305,
                "tmdb_kind": "tv",
            }
        ],
    )

    prio_calls: list[tuple[str, list[int], int]] = []
    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg: [])
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, path=None: 500 * 1024**3)
    monkeypatch.setattr("app.services.auto_download_planner.check_disk_space_ok", lambda *a, **kw: (True, 500.0))
    monkeypatch.setattr(c.qb_pool, "add_torrent", lambda cfg, **kw: "h_hw")
    monkeypatch.setattr(
        c.qb_pool,
        "list_torrent_files",
        lambda cfg, h: [
            SimpleNamespace(index=0, name="Dao/Dao.S01E01.2160p.mkv"),
            SimpleNamespace(index=1, name="Dao/Dao.S01E02.2160p.mkv"),
            SimpleNamespace(index=2, name="Dao/Dao.S01E03.2160p.mkv"),
        ],
    )
    monkeypatch.setattr(c.qb_pool, "set_file_priority", lambda cfg, h, ids, prio: prio_calls.append((h, list(ids), prio)))
    monkeypatch.setattr(c.renamer_service, "rename_torrent_pre_download", lambda *a, **kw: {"matched": 0})

    res = c.wall_service.run_auto_download(only_tmdb=(261305, "tv"), immediate_start=True)
    assert res["pushed"] == 1
    assert ("h_hw", [1, 2], 0) in prio_calls


def test_mteam_gen_dl_token_retries_rate_limit_and_douban_retries_ssl_eof(monkeypatch: Any) -> None:
    # 1) M-Team genDlToken transient rate-limit backoff
    mt_calls = 0

    class _FakeMtClient:
        def __init__(self, **kw: Any) -> None:
            pass

        def __enter__(self) -> _FakeMtClient:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def post(self, url: str, *, params: Any = None, headers: Any = None) -> Any:
            nonlocal mt_calls
            mt_calls += 1
            if mt_calls == 1:
                return httpx.Response(200, json={"code": "1", "message": "請求過於頻繁"}, request=httpx.Request("POST", url))
            return httpx.Response(
                200,
                json={"code": "0", "data": "https://cdn.m-team.cc/dl/ok.torrent"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("app.clients.mteam_search.httpx.Client", _FakeMtClient)
    monkeypatch.setattr("app.clients.mteam_search.time.sleep", lambda *_: None)
    dl = resolve_mteam_download_url("https://api.m-team.cc/api/torrent/genDlToken?id=123", api_key="k")
    assert dl == "https://cdn.m-team.cc/dl/ok.torrent"
    assert mt_calls == 2

    # 2) DoubanClient retries transient SSLEOFError on direct before failing/falling back
    db_calls = 0

    class _FakeDbClient:
        def __init__(self, **kw: Any) -> None:
            pass

        def __enter__(self) -> _FakeDbClient:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def get(self, url: str, *, params: Any = None) -> Any:
            nonlocal db_calls
            db_calls += 1
            if db_calls == 1:
                raise ssl.SSLEOFError("EOF occurred in violation of protocol")
            return httpx.Response(
                200,
                json={"subject_collection_items": [{"id": "1", "title": "测试剧", "year": "2026"}]},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr("app.clients.douban.httpx.Client", _FakeDbClient)
    monkeypatch.setattr("app.clients.douban.time.sleep", lambda *_: None)
    items = DoubanClient().fetch_collection_items("tv_domestic", count=5)
    assert len(items) == 1
    assert db_calls == 2

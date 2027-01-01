"""Regression & feature tests for v1.8.0: dual-track .strm ledger, donghua/variety parser, RSS gap search, and stability locks."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.clients.emby import _merge_stream_specs, infer_explicit_sdr_from_path
from app.clients.rss import build_nexusphp_search_url, redact_rss_secrets
from app.container import build_container
from app.db.connection import Database
from app.domain.episode_mapping import map_episode_with_offset_rules, matches_offset_pattern
from app.domain.parser import parse_torrent_title
from app.domain.spec import build_spec_profile
from app.domain.target_scope import save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def _make_test_container(tmp_path: Path):
    db = Database(tmp_path / "test_v18.db")
    return build_container(db, data_dir=tmp_path)


def test_dual_track_strm_without_hdr_tag_does_not_false_wash() -> None:
    """Historical CMS .strm paths lack HDR tags; Emby-only 2160p without explicit SDR must be treated as satisfied."""
    path_no_hdr = "/media/embymedia/cnshow/剧名 (2026) [tmdb=12345]/Season 01/剧名 (2026) - S01E01 - 2160p - WEB-DL - H265 - AAC.strm"
    assert infer_explicit_sdr_from_path(path_no_hdr) is False

    path_explicit_sdr = "/media/embymedia/cnshow/剧名 (2026) [tmdb=12345]/Season 01/剧名 (2026) - S01E01 - 2160p - SDR - H265.strm"
    assert infer_explicit_sdr_from_path(path_explicit_sdr) is True

    hdr_cand = build_spec_profile(parse_torrent_title("Show S01E01 2026 2160p WEB-DL H265 HDR-TeamWebA"), "tv")
    sub = {"target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "target_hfr": False, "sdr_fallback": True}

    act_no_tag, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=hdr_cand.tier,
        cand_score=hdr_cand.score,
        cand_gb=4.0,
        cand_res="2160p",
        cand_label=hdr_cand.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={"resolution": "2160p", "is_hdr": False, "is_hfr": False, "explicit_sdr": False},
        dl_rec=None,
        sub=sub,
    )
    assert act_no_tag == "in_emby"

    act_explicit_sdr, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=hdr_cand.tier,
        cand_score=hdr_cand.score,
        cand_gb=4.0,
        cand_res="2160p",
        cand_label=hdr_cand.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={"resolution": "2160p", "is_hdr": False, "is_hfr": False, "explicit_sdr": True},
        dl_rec=None,
        sub=sub,
    )
    assert act_explicit_sdr == "upgrade"


def test_mediastreams_60fps_washes_non_hfr_and_protects_remux() -> None:
    """A 60FPS WEB-DL candidate upgrades non-HFR Emby episodes but must NOT overwrite BluRay/REMUX."""
    res, hdr, hfr = _merge_stream_specs(
        {"MediaStreams": [{"Type": "Video", "Width": 3840, "Height": 2160, "VideoRangeType": "HDR10", "RealFrameRate": 59.94}]},
        "",
        False,
        False,
    )
    assert (res, hdr, hfr) == ("2160p", True, True)

    hfr_cand = build_spec_profile(parse_torrent_title("Show S01E01 2026 2160p 60FPS WEB-DL H265 HDR-TeamWebA"), "tv")
    sub_std = {"target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "target_hfr": False, "sdr_fallback": True}
    act_wash, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=hfr_cand.tier,
        cand_score=hfr_cand.score,
        cand_gb=5.0,
        cand_res="2160p",
        cand_label=hfr_cand.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={"resolution": "2160p", "is_hdr": True, "is_hfr": False, "explicit_sdr": False},
        dl_rec=None,
        sub=sub_std,
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_wash == "upgrade"

    act_keep_remux, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=hfr_cand.tier,
        cand_score=hfr_cand.score,
        cand_gb=5.0,
        cand_res="2160p",
        cand_label=hfr_cand.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "2160p",
            "is_hdr": True,
            "is_hfr": False,
            "explicit_sdr": False,
            "path": "/media/embymedia/cnshow/Show [tmdb=1]/Season 01/Show - S01E01 - 2160p - BluRay - REMUX.strm",
        },
        dl_rec=None,
        sub=sub_std,
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_keep_remux == "in_emby"


def test_parser_donghua_variety_dates_and_split_parts() -> None:
    p_donghua = parse_torrent_title("A Record of a Mortals Journey to Immortality S01E180 2026 2160p WEB-DL H265-TeamWebA [凡人修仙传 年番3 第180集]")
    assert p_donghua.season == 1
    assert p_donghua.episodes == [180]

    p_variety_date = parse_torrent_title("[综艺]Back to Field 20260512 1080p WEB-DL H264[向往的生活 2026-05-12]")
    assert p_variety_date.media_type == "variety"
    assert p_variety_date.episodes == [20260512]

    p_split_a = parse_torrent_title("Great Escape S06E01-1 2026 1080p WEB-DL[密室大逃脱 第01集 上]")
    p_split_b = parse_torrent_title("Great Escape S06E01-2 2026 1080p WEB-DL[密室大逃脱 第01集 下]")
    assert p_split_a.episodes == [1] and p_split_b.episodes == [1]
    assert p_split_a.episode_part != p_split_b.episode_part
    assert p_split_a.episode_part == "上" and p_split_b.episode_part == "下"
    p_split_num = parse_torrent_title("Great Escape S06E01-2 2026 1080p WEB-DL")
    assert p_split_num.episodes == [1] and p_split_num.episode_part == "下"

    p_pilot = parse_torrent_title("Test Show S01E00 2026 2160p WEB-DL HDR-TeamWebA[先导片]")
    assert p_pilot.episodes == [0] and not p_pilot.is_complete_pack

    p_multi = parse_torrent_title("Test Show S01E10-S01E11 2026 2160p WEB-DL HDR-TeamWebA[第10-11集]")
    assert p_multi.episodes == [10, 11]


def test_offset_rule_matches_chinese_pattern_and_tmdb_id() -> None:
    rules = [
        {
            "name": "仙逆偏移",
            "enabled": True,
            "mode": "offset",
            "match_pattern": "仙逆",
            "source_season": 4,
            "target_season": 1,
            "episode_offset": 185,
        }
    ]
    assert matches_offset_pattern("仙 逆", "仙逆.Renegade.Immortal.S04E01")
    s, e = map_episode_with_offset_rules(["Renegade.Immortal.S04E02-[tmdb=235758].mkv"], 4, 2, rules, tmdb_id=235758)
    assert (s, e) == (4, 2)
    rules[0]["match_pattern"] = "tmdb=235758"
    s2, e2 = map_episode_with_offset_rules(["Renegade.Immortal.S04E02.mkv"], 4, 2, rules, tmdb_id=235758)
    assert (s2, e2) == (1, 187)


def test_qb_inventory_pure_english_tmdb_tag_and_complete_pack_sentinel(tmp_path: Path, monkeypatch) -> None:
    c = _make_test_container(tmp_path)
    c.qb_repo.upsert_client("qb1", "http://127.0.0.1:8080", "admin", "pass")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "qb1", "category": "tv", "save_path": "/downloads/tv", "media_types": ["tv", "donghua", "anime"]}],
    )

    fake_torrents = [
        SimpleNamespace(
            hash="h_eng",
            name="Tensei.Kizoku.Kantei.Skill.de.Nariagaru.S01.2026.1080p.CR.WEB-DL.H264.AAC-[tmdb=237150]",
            category="tv",
            save_path="/downloads/tv",
            progress=1.0,
            size=500_000_000,
            state="uploading",
        ),
        SimpleNamespace(
            hash="h_pack",
            name="Pack Show S01 Complete 2026 2160p WEB-DL HDR-TeamWebA-[tmdb=99001]",
            category="tv",
            save_path="/downloads/tv",
            progress=1.0,
            size=20_000_000_000,
            state="uploading",
        ),
    ]
    files_map = {
        "h_eng": [SimpleNamespace(name="Tensei.Kizoku.S01E36.1080p.CR.WEB-DL.mkv")],
        "h_pack": [],
    }

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda _cfg: fake_torrents)
    monkeypatch.setattr(c.qb_pool, "list_torrent_files", lambda _cfg, h: files_map.get(h, []))

    inv = c.wall_service.get_qb_inventory(force_refresh=True)
    assert (237150, "tv", 1, 36) in inv
    assert "CR" in inv[(237150, "tv", 1, 36)]["label"]
    assert (99001, "tv", 1, -1) in inv
    assert (99001, "tv", 1, 0) not in inv


def test_completed_ledger_preserved_and_multi_ep_recorded(tmp_path: Path) -> None:
    c = _make_test_container(tmp_path)
    rec = c.downloads_repo.create(
        {
            "tmdb_id": 5001,
            "tmdb_kind": "tv",
            "season": 1,
            "episodes": [1],
            "torrent_hash": "h_done",
            "title": "Show",
            "raw_title": "Show S01E01",
            "spec_key": "2160p:HDR",
            "quality_tier": 2300,
            "quality_score": 2320,
            "per_episode_gb": 4.0,
            "status": "pushed",
        }
    )
    c.downloads_repo.update(rec["id"], {"status": "completed", "cleanup_status": "cleaned"})
    best = c.downloads_repo.list_best_by_episode()
    assert best[(5001, "tv", 1, 1)]["status"] == "completed"

    c.downloads_repo.create(
        {
            "tmdb_id": 5001,
            "tmdb_kind": "tv",
            "season": 1,
            "episodes": [10, 11],
            "torrent_hash": "h_multi",
            "title": "Show",
            "raw_title": "Show S01E10-S01E11",
            "spec_key": "2160p:HDR",
            "quality_tier": 2300,
            "quality_score": 2320,
            "per_episode_gb": 4.1,
            "status": "pushed",
        }
    )
    best2 = c.downloads_repo.list_best_by_episode()
    assert (5001, "tv", 1, 10) in best2 and (5001, "tv", 1, 11) in best2


def test_deferred_cleanup_superseded_on_actively_downloading_fallback(tmp_path: Path, monkeypatch) -> None:
    c = _make_test_container(tmp_path)
    c.settings_repo.set("mode", {"auto_download_dry_run": False})
    c.qb_repo.upsert_client("qb1", "http://127.0.0.1:8080", "admin", "pass")
    old_dl = c.downloads_repo.create(
        {
            "tmdb_id": 6001,
            "tmdb_kind": "tv",
            "season": 1,
            "episodes": [2],
            "torrent_hash": "h_old_active",
            "qb_client": "qb1",
            "raw_title": "Show S01E02 SDR",
            "status": "pushed",
            "cleanup_status": "waiting_new_complete",
        }
    )
    c.downloads_repo.create(
        {
            "tmdb_id": 6001,
            "tmdb_kind": "tv",
            "season": 1,
            "episodes": [2],
            "torrent_hash": "h_new_hdr",
            "qb_client": "qb1",
            "raw_title": "Show S01E02 HDR",
            "is_upgrade": True,
            "supersedes_id": old_dl["id"],
            "status": "pushed",
        }
    )

    torrents: dict[str, Any] = {
        "h_old_active": SimpleNamespace(hash="h_old_active", name="old", category="tv", save_path="/d", progress=0.35, state="downloading"),
        "h_new_hdr": SimpleNamespace(hash="h_new_hdr", name="new", category="tv", save_path="/d", progress=0.5, state="downloading"),
    }
    deleted_hashes: list[str] = []

    def _list_torrents(_cfg):
        return list(torrents.values())

    def _delete_torrent(_cfg, h: str, delete_files: bool = True):
        deleted_hashes.append(h)
        torrents.pop(h, None)

    monkeypatch.setattr(c.qb_pool, "list_torrents", _list_torrents)
    monkeypatch.setattr(c.qb_pool, "delete_torrent", _delete_torrent)

    # Before h_new_hdr finishes, cleanup_superseded must NOT delete
    res1 = c.wall_service.cleanup_superseded()
    assert res1["cleaned"] == 0 and "h_old_active" in torrents

    # Once h_new_hdr reaches 100%, cleanup_superseded removes h_old_active
    torrents["h_new_hdr"] = SimpleNamespace(hash="h_new_hdr", name="new", category="tv", save_path="/d", progress=1.0, state="uploading")
    res2 = c.wall_service.cleanup_superseded()
    assert res2["cleaned"] == 1 and "h_old_active" not in torrents and "h_old_active" in deleted_hashes


def test_emby_empty_mount_circuit_breaker(tmp_path: Path, monkeypatch) -> None:
    c = _make_test_container(tmp_path)
    c.settings_repo.set("emby", {"url": "http://emby.local:8096", "api_key": "fake_key"})

    series_rows = [
        {
            "emby_series_id": f"s{i}",
            "title": f"Show {i}",
            "library_code": "cnshow",
            "library_name": "国产剧",
            "tmdb_id": 7000 + i,
            "episode_count": 1,
        }
        for i in range(1, 13)
    ]
    c.emby_repo.replace_snapshot(series_rows, [])

    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: SimpleNamespace(get_libraries=lambda: [], list_series=lambda: []))

    with pytest.raises(RuntimeError, match="熔断"):
        c.library_service.sync_emby_library(force=False)
    assert len(c.emby_repo.list_series()) == 12


def test_nexusphp_search_url_secret_redaction_and_gap_api(tmp_path: Path) -> None:
    raw = "https://pt.example.org/torrentrss.php?rows=50&passkey=SECRET_ABC&rsskey=SECRET_XYZ&sign=SIG123&linktype=dl"
    redacted = redact_rss_secrets(f"Fetch failed for {raw}")
    assert "SECRET_ABC" not in redacted and "SECRET_XYZ" not in redacted and "SIG123" not in redacted
    assert "passkey=***" in redacted

    s_url = build_nexusphp_search_url(raw, "仙逆")
    assert s_url is not None and "search=" in s_url
    assert build_nexusphp_search_url("https://rss.tracker-c.example/api/rss/fetch?sign=abc", "仙逆") is None

    app = create_app(db_path=tmp_path / "t.db", start_scheduler=False)
    with TestClient(app) as client:
        r = client.post("/api/library/gaps/search-rss", json={"tmdb_id": 235758, "title": "仙逆"})
        assert r.status_code == 200
        body: dict[str, Any] = r.json()
        assert body["tmdb_id"] == 235758
        assert body["searched_feeds"] == 0


def test_episode_part_independent_dedup_and_upgrade(tmp_path: Path, monkeypatch) -> None:
    c = _make_test_container(tmp_path)
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": True, "renamer_dry_run": True})
    c.qb_repo.upsert_client("qb1", "http://127.0.0.1:8080", "admin", "pass")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "qb1", "category": "web", "save_path": "/downloads/web", "media_types": []}],
    )
    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda _cfg: [])
    monkeypatch.setattr(c.qb_pool, "list_torrent_files", lambda _cfg, _h: [])
    pushed_calls: list[dict[str, Any]] = []

    def _fake_push(
        *,
        row: dict[str, Any],
        episodes: list[int],
        is_upgrade: bool = False,
        old_rec: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        pushed_calls.append(
            {
                "raw_title": row["raw_title"],
                "episodes": list(episodes),
                "is_upgrade": bool(is_upgrade),
                "old_rec_id": old_rec["id"] if old_rec else None,
            }
        )
        return {"status": "pushed"}

    monkeypatch.setattr(c.wall_service.planner, "push_release", _fake_push)

    tid = 257161
    c.catalog_repo.upsert(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": "variety",
            "title": "喜人奇妙夜",
            "original_title": "Amazing Night",
            "year": 2024,
            "status": "Returning Series",
            "number_of_seasons": 3,
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "category": "variety",
            "title": "喜人奇妙夜",
            "target_spec_key": "2160p:SDR",
            "target_resolution": "2160p",
            "target_dr": "SDR",
            "sdr_fallback": True,
            "status": "active",
            "source": "auto_emby",
        }
    )

    # S03E03: main episode (2160p 60FPS) AND Plus part (2160p SDR) already completed & cleaned from qB.
    # S03E04: only Plus part (2160p SDR) completed; main episode has NOT been downloaded yet.
    # S03E05: main episode (2160p 60FPS) completed, Plus part only has 1080p SDR (upgradeable to 2160p).
    rec_e3_main = c.downloads_repo.create(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "title": "喜人奇妙夜",
            "season": 3,
            "episodes": [3],
            "spec_key": "2160p:SDR:60FPS",
            "match_level": 2,
            "raw_title": "[综艺]Amazing Night S03E03 2024 2160p TX WEB-DL H.265 HFR DDP2.0-HHWEB[喜人奇妙夜 第03集]",
            "resolution": "2160p",
            "is_hfr": True,
            "quality_tier": 3,
            "quality_score": 3200,
            "status": "completed",
            "cleanup_status": "cleaned",
        }
    )
    c.downloads_repo.create(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "title": "喜人奇妙夜",
            "season": 3,
            "episodes": [3],
            "spec_key": "2160p:SDR",
            "match_level": 2,
            "raw_title": "[综艺]Amazing Night S03E03 Plus 2026 2160p TX WEB-DL H265 DDP2.0-ADWeb[喜人奇妙夜 第03期加更]",
            "resolution": "2160p",
            "quality_tier": 3,
            "quality_score": 3100,
            "status": "completed",
            "cleanup_status": "cleaned",
        }
    )
    c.downloads_repo.create(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "title": "喜人奇妙夜",
            "season": 3,
            "episodes": [4],
            "spec_key": "2160p:SDR",
            "match_level": 2,
            "raw_title": "[综艺]Amazing Night S03E04 Plus 2026 2160p TX WEB-DL H265 DDP2.0-ADWeb[喜人奇妙夜 第04期加更]",
            "resolution": "2160p",
            "quality_tier": 3,
            "quality_score": 3100,
            "status": "completed",
            "cleanup_status": "cleaned",
        }
    )
    rec_e5_main = c.downloads_repo.create(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "title": "喜人奇妙夜",
            "season": 3,
            "episodes": [5],
            "spec_key": "2160p:SDR:60FPS",
            "match_level": 2,
            "raw_title": "[综艺]Amazing Night S03E05 2024 2160p TX WEB-DL H.265 HFR DDP2.0-HHWEB[喜人奇妙夜 第05集]",
            "resolution": "2160p",
            "is_hfr": True,
            "quality_tier": 3,
            "quality_score": 3200,
            "status": "completed",
            "cleanup_status": "cleaned",
        }
    )
    rec_e5_plus_1080 = c.downloads_repo.create(
        {
            "tmdb_id": tid,
            "tmdb_kind": "tv",
            "title": "喜人奇妙夜",
            "season": 3,
            "episodes": [5],
            "spec_key": "1080p:SDR",
            "match_level": 1,
            "raw_title": "[综艺]Amazing Night S03E05 Plus 2026 1080p TX WEB-DL H265 AAC-ADWeb[喜人奇妙夜 第05期加更]",
            "resolution": "1080p",
            "quality_tier": 0,
            "quality_score": 80,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    assert rec_e3_main["id"] and rec_e5_main["id"]

    feed = c.feeds_repo.create(name="audiences", url="https://pt.example.org/rss")
    rss_rows = [
        {
            "guid_key": "g_e3_plus_1080",
            "feed_id": feed["id"],
            "feed_name": feed["name"],
            "raw_title": "[综艺]Amazing Night S03E03 Plus 2026 1080p TX WEB-DL H265 AAC-ADWeb[喜人奇妙夜 第03期加更]",
            "download_url": "https://pt.example.org/dl/1",
            "enclosure_bytes": 1_500_000_000,
            "tmdb_id": tid,
            "tmdb_kind": "tv",
        },
        {
            "guid_key": "g_e4_main_2160",
            "feed_id": feed["id"],
            "feed_name": feed["name"],
            "raw_title": "[综艺]Amazing Night S03E04 2026 2160p TX WEB-DL H265 DDP2.0-ADWeb[喜人奇妙夜 第04集]",
            "download_url": "https://pt.example.org/dl/2",
            "enclosure_bytes": 4_000_000_000,
            "tmdb_id": tid,
            "tmdb_kind": "tv",
        },
        {
            "guid_key": "g_e5_plus_2160",
            "feed_id": feed["id"],
            "feed_name": feed["name"],
            "raw_title": "[综艺]Amazing Night S03E05 Plus 2026 2160p TX WEB-DL H265 DDP2.0-ADWeb[喜人奇妙夜 第05期加更]",
            "download_url": "https://pt.example.org/dl/3",
            "enclosure_bytes": 3_500_000_000,
            "tmdb_id": tid,
            "tmdb_kind": "tv",
        },
    ]
    c.rss_items_repo.upsert_items(feed["id"], feed["name"], rss_rows)

    res = c.wall_service.run_auto_download(only_tmdb=(tid, "tv"))
    assert res["pushed"] == 1
    assert res["upgraded"] == 1
    assert len(pushed_calls) == 2

    by_ep = {tuple(x["episodes"]): x for x in pushed_calls}
    assert (3,) not in by_ep
    assert (4,) in by_ep and by_ep[(4,)]["is_upgrade"] is False
    assert (5,) in by_ep and by_ep[(5,)]["is_upgrade"] is True
    assert by_ep[(5,)]["old_rec_id"] == rec_e5_plus_1080["id"]


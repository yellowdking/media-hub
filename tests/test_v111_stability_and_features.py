"""Tests for v1.11.0 7x24 stability hardening and core functional closed-loop features."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.clients import qbittorrent as qb_mod
from app.clients.qbittorrent import QbClientPool
from app.domain.episode_mapping import map_episode_with_offset_rules
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import compute_new_foldername
from app.domain.spec import build_spec_profile
from app.domain.target_scope import check_disk_space_ok, save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def test_parser_cn_punctuation_and_teamwebc_brackets_plus_self_hold_heal(tmp_path: Path) -> None:
    p_comma = parse_torrent_title("你好，我是警察.Hello.I.m.a.Police.Officer.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-TeamWebB")
    assert p_comma.title_cn == "你好，我是警察"
    assert p_comma.title_en == "Hello I m a Police Officer"

    p_ub = parse_torrent_title("[胜意昭华].Radiant.Will.2026.S01.2160p.WEB-DL.H265.AAC-TeamWebC")
    assert p_ub.title_cn == "胜意昭华"
    assert p_ub.title_en == "Radiant Will"
    assert p_ub.media_type != "short_drama"

    app = create_app(db_path=tmp_path / "self_hold.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"qb_manager_dry_run": False, "renamer_dry_run": False})
    c.qb_repo.upsert_client("QB1", "http://127.0.0.1:8080")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "QB1", "category": "web", "save_path": "/downloads/web", "add_paused": True}],
    )
    # No delay rule (or 0h delay) MUST still pre-rename & start chase torrents
    c.downloads_repo.create(
        {
            "tmdb_id": 335739,
            "tmdb_kind": "tv",
            "title": "你好，我是警察",
            "season": 1,
            "episodes": [22],
            "torrent_hash": "h_self_pushed",
            "qb_client": "QB1",
            "raw_title": "你好，我是警察.S01E22.2160p-TeamWebB",
            "status": "pushed",
        }
    )
    # Pre-seed stale pending hold to verify ledger unification auto-heals it
    c.pending_ident_repo.upsert_pending(
        {
            "norm_key": "nihao",
            "torrent_hash": "h_self_pushed",
            "qb_client": "QB1",
            "raw_title": "你好，我是警察.Hello.I.m.a.Police.Officer.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-TeamWebB",
            "title_guess": "你好，我是警察",
        }
    )
    assert c.pending_ident_repo.is_hash_held("h_self_pushed") is True

    resumed: list[str] = []
    renamed_files: list[tuple[str, str]] = []
    t_obj = SimpleNamespace(
        hash="h_self_pushed",
        name="你好，我是警察.Hello.I.m.a.Police.Officer.S01.2026.2160p.MGTV.WEB-DL.H265.AAC-TeamWebB",
        category="web",
        state="stoppedDL",
        progress=0.0,
        added_on=int(time.time()) - 60,
        completion_on=0,
        save_path="/downloads/web",
    )
    c.qb_pool.list_torrents = lambda cfg: [t_obj]  # type: ignore[method-assign]
    c.qb_pool.list_torrent_files = lambda cfg, h: [  # type: ignore[method-assign]
        SimpleNamespace(name=f"{t_obj.name}/Hello.S01E22.2160p.WEB-DL-TeamWebB.mkv")
    ]
    c.qb_pool.rename_file = lambda cfg, h, o, n: renamed_files.append((o, n))  # type: ignore[method-assign]
    c.qb_pool.rename_folder = lambda cfg, h, o, n: None  # type: ignore[method-assign]
    c.qb_pool.resume_torrent = lambda cfg, h: resumed.append(h)  # type: ignore[method-assign]

    rep = c.qb_manager_service.run_cycle()
    assert c.pending_ident_repo.is_hash_held("h_self_pushed") is False
    assert resumed == ["h_self_pushed"]
    assert any("[tmdb=335739]" in n for _, n in renamed_files)
    assert any(a["action"] == "start" for a in rep["actions"])


def test_disk_breaker_per_client_lock_and_pt_preconnect(tmp_path: Path, monkeypatch) -> None:
    low_dir = tmp_path / "dl"
    low_dir.mkdir()
    monkeypatch.setattr(
        "app.domain.target_scope.shutil.disk_usage",
        lambda _p: SimpleNamespace(total=500 * 1024**3, used=480 * 1024**3, free=20 * 1024**3),
    )
    ok_low, free_gb = check_disk_space_ok(str(low_dir), 5 * 1024**3, min_free_gb=50)
    assert ok_low is False and free_gb == 20.0

    # QbClientPool must connect to local QB BEFORE hitting PT torrent download URL
    pool = QbClientPool()
    pt_hits: list[str] = []
    monkeypatch.setattr(qb_mod, "download_torrent_bytes", lambda url, **kw: pt_hits.append(url) or b"")
    monkeypatch.setattr(pool, "_get_or_connect", lambda cfg: (_ for _ in ()).throw(ConnectionError("qb down")))
    try:
        pool.add_torrent({"name": "QB1", "host": "http://127.0.0.1:1"}, urls="https://pt.example/dl.php?id=1")
    except ConnectionError:
        pass
    assert pt_hits == []

    # Per-client lock isolation: QB1 blocked inside _call must not block QB2
    pool2 = QbClientPool()
    qb1_entered = threading.Event()
    qb1_release = threading.Event()
    monkeypatch.setattr(pool2, "_get_or_connect", lambda cfg: SimpleNamespace(name=cfg["name"]))

    def slow_qb1(_c):
        qb1_entered.set()
        qb1_release.wait(timeout=3.0)
        return "qb1"

    t1 = threading.Thread(target=lambda: pool2._call({"name": "QB1"}, slow_qb1))
    t1.start()
    assert qb1_entered.wait(timeout=2.0)
    assert pool2._call({"name": "QB2"}, lambda _c: "qb2_fast") == "qb2_fast"
    qb1_release.set()
    t1.join(timeout=2.0)


def test_stepped_cd2_cooldown_rss_svg_fallback_and_tmdb_miss_cache(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "cd2_rss.db", start_scheduler=False)
    c = app.state.container
    assert c.cd2_cleanup_service._cooldown_for_miss(1) == 2700.0
    assert c.cd2_cleanup_service._cooldown_for_miss(2) == 7200.0
    assert c.cd2_cleanup_service._cooldown_for_miss(3) == 21600.0

    # CD2 upload queue failure must surface as error and abort cleanup cleanly
    c.settings_repo.patch("clouddrive2", {"enabled": True, "url": "http://127.0.0.1:19798", "api_token": "t", "cleanup_targets": [{"client_name": "QB1", "category": "web"}]})
    c.cd2_cleanup_service.get_client = lambda: SimpleNamespace(  # type: ignore[method-assign]
        list_backups=lambda raise_on_error=True: [{"source_path": "/downloads", "dest_path": "/115/dl", "status": 1}],
        list_upload_tasks=lambda raise_on_error=True: (_ for _ in ()).throw(RuntimeError("cd2 offline")),
    )
    rep = c.cd2_cleanup_service.check_and_cleanup(execute=False)
    assert "cd2 offline" in rep["error"]
    assert "cd2 offline" in c.cd2_cleanup_service.last_error

    # ensure_feed_icon fallback writes SVG once so unreachable PT homepages are not re-crawled
    feed = c.feeds_repo.create(name="SiteA", url="https://tracker-a.example/rss.php")
    monkeypatch.setattr(c.wall_service.rss_client, "fetch_site_favicon", lambda *a, **kw: "")
    icon_p = c.wall_service.ensure_feed_icon(feed)
    assert icon_p.endswith(".svg") and Path(icon_p).exists()

    # TmdbResolver 6h negative cache avoids re-querying TMDB API on unresolved titles
    api_calls = 0

    def fake_search_tv(q: str, year=None):
        nonlocal api_calls
        api_calls += 1
        return []

    c.tmdb_resolver.get_tmdb_client = lambda: SimpleNamespace(  # type: ignore[method-assign]
        search_tv=fake_search_tv,
        search_movie=lambda q, year=None: [],
    )
    p = parse_torrent_title("Unmatched Mystery Show S01E01 2026 1080p-TeamWebA")
    r1 = c.tmdb_resolver.resolve_parsed(p, allow_api=True)
    r2 = c.tmdb_resolver.resolve_parsed(p, allow_api=True)
    assert r1["confident"] is False and r2["confident"] is False
    assert api_calls == 1  # Only 1st resolve ran EN search; 2nd hit 6h miss cache


def test_active_wash_lock_hfr_lock_upgrade_pause_and_pack_selective_priority(tmp_path: Path) -> None:
    p_hdr = parse_torrent_title("[剧集]Fire Show S01E08 2026 2160p WEB-DL H265 HDR-TeamWebB[4.90 GB]")
    p_hfr = parse_torrent_title("[剧集]Fire Show S01E08 2026 2160p WEB-DL 60FPS H265 HDR-TeamWebC[4.97 GB]")
    sp_hdr = build_spec_profile(p_hdr, "tv")
    sp_hfr = build_spec_profile(p_hfr, "tv")

    # Active airing subscription satisfied at 2160p:HDR (match_level=2):
    # - 2160p HDR 60FPS IS higher-spec and upgrades non-HFR 2160p HDR
    # - Same-tier non-HFR->non-HFR and HFR->HFR WEB-DL size bumps remain locked against churn
    sub_active = {
        "status": "active",
        "target_spec_key": "2160p:HDR",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": False,
        "target_platform": "",
        "sdr_fallback": True,
        "allow_dv": False,
    }
    act_hfr, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.97,
        cand_res="2160p",
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec={
            "match_level": 2,
            "quality_tier": sp_hdr.tier,
            "quality_score": sp_hdr.score,
            "per_episode_gb": 2.5,
            "resolution": "2160p",
            "is_hfr": False,
        },
        sub=sub_active,
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_hfr == "upgrade"

    act_same_hdr, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hdr.tier,
        cand_score=sp_hdr.score,
        cand_gb=4.90,
        cand_res="2160p",
        cand_label=sp_hdr.label,
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec={
            "match_level": 2,
            "quality_tier": sp_hdr.tier,
            "quality_score": sp_hdr.score,
            "per_episode_gb": 2.5,
            "resolution": "2160p",
            "is_hfr": False,
        },
        sub=sub_active,
        cand_is_hfr=False,
        cand_source="WEB-DL",
    )
    assert act_same_hdr == "in_qb"

    act_same_hfr, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=5.20,
        cand_res="2160p",
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec={
            "match_level": 2,
            "quality_tier": sp_hfr.tier,
            "quality_score": sp_hfr.score,
            "per_episode_gb": 3.0,
            "resolution": "2160p",
            "is_hfr": True,
        },
        sub=sub_active,
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_same_hfr == "in_qb"

    # Active pack pushing selectively sets priority=0 for already-satisfied episodes
    app = create_app(db_path=tmp_path / "pack_prio.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False})
    c.qb_repo.upsert_client("QB1", "http://127.0.0.1:8080")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "QB1", "category": "web", "save_path": "/downloads/web", "add_paused": True}],
    )
    feed = c.feeds_repo.create(name="PT1", url="https://pt.example/rss.php")
    c.catalog_repo.upsert(
        {
            "tmdb_id": 8801,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "收官剧",
            "original_title": "Finale Show",
            "year": 2026,
            "status": "Returning Series",
            "number_of_seasons": 1,
        }
    )
    c.emby_repo.replace_snapshot(
        [{"emby_series_id": "es_8801", "tmdb_id": 8801, "title": "收官剧", "category": "tv", "status": "Continuing"}],
        [
            {"emby_series_id": "es_8801", "season": 1, "episode": ep, "resolution": "2160p", "is_hdr": True, "is_hfr": False}
            for ep in range(1, 5)
        ],
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 8801,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "收官剧",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "status": "active",
        }
    )
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "PT1",
        [
            {
                "guid_key": "gk_pack_8801",
                "raw_title": "[剧集]Finale Show S01 Complete 2026 2160p WEB-DL H265 HDR-TeamWebA[收官剧 全6集][24.0 GB]",
                "download_url": "https://pt.example/dl/pack.torrent",
                "enclosure_bytes": 24 * 1024**3,
                "tmdb_id": 8801,
                "tmdb_kind": "tv",
            }
        ],
    )
    file_priorities: list[tuple[list[int], int]] = []
    pack_files = [SimpleNamespace(index=i - 1, name=f"Finale.Show.S01/Finale.Show.S01E0{i}.mkv") for i in range(1, 7)]
    c.qb_pool.add_torrent = lambda cfg, **kw: "h_pack_8801"  # type: ignore[method-assign]
    c.qb_pool.list_torrents = lambda cfg: []  # type: ignore[method-assign]
    c.qb_pool.list_torrent_files = lambda cfg, h: pack_files  # type: ignore[method-assign]
    c.qb_pool.set_file_priority = lambda cfg, h, ids, pr: file_priorities.append((list(ids), pr))  # type: ignore[method-assign]
    c.qb_pool.rename_file = lambda *a, **kw: None  # type: ignore[method-assign]
    c.qb_pool.rename_folder = lambda *a, **kw: None  # type: ignore[method-assign]
    c.qb_pool.resume_torrent = lambda *a, **kw: None  # type: ignore[method-assign]

    dl_res = c.wall_service.run_auto_download(only_tmdb=(8801, "tv"))
    assert dl_res["pushed"] == 1
    assert file_priorities == [([0, 1, 2, 3], 0)]


def test_tmdb_bound_multi_season_offset_folder_and_season_guard(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "offset_guard.db", start_scheduler=False)
    c = app.state.container
    c.renamer_repo.create_rule(
        {
            "name": "仙逆-S03",
            "match_pattern": "仙逆",
            "source_season": 3,
            "target_season": 1,
            "episode_offset": 100,
            "episode_pad_width": 3,
            "tmdb_id": 235758,
            "max_source_ep": 50,
        }
    )
    c.renamer_repo.create_rule(
        {
            "name": "仙逆-S04",
            "match_pattern": "仙逆",
            "source_season": 4,
            "target_season": 1,
            "episode_offset": 185,
            "episode_pad_width": 3,
            "tmdb_id": 235758,
        }
    )
    rules = c.renamer_repo.list_rules(enabled_only=True)
    # Pure English filename matches via tmdb_id!
    assert map_episode_with_offset_rules(["Renegade.Immortal.S04E01"], 4, 1, rules, tmdb_id=235758) == (1, 186)
    # max_source_ep prevents double-offsetting episodes > 50 on S03
    assert map_episode_with_offset_rules(["Renegade.Immortal.S03E55"], 3, 55, rules, tmdb_id=235758) == (3, 55)

    # Single-episode folder rename preserves both S01 and E186
    rcfg = c.renamer_service._row_to_config(rules[1])
    from dataclasses import replace

    assert compute_new_foldername("Renegade.Immortal.S04E01.2026-TeamWebA", replace(rcfg, match_pattern="")) == "Renegade.Immortal.S01E186.2026-TeamWebA"

    # Out-of-range season guard skips S02E01 when TMDB number_of_seasons == 1 and no offset rule maps S02
    c.catalog_repo.upsert(
        {
            "tmdb_id": 9901,
            "tmdb_kind": "tv",
            "category": "donghua",
            "title": "年番测试",
            "original_title": "Year Show",
            "year": 2025,
            "number_of_seasons": 1,
        }
    )
    c.subs_repo.upsert({"tmdb_id": 9901, "tmdb_kind": "tv", "category": "donghua", "title": "年番测试", "status": "active"})
    feed = c.feeds_repo.create(name="PT1", url="https://pt.example/rss.php")
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "PT1",
        [
            {
                "guid_key": "gk_oor",
                "raw_title": "[国漫]Year Show S02E01 2026 2160p WEB-DL HDR-TeamWebA[年番测试 第二季 第01集][2.1 GB]",
                "enclosure_bytes": 2 * 1024**3,
                "tmdb_id": 9901,
                "tmdb_kind": "tv",
            }
        ],
    )
    res_oor = c.wall_service.run_auto_download(only_tmdb=(9901, "tv"))
    assert res_oor["pushed"] == 0


def test_only_new_anchor_single_ignore_counts_and_full_rebind(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "loop_rebind.db", start_scheduler=False)
    c = app.state.container
    feed = c.feeds_repo.create(name="PT1", url="https://pt.example/rss.php")

    c.catalog_repo.upsert(
        {
            "tmdb_id": 5001,
            "tmdb_kind": "tv",
            "category": "variety",
            "title": "老牌综艺",
            "original_title": "Variety Show",
            "year": 2024,
            "aired_episodes": ["S01E01", "S01E02", "S01E03"],
        }
    )
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "PT1",
        [
            {"guid_key": "v1", "raw_title": "[综艺]Variety Show S01E01 2026 1080p WEB-DL-TeamWebB[老牌综艺 第01期]", "tmdb_id": 5001, "tmdb_kind": "tv"},
            {"guid_key": "v3", "raw_title": "[综艺]Variety Show S01E03 2026 1080p WEB-DL-TeamWebB[老牌综艺 第03期]", "tmdb_id": 5001, "tmdb_kind": "tv"},
        ],
    )

    with TestClient(app) as client:
        sub_r = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 5001,
                "tmdb_kind": "tv",
                "category": "variety",
                "title": "老牌综艺",
                "target_spec_key": "1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "only_new": True,
                "run_now": True,
            },
        )
        assert sub_r.status_code == 200
        # Anchor stops S01E01 from downloading while allowing latest S01E03
        dls = c.downloads_repo.list_with_tmdb()
        assert len(dls) == 1 and dls[0]["episodes"] == [3]

        # Single-episode gap ignore removes dirty TMDB episode from Following card missing count
        c.emby_repo.replace_snapshot(
            [{"emby_series_id": "es_5002", "tmdb_id": 5002, "title": "精校剧", "category": "tv", "status": "Continuing", "episode_count": 2}],
            [
                {"emby_series_id": "es_5002", "season": 1, "episode": 1, "resolution": "2160p", "is_hdr": True, "is_hfr": False},
                {"emby_series_id": "es_5002", "season": 1, "episode": 2, "resolution": "2160p", "is_hdr": True, "is_hfr": False},
            ],
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 5002,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "精校剧",
                "original_title": "Clean Show",
                "year": 2026,
                "aired_episodes": ["S01E01", "S01E02", "S01E99"],
            }
        )
        c.subs_repo.upsert({"tmdb_id": 5002, "tmdb_kind": "tv", "category": "tv", "title": "精校剧", "status": "active"})
        fol_before = client.get("/api/wall/following").json()
        card_b = next(x for x in fol_before["cards"] if x["tmdb_id"] == 5002)
        assert card_b["missing_ep_count"] == 1

        client.post("/api/library/gaps/ignore", json={"show_key": "tmdb:5002", "tmdb_id": 5002, "title": "精校剧", "season": 1, "episode": 99})
        fol_after = client.get("/api/wall/following").json()
        card_a = next(x for x in fol_after["cards"] if x["tmdb_id"] == 5002)
        assert card_a["missing_ep_count"] == 0

        # Full TMDB rebinding overwrites old tmdb_mappings and migrates subscription & downloads
        c.catalog_repo.upsert({"tmdb_id": 6001, "tmdb_kind": "tv", "category": "tv", "title": "认错的老剧", "original_title": "Wrong Old", "year": 2020})
        c.catalog_repo.upsert({"tmdb_id": 6002, "tmdb_kind": "tv", "category": "tv", "title": "真正的新剧", "original_title": "Right New", "year": 2026})
        c.mappings_repo.upsert(norm_key="wrongenglish", tmdb_id=6001, tmdb_kind="tv", category="tv", tmdb_name="认错的老剧", source="auto")
        c.subs_repo.upsert({"tmdb_id": 6001, "tmdb_kind": "tv", "category": "tv", "title": "认错的老剧", "status": "active"})
        c.rss_items_repo.upsert_items(
            int(feed["id"]),
            "PT1",
            [{"guid_key": "gk_wrong", "raw_title": "[剧集]Wrong English S01E01 2026 2160p HDR-TeamWebA[真正的新剧]", "tmdb_id": 6001, "tmdb_kind": "tv"}],
        )
        rebind_res = client.post(
            "/api/wall/identify/resolve",
            json={"tmdb_id": 6002, "tmdb_kind": "tv", "old_tmdb_id": 6001, "old_tmdb_kind": "tv"},
        )
        assert rebind_res.status_code == 200
        assert c.subs_repo.get(6001, "tv") is None
        assert c.subs_repo.get(6002, "tv") is not None
        assert c.mappings_repo.list_map()["wrongenglish"]["tmdb_id"] == 6002

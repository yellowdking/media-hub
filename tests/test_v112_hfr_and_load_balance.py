"""Tests for v1.12.0: 60FPS higher-spec washing and multi-qB free-space load balancing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.domain.parser import parse_torrent_title
from app.domain.spec import build_spec_profile
from app.domain.target_scope import check_disk_space_ok, save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def test_60fps_higher_spec_wash_end_to_end(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "hfr_wash.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": True})
    c.qb_repo.upsert_client("QB1", "http://127.0.0.1:8080")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "QB1", "category": "web", "save_path": "/downloads/web", "add_paused": True}],
    )
    feed = c.feeds_repo.create(name="PT1", url="https://pt.example/rss.php")

    c.catalog_repo.upsert(
        {
            "tmdb_id": 7101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "高帧洗版剧",
            "original_title": "High FPS Drama",
            "year": 2026,
            "status": "Returning Series",
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 7101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "高帧洗版剧",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "target_hfr": False,
            "status": "active",
        }
    )
    # Episode 1 already pushed as 2160p HDR (non-60FPS)
    c.downloads_repo.create(
        {
            "tmdb_id": 7101,
            "tmdb_kind": "tv",
            "title": "高帧洗版剧",
            "season": 1,
            "episodes": [1],
            "spec_key": "2160p:HDR",
            "match_level": 2,
            "torrent_hash": "h_hdr_ep1",
            "qb_client": "QB1",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": "[剧集]High FPS Drama S01E01 2026 2160p WEB-DL H265 HDR-TeamWebB[4.2 GB]",
            "resolution": "2160p",
            "is_hdr": True,
            "is_hfr": False,
            "per_episode_gb": 4.2,
            "quality_tier": 4,
            "quality_score": 4115,
            "status": "pushed",
        }
    )
    # 60FPS version arrives in RSS (note smaller GB than standard HDR in some encodes, still higher tier=5)
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "PT1",
        [
            {
                "guid_key": "gk_hfr_ep1",
                "raw_title": "[剧集]High FPS Drama S01E01 2026 2160p WEB-DL 60FPS H265 HDR-TeamWebC[3.8 GB]",
                "download_url": "https://pt.example/dl/hfr1.torrent",
                "enclosure_bytes": int(3.8 * 1024**3),
                "tmdb_id": 7101,
                "tmdb_kind": "tv",
            }
        ],
    )

    c.qb_pool.list_torrents = lambda cfg: []  # type: ignore[method-assign]
    c.qb_pool.get_free_space_bytes = lambda cfg, **kw: 200 * 1024**3  # type: ignore[method-assign]
    pushed_hashes: list[str] = []
    c.qb_pool.add_torrent = lambda cfg, **kw: pushed_hashes.append("h_hfr_ep1") or "h_hfr_ep1"  # type: ignore[method-assign]
    c.qb_pool.list_torrent_files = lambda cfg, h: []  # type: ignore[method-assign]

    res1 = c.wall_service.run_auto_download(only_tmdb=(7101, "tv"))
    assert res1["upgraded"] == 1
    assert pushed_hashes == ["h_hfr_ep1"]

    # Second run must be idempotent (no duplicate wash once 60FPS is pushed)
    res2 = c.wall_service.run_auto_download(only_tmdb=(7101, "tv"))
    assert res2["upgraded"] == 0
    assert res2["pushed"] == 0

    # 1080p SDR -> 1080p SDR 60FPS also qualifies as upgrade; BluRay -> WEB-DL 60FPS is blocked
    p_1080_sdr = parse_torrent_title("Show S01E02 2026 1080p WEB-DL H264-TeamWebB[1.2 GB]")
    p_1080_hfr = parse_torrent_title("Show S01E02 2026 1080p WEB-DL 60FPS H265-TeamWebC[1.4 GB]")
    sp_1080_sdr = build_spec_profile(p_1080_sdr, "tv")
    sp_1080_hfr = build_spec_profile(p_1080_hfr, "tv")
    sub_1080 = {
        "status": "active",
        "target_spec_key": "1080p:SDR",
        "target_resolution": "1080p",
        "target_dr": "SDR",
        "target_hfr": False,
        "sdr_fallback": True,
        "allow_dv": False,
    }
    act_1080, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_1080_hfr.tier,
        cand_score=sp_1080_hfr.score,
        cand_gb=1.4,
        cand_res="1080p",
        cand_label=sp_1080_hfr.label,
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec={
            "match_level": 2,
            "quality_tier": sp_1080_sdr.tier,
            "quality_score": sp_1080_sdr.score,
            "per_episode_gb": 1.2,
            "resolution": "1080p",
            "is_hfr": False,
            "raw_title": p_1080_sdr.raw_title,
        },
        sub=sub_1080,
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_1080 == "upgrade"

    p_hdr_hfr = parse_torrent_title("Show S01E03 2026 2160p WEB-DL 60FPS H265 HDR-TeamWebC[5.0 GB]")
    sp_hdr_hfr = build_spec_profile(p_hdr_hfr, "tv")
    act_bluray, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hdr_hfr.tier,
        cand_score=sp_hdr_hfr.score,
        cand_gb=5.0,
        cand_res="2160p",
        cand_label=sp_hdr_hfr.label,
        qb_entry={"tier": 4, "score": 4400, "per_episode_gb": 12.0, "match_level": 2, "label": "2160p HDR", "name": "Show S01E03 2026 2160p BluRay H265 HDR-HDWinG", "progress": 1.0, "client_name": "QB1", "is_hfr": False, "source": "BluRay"},
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub={"status": "active", "target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "target_hfr": False},
        cand_is_hfr=True,
        cand_source="WEB-DL",
    )
    assert act_bluray == "in_qb"


def test_multi_qb_load_balancing_large_torrent_priority_and_pending_space(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "lb.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": True})
    c.settings_repo.patch("download_target", {"min_free_disk_gb": 50, "balance_mode": "load_balance", "large_torrent_gb": 15})
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090")
    c.qb_repo.upsert_client("qb-secondary", "http://127.0.0.1:29091")
    save_chase_targets(
        c.settings_repo,
        [
            {"qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "media_types": [], "add_paused": True},
            {"qb_client": "qb-secondary", "category": "send", "save_path": "/downloads/send", "media_types": [], "add_paused": True},
        ],
    )

    # check_disk_space_ok must trust qb_pool.get_free_space_bytes (5225 GiB) over container-local shutil.disk_usage (20 GiB)
    monkeypatch.setattr(
        "app.domain.target_scope.shutil.disk_usage",
        lambda _p: SimpleNamespace(total=200 * 1024**3, used=180 * 1024**3, free=20 * 1024**3),
    )
    dl_local = tmp_path / "downloads"
    dl_local.mkdir()
    fake_pool = SimpleNamespace(get_free_space_bytes=lambda cfg, **kw: 5225 * 1024**3 if cfg["name"] == "qb-secondary" else 134 * 1024**3)
    ok_qb2, free_qb2 = check_disk_space_ok(str(dl_local), 95 * 1024**3, 50, qb_pool=fake_pool, qb_cfg={"name": "qb-secondary"})
    assert ok_qb2 is True and free_qb2 == 5225.0

    feed = c.feeds_repo.create(name="PT1", url="https://pt.example/rss.php")
    # Prepare 4 single-ep shows (4 GiB each) + 2 packs (95 GiB 60FPS TV pack + 8 GiB anime pack)
    rss_rows = []
    for idx in range(1, 5):
        tid = 9100 + idx
        c.catalog_repo.upsert({"tmdb_id": tid, "tmdb_kind": "tv", "category": "tv", "title": f"单集剧{idx}", "original_title": f"Single Show {idx}", "year": 2026})
        c.subs_repo.upsert({"tmdb_id": tid, "tmdb_kind": "tv", "category": "tv", "title": f"单集剧{idx}", "target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "status": "active"})
        rss_rows.append({
            "guid_key": f"gk_s_{idx}",
            "raw_title": f"[剧集]Single Show {idx} S01E01 2026 2160p WEB-DL H265 HDR-TeamWebB[4.0 GB]",
            "download_url": f"https://pt.example/dl/s{idx}.torrent",
            "enclosure_bytes": 4 * 1024**3,
            "tmdb_id": tid,
            "tmdb_kind": "tv",
        })

    c.catalog_repo.upsert({"tmdb_id": 9201, "tmdb_kind": "tv", "category": "tv", "title": "大包剧", "original_title": "Big Pack Drama", "year": 2026})
    c.subs_repo.upsert({"tmdb_id": 9201, "tmdb_kind": "tv", "category": "tv", "title": "大包剧", "target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "status": "active"})
    rss_rows.append({
        "guid_key": "gk_big_pack",
        "raw_title": "[剧集]Big Pack Drama S01 Complete 2026 2160p WEB-DL 60FPS H265 HDR-TeamWebC[全20集][95.0 GB]",
        "download_url": "https://pt.example/dl/big.torrent",
        "enclosure_bytes": 95 * 1024**3,
        "tmdb_id": 9201,
        "tmdb_kind": "tv",
    })

    c.catalog_repo.upsert({"tmdb_id": 9202, "tmdb_kind": "tv", "category": "anime", "title": "番剧合集", "original_title": "Anime Pack", "year": 2026})
    c.subs_repo.upsert({"tmdb_id": 9202, "tmdb_kind": "tv", "category": "anime", "title": "番剧合集", "target_spec_key": "CR:1080p:SDR", "target_resolution": "1080p", "target_dr": "SDR", "target_platform": "CR", "status": "active"})
    rss_rows.append({
        "guid_key": "gk_ani_pack",
        "raw_title": "[动漫]Anime Pack S01 Complete 2026 1080p CR WEB-DL H264-TeamWebB[全12集][8.0 GB]",
        "download_url": "https://pt.example/dl/anipack.torrent",
        "enclosure_bytes": 8 * 1024**3,
        "tmdb_id": 9202,
        "tmdb_kind": "tv",
    })
    c.rss_items_repo.upsert_items(int(feed["id"]), "PT1", rss_rows)

    torrents_by_client: dict[str, list[SimpleNamespace]] = {"qb-primary": [], "qb-secondary": []}
    pushed: list[tuple[str, str, str, bool]] = []
    c.qb_pool.list_torrents = lambda cfg: torrents_by_client.get(cfg["name"], [])  # type: ignore[method-assign]
    c.qb_pool.get_free_space_bytes = lambda cfg, **kw: (5225 * 1024**3) if cfg["name"] == "qb-secondary" else (134 * 1024**3)  # type: ignore[method-assign]

    def fake_add(cfg, *, urls="", category="", save_path="", is_paused=True, **kw):
        pushed.append((cfg["name"], urls, category, is_paused))
        return f"h_{cfg['name']}_{len(pushed)}"

    c.qb_pool.add_torrent = fake_add  # type: ignore[method-assign]
    c.qb_pool.list_torrent_files = lambda cfg, h: []  # type: ignore[method-assign]

    res = c.wall_service.run_auto_download()
    assert res["pushed"] == 6

    recs = c.downloads_repo.list_with_tmdb()
    by_tid = {int(r["tmdb_id"]): r["qb_client"] for r in recs}
    # Both packs MUST route to qb-secondary (larger free space)
    assert by_tid[9201] == "qb-secondary"
    assert by_tid[9202] == "qb-secondary"
    # 4 single episodes balance between qb-primary and qb-secondary (since qb2 received 2 packs first, 4 singles split to even unfinished counts + qb2 edge -> qb1 gets at least 2!)
    single_clients = [by_tid[9100 + i] for i in range(1, 5)]
    assert single_clients.count("qb-primary") >= 2

    # Now simulate qb-primary having 90 GiB paused unfinished amount_left -> effective free = 44 GiB (< 50 GiB threshold)
    torrents_by_client["qb-primary"] = [
        SimpleNamespace(hash="h_pending", name="Pending.Paused.Show", category="web", state="stoppedDL", progress=0.0, amount_left=90 * 1024**3, total_size=90 * 1024**3, save_path="/downloads/web"),
    ]
    c.catalog_repo.upsert({"tmdb_id": 9301, "tmdb_kind": "tv", "category": "tv", "title": "溢流新剧", "original_title": "Overflow Show", "year": 2026})
    c.subs_repo.upsert({"tmdb_id": 9301, "tmdb_kind": "tv", "category": "tv", "title": "溢流新剧", "target_spec_key": "2160p:HDR", "target_resolution": "2160p", "target_dr": "HDR", "status": "active"})
    c.rss_items_repo.upsert_items(int(feed["id"]), "PT1", [{
        "guid_key": "gk_overflow",
        "raw_title": "[剧集]Overflow Show S01E01 2026 2160p WEB-DL H265 HDR-TeamWebB[4.0 GB]",
        "download_url": "https://pt.example/dl/overflow.torrent",
        "enclosure_bytes": 4 * 1024**3,
        "tmdb_id": 9301,
        "tmdb_kind": "tv",
    }])
    pushed.clear()
    res_ov = c.wall_service.run_auto_download(only_tmdb=(9301, "tv"))
    assert res_ov["pushed"] == 1
    assert pushed == [("qb-secondary", "https://pt.example/dl/overflow.torrent", "send", True)]


def test_multi_qb_offset_pre_rename_and_strategy_api(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api_lb.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090")
    c.qb_repo.upsert_client("qb-secondary", "http://127.0.0.1:29091")
    save_chase_targets(
        c.settings_repo,
        [
            {"qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "add_paused": True},
            {"qb_client": "qb-secondary", "category": "send", "save_path": "/downloads/send", "add_paused": True},
        ],
    )
    # Offset rule created with legacy scan_dir=/downloads/web must still apply to chase torrent routed to qb-secondary (/downloads/send)
    c.renamer_repo.create_rule(
        {
            "name": "仙逆-S04",
            "scan_dir": "/downloads/web",
            "match_pattern": "仙逆",
            "source_season": 4,
            "target_season": 1,
            "episode_offset": 185,
            "episode_pad_width": 3,
            "tmdb_id": 235758,
        }
    )
    renamed_files: list[tuple[str, str]] = []
    c.qb_pool.list_torrent_files = lambda cfg, h: [SimpleNamespace(name="Renegade.Immortal.S04E01/Renegade.Immortal.S04E01.2160p-TeamWebA.mkv")]  # type: ignore[method-assign]
    c.qb_pool.rename_file = lambda cfg, h, o, n: renamed_files.append((o, n))  # type: ignore[method-assign]
    c.qb_pool.rename_folder = lambda *a, **kw: None  # type: ignore[method-assign]

    t_qb2 = SimpleNamespace(
        hash="h_qb2_off",
        name="Renegade.Immortal.S04E01.2160p-TeamWebA",
        category="send",
        save_path="/downloads/send",
        state="stoppedDL",
        progress=0.0,
    )
    res_rn = c.renamer_service.rename_torrent_pre_download(
        c.qb_repo.get_client("qb-secondary"),  # type: ignore[arg-type]
        t_qb2,
        known_tmdb_id=235758,
        dry_run=False,
    )
    assert res_rn["executed"] >= 1
    assert any("S01E186" in n and "[tmdb=235758]" in n for _, n in renamed_files)

    c.qb_pool.get_free_space_bytes = lambda cfg, **kw: 5225 * 1024**3 if cfg["name"] == "qb-secondary" else 134 * 1024**3  # type: ignore[method-assign]
    with TestClient(app) as client:
        clients = client.get("/api/downloader/clients").json()
        by_name = {x["name"]: x for x in clients}
        assert by_name["qb-primary"]["free_space_gb"] == 134.0
        assert by_name["qb-secondary"]["free_space_gb"] == 5225.0

        put_res = client.put(
            "/api/downloader/target",
            json={"qb_client": "", "balance_mode": "order", "large_torrent_gb": 30, "min_free_disk_gb": 80},
        )
        assert put_res.status_code == 200
        dt = put_res.json()
        assert dt["balance_mode"] == "order"
        assert dt["large_torrent_gb"] == 30
        assert dt["min_free_disk_gb"] == 80
        # Multi-targets list must remain intact
        assert len(client.get("/api/downloader/targets").json()) == 2

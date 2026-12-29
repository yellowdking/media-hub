"""Regression tests for v1.15.11 overnight audit fixes."""

import base64
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from app.clients.qbittorrent import is_url_jwt_expired
from app.domain.parser import parse_torrent_title
from app.domain.spec import build_spec_profile
from app.domain.target_scope import save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def _make_jwt(exp: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sig"


def test_emby_blind_strm_does_not_false_wash_hfr_while_valid_upgrades_remain() -> None:
    """Blind 2160p .strm without HDR/HFR/SDR markers must not trigger 60FPS false wash."""
    p_hfr = parse_torrent_title("Show S01E01 2026 2160p WEB-DL 60Fps HDR10 H265-TeamA[4.8 GB]")
    sp_hfr = build_spec_profile(p_hfr, "tv")
    sub = {
        "status": "completed",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": False,
        "sdr_fallback": True,
        "allow_dv": False,
    }

    # 1. Blind .strm 2160p -> must NOT wash
    act_blind, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.8,
        cand_res=sp_hfr.resolution,
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "2160p",
            "is_hdr": False,
            "is_hfr": False,
            "explicit_sdr": False,
            "path": "/media/embymedia/cnshow/剧名 (2026) [tmdb=1]/Season 01/剧名 (2026) - S01E01 - 2160p - WEB-DL - H265 - DDP.strm",
        },
        dl_rec=None,
        sub=sub,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_blind == "in_emby"

    # 2. 1080p .strm -> resolution upgrade still works
    act_1080, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.8,
        cand_res=sp_hfr.resolution,
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "1080p",
            "is_hdr": False,
            "is_hfr": False,
            "explicit_sdr": False,
            "path": "/media/embymedia/cnshow/剧名 (2026) [tmdb=1]/Season 01/剧名 (2026) - S01E01 - 1080p - WEB-DL - H264.strm",
        },
        dl_rec=None,
        sub=sub,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_1080 == "upgrade"

    # 3. Explicit SDR .strm -> upgrades to HDR
    act_sdr_strm, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.8,
        cand_res=sp_hfr.resolution,
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "2160p",
            "is_hdr": False,
            "is_hfr": False,
            "explicit_sdr": True,
            "path": "/media/embymedia/cnshow/剧名 (2026) [tmdb=1]/Season 01/剧名 (2026) - S01E01 - 2160p - SDR - H265.strm",
        },
        dl_rec=None,
        sub=sub,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_sdr_strm == "upgrade"

    # 4. Probed HDR .strm -> upgrades to 60FPS
    act_hdr_strm, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.8,
        cand_res=sp_hfr.resolution,
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "2160p",
            "is_hdr": True,
            "is_hfr": False,
            "explicit_sdr": False,
            "path": "/media/embymedia/cnshow/剧名 (2026) [tmdb=1]/Season 01/剧名 (2026) - S01E01 - 2160p - WEB-DL.strm",
        },
        dl_rec=None,
        sub=sub,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_hdr_strm == "upgrade"

    # 5. Local .mkv (non-.strm) -> upgrades to 60FPS
    act_mkv, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hfr.tier,
        cand_score=sp_hfr.score,
        cand_gb=4.8,
        cand_res=sp_hfr.resolution,
        cand_label=sp_hfr.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={
            "resolution": "2160p",
            "is_hdr": False,
            "is_hfr": False,
            "explicit_sdr": False,
            "path": "/media/cnshow/剧名 (2026) [tmdb=1]/Season 01/剧名.S01E01.2160p.mkv",
        },
        dl_rec=None,
        sub=sub,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_mkv == "upgrade"


def test_multi_ep_upgrade_and_mixed_pack_clean_all_superseded_paused_torrents(tmp_path: Path) -> None:
    """Multi-episode upgrade (E05-E06) and mixed missing+upgrade pack must clean ALL superseded paused torrents."""
    app = create_app(db_path=tmp_path / "multi_wash.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": True})
    c.settings_repo.set("download_target", {"min_free_disk_gb": 0})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "main-qb", "category": "web", "save_path": str(tmp_path), "add_paused": True}],
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 9101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "隐瞒之事",
            "original_title": "True Love in Disguise",
            "year": 2026,
            "number_of_seasons": 1,
            "aliases": ["隐瞒之事", "True Love in Disguise"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 9101,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "隐瞒之事",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "allow_dv": False,
            "exclude_tags": ["DV"],
            "sdr_fallback": True,
            "status": "active",
        }
    )
    feed = c.feeds_repo.create(name="FeedOne", url="https://example.invalid/rss.xml", interval_seconds=600, use_proxy=False, for_chase=True)

    rec_e5 = c.downloads_repo.create(
        {
            "tmdb_id": 9101,
            "tmdb_kind": "tv",
            "title": "隐瞒之事",
            "season": 1,
            "episodes": [5],
            "spec_key": "2160p:HDR",
            "match_level": 2,
            "torrent_hash": "hash_old_e5",
            "qb_client": "main-qb",
            "category": "web",
            "save_path": str(tmp_path),
            "raw_title": "True Love in Disguise 2026 S01E05 2160p WEB-DL HDR-ADWeb",
            "resolution": "2160p",
            "is_hdr": 1,
            "is_hfr": 0,
            "quality_tier": 4,
            "quality_score": 4100,
            "per_episode_gb": 3.3,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    rec_e6 = c.downloads_repo.create(
        {
            "tmdb_id": 9101,
            "tmdb_kind": "tv",
            "title": "隐瞒之事",
            "season": 1,
            "episodes": [6],
            "spec_key": "2160p:HDR",
            "match_level": 2,
            "torrent_hash": "hash_old_e6",
            "qb_client": "main-qb",
            "category": "web",
            "save_path": str(tmp_path),
            "raw_title": "True Love in Disguise 2026 S01E06 2160p WEB-DL HDR-ADWeb",
            "resolution": "2160p",
            "is_hdr": 1,
            "is_hfr": 0,
            "quality_tier": 4,
            "quality_score": 4100,
            "per_episode_gb": 3.4,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )

    c.rss_items_repo.upsert_items(
        feed["id"],
        "FeedOne",
        [
            {
                "guid_key": "gk_e56_hfr",
                "raw_title": "[电视剧]True Love in Disguise 2026 S01E05-S01E06 2160p WEB-DL 60Fps HDR10 H265-UBWEB[隐瞒之事 第05-06集][7.20 GB]",
                "download_url": "https://example.invalid/e56_hfr.torrent",
                "enclosure_bytes": int(7.2 * 1024**3),
                "tmdb_id": 9101,
                "tmdb_kind": "tv",
            }
        ],
    )

    qb_torrents = [
        SimpleNamespace(
            hash="hash_old_e5",
            name="True Love in Disguise 2026 S01E05 2160p WEB-DL HDR-ADWeb",
            category="web",
            save_path=str(tmp_path),
            state="stoppedDL",
            progress=0.0,
            size=int(3.3 * 1024**3),
        ),
        SimpleNamespace(
            hash="hash_old_e6",
            name="True Love in Disguise 2026 S01E06 2160p WEB-DL HDR-ADWeb",
            category="web",
            save_path=str(tmp_path),
            state="stoppedDL",
            progress=0.0,
            size=int(3.4 * 1024**3),
        ),
    ]
    c.qb_pool.list_torrents = MagicMock(return_value=qb_torrents)
    c.qb_pool.add_torrent = MagicMock(return_value="hash_new_e56_hfr")
    c.qb_pool.delete_torrent = MagicMock()
    c.wall_service.planner.same_site_push_delay = 0.0

    grouped, _ = c.wall_service._collect_media_groups()
    res = c.wall_service.planner.run_auto_download(grouped=grouped)
    assert res["upgraded"] == 1
    deleted_hashes = {call.args[1] for call in c.qb_pool.delete_torrent.call_args_list}
    assert deleted_hashes == {"hash_old_e5", "hash_old_e6"}
    assert c.downloads_repo.get(int(rec_e5["id"]))["status"] == "cleaned"
    assert c.downloads_repo.get(int(rec_e6["id"]))["status"] == "cleaned"

    # Also verify complete pack covering missing ep (E01) + lower-spec paused ep (E02) cleans E02
    c.catalog_repo.upsert(
        {
            "tmdb_id": 9102,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "合集洗版测试",
            "original_title": "Pack Wash Test",
            "year": 2026,
            "number_of_seasons": 1,
            "aired_episodes": [{"season": 1, "episode": e} for e in range(1, 5)],
            "aliases": ["合集洗版测试", "Pack Wash Test"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 9102,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "合集洗版测试",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "sdr_fallback": True,
            "status": "active",
        }
    )
    rec_pack_e2 = c.downloads_repo.create(
        {
            "tmdb_id": 9102,
            "tmdb_kind": "tv",
            "title": "合集洗版测试",
            "season": 1,
            "episodes": [2],
            "spec_key": "1080p:SDR",
            "match_level": 1,
            "torrent_hash": "hash_pack_old_e2",
            "qb_client": "main-qb",
            "category": "web",
            "save_path": str(tmp_path),
            "raw_title": "Pack Wash Test 2026 S01E02 1080p WEB-DL-ADWeb",
            "resolution": "1080p",
            "is_hdr": 0,
            "is_hfr": 0,
            "quality_tier": 1,
            "quality_score": 1100,
            "per_episode_gb": 1.0,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    c.rss_items_repo.upsert_items(
        feed["id"],
        "FeedOne",
        [
            {
                "guid_key": "gk_pack_9102",
                "raw_title": "[电视剧]Pack Wash Test 2026 S01 Complete 2160p WEB-DL HDR10 H265-UBWEB[合集洗版测试 全4集][16.0 GB]",
                "download_url": "https://example.invalid/pack_9102.torrent",
                "enclosure_bytes": 16 * 1024**3,
                "tmdb_id": 9102,
                "tmdb_kind": "tv",
            }
        ],
    )
    c.qb_pool.list_torrents = MagicMock(
        return_value=[
            SimpleNamespace(
                hash="hash_pack_old_e2",
                name="Pack Wash Test 2026 S01E02 1080p WEB-DL-ADWeb",
                category="web",
                save_path=str(tmp_path),
                state="stoppedDL",
                progress=0.0,
                size=1024**3,
            )
        ]
    )
    c.qb_pool.add_torrent = MagicMock(return_value="hash_new_pack_9102")
    c.qb_pool.delete_torrent = MagicMock()
    grouped2, _ = c.wall_service._collect_media_groups()
    c.wall_service.planner.run_auto_download(grouped=grouped2, only_tmdb=(9102, "tv"))
    c.qb_pool.delete_torrent.assert_called_once()
    assert c.qb_pool.delete_torrent.call_args.args[1] == "hash_pack_old_e2"
    assert c.downloads_repo.get(int(rec_pack_e2["id"]))["status"] == "cleaned"


def test_renamer_concurrent_pre_download_and_watcher_no_duplicate_failures(tmp_path: Path) -> None:
    """Concurrent rename_torrent_pre_download and watch_new_torrents must serialize via RLock with 0 failures."""
    app = create_app(db_path=tmp_path / "renamer_lock.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "main-qb", "category": "web", "save_path": "/downloads/web", "add_paused": True}],
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 9201,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "请再好好活一次",
            "original_title": "Renewed Life",
            "year": 2026,
            "number_of_seasons": 1,
            "aliases": ["请再好好活一次", "Renewed Life"],
        }
    )

    t_hash = "ab" * 20
    files_state = [
        SimpleNamespace(
            name="Renewed.Life.S01.2026.2160p.WEB-DL/Renewed.Life.S01E12.2026.2160p.WEB-DL.mkv",
            index=0,
            priority=1,
            size=1024,
        )
    ]
    state_lock = threading.Lock()
    entered_rename = threading.Event()
    release_rename = threading.Event()

    def _list_torrents(_cfg: dict[str, Any]) -> list[Any]:
        return [
            SimpleNamespace(
                hash=t_hash,
                name="Renewed.Life.S01.2026.2160p.WEB-DL",
                category="web",
                save_path="/downloads/web",
                state="stoppedDL",
                progress=0.0,
            )
        ]

    def _list_files(_cfg: dict[str, Any], _h: str) -> list[Any]:
        with state_lock:
            return [SimpleNamespace(name=f.name, index=f.index, priority=f.priority, size=f.size) for f in files_state]

    def _rename_file(_cfg: dict[str, Any], _h: str, old_p: str, new_p: str) -> None:
        entered_rename.set()
        release_rename.wait(timeout=3.0)
        with state_lock:
            for f in files_state:
                if f.name == old_p:
                    f.name = new_p
                    return
        raise RuntimeError(f"文件不存在：{old_p}")

    def _rename_folder(_cfg: dict[str, Any], _h: str, old_p: str, new_p: str) -> None:
        with state_lock:
            for f in files_state:
                if f.name.startswith(old_p + "/"):
                    f.name = new_p + f.name[len(old_p) :]

    c.qb_pool.list_torrents = _list_torrents  # type: ignore[method-assign]
    c.qb_pool.list_torrent_files = _list_files  # type: ignore[method-assign]
    c.qb_pool.rename_file = _rename_file  # type: ignore[method-assign]
    c.qb_pool.rename_folder = _rename_folder  # type: ignore[method-assign]

    qb_cfg = c.qb_repo.get_client("main-qb")
    t_obj = _list_torrents(qb_cfg)[0]
    results: dict[str, dict[str, Any]] = {}

    def _run_pre() -> None:
        results["pre"] = c.renamer_service.rename_torrent_pre_download(qb_cfg, t_obj, known_tmdb_id=9201, dry_run=False)

    def _run_watch() -> None:
        entered_rename.wait(timeout=2.0)
        results["watch"] = c.renamer_service.watch_new_torrents()

    th1 = threading.Thread(target=_run_pre)
    th2 = threading.Thread(target=_run_watch)
    th1.start()
    th2.start()
    time.sleep(0.1)
    release_rename.set()
    th1.join(timeout=5.0)
    th2.join(timeout=5.0)

    assert results["pre"]["failed"] == 0
    assert results["pre"]["executed"] == 2
    assert results["watch"].get("skipped_busy") is True
    assert t_hash in c.renamer_service._verified_clean_hashes
    # Subsequent watcher run skips already-verified hash and logs 0 failures
    res_next = c.renamer_service.watch_new_torrents()
    assert res_next == {"dry_run": False, "matched": 0, "executed": 0, "failed": 0}
    hist = c.renamer_repo.list_history(limit=20)
    assert all(h["status"] == "renamed" for h in hist)


def test_expired_jwt_rss_item_skipped_before_ranking_and_falls_back_to_live_mirror(tmp_path: Path) -> None:
    """Expired JWT item must not shadow a live lower-ranked mirror and must be evicted cleanly."""
    app = create_app(db_path=tmp_path / "jwt_skip.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": True, "renamer_dry_run": True})
    c.settings_repo.set("download_target", {"min_free_disk_gb": 0})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "main-qb", "category": "web", "save_path": str(tmp_path), "add_paused": True}],
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 9301,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "回退测试剧",
            "original_title": "Fallback Show",
            "year": 2026,
            "number_of_seasons": 1,
            "aliases": ["回退测试剧", "Fallback Show"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 9301,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "回退测试剧",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "sdr_fallback": True,
            "status": "active",
        }
    )
    feed = c.feeds_repo.create(name="ubits", url="https://ubits.club/rss.php", interval_seconds=600, use_proxy=False, for_chase=True)
    expired_url = f"https://ubits.club/download.php?id=1&downhash=1|{_make_jwt(int(time.time()) - 3600)}"
    live_url = "https://hhanclub.net/download.php?id=2"
    assert is_url_jwt_expired(expired_url) is True
    assert is_url_jwt_expired(live_url) is False

    c.rss_items_repo.upsert_items(
        feed["id"],
        "ubits",
        [
            {
                "guid_key": "gk_expired_hfr",
                "raw_title": "[剧集]Fallback Show S01E01 2026 2160p WEB-DL 60Fps HDR10-UBWEB[回退测试剧 第01集][5.00 GB]",
                "download_url": expired_url,
                "enclosure_bytes": 5 * 1024**3,
                "tmdb_id": 9301,
                "tmdb_kind": "tv",
            },
            {
                "guid_key": "gk_live_hdr",
                "raw_title": "[剧集]Fallback Show S01E01 2026 2160p WEB-DL HDR-HHWEB[回退测试剧 第01集][3.50 GB]",
                "download_url": live_url,
                "enclosure_bytes": int(3.5 * 1024**3),
                "tmdb_id": 9301,
                "tmdb_kind": "tv",
            },
        ],
    )

    pushed_urls: list[str] = []

    def _fake_add(_cfg: dict[str, Any], *, urls: str = "", **_kw: Any) -> str:
        pushed_urls.append(urls)
        return "hash_live_hdr"

    c.qb_pool.list_torrents = MagicMock(return_value=[])
    c.qb_pool.add_torrent = _fake_add  # type: ignore[method-assign]
    c.wall_service.planner.same_site_push_delay = 0.0

    grouped, _ = c.wall_service._collect_media_groups()
    res = c.wall_service.planner.run_auto_download(grouped=grouped)
    assert res["pushed"] == 1
    assert res["errors"] == []
    assert pushed_urls == [live_url]
    assert c.rss_items_repo.get("gk_expired_hfr") is None
    assert c.rss_items_repo.get("gk_live_hdr") is not None

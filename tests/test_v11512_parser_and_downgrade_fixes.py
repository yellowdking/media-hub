"""Regression tests for v1.15.12 anime 第N期 parser, anti-downgrade, and redundant paused ep cleanup."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.domain.parser import parse_torrent_title
from app.domain.target_scope import save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def test_parser_anime_di_n_qi_is_season_not_episode_while_variety_preserved() -> None:
    p_pack = parse_torrent_title(
        "[动漫(Animations)]Tougen Anki Nikko Kegon no Taki-hen 2026 S02 Complete 1080p LINETV WEB-DL H264 AAC-UBWEB"
        "[2026年10月新番 | 桃源暗鬼 第2期/桃源暗鬼 第二季 | 全12集][9.06 GB]",
        site_name="ubits",
        enclosure_bytes=int(9.06 * 1024**3),
    )
    assert p_pack.season == 2
    assert p_pack.episodes == []
    assert p_pack.is_complete_pack is True
    assert p_pack.pack_episode_count == 12

    p_anime_ep = parse_torrent_title(
        "[动漫]Some Anime 2026 1080p WEB-DL H264 AAC-TeamA[某动画 第2期 | 第05集][0.80 GB]",
    )
    assert p_anime_ep.season == 2
    assert p_anime_ep.episodes == [5]
    assert p_anime_ep.is_complete_pack is False

    p_anime_s_only = parse_torrent_title(
        "[动漫]Some Anime 2026 1080p WEB-DL H264 AAC-TeamA[某动画 第2期][0.80 GB]",
    )
    assert p_anime_s_only.season == 2
    assert p_anime_s_only.episodes == []

    p_var = parse_torrent_title(
        "[综艺]Some Variety 2026 1080p WEB-DL H264 AAC-TeamA[某综艺 第05期][1.20 GB]",
    )
    assert p_var.media_type == "variety"
    assert p_var.episodes == [5]
    assert p_var.is_complete_pack is False


def test_evaluate_episode_action_prevents_downgrade_when_qb_older_than_dl_rec() -> None:
    sub = {
        "status": "active",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": False,
        "sdr_fallback": True,
        "allow_dv": False,
    }
    qb_sdr_pack = {
        "tier": 2,
        "score": 2100,
        "per_episode_gb": 0.351,
        "match_level": 1,
        "is_hfr": False,
        "source": "WEB-DL",
        "label": "2160p SDR",
        "progress": 1.0,
        "client_name": "local-qb1",
    }
    dl_hdr_hfr = {
        "quality_tier": 5,
        "quality_score": 5250,
        "per_episode_gb": 0.837,
        "match_level": 2,
        "is_hfr": True,
        "source": "WEB-DL",
        "resolution": "2160p",
        "raw_title": "The Big Case 2026 S01E01 2160p WEB-DL 60Fps HDRVivid H265-UBWEB",
    }

    # Candidate 2160p HDR (tier=4, non-HFR) beats qb_sdr_pack (tier=2), but MUST NOT downgrade dl_hdr_hfr (tier=5, HFR)
    act_downgrade, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=4,
        cand_score=4061,
        cand_gb=1.247,
        cand_res="2160p",
        cand_label="2160p HDR",
        qb_entry=qb_sdr_pack,
        in_emby=False,
        emby_ep=None,
        dl_rec=dl_hdr_hfr,
        sub=sub,
        cand_is_hfr=False,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_downgrade == "in_qb"

    # Candidate that beats BOTH qb_entry AND dl_rec still upgrades
    act_real_upg, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=6,
        cand_score=6500,
        cand_gb=8.0,
        cand_res="2160p",
        cand_label="2160p BluRay HDR",
        qb_entry=qb_sdr_pack,
        in_emby=False,
        emby_ep=None,
        dl_rec=dl_hdr_hfr,
        sub=sub,
        cand_is_hfr=False,
        cand_source="BluRay",
        cand_is_hdr=True,
    )
    assert act_real_upg == "upgrade"


def test_multi_ep_pack_cleans_same_spec_paused_zero_but_preserves_downloading(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "multi_redundant.db", start_scheduler=False)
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
            "tmdb_id": 9401,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "古乐风华录",
            "original_title": "The Melody of Love",
            "year": 2026,
            "number_of_seasons": 1,
            "aliases": ["古乐风华录", "The Melody of Love"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 9401,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "古乐风华录",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "sdr_fallback": True,
            "status": "active",
        }
    )
    feed = c.feeds_repo.create(name="FeedOne", url="https://example.invalid/rss.xml", interval_seconds=600, use_proxy=False, for_chase=True)

    rec_e35_paused = c.downloads_repo.create(
        {
            "tmdb_id": 9401,
            "tmdb_kind": "tv",
            "title": "古乐风华录",
            "season": 1,
            "episodes": [35],
            "spec_key": "2160p:HDR:60FPS",
            "match_level": 2,
            "torrent_hash": "hash_e35_paused",
            "qb_client": "main-qb",
            "category": "web",
            "save_path": str(tmp_path),
            "raw_title": "The Melody of Love S01E35 2026 2160p TX WEB-DL H265 HDR 60FPS-ADWeb",
            "resolution": "2160p",
            "is_hdr": 1,
            "is_hfr": 1,
            "quality_tier": 5,
            "quality_score": 5250,
            "per_episode_gb": 2.474,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    rec_e36_dl = c.downloads_repo.create(
        {
            "tmdb_id": 9401,
            "tmdb_kind": "tv",
            "title": "古乐风华录",
            "season": 1,
            "episodes": [36],
            "spec_key": "2160p:HDR:60FPS",
            "match_level": 2,
            "torrent_hash": "hash_e36_dl",
            "qb_client": "main-qb",
            "category": "web",
            "save_path": str(tmp_path),
            "raw_title": "The Melody of Love S01E36 2026 2160p TX WEB-DL H265 HDR 60FPS-ADWeb",
            "resolution": "2160p",
            "is_hdr": 1,
            "is_hfr": 1,
            "quality_tier": 5,
            "quality_score": 5250,
            "per_episode_gb": 2.474,
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    c.rss_items_repo.upsert_items(
        feed["id"],
        "FeedOne",
        [
            {
                "guid_key": "gk_e35_40",
                "raw_title": "[电视剧]The Melody of Love S01 2026 2160p TX WEB-DL H.265 HDR HFR DDP5.1-HHWEB[古乐风华录 | 第35-40集][18.50 GB]",
                "download_url": "https://example.invalid/e35_40.torrent",
                "enclosure_bytes": int(18.5 * 1024**3),
                "tmdb_id": 9401,
                "tmdb_kind": "tv",
            }
        ],
    )
    c.qb_pool.list_torrents = MagicMock(
        return_value=[
            SimpleNamespace(
                hash="hash_e35_paused",
                name="The Melody of Love S01E35 2026 2160p TX WEB-DL H265 HDR 60FPS-ADWeb",
                category="web",
                save_path=str(tmp_path),
                state="stoppedDL",
                progress=0.0,
                size=int(2.474 * 1024**3),
            ),
            SimpleNamespace(
                hash="hash_e36_dl",
                name="The Melody of Love S01E36 2026 2160p TX WEB-DL H265 HDR 60FPS-ADWeb",
                category="web",
                save_path=str(tmp_path),
                state="downloading",
                progress=0.35,
                size=int(2.474 * 1024**3),
            ),
        ]
    )
    c.qb_pool.add_torrent = MagicMock(return_value="hash_new_e35_40")
    c.qb_pool.delete_torrent = MagicMock()
    c.qb_pool.pause_torrent = MagicMock()
    c.wall_service.planner.same_site_push_delay = 0.0

    grouped, _ = c.wall_service._collect_media_groups()
    res = c.wall_service.planner.run_auto_download(grouped=grouped)
    assert res["pushed"] == 1
    deleted_hashes = {call.args[1] for call in c.qb_pool.delete_torrent.call_args_list}
    assert deleted_hashes == {"hash_e35_paused"}
    c.qb_pool.pause_torrent.assert_not_called()
    assert c.downloads_repo.get(int(rec_e35_paused["id"]))["status"] == "cleaned"
    assert c.downloads_repo.get(int(rec_e36_dl["id"]))["status"] == "pushed"
    assert c.downloads_repo.get(int(rec_e36_dl["id"]))["cleanup_status"] == "none"

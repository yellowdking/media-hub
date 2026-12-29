"""Regression tests for instant active-torrent renaming, qB add webhook, and multi-source offset safety."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.domain.episode_mapping import map_episode_with_offset_rules, matches_offset_pattern
from app.domain.models import RenameRuleConfig
from app.domain.renamer_logic import plan_qb_torrent_renames
from app.domain.target_scope import save_chase_targets
from app.main import create_app


def test_instant_rename_for_downloading_torrent_and_on_torrent_added_hook(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "instant.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090", "u", "p")
    save_chase_targets(
        c.settings_repo,
        [{"qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "media_types": []}],
    )
    c.settings_repo.set(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
    )
    c.settings_repo.patch("tmdb_rename", {"tag_style": "hyphen_append", "scan_dirs": ["/downloads/web"]})
    c.catalog_repo.upsert(
        {
            "tmdb_id": 106449,
            "tmdb_kind": "tv",
            "category": "donghua",
            "title": "凡人修仙传",
            "original_title": "A Record of a Mortal's Journey to Immortality",
            "year": 2020,
            "aliases": ["凡人修仙传", "A Mortal's Journey", "A Mortal s Journey"],
        }
    )
    c.tmdb_resolver.refresh_indexes()

    t_hash = "71dd60c0fcf4d01a72b1af2c5e1292c602a63461"
    raw_dir = "凡人修仙传.A.Mortal.s.Journey.S05.2026.1080p.LINETV.WEB-DL.H264.AAC-TeamWebB"
    raw_file = f"{raw_dir}/凡人修仙传.A.Mortal.s.Journey.S05E28.2026.1080p.LINETV.WEB-DL.H264.AAC-TeamWebB.mkv"
    state = {"dir": raw_dir, "file": raw_file}

    # Manually added unpaused torrent is actively 'downloading' (< 1.0)
    tor = SimpleNamespace(hash=t_hash, name=raw_dir, category="web", save_path="/downloads/web", state="downloading", progress=0.15)
    c.qb_pool.list_torrents = MagicMock(return_value=[tor])
    c.qb_pool.list_torrent_files = MagicMock(side_effect=lambda _cfg, _h: [SimpleNamespace(name=state["file"])])

    def _rename_file(_cfg, _h, old_p, new_p):
        assert old_p == state["file"]
        state["file"] = new_p

    def _rename_folder(_cfg, _h, old_d, new_d):
        assert state["file"].startswith(old_d + "/")
        state["file"] = new_d + state["file"][len(old_d) :]
        state["dir"] = new_d

    c.qb_pool.rename_file = MagicMock(side_effect=_rename_file)
    c.qb_pool.rename_folder = MagicMock(side_effect=_rename_folder)

    # First webhook call immediately tags -[tmdb=106449] on downloading torrent
    with TestClient(app) as client:
        r = client.post(f"/api/downloader/on-torrent-added?hash={t_hash}")
        assert r.status_code == 200
        assert r.json()["executed"] == 2
        assert "-[tmdb=106449]" in state["file"]
        assert "S05E28" in state["file"]

        # Steady-state watcher skips list_torrent_files for already-verified hash (0 extra RPCs)
        c.qb_pool.list_torrent_files.reset_mock()
        w_idle = c.renamer_service.watch_new_torrents()
        assert w_idle["executed"] == 0
        c.qb_pool.list_torrent_files.assert_not_called()

        # Creating an offset rule immediately invalidates cache & runs watch_new_torrents -> instant S05E28 -> S01E204
        rn_res = client.post(
            "/api/downloader/rename-rules",
            json={
                "name": "凡人修仙传 LINETV",
                "scan_dir": "/downloads/web",
                "match_pattern": "凡人修仙传.A.Mortal.s.Journey LINETV",
                "mode": "offset",
                "source_code": "S05E01",
                "target_code": "S01E177",
                "source_year": "2026",
                "target_year": "2020",
            },
        )
        assert rn_res.status_code == 200
        assert "S01E204.2020." in state["file"]
        assert "-[tmdb=106449]" in state["file"]


def test_multi_source_offset_safety_and_platform_qualifier() -> None:
    assert matches_offset_pattern("凡人修仙传 LINETV", "凡人修仙传.A.Mortal.s.Journey.S01E28.LINETV.mkv") is True
    assert matches_offset_pattern("凡人修仙传 LINETV", "凡人修仙传.A.Mortal.s.Journey.S01E28.Bilibili.mkv") is False

    # Case 1: S05 -> S01 offset rule never touches already-correct S01E204 source
    s5_rule = RenameRuleConfig(
        id=1,
        name="凡人S05",
        scan_dir="/downloads/web",
        match_pattern="凡人修仙传.A.Mortal.s.Journey",
        source_season=5,
        target_season=1,
        episode_offset=176,
        episode_pad_width=3,
        source_year="2026",
        target_year="2020",
        tmdb_id=106449,
    )
    ok_file = "凡人修仙传.A.Mortal.s.Journey.S01.2020/凡人修仙传.A.Mortal.s.Journey.S01E204.2026.WEB-DL.mkv"
    ops_s1 = plan_qb_torrent_renames([ok_file], offset_rules=[s5_rule], tmdb_id=None)
    assert ops_s1 == []

    # Case 2: Same-season multi-source (S01 -> S01 +176) scoped by LINETV qualifier & max_source_ep
    rules = [
        {
            "name": "凡人LINETV",
            "enabled": True,
            "mode": "offset",
            "match_pattern": "凡人修仙传 LINETV",
            "tmdb_id": 106449,
            "source_season": 1,
            "target_season": 1,
            "episode_offset": 176,
            "max_source_ep": 52,
        }
    ]
    # LINETV S01E28 (ep <= 52, has LINETV) offsets -> S01E204
    assert map_episode_with_offset_rules(["凡人修仙传.S01E28.LINETV.mkv"], 1, 28, rules, tmdb_id=106449) == (1, 204)
    # Bilibili S01E28 or S01E204 (even with matching tmdb_id=106449!) must NOT be touched
    assert map_episode_with_offset_rules(["凡人修仙传.S01E28.Bilibili.mkv"], 1, 28, rules, tmdb_id=106449) == (1, 28)
    assert map_episode_with_offset_rules(["凡人修仙传.S01E204.LINETV.mkv"], 1, 204, rules, tmdb_id=106449) == (1, 204)


def test_on_torrent_added_loopback_auth_guard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_PASSWORD", "secret_pw_123")
    app = create_app(db_path=tmp_path / "auth_hook.db", start_scheduler=False)
    with TestClient(app) as client:
        # Direct local call (client.host == 'testclient', no X-Forwarded-For) succeeds without login
        r_local = client.post("/api/downloader/on-torrent-added?hash=invalid_short")
        assert r_local.status_code == 200

        # Remote forwarded request must still be rejected with 401
        r_remote = client.post(
            "/api/downloader/on-torrent-added?hash=invalid_short",
            headers={"X-Forwarded-For": "203.0.113.9"},
        )
        assert r_remote.status_code == 401

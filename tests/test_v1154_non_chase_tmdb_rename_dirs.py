"""Tests for multi-directory TMDB auto-numbering across non-chase directories and raw disc guards."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.domain.renamer_logic import plan_qb_torrent_renames, plan_tmdb_tag_renames
from app.domain.target_scope import save_chase_targets
from app.main import create_app


class _FakeTmdbMovieTvClient:
    """Stub TMDB client verifying bare movie fallback and non-chase cooldown behavior."""

    def __init__(self) -> None:
        self.tv_queries: list[str] = []
        self.movie_queries: list[str] = []

    def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        self.tv_queries.append(query)
        return []

    def search_movie(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        self.movie_queries.append(query)
        if "Matrix" in query or "黑客帝国" in query:
            return [
                {
                    "id": 603,
                    "title": "黑客帝国",
                    "original_title": "The Matrix",
                    "release_date": "1999-03-31",
                    "popularity": 100.0,
                }
            ]
        if "Inception" in query or "盗梦空间" in query:
            return [
                {
                    "id": 27205,
                    "title": "盗梦空间",
                    "original_title": "Inception",
                    "release_date": "2010-07-16",
                    "popularity": 90.0,
                }
            ]
        return []

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return {}

    def get_movie_details(self, tmdb_id: int) -> dict[str, Any]:
        if tmdb_id == 603:
            return {"id": 603, "title": "黑客帝国", "original_title": "The Matrix", "release_date": "1999-03-31"}
        if tmdb_id == 27205:
            return {"id": 27205, "title": "盗梦空间", "original_title": "Inception", "release_date": "2010-07-16"}
        return {}


def test_raw_disc_structures_and_iso_tagging() -> None:
    bdmv_files = [
        "The.Matrix.1999.2160p.BluRay/BDMV/index.bdmv",
        "The.Matrix.1999.2160p.BluRay/BDMV/STREAM/00000.m2ts",
        "The.Matrix.1999.2160p.BluRay/CERTIFICATE/id.bdmv",
    ]
    qb_ops = plan_qb_torrent_renames(bdmv_files, tmdb_id=603, tag_style="hyphen_append")
    assert qb_ops == [
        ("The.Matrix.1999.2160p.BluRay", "The.Matrix.1999.2160p.BluRay-[tmdb=603]", True),
    ]

    dvd_ops = plan_qb_torrent_renames(
        ["The.Matrix.1999.DVD/VIDEO_TS/VIDEO_TS.IFO", "The.Matrix.1999.DVD/VIDEO_TS/VTS_01_1.VOB"],
        tmdb_id=603,
        tag_style="hyphen_append",
    )
    assert dvd_ops == [("The.Matrix.1999.DVD", "The.Matrix.1999.DVD-[tmdb=603]", True)]

    iso_ops = plan_qb_torrent_renames(["The.Matrix.1999.2160p.BluRay.iso"], tmdb_id=603, tag_style="hyphen_append")
    assert iso_ops == [("The.Matrix.1999.2160p.BluRay.iso", "The.Matrix.1999.2160p.BluRay-[tmdb=603].iso", False)]

    disk_ops = plan_tmdb_tag_renames(
        "/8t/remux_a/The.Matrix.1999.2160p.BluRay",
        603,
        [
            "/8t/remux_a/The.Matrix.1999.2160p.BluRay/BDMV/STREAM/00000.m2ts",
            "/8t/remux_a/The.Matrix.1999.2160p.BluRay/The.Matrix.1999.mkv",
        ],
        is_folder=True,
        tag_style="hyphen_append",
    )
    old_rels = [Path(o).name for o, _, _ in disk_ops]
    assert "00000.m2ts" not in old_rels
    assert "The.Matrix.1999.mkv" in old_rels
    assert "The.Matrix.1999.2160p.BluRay" in old_rels


def test_non_chase_scan_dirs_rename_without_holding_and_cooldown_prevents_hammering(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "nc.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.qb_repo.upsert_rule(
        {"client_name": "qb-primary", "category": "remux_a", "delay_start_hours": 0, "seed_mode": "none", "enabled": 1}
    )
    c.settings_repo.patch(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False},
    )
    c.settings_repo.set("tmdb", {"api_key": "fake_key"})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web"}],
    )
    # Opt ONLY /8t/remux_a into TMDB auto-numbering; /8t/other_b is NOT opted in
    c.settings_repo.patch("tmdb_rename", {"enabled": True, "scan_dirs": ["/8t/remux_a"], "tag_style": "hyphen_append"})

    fake_tmdb = _FakeTmdbMovieTvClient()
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: fake_tmdb)

    # Seed RSS rule history for Inception (torrent name lacks [电影] tag, RSS history carries it)
    feed = c.feeds_repo.create(
        name="SiteA",
        url="https://example.com/rss_a.xml",
        interval_seconds=600,
        for_chase=False,
    )
    rule = c.rss_rules_repo.create(
        {
            "name": "remux_a",
            "feed_ids": [feed["id"]],
            "qb_client": "qb-primary",
            "category": "remux_a",
            "save_path": "/8t/remux_a",
        }
    )
    h_bare = "a" * 40
    h_done = "b" * 40
    h_concert = "c" * 40
    h_ignored_dir = "d" * 40
    c.rss_rules_repo.upsert_history(
        rule_id=rule["id"],
        feed_id=feed["id"],
        guid_key="g-inc",
        torrent_hash=h_done,
        raw_title="[电影(Movie)]Inception 2010 2160p UHD BluRay REMUX[盗梦空间]",
        enclosure_bytes=30 * 1024**3,
        qb_client="qb-primary",
        category="remux_a",
        save_path="/8t/remux_a",
        status="pushed",
    )

    torrents = [
        SimpleNamespace(
            hash=h_bare,
            name="The.Matrix.1999.2160p.BluRay.x265-SiteGroup",
            category="remux_a",
            save_path="/8T/remux_a",  # alias /8T must match /8t/remux_a
            state="stoppedDL",
            progress=0.0,
            added_on=1,
            size=20 * 1024**3,
            amount_left=20 * 1024**3,
        ),
        SimpleNamespace(
            hash=h_done,
            name="Inception.2010.2160p.BluRay.REMUX",
            category="remux_a",
            save_path="/mnt/8t/remux_a",  # alias /mnt/8t must match /8t/remux_a
            state="stoppedUP",
            progress=1.0,
            added_on=1,
            size=30 * 1024**3,
            amount_left=0,
        ),
        SimpleNamespace(
            hash=h_concert,
            name="Live.Concert.Tour.2024.1080p.BluRay",
            category="remux_a",
            save_path="/8t/remux_a",
            state="stoppedDL",
            progress=0.0,
            added_on=1,
            size=10 * 1024**3,
            amount_left=10 * 1024**3,
        ),
        SimpleNamespace(
            hash=h_ignored_dir,
            name="The.Matrix.1999.OTHER",
            category="other_b",
            save_path="/8t/other_b",
            state="stoppedDL",
            progress=0.0,
            added_on=1,
            size=10 * 1024**3,
            amount_left=10 * 1024**3,
        ),
    ]
    files_by_hash = {
        h_bare: [
            SimpleNamespace(name="The.Matrix.1999.2160p.BluRay.x265-SiteGroup/The.Matrix.1999.mkv"),
            SimpleNamespace(name="The.Matrix.1999.2160p.BluRay.x265-SiteGroup/BDMV/STREAM/00000.m2ts"),
        ],
        h_done: [SimpleNamespace(name="Inception.2010.2160p.BluRay.REMUX.mkv")],
        h_concert: [SimpleNamespace(name="Live.Concert.Tour.2024.1080p.BluRay.mkv")],
        h_ignored_dir: [SimpleNamespace(name="The.Matrix.1999.OTHER.mkv")],
    }
    renamed_files: list[tuple[str, str, str]] = []
    renamed_folders: list[tuple[str, str, str]] = []
    resumed: list[str] = []

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda _cfg: torrents)
    monkeypatch.setattr(c.qb_pool, "list_torrent_files", lambda _cfg, h: files_by_hash.get(h, []))
    monkeypatch.setattr(c.qb_pool, "list_torrent_trackers", lambda _cfg, _h: [])
    monkeypatch.setattr(
        c.qb_pool,
        "rename_file",
        lambda _cfg, h, old_p, new_p: renamed_files.append((h, old_p, new_p)),
    )
    monkeypatch.setattr(
        c.qb_pool,
        "rename_folder",
        lambda _cfg, h, old_p, new_p: renamed_folders.append((h, old_p, new_p)),
    )
    monkeypatch.setattr(c.qb_pool, "resume_torrent", lambda _cfg, h: resumed.append(h))

    # Preview includes paused & completed non-chase items in /8t/remux_a, excludes /8t/other_b & BDMV internal files
    pre = c.renamer_service.preview_qb_pre_download()
    pre_olds = [x["old_path"] for x in pre]
    assert "The.Matrix.1999.2160p.BluRay.x265-SiteGroup/The.Matrix.1999.mkv" in pre_olds
    assert "The.Matrix.1999.2160p.BluRay.x265-SiteGroup" in pre_olds
    assert "Inception.2010.2160p.BluRay.REMUX.mkv" in pre_olds
    assert not any("00000.m2ts" in p or "OTHER" in p for p in pre_olds)

    # watch_new_torrents renames opted-in non-chase torrents and skips non-opted-in /8t/other_b
    w1 = c.renamer_service.watch_new_torrents()
    assert w1["executed"] == 3
    assert (h_bare, "The.Matrix.1999.2160p.BluRay.x265-SiteGroup", "The.Matrix.1999.2160p.BluRay.x265-SiteGroup-[tmdb=603]") in renamed_folders
    assert (h_done, "Inception.2010.2160p.BluRay.REMUX.mkv", "Inception.2010.2160p.BluRay.REMUX-[tmdb=27205].mkv") in renamed_files
    assert all(x[0] != h_ignored_dir for x in renamed_files)

    # Second 3s tick must NOT re-query TMDB for unidentified concert torrent (300s cooldown)
    calls_after_w1 = len(fake_tmdb.tv_queries) + len(fake_tmdb.movie_queries)
    c.renamer_service.watch_new_torrents()
    calls_after_w2 = len(fake_tmdb.tv_queries) + len(fake_tmdb.movie_queries)
    assert calls_after_w2 == calls_after_w1

    # QbManagerService starts unidentifiable non-chase torrent normally (NEVER creates pending identification hold)
    qb_res = c.qb_manager_service.run_cycle()
    assert qb_res["clients"]["qb-primary"]["held"] == 0
    assert c.pending_ident_repo.list(status="pending") == []
    assert h_concert in resumed

    # Manual add hook rename_torrent_by_hash also works for opted-in /8t/remux_a
    c.renamer_service.invalidate_cache()
    renamed_files.clear()
    renamed_folders.clear()
    hook_res = c.renamer_service.rename_torrent_by_hash(h_bare)
    assert hook_res["executed"] >= 1


def test_tmdb_rename_api_candidate_dirs_and_dedup(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api_tr.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.qb_repo.upsert_rule(
        {"client_name": "qb-primary", "category": "remux_a", "delay_start_hours": 0, "seed_mode": "none", "enabled": 1}
    )
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web"}],
    )
    c.rss_rules_repo.create(
        {
            "name": "rule_a",
            "qb_client": "qb-primary",
            "category": "remux_a",
            "save_path": "/8t/remux_a",
        }
    )

    with TestClient(app) as client:
        cfg = client.get("/api/downloader/tmdb-rename").json()
        assert "/downloads/web" in cfg["candidate_dirs"]
        assert "/8t/remux_a" in cfg["candidate_dirs"]

        upd = client.put(
            "/api/downloader/tmdb-rename",
            json={
                "enabled": True,
                "scan_dirs": ["/downloads/web/", "/8t/remux_a", "/mnt/8t/remux_a"],
                "tag_style": "hyphen_append",
                "rename_folder": True,
                "rename_files": True,
                "use_qb_api_first": True,
                "block_unidentified_start": True,
            },
        )
        assert upd.status_code == 200
        # /mnt/8t/remux_a is canonical-deduplicated against /8t/remux_a
        assert upd.json()["scan_dirs"] == ["/downloads/web", "/8t/remux_a"]

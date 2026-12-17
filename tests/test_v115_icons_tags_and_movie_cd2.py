"""Regression tests for RSS icon caching/reuse, qB mh-add tag cleanup & /8t isolation, and movie CD2 cleanup."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.clients.qbittorrent import QbClientPool
from app.main import create_app


def test_rss_icon_versioning_same_origin_reuse_and_delete_cleanup(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "test.db", start_scheduler=False)
    c = app.state.container
    ico_bytes = b"\x00\x00\x01\x00ICON_SITE_A"
    calls: list[str] = []

    def _fake_fetch(url: str, icons_dir: Path, feed_id: int, proxy: str | None = None) -> str:
        calls.append(url)
        icons_dir.mkdir(parents=True, exist_ok=True)
        out = icons_dir / f"feed_{feed_id}.ico"
        out.write_bytes(ico_bytes)
        return str(out)

    monkeypatch.setattr(c.rss_client, "fetch_site_favicon", _fake_fetch)

    with TestClient(app) as client:
        r1 = client.post(
            "/api/rss/feeds",
            json={"name": "site-a-chase", "url": "https://tracker-a.example/torrentrss.php?rsskey=111", "for_chase": True},
        )
        assert r1.status_code == 200
        f1 = r1.json()
        assert f1["has_icon"] is True
        assert f1["icon_ver"]
        assert len(calls) == 1

        # Second feed on same site_origin must reuse first feed's cached .ico without a second HTTP crawl
        r2 = client.post(
            "/api/rss/feeds",
            json={"name": "site-a-rule", "url": "https://tracker-a.example/torrentrss.php?cat=21&rsskey=111", "for_chase": False},
        )
        assert r2.status_code == 200
        f2 = r2.json()
        assert f2["has_icon"] is True
        assert len(calls) == 1
        assert (c.wall_service.rss_ingest.icons_dir / f"feed_{f2['id']}.ico").read_bytes() == ico_bytes

        # Icon endpoint returns Cache-Control: no-cache + ETag and 304 on If-None-Match
        ir = client.get(f"/api/rss/feeds/{f2['id']}/icon")
        assert ir.status_code == 200
        assert ir.headers.get("cache-control") == "no-cache"
        expected_etag = f'"{hashlib.md5(ico_bytes).hexdigest()[:16]}"'
        assert ir.headers.get("etag") == expected_etag
        assert ir.content == ico_bytes

        ir304 = client.get(f"/api/rss/feeds/{f2['id']}/icon", headers={"If-None-Match": expected_etag})
        assert ir304.status_code == 304

        # Deleting feed removes its icon file from disk
        dr = client.delete(f"/api/rss/feeds/{f2['id']}")
        assert dr.status_code == 200
        assert not (c.wall_service.rss_ingest.icons_dir / f"feed_{f2['id']}.ico").exists()


def test_qb_add_torrent_deletes_global_corr_tag_and_isolates_8t_incomplete(tmp_path: Path) -> None:
    pool = QbClientPool()
    fake_client = MagicMock()
    added_calls: list[dict] = []

    def _fake_add(**kwargs):
        added_calls.append(dict(kwargs))
        return "Ok."

    fake_client.torrents_add.side_effect = _fake_add
    fake_client.torrents_info.return_value = [
        SimpleNamespace(hash="abc123def456", tags="")
    ]

    cfg = {"name": "qb-primary", "host": "http://127.0.0.1:29090", "username": "u", "password": "p"}
    pool._clients["qb-primary"] = ((cfg["host"], "u", "p"), fake_client)

    # 8TB path passes use_download_path=True, download_path="/8t/incomplete" and deletes corr_tag globally
    h1 = pool.add_torrent(
        cfg,
        urls="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        category="cat_a",
        save_path="/8t/cat_a",
        fetch_url=False,
        poll_attempts=1,
    )
    assert h1 == ""
    assert len(added_calls) == 1
    assert added_calls[0]["use_download_path"] is True
    assert added_calls[0]["download_path"] == "/8t/incomplete"
    fake_client.torrents_delete_tags.assert_called_once()
    deleted_tags_1 = fake_client.torrents_delete_tags.call_args.kwargs["tags"]
    assert len(deleted_tags_1) == 1 and deleted_tags_1[0].startswith("mh-add-")

    # SSD /downloads/web path does NOT override download_path
    fake_client.torrents_delete_tags.reset_mock()
    added_calls.clear()
    pool.add_torrent(
        cfg,
        urls="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        category="web",
        save_path="/downloads/web",
        fetch_url=False,
        poll_attempts=1,
    )
    assert "use_download_path" not in added_calls[0]
    assert "download_path" not in added_calls[0]
    fake_client.torrents_delete_tags.assert_called_once()


def test_qb_manager_sweeps_stale_mh_add_tags(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "test.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090", "u", "p")
    c.settings_repo.set(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
    )

    c.qb_pool.list_torrents = MagicMock(
        return_value=[SimpleNamespace(hash="h1", name="Show", category="web", state="stoppedUP", progress=1.0, tags="mh-add-keepme, custom")]
    )
    c.qb_pool.list_tags = MagicMock(return_value=["mh-add-keepme", "mh-add-orphan1", "mh-add-orphan2", "user-tag"])
    c.qb_pool.delete_tags = MagicMock()

    rep = c.qb_manager_service.run_cycle()
    assert rep["clients"]["qb-primary"]["cleaned_tags"] == 2
    c.qb_pool.delete_tags.assert_called_once()
    deleted = c.qb_pool.delete_tags.call_args.args[1]
    assert set(deleted) == {"mh-add-orphan1", "mh-add-orphan2"}


def test_cd2_cleanup_verifies_organized_movie_via_emby_and_exact_size(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "test.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090", "u", "p")
    c.settings_repo.set(
        "mode",
        {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": False, "cd2_cleanup_dry_run": False},
    )
    c.settings_repo.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "path_mappings": [],
            "cleanup_targets": [{"client_name": "qb-primary", "category": "cat_b"}],
            "require_seeding_stopped": True,
            "min_completed_minutes": 1,
            "delete_files": True,
        },
    )

    movie_size = 93240629005
    bad_size = 64763117877
    t_match = SimpleNamespace(
        hash="h_ep",
        name="The English Patient 1996 USA CC V2 Repack BluRay Remux UHD DoVi HDR10 2160p DTS-HDMA5.1-GroupR",
        category="cat_b",
        save_path="/8t/send",
        state="stoppedUP",
        progress=1.0,
        completion_on=100,
    )
    t_mismatch = SimpleNamespace(
        hash="h_bad",
        name="Fall 2 Deadpoint 2026 USA V2 BluRay Remux UHD DoVi HDR10 2160p DTS-HDMA5.1-GroupR",
        category="cat_b",
        save_path="/8t/send",
        state="stoppedUP",
        progress=1.0,
        completion_on=100,
    )

    c.qb_pool.list_torrents = MagicMock(return_value=[t_match, t_mismatch])
    c.qb_pool.list_torrent_files = MagicMock(
        side_effect=lambda _cfg, h: (
            [SimpleNamespace(name="The English Patient 1996/The English Patient 1996.mkv", size=movie_size, priority=1)]
            if h == "h_ep"
            else [SimpleNamespace(name="Fall 2 Deadpoint 2026/Fall 2.mkv", size=bad_size, priority=1)]
        )
    )
    c.qb_pool.delete_torrent = MagicMock()

    class _FakeEmby:
        def list_series(self):
            return []

        def search_movies(self, query: str = "", *, tmdb_id: int | None = None, limit: int = 25):
            ql = query.lower()
            if "english patient" in ql:
                return [
                    {
                        "Name": "英国病人",
                        "OriginalTitle": "The English Patient",
                        "ProductionYear": 1996,
                        "ProviderIds": {"Tmdb": "409"},
                        "Path": "/media/embymedia/BluRaymovie/Y-英国病人 (1996) [tmdb=409]/英国病人 (1996) - 2160p - BluRay - REMUX - DTS-HD - [tmdb=409].strm",
                    }
                ]
            if "fall 2" in ql:
                return [
                    {
                        "Name": "坠落2：死点",
                        "OriginalTitle": "Fall 2: Deadpoint",
                        "ProductionYear": 2026,
                        "ProviderIds": {"Tmdb": "1101412"},
                        "Path": "/media/embymedia/BluRaymovie/Z-坠落2：死点 (2026) [tmdb=1101412]/坠落2：死点 (2026) - 2160p - BluRay - REMUX - DTS-HD - [tmdb=1101412].strm",
                    }
                ]
            return []

    class _FakeCd2:
        def list_backups(self, raise_on_error: bool = False):
            return [{"source_path": "/8T/send", "dest_path": "/cloud_drive/本地上传", "status": 1}]

        def list_upload_tasks(self, raise_on_error: bool = False):
            return []

        def discover_cloud_folders(self):
            return {
                "cloud_roots": ["/cloud_drive"],
                "cloud_dirs": ["/cloud_drive/embymedia", "/cloud_drive/本地上传"],
            }

        def verify_file_uploaded(self, cloud_path: str, expected_size: int, dir_cache=None):
            return {"verified": False, "cloud_path": cloud_path, "cloud_size": 0, "expected_size": expected_size, "reason": "网盘未找到该文件"}

        def find_file_by_path(self, cloud_path: str):
            if cloud_path == "/cloud_drive/embymedia/BluRaymovie/Y-英国病人 (1996) [tmdb=409]/英国病人 (1996) - 2160p - BluRay - REMUX - DTS-HD - [tmdb=409].mkv":
                return {"is_dir": False, "size": movie_size}
            if cloud_path == "/cloud_drive/embymedia/BluRaymovie/Z-坠落2：死点 (2026) [tmdb=1101412]/坠落2：死点 (2026) - 2160p - BluRay - REMUX - DTS-HD - [tmdb=1101412].mkv":
                return {"is_dir": False, "size": 12345}  # size mismatch must NOT delete!
            return None

        def list_sub_files(self, cdir: str, force_refresh: bool = False):
            return []

    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _FakeEmby())
    monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: _FakeCd2())

    res = c.cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=False)
    assert res["checked"] == 2
    assert res["verified"] == 1
    assert res["deleted"] == 1
    c.qb_pool.delete_torrent.assert_called_once()
    assert c.qb_pool.delete_torrent.call_args.args[1] == "h_ep"


def test_cross_channel_dedup_between_chase_and_rss_rules(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "dedup.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("qb-primary", "http://127.0.0.1:29090", "u", "p")
    c.settings_repo.patch("mode", {"auto_download_dry_run": False})

    feed = c.feeds_repo.create(name="SiteA", url="https://tracker-a.example/rss", for_chase=True)
    c.feeds_repo.record_fetch(int(feed["id"]), status="ok", item_count=0)

    r1 = c.rss_rules_repo.create(
        {
            "name": "RuleOne",
            "enabled": True,
            "feed_ids": [int(feed["id"])],
            "must_contain": "",
            "qb_client": "qb-primary",
            "category": "enc",
            "save_path": "/8t/enc",
            "skip_existing": False,
        }
    )
    r2 = c.rss_rules_repo.create(
        {
            "name": "RuleTwo",
            "enabled": True,
            "feed_ids": [int(feed["id"])],
            "must_contain": "",
            "qb_client": "qb-primary",
            "category": "enc2",
            "save_path": "/8t/enc2",
            "skip_existing": False,
        }
    )

    # Direction 1: chase already pushed TitleA -> RssRuleService marks skipped_dup without pushing to qB
    chase_title = "Show.One.S01E01.2026.2160p.WEB-DL.HDR-GroupA"
    c.downloads_repo.create(
        {
            "tmdb_id": 50001,
            "tmdb_kind": "tv",
            "title": "Show One",
            "season": 1,
            "episodes": [1],
            "spec_key": "2160p:HDR",
            "torrent_hash": "hash_chase_1",
            "qb_client": "qb-primary",
            "category": "web",
            "save_path": "/downloads/web",
            "raw_title": chase_title,
            "status": "pushed",
        }
    )

    rule_only_title = "Show.Two.S01E01.2026.1080p.WEB-DL-GroupB"
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "SiteA",
        [
            {
                "guid_key": "gk_shared_chase",
                "raw_title": chase_title,
                "download_url": "https://tracker-a.example/dl/1",
                "enclosure_bytes": 4 * 1024**3,
            },
            {
                "guid_key": "gk_rule_first",
                "raw_title": rule_only_title,
                "download_url": "https://tracker-a.example/dl/2",
                "enclosure_bytes": 2 * 1024**3,
            },
        ],
    )

    pushed_urls: list[str] = []
    c.qb_pool.list_torrents = MagicMock(return_value=[])
    c.qb_pool.get_free_space_bytes = MagicMock(return_value=1000 * 1024**3)
    c.qb_pool.add_torrent = MagicMock(side_effect=lambda _cfg, **kw: pushed_urls.append(kw["urls"]) or f"h_{len(pushed_urls)}")
    c.rss_rule_service.same_site_push_delay = 0.0

    rep = c.rss_rule_service.run_rules()
    # TitleA skipped as dup across chase; TitleB pushed once by RuleOne and skipped_dup by RuleTwo
    assert rep["pushed"] == 1
    assert pushed_urls == ["https://tracker-a.example/dl/2"]
    h_r1 = c.rss_rules_repo.get_history_by_guids(int(r1["id"]), ["gk_shared_chase", "gk_rule_first"])
    h_r2 = c.rss_rules_repo.get_history_by_guids(int(r2["id"]), ["gk_rule_first"])
    assert h_r1["gk_shared_chase"]["status"] == "skipped_dup"
    assert h_r1["gk_rule_first"]["status"] == "pushed"
    assert h_r2["gk_rule_first"]["status"] == "skipped_dup"

    # Direction 2: AutoDownloadPlanner recognizes TitleB pushed via RSS rule
    assert c.wall_service.planner._has_already_pushed(rule_only_title, guid_key="gk_rule_first", include_dry_run=False) is True
    assert c.wall_service.planner._has_already_pushed("Unpushed.Show.S01E01", guid_key="gk_none", include_dry_run=False) is False

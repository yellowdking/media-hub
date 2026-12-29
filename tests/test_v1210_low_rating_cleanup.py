"""Tests for v1.21.0 low-rating show alerts and linked CloudDrive2/qBittorrent cleanup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.clients.clouddrive2 import CloudDrive2Client, CloudDrive2Error, _encode_bool, _encode_str
from app.container import build_container
from app.db.connection import Database
from app.main import create_app
from app.services.cd2_cleanup_service import is_safe_media_delete_path, normalize_media_library_dir


def test_is_safe_media_delete_path_redlines() -> None:
    root = "/115open/embymedia"

    ok, norm = is_safe_media_delete_path(
        "/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]",
        root,
        346567,
    )
    assert ok is True
    assert norm == "/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]"

    ok_no_tag, norm_no_tag = is_safe_media_delete_path(
        "/115open/embymedia/cnshow/帝心难藏 (2026)",
        root,
        346567,
        expected_emby_basename="帝心难藏 (2026)",
    )
    assert ok_no_tag is True
    assert norm_no_tag == "/115open/embymedia/cnshow/帝心难藏 (2026)"

    # Block root, media_library_dir itself, and top-level library folder
    assert is_safe_media_delete_path("/", root, 346567)[0] is False
    assert is_safe_media_delete_path("/115open/embymedia", root, 346567)[0] is False
    assert is_safe_media_delete_path("/115open/embymedia/cnshow", root, 346567)[0] is False

    # Block path traversal and mismatched root
    assert is_safe_media_delete_path("/115open/embymedia/cnshow/../../other [tmdb=346567]", root, 346567)[0] is False
    assert is_safe_media_delete_path("/115open/other/cnshow/Show [tmdb=346567]", root, 346567)[0] is False

    # Block single-segment root
    assert is_safe_media_delete_path("/115open/cnshow/Show [tmdb=346567]", "/115open", 346567)[0] is False

    # Block TMDB ID mismatch
    ok_mis, reason = is_safe_media_delete_path(
        "/115open/embymedia/cnshow/Show [tmdb=999999]",
        root,
        346567,
    )
    assert ok_mis is False
    assert "不一致" in reason

    # Block missing tag when basename does not match expected Emby basename
    assert is_safe_media_delete_path("/115open/embymedia/cnshow/RandomDir", root, 346567)[0] is False
    assert normalize_media_library_dir(" /115open/embymedia/ ") == "/115open/embymedia"
    assert normalize_media_library_dir("/115open/../etc") == ""


def test_cd2_client_delete_file_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    client = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")

    with pytest.raises(CloudDrive2Error):
        client.delete_file("/")

    calls: list[tuple[str, bytes]] = []

    def fake_call_ok(method: str, payload: bytes = b"") -> list[bytes]:
        calls.append((method, payload))
        return [_encode_bool(1, True)]

    monkeypatch.setattr(client, "_call", fake_call_ok)
    ok, msg = client.delete_file("/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]")
    assert ok is True
    assert calls[0][0] == "DeleteFile"
    assert b"/115open/embymedia/cnshow/" in calls[0][1]

    def fake_call_fail(method: str, payload: bytes = b"") -> list[bytes]:
        return [_encode_bool(1, False) + _encode_str(2, "permission denied")]

    monkeypatch.setattr(client, "_call", fake_call_fail)
    ok2, msg2 = client.delete_file("/115open/embymedia/cnshow/Show [tmdb=1]")
    assert ok2 is False
    assert "permission denied" in msg2

    def fake_call_not_found(method: str, payload: bytes = b"") -> list[bytes]:
        raise CloudDrive2Error("not found", grpc_status=5)

    monkeypatch.setattr(client, "_call", fake_call_not_found)
    ok3, msg3 = client.delete_file("/115open/embymedia/cnshow/Show [tmdb=1]")
    assert ok3 is True
    assert "不存在" in msg3


def test_resolve_media_cloud_path_and_low_rating_detection(tmp_path: Path) -> None:
    db = Database(tmp_path / "hub.db")
    c = build_container(db, data_dir=tmp_path)
    c.settings_repo.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "media_library_dir": "/115open/embymedia",
            "low_rating_enabled": True,
            "low_rating_delete_qb": True,
        },
    )
    c.emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "emby-346567",
                "tmdb_id": 346567,
                "title": "帝心难藏",
                "original_title": "Di Xin Nan Cang",
                "year": 2026,
                "library_name": "国产剧",
                "library_code": "cnshow",
                "category": "tv",
                "status": "Continuing",
                "path": "/media/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]",
                "episode_count": 4,
            }
        ],
        [],
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 346567,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "帝心难藏",
            "year": 2026,
            "status": "Returning Series",
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 346567,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "帝心难藏",
            "target_spec_key": "2160p:HDR",
            "status": "active",
            "source": "auto_hotlist",
        }
    )

    sid, epath, cpath = c.cd2_cleanup_service.resolve_media_cloud_path(346567)
    assert sid == "emby-346567"
    assert epath == "/media/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]"
    assert cpath == "/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]"

    class FakeDouban:
        def __init__(self) -> None:
            self.search_calls = 0

        def search_tv_rating(self, title: str, *, year: int | None = None) -> dict[str, Any] | None:
            self.search_calls += 1
            return {"douban_id": "36999999", "title": title, "year": year, "rating": 4.8, "rating_count": 1200}

        def fetch_tv_detail(self, douban_id: str) -> dict[str, Any] | None:
            return {"douban_id": douban_id, "title": "帝心难藏", "rating": 4.8, "rating_count": 1200}

    fake_db = FakeDouban()
    c.hotlist_service._injected_douban = fake_db
    c.hotlist_service.request_delay = 0.0

    # Channel 1: snapshot detection (0 HTTP)
    res1 = c.hotlist_service.check_low_rating_subscriptions(
        douban_snapshot=[{"douban_id": "36999999", "title": "帝心难藏", "rating": 4.6, "rating_count": 500}],
        force=False,
    )
    assert res1["flagged"] == 1
    assert fake_db.search_calls == 0

    alerts = c.wall_service.list_low_rating_alerts()
    assert len(alerts) == 1
    assert alerts[0]["tmdb_id"] == 346567
    assert alerts[0]["douban_rating"] == 4.6
    assert alerts[0]["cloud_path"] == "/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]"

    # If user marks kept, subsequent scans never re-flag
    c.wall_service.keep_low_rating_alert(alerts[0]["id"])
    assert c.wall_service.list_low_rating_alerts() == []
    res2 = c.hotlist_service.check_low_rating_subscriptions(
        douban_snapshot=[{"douban_id": "36999999", "title": "帝心难藏", "rating": 4.1, "rating_count": 800}],
        force=True,
    )
    assert res2["flagged"] == 0
    assert c.wall_service.list_low_rating_alerts() == []

    # Channel 2: search_tv_rating fallback for another show
    c.catalog_repo.upsert(
        {"tmdb_id": 400001, "tmdb_kind": "tv", "category": "tv", "title": "烂片测试剧", "year": 2026, "status": "Returning Series"}
    )
    c.subs_repo.upsert(
        {"tmdb_id": 400001, "tmdb_kind": "tv", "category": "tv", "title": "烂片测试剧", "status": "active", "source": "auto_hotlist"}
    )
    res3 = c.hotlist_service.check_low_rating_subscriptions(douban_snapshot=[], force=True)
    assert res3["flagged"] == 1
    assert fake_db.search_calls == 1
    alerts3 = c.wall_service.list_low_rating_alerts()
    assert len(alerts3) == 1 and alerts3[0]["tmdb_id"] == 400001

    # Rating rises above threshold -> pending alert auto-cleared
    res4 = c.hotlist_service.check_low_rating_subscriptions(
        douban_snapshot=[{"douban_id": "36999999", "title": "烂片测试剧", "rating": 7.4, "rating_count": 3000}],
        force=True,
    )
    assert res4["flagged"] == 0
    assert c.wall_service.list_low_rating_alerts() == []


def test_low_rating_api_settings_and_drop_cleanup_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)

    with TestClient(app) as client:
        c = app.state.container

        # Reject invalid single-segment media_library_dir
        bad = client.put("/api/library/settings", json={"clouddrive2": {"media_library_dir": "/115open"}})
        assert bad.status_code == 400

        # Persist valid low-rating settings
        ok_resp = client.put(
            "/api/library/settings",
            json={
                "clouddrive2": {
                    "enabled": True,
                    "url": "http://127.0.0.1:19798",
                    "api_token": "secret_tok",
                    "low_rating_enabled": True,
                    "media_library_dir": "/115open/embymedia/",
                    "low_rating_min_score": 6.2,
                    "low_rating_delete_qb": True,
                }
            },
        )
        assert ok_resp.status_code == 200
        cd2_cfg = ok_resp.json()["clouddrive2"]
        assert cd2_cfg["media_library_dir"] == "/115open/embymedia"
        assert cd2_cfg["low_rating_min_score"] == 6.2
        assert cd2_cfg["low_rating_delete_qb"] is True

        # Seed subscription, Emby series, download record, qB client + chase target, and pending low-rating alert
        c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", enabled=True)
        c.settings_repo.set(
            "download_targets",
            {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web", "save_path": "/downloads/web"}]},
        )
        c.catalog_repo.upsert(
            {"tmdb_id": 346567, "tmdb_kind": "tv", "category": "tv", "title": "帝心难藏", "year": 2026}
        )
        c.subs_repo.upsert(
            {"tmdb_id": 346567, "tmdb_kind": "tv", "category": "tv", "title": "帝心难藏", "status": "active", "source": "auto_hotlist"}
        )
        c.emby_repo.replace_snapshot(
            [
                {
                    "emby_series_id": "sid-1",
                    "tmdb_id": 346567,
                    "title": "帝心难藏",
                    "library_code": "cnshow",
                    "category": "tv",
                    "status": "Continuing",
                    "path": "/media/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]",
                    "episode_count": 3,
                }
            ],
            [],
        )
        dl = c.downloads_repo.create(
            {
                "tmdb_id": 346567,
                "tmdb_kind": "tv",
                "title": "帝心难藏",
                "season": 1,
                "episodes": [1],
                "torrent_hash": "hash_low_1",
                "qb_client": "qb1",
                "category": "web",
                "raw_title": "Di.Xin.Nan.Cang.S01E01.1080p",
                "status": "pushed",
            }
        )
        alert = c.low_rating_alerts_repo.upsert_pending(
            {
                "tmdb_id": 346567,
                "tmdb_kind": "tv",
                "title": "帝心难藏",
                "douban_id": "36999999",
                "douban_rating": 4.9,
                "douban_rating_count": 900,
                "min_rating": 6.2,
                "emby_path": "/media/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]",
                "cloud_path": "/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]",
            }
        )
        assert alert is not None

        # Fake qB pool: 2 chase torrents matching show (1 by dl_rec, 1 by [tmdb=346567]) + 1 unrelated non-chase torrent
        deleted_qb_hashes: list[tuple[str, bool]] = []
        fake_torrents = [
            SimpleNamespace(hash="hash_low_1", name="Di.Xin.Nan.Cang.S01E01", category="web", save_path="/downloads/web"),
            SimpleNamespace(hash="hash_low_2", name="Di.Xin.Nan.Cang.S01E02-[tmdb=346567]", category="web", save_path="/downloads/web"),
            SimpleNamespace(hash="hash_other_cat", name="Di.Xin.Nan.Cang.S01E03-[tmdb=346567]", category="movies", save_path="/downloads/movies"),
        ]
        monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg: fake_torrents)
        monkeypatch.setattr(
            c.qb_pool,
            "delete_torrent",
            lambda cfg, h, delete_files=True: deleted_qb_hashes.append((h, bool(delete_files))),
        )

        # Fake CD2 client
        cd2_deleted_paths: list[str] = []

        class FakeCd2:
            def find_file_by_path(self, path: str) -> dict[str, Any] | None:
                return {"name": "D-帝心难藏 (2026) [tmdb=346567]", "full_path": path, "is_dir": True}

            def delete_file(self, path: str) -> tuple[bool, str]:
                cd2_deleted_paths.append(path)
                return True, "已删除"

        monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: FakeCd2())

        # GET /api/wall exposes low_rating_count and alerts
        wall_resp = client.get("/api/wall")
        assert wall_resp.status_code == 200
        wall_data = wall_resp.json()
        assert wall_data["low_rating_count"] == 1
        assert wall_data["low_rating_alerts"][0]["title"] == "帝心难藏"

        # POST /api/wall/low-rating/{id}/drop executes subscription ignore + qB cleanup + CD2 delete
        drop_resp = client.post(
            f"/api/wall/low-rating/{alert['id']}/drop",
            json={"delete_cloud": True},
        )
        assert drop_resp.status_code == 200
        drop_data = drop_resp.json()
        assert drop_data["ok"] is True
        assert drop_data["subscription_ignored"] is True
        assert drop_data["qb_deleted"] == 2
        assert drop_data["cloud_status"] == "deleted"
        assert cd2_deleted_paths == ["/115open/embymedia/cnshow/D-帝心难藏 (2026) [tmdb=346567]"]
        assert deleted_qb_hashes == [("hash_low_1", True), ("hash_low_2", True)]

        # Verify persistent DB state (clears Media Hub's local SQLite Emby mirror without touching Emby/.strm)
        sub_after = c.subs_repo.get(346567, "tv")
        assert sub_after is not None and sub_after["status"] == "ignored"
        dl_after = c.downloads_repo.get(int(dl["id"]))
        assert dl_after is not None and dl_after["cleanup_status"] == "cleaned"
        assert c.emby_repo.list_series() == []
        assert client.get("/api/wall").json()["low_rating_count"] == 0


def test_drop_only_never_deletes_qb_or_cloud_and_respects_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    with TestClient(app) as client:
        c = app.state.container
        c.settings_repo.patch(
            "clouddrive2",
            {
                "enabled": True,
                "url": "http://127.0.0.1:19798",
                "api_token": "tok",
                "media_library_dir": "/115open/embymedia",
                "low_rating_delete_qb": True,
            },
        )
        c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", enabled=True)
        c.settings_repo.set(
            "download_targets",
            {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web", "save_path": "/downloads/web"}]},
        )
        c.subs_repo.upsert(
            {"tmdb_id": 55501, "tmdb_kind": "tv", "category": "tv", "title": "仅弃剧测试", "status": "active"}
        )
        c.downloads_repo.create(
            {
                "tmdb_id": 55501,
                "tmdb_kind": "tv",
                "title": "仅弃剧测试",
                "season": 1,
                "episodes": [1],
                "torrent_hash": "hash_tv_55501",
                "qb_client": "qb1",
                "category": "web",
                "raw_title": "Drop.Only.S01E01.2160p",
                "status": "pushed",
            }
        )
        # Same TMDB ID but movie record (conflict!) + ambiguous tag-only torrent
        c.downloads_repo.create(
            {
                "tmdb_id": 55501,
                "tmdb_kind": "movie",
                "title": "同名同号电影",
                "season": 1,
                "episodes": [0],
                "torrent_hash": "hash_movie_55501",
                "qb_client": "qb1",
                "category": "web",
                "raw_title": "Same.Id.Movie.2026.2160p-[tmdb=55501]",
                "status": "pushed",
            }
        )
        alert = c.low_rating_alerts_repo.upsert_pending(
            {
                "tmdb_id": 55501,
                "tmdb_kind": "tv",
                "title": "仅弃剧测试",
                "douban_rating": 4.2,
                "cloud_path": "/115open/embymedia/cnshow/J-仅弃剧测试 (2026) [tmdb=55501]",
            }
        )
        assert alert is not None

        qb_deletes: list[tuple[str, bool]] = []
        cd2_deletes: list[str] = []
        fake_torrents = [
            SimpleNamespace(hash="hash_tv_55501", name="Drop.Only.S01E01.2160p", category="web", save_path="/downloads/web"),
            SimpleNamespace(
                hash="hash_movie_55501",
                name="Same.Id.Movie.2026.2160p-[tmdb=55501]",
                category="web",
                save_path="/downloads/web",
            ),
            SimpleNamespace(
                hash="hash_movie_tag_only",
                name="Another.Movie.2026.2160p.BluRay-[tmdb=55501]",
                category="web",
                save_path="/downloads/web",
            ),
        ]
        monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg: fake_torrents)
        monkeypatch.setattr(
            c.qb_pool,
            "delete_torrent",
            lambda cfg, h, delete_files=True: qb_deletes.append((h, bool(delete_files))),
        )

        class _FakeCd2:
            def find_file_by_path(self, path: str) -> dict[str, Any] | None:
                return {"name": "J-仅弃剧测试 (2026) [tmdb=55501]", "full_path": path, "is_dir": True}

            def delete_file(self, path: str) -> tuple[bool, str]:
                cd2_deletes.append(path)
                return True, "ok"

        monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: _FakeCd2())

        # Case 1: "Drop only" (delete_cloud=False without delete_qb) must NEVER touch qB or CD2
        r_only = client.post(f"/api/wall/low-rating/{alert['id']}/drop", json={"delete_cloud": False})
        assert r_only.status_code == 200
        assert r_only.json()["ok"] is True
        assert qb_deletes == []
        assert cd2_deletes == []
        assert c.subs_repo.get(55501, "tv")["status"] == "ignored"

        # Case 2: Explicit delete_qb=True with delete_qb_files=False skips movie conflict & movie tag
        res_clean = c.cd2_cleanup_service.delete_low_rating_media(
            55501,
            "tv",
            delete_cloud=False,
            delete_qb=True,
            delete_qb_files=False,
            subs_repo=c.subs_repo,
        )
        assert res_clean["ok"] is True
        assert qb_deletes == [("hash_tv_55501", False)]
        assert res_clean["qb_skipped"] >= 2


def test_low_rating_partial_failure_stays_visible_and_batch_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    app = create_app(start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "media_library_dir": "/115open/embymedia",
            "low_rating_delete_qb": True,
        },
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", enabled=True)
    c.settings_repo.set(
        "download_targets",
        {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web", "save_path": "/downloads/web"}]},
    )
    c.subs_repo.upsert({"tmdb_id": 66601, "tmdb_kind": "tv", "category": "tv", "title": "半失败剧", "status": "active"})
    c.downloads_repo.create(
        {
            "tmdb_id": 66601,
            "tmdb_kind": "tv",
            "title": "半失败剧",
            "season": 1,
            "episodes": [1],
            "torrent_hash": "hash_partial_1",
            "qb_client": "qb1",
            "category": "web",
            "raw_title": "Partial.Show.S01E01.2160p",
            "status": "pushed",
        }
    )
    alert = c.low_rating_alerts_repo.upsert_pending(
        {
            "tmdb_id": 66601,
            "tmdb_kind": "tv",
            "title": "半失败剧",
            "douban_rating": 4.0,
            "cloud_path": "/115open/embymedia/cnshow/B-半失败剧 (2026) [tmdb=66601]",
        }
    )
    assert alert is not None

    qb_calls: list[str] = []
    cd2_fail = [True]
    monkeypatch.setattr(
        c.qb_pool,
        "list_torrents",
        lambda cfg: [SimpleNamespace(hash="hash_partial_1", name="Partial.Show.S01E01", category="web", save_path="/downloads/web")],
    )
    monkeypatch.setattr(c.qb_pool, "delete_torrent", lambda cfg, h, delete_files=True: qb_calls.append(h))

    class _ToggleCd2:
        def find_file_by_path(self, path: str) -> dict[str, Any] | None:
            return {"name": "B-半失败剧 (2026) [tmdb=66601]", "full_path": path, "is_dir": True}

        def delete_file(self, path: str) -> tuple[bool, str]:
            if cd2_fail[0]:
                return False, "网盘临时超时"
            return True, "已删除"

    monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: _ToggleCd2())

    # First attempt: qB succeeds, CD2 fails -> alert MUST stay visible even though subscription is ignored
    r1 = c.wall_service.drop_low_rating_alert(alert["id"], delete_cloud=True, delete_qb=True)
    assert r1["ok"] is False
    assert qb_calls == ["hash_partial_1"]
    assert c.subs_repo.get(66601, "tv")["status"] == "ignored"
    visible = c.wall_service.list_low_rating_alerts()
    assert len(visible) == 1
    assert visible[0]["qb_cleanup_status"] == "done"
    assert visible[0]["cloud_cleanup_status"] == "failed"

    # Retry after CD2 recovers: must NOT repeat qB delete, and completes alert cleanly
    cd2_fail[0] = False
    r2 = c.wall_service.drop_low_rating_alert(alert["id"], delete_cloud=True, delete_qb=True)
    assert r2["ok"] is True
    assert qb_calls == ["hash_partial_1"]
    assert c.wall_service.list_low_rating_alerts() == []

    # Batch DB connection check: 20 alerts should not grow DB connections linearly
    for idx in range(20):
        tid = 70000 + idx
        c.subs_repo.upsert({"tmdb_id": tid, "tmdb_kind": "tv", "category": "tv", "title": f"批量剧{idx}", "status": "active"})
        c.low_rating_alerts_repo.upsert_pending(
            {"tmdb_id": tid, "tmdb_kind": "tv", "title": f"批量剧{idx}", "douban_rating": 4.5}
        )
    conn_count = [0]
    orig_connect = c.db.connect

    def _counting_connect():
        conn_count[0] += 1
        return orig_connect()

    monkeypatch.setattr(c.db, "connect", _counting_connect)
    batch_alerts = c.wall_service.list_low_rating_alerts()
    assert len(batch_alerts) == 20
    assert conn_count[0] <= 6

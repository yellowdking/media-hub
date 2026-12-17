"""Tests for v1.9.0 hardening: offset rename idempotency, optional auth, 422 redaction, 404/409 validation, warn scheduler, SVG escape, anime dash ep, and DB prune."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.clients.rss import build_fallback_svg_icon
from app.domain.parser import parse_torrent_title
from app.main import create_app
from app.services.scheduler import BackgroundScheduler
from app.settings import APP_VERSION


def test_offset_rename_idempotent_on_disk_and_qb_and_auto_pad(tmp_path: Path, monkeypatch) -> None:
    scan_dir = tmp_path / "dl"
    show_dir = scan_dir / "Show.S01"
    show_dir.mkdir(parents=True)
    f1 = show_dir / "Show.S01E01.2026.1080p.mkv"
    f2 = show_dir / "Show.S01E02.2026.1080p.mkv"
    f1.write_bytes(b"ep1")
    f2.write_bytes(b"ep2")

    app = create_app(db_path=tmp_path / "idemp.db", start_scheduler=False)
    with TestClient(app) as client:
        client.put("/api/library/mode", json={"renamer_dry_run": False})
        r = client.post(
            "/api/downloader/rename-rules",
            json={
                "name": "SameSeasonPlus12",
                "scan_dir": str(scan_dir),
                "match_pattern": "Show",
                "mode": "offset",
                "source_season": 1,
                "target_season": 1,
                "episode_offset": 12,
            },
        )
        assert r.status_code == 200
        assert r.json()["episode_pad_width"] == 0

        res1 = client.post("/api/downloader/rename-run").json()
        assert res1["executed"] == 2
        assert (show_dir / "Show.S01E13.2026.1080p.mkv").exists()
        assert (show_dir / "Show.S01E14.2026.1080p.mkv").exists()

        # Re-running same-season offset twice more MUST NOT re-shift E13 -> E25 -> E37
        res2 = client.post("/api/downloader/rename-run").json()
        res3 = client.post("/api/downloader/rename-run").json()
        assert res2["executed"] == 0 and res2["matched"] == 0
        assert res3["executed"] == 0 and res3["matched"] == 0
        assert (show_dir / "Show.S01E13.2026.1080p.mkv").exists()
        assert (show_dir / "Show.S01E14.2026.1080p.mkv").exists()

        # Also verify QB pre-download same-season offset runs only once
        c = app.state.container
        c.qb_repo.upsert_client("qb1", "http://127.0.0.1:8080", "u", "p")
        qb_files = ["Show.S01/Show.S01E05.mkv"]

        def _fake_list_files(_cfg, _h):
            return [SimpleNamespace(name=fn) for fn in qb_files]

        def _fake_rename_file(_cfg, _h, old_rel: str, new_rel: str):
            qb_files[0] = new_rel

        monkeypatch.setattr(c.qb_pool, "list_torrent_files", _fake_list_files)
        monkeypatch.setattr(c.qb_pool, "rename_file", _fake_rename_file)
        monkeypatch.setattr(c.qb_pool, "rename_folder", lambda *_a, **_kw: None)

        tor = SimpleNamespace(hash="abc123", name="Show S01E05", save_path=str(scan_dir), state="stoppedDL", progress=0.0)
        cfg = c.qb_repo.get_client("qb1")
        q1 = c.renamer_service.rename_torrent_pre_download(cfg, tor, dry_run=False)
        assert q1["executed"] == 1 and qb_files[0] == "Show.S01/Show.S01E17.mkv"
        q2 = c.renamer_service.rename_torrent_pre_download(cfg, tor, dry_run=False)
        assert q2["executed"] == 0 and qb_files[0] == "Show.S01/Show.S01E17.mkv"


def test_optional_auth_password_cookie_and_backup(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_PASSWORD", "secret_pw_19")
    app = create_app(db_path=tmp_path / "auth.db", start_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/api/library/health").json()["version"] == APP_VERSION
        st = client.get("/api/auth/status").json()
        assert st["auth_enabled"] is True and st["authenticated"] is False
        assert client.get("/api/library/overview").status_code == 401

        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"password": "secret_pw_19"}).status_code == 200
        assert client.get("/api/library/overview").status_code == 200

        bak = client.get("/api/library/backup/db")
        assert bak.status_code == 200
        assert bak.content.startswith(b"SQLite format 3\x00")

        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/library/overview").status_code == 401
        assert client.get("/api/library/overview", headers={"X-API-Key": "secret_pw_19"}).status_code == 200


def test_422_redacts_secrets_and_validation_404_409(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "val.db", start_scheduler=False)
    with TestClient(app) as client:
        # 422 must redact password/api_key fields
        r422 = client.post(
            "/api/downloader/clients",
            json={"host": "http://127.0.0.1:8080", "password": "plain_secret_password"},
        )
        assert r422.status_code == 422
        assert "plain_secret_password" not in r422.text

        # Empty feed name / invalid URL -> 400
        assert client.post("/api/rss/feeds", json={"name": "  ", "url": "https://a.com/rss"}).status_code == 400
        assert client.post("/api/rss/feeds", json={"name": "Site", "url": "not-a-url"}).status_code == 400

        # Invalid proxy / Emby URL -> 400
        assert client.put("/api/library/settings", json={"proxy": {"url": "::bad::"}}).status_code == 400
        assert client.put("/api/library/settings", json={"emby": {"url": "ftp://bad"}}).status_code == 400

        # Duplicate download target -> 409
        t_payload = {"qb_client": "QB1", "category": "tv", "save_path": "/downloads/tv", "media_types": ["tv"]}
        assert client.post("/api/downloader/targets", json=t_payload).status_code == 200
        assert client.post("/api/downloader/targets", json=t_payload).status_code == 409

        # Nonexistent DELETE -> 404
        assert client.delete("/api/rss/feeds/999").status_code == 404
        assert client.delete("/api/downloader/clients/Nope").status_code == 404
        assert client.delete("/api/downloader/targets/999").status_code == 404
        assert client.delete("/api/downloader/rules/999").status_code == 404
        assert client.delete("/api/downloader/rename-rules/999").status_code == 404
        assert client.delete("/api/downloader/tmdb-mappings/999").status_code == 404
        assert client.delete("/api/library/gaps/ignore/999").status_code == 404

        # Over-length parse-test -> 422
        assert client.post("/api/rss/parse-test", json={"raw_title": "A" * 2500}).status_code == 422


def test_subscribe_validates_tmdb_existence_and_qb_error_surfaces(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "sub_qb.db", start_scheduler=False)
    with TestClient(app) as client:
        # Unconfigured TMDB + empty title -> 400
        r_no_key = client.post("/api/wall/subscribe", json={"tmdb_id": 999999, "tmdb_kind": "tv", "run_now": False})
        assert r_no_key.status_code == 400

        # Configured TMDB returning 404/empty -> 404
        c = app.state.container
        c.settings_repo.set("tmdb", {"api_key": "fake_key", "language": "zh-CN"})
        monkeypatch.setattr(
            c.tmdb_resolver,
            "get_tmdb_client",
            lambda: SimpleNamespace(get_tv_details=lambda _tid: {}, get_movie_details=lambda _tid: {}),
        )
        r_missing = client.post(
            "/api/wall/subscribe",
            json={"tmdb_id": 999999, "tmdb_kind": "tv", "title": "Nope", "run_now": False},
        )
        assert r_missing.status_code == 404

        # /api/downloader/torrents connection failure updates client last_status="error"
        c.qb_repo.upsert_client("QBDown", "http://127.0.0.1:9999", "u", "p")
        monkeypatch.setattr(
            c.qb_pool,
            "list_torrents",
            lambda _cfg: (_ for _ in ()).throw(RuntimeError("Connection refused")),
        )
        assert client.get("/api/downloader/torrents").json() == []
        clients = client.get("/api/downloader/clients").json()
        qb_down = next(x for x in clients if x["name"] == "QBDown")
        assert qb_down["last_status"] == "error" and "Connection refused" in qb_down["last_error"]


def test_scheduler_partial_failure_marks_warn_and_redacts() -> None:
    sched = BackgroundScheduler()
    sched.register(
        "rss_poll",
        300,
        lambda: {"feeds_polled": 0, "errors": ["SiteA: https://pt.example.com/rss?passkey=SECRET123"]},
    )
    asyncio.run(sched.run_now("rss_poll"))
    snap = sched.status_snapshot()[0]
    assert snap["last_status"] == "warn"
    assert "SECRET123" not in snap["last_error"] and "passkey=***" in snap["last_error"]


def test_svg_escape_anime_dash_parser_and_rss_prune(tmp_path: Path) -> None:
    svg = build_fallback_svg_icon("<script>").decode("utf-8")
    assert ">&lt;<" in svg and "><script>" not in svg

    p_frieren = parse_torrent_title("[动漫] 葬送的芙莉莲 Sousou no Frieren - 12 [1080p]")
    assert p_frieren.media_type == "anime"
    assert p_frieren.season == 1
    assert p_frieren.episodes == [12]

    app = create_app(db_path=tmp_path / "prune.db", start_scheduler=False)
    c = app.state.container
    feed = c.feeds_repo.create(name="Site", url="https://example.com/rss")
    fid = int(feed["id"])
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat(timespec="seconds")
    c.rss_items_repo.upsert_items(
        fid,
        "Site",
        [{"guid_key": f"g_{i}", "raw_title": f"Show S01E{i:02d}", "enclosure_bytes": 1000} for i in range(1, 6)],
    )
    with sqlite3.connect(str(tmp_path / "prune.db")) as conn:
        conn.execute("UPDATE rss_items SET fetched_at = ? WHERE guid_key IN ('g_1', 'g_2')", (old_ts,))
        conn.commit()
    pruned = c.rss_items_repo.prune_old(days=30, keep_per_feed=3)
    assert pruned == 2
    remaining = {r["guid_key"] for r in c.rss_items_repo.list(limit=20)}
    assert remaining == {"g_3", "g_4", "g_5"}

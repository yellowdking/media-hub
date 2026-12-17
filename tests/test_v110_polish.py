"""Tests for v1.10.0 polish: login rate-limiting, HTTPS Secure cookie, search count consistency, status-summary, and card/spec metadata."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import APP_VERSION


def test_login_rate_limit_and_https_secure_cookie(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AUTH_PASSWORD", "pw_rate_limit")
    app = create_app(db_path=tmp_path / "rate.db", start_scheduler=False)
    with TestClient(app) as client:
        for _ in range(5):
            r = client.post("/api/auth/login", json={"password": "wrong"})
            assert r.status_code == 401
        r_blocked = client.post("/api/auth/login", json={"password": "pw_rate_limit"})
        assert r_blocked.status_code == 429

    # Different client IP via X-Forwarded-For over HTTPS gets Secure cookie
    with TestClient(app) as client2:
        r_ok = client2.post(
            "/api/auth/login",
            json={"password": "pw_rate_limit"},
            headers={"X-Forwarded-For": "10.0.0.9", "X-Forwarded-Proto": "https"},
        )
        assert r_ok.status_code == 200
        set_cookie = r_ok.headers.get("set-cookie", "")
        assert "mh_session=" in set_cookie
        assert "Secure" in set_cookie


def test_search_category_counts_consistent_and_card_spec_metadata(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "counts.db", start_scheduler=False)
    c = app.state.container
    feed = c.feeds_repo.create(name="Site", url="https://example.com/rss")
    c.catalog_repo.upsert(
        {
            "tmdb_id": 7701,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "Alpha Show",
            "original_title": "Alpha Show",
            "year": 2026,
            "aired_episodes": ["1", "2", "3", "4"],
        }
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 7702,
            "tmdb_kind": "tv",
            "category": "doc",
            "title": "Beta Doc",
            "original_title": "Beta Doc",
            "year": 2026,
        }
    )
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "Site",
        [
            {
                "guid_key": "gk1",
                "raw_title": "[剧集]Alpha Show S01E03 2026 2160p WEB-DL H265 HDR-TeamWebA",
                "enclosure_bytes": 4_000_000_000,
                "tmdb_id": 7701,
                "tmdb_kind": "tv",
            },
            {
                "guid_key": "gk2",
                "raw_title": "[纪录片]Beta Doc S01E05 2026 1080p WEB-DL-TeamWebB",
                "enclosure_bytes": 1_000_000_000,
                "tmdb_id": 7702,
                "tmdb_kind": "tv",
            },
        ],
    )

    with TestClient(app) as client:
        wall_all = client.get("/api/wall").json()
        assert wall_all["counts"]["all"] == 2

        wall_miss = client.get("/api/wall?search=NO_SUCH_TITLE_XYZ").json()
        assert wall_miss["counts"]["all"] == 0
        assert wall_miss["cards"] == []

        wall_hit = client.get("/api/wall?search=Alpha").json()
        assert wall_hit["counts"]["all"] == 1 and wall_hit["counts"]["tv"] == 1

        detail = client.get("/api/wall/media/tv/7701").json()
        assert detail["specs"][0]["latest_ep_code"] == "S01E03"

        # Subscribe & verify following search counts + progress_pct
        c.emby_repo.replace_snapshot(
            [{"emby_series_id": "es1", "tmdb_id": 7701, "title": "Alpha Show", "library_code": "cnshow", "episode_count": 2}],
            [],
        )
        c.subs_repo.upsert(
            {
                "tmdb_id": 7701,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "Alpha Show",
                "target_spec_key": "2160p:HDR",
                "status": "active",
            }
        )
        fol_miss = client.get("/api/wall/following?search=NO_SUCH_TITLE").json()
        assert fol_miss["counts"]["all"] == 0 and fol_miss["cards"] == []

        fol_hit = client.get("/api/wall/following?search=Alpha").json()
        assert fol_hit["counts"]["all"] == 1
        card = fol_hit["cards"][0]
        assert card["aired_ep_count"] == 4
        assert card["emby_ep_count"] == 2
        assert card["progress_pct"] == 50
        assert card["missing_ep_count"] == 2


def test_status_summary_aggregates_health_cleanly(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "stat.db", start_scheduler=False)
    c = app.state.container
    with TestClient(app) as client:
        s0 = client.get("/api/library/status-summary").json()
        assert s0["version"] == APP_VERSION
        assert s0["level"] == "warn"  # TMDB unconfigured

        c.settings_repo.set("tmdb", {"api_key": "k_ok", "language": "zh-CN"})
        s_ok = client.get("/api/library/status-summary").json()
        assert s_ok["level"] == "ok" and s_ok["issue_count"] == 0

        f = c.feeds_repo.create(name="F1", url="https://example.com/rss")
        c.feeds_repo.record_fetch(int(f["id"]), status="error", error="timeout", item_count=0)
        c.qb_repo.upsert_client("QB1", "http://127.0.0.1:8080")
        c.qb_repo.update_client_status("QB1", "error", "refused")
        s_err = client.get("/api/library/status-summary").json()
        assert s_err["level"] == "err" and s_err["issue_count"] >= 2

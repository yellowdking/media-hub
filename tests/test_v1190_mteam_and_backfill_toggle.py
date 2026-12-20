"""Tests for v1.19.0 M-Team API v2 search/download and independent per-feed backfill selection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.clients.mteam_search import (
    MTeamAuthError,
    is_mteam_dl_token_url,
    is_mteam_site,
    parse_mteam_search_payload,
    resolve_mteam_api_origin,
)
from app.clients.qbittorrent import download_torrent_bytes
from app.clients.rss import RssItem
from app.main import create_app


def test_mteam_domain_detection_and_api_origin() -> None:
    assert is_mteam_site("https://rss.m-team.cc/api/rss/fetch?uid=1") is True
    assert is_mteam_site("https://m-team.cc") is True
    assert is_mteam_site("https://kp.m-team.io/browse") is True
    assert is_mteam_site("https://audiences.me/torrentrss.php") is False

    assert resolve_mteam_api_origin("https://rss.m-team.cc/api/rss/fetch") == "https://api.m-team.cc"
    assert resolve_mteam_api_origin("https://m-team.cc") == "https://api.m-team.cc"
    assert resolve_mteam_api_origin("https://kp.m-team.io") == "https://api.m-team.io"
    assert resolve_mteam_api_origin("https://api.m-team.cc") == "https://api.m-team.cc"


def test_parse_mteam_search_payload_and_auth_errors() -> None:
    payload = {
        "code": "0",
        "message": "SUCCESS",
        "data": {
            "pageNumber": 1,
            "totalPages": 1,
            "data": [
                {
                    "id": "998877",
                    "name": "The.Ramparts.of.Ice.2026.S01E02.1080p.NF.WEB-DL.H264.AAC-MTWEB",
                    "smallDescr": "冰之城墙 第02集",
                    "category": "405",
                    "size": "950000000",
                    "createdDate": "2026-04-12 20:15:00",
                    "status": {"seeders": "34", "leechers": "2"},
                },
                {
                    "id": "998878",
                    "name": "The.Ramparts.of.Ice.2026.S01E03.1080p.NF.WEB-DL.H264.AAC-MTWEB",
                    "smallDescr": "",
                    "category": "405",
                    "size": "910000000",
                    "createdDate": 1775996100000,
                    "status": {"seeders": "0"},
                },
            ],
        },
    }
    items = parse_mteam_search_payload(payload, api_origin="https://api.m-team.cc", feed_id=9)
    assert len(items) == 2
    assert items[0].title == "The.Ramparts.of.Ice.2026.S01E02.1080p.NF.WEB-DL.H264.AAC-MTWEB[冰之城墙 第02集]"
    assert items[0].category == "动漫"
    assert items[0].seeders == 34
    assert items[0].enclosure_bytes == 950_000_000
    assert items[0].download_url == "https://api.m-team.cc/api/torrent/genDlToken?id=998877"
    assert is_mteam_dl_token_url(items[0].download_url) is True
    assert items[1].seeders == 0
    assert items[1].pub_date.startswith("2026-")

    with pytest.raises(MTeamAuthError):
        parse_mteam_search_payload({"code": "1001", "message": "Invalid API Key"}, api_origin="https://api.m-team.cc")


def test_download_torrent_bytes_resolves_mteam_gen_dl_token(monkeypatch: Any) -> None:
    # Minimal valid bencoded .torrent with an info dict
    fake_torrent = b"d4:infod4:name4:test12:piece lengthi16384e6:pieces20:12345678901234567890ee"
    seen_requests: list[tuple[str, str, dict[str, str]]] = []

    class _FakeClient:
        def __init__(self, **kw: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def post(self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> Any:
            seen_requests.append(("POST", f"{url}?id={(params or {}).get('id')}", dict(headers or {})))
            return httpx.Response(
                200,
                json={"code": "0", "data": "https://cdn.m-team.cc/dl/temp_token_abc/998877.torrent"},
                request=httpx.Request("POST", url),
            )

        def get(self, url: str, *, headers: dict[str, str] | None = None) -> Any:
            seen_requests.append(("GET", url, dict(headers or {})))
            return httpx.Response(200, content=fake_torrent, request=httpx.Request("GET", url))

    monkeypatch.setattr("app.clients.mteam_search.httpx.Client", _FakeClient)
    monkeypatch.setattr("app.clients.qbittorrent.httpx.Client", _FakeClient)

    data = download_torrent_bytes(
        "https://api.m-team.cc/api/torrent/genDlToken?id=998877",
        cookie="mt_secret_api_key_xyz",
    )
    assert data == fake_torrent
    assert seen_requests[0][0] == "POST"
    assert seen_requests[0][1] == "https://api.m-team.cc/api/torrent/genDlToken?id=998877"
    assert seen_requests[0][2]["x-api-key"] == "mt_secret_api_key_xyz"
    assert seen_requests[1][0] == "GET"
    assert seen_requests[1][1] == "https://cdn.m-team.cc/dl/temp_token_abc/998877.torrent"
    assert "Cookie" not in seen_requests[1][2]


def test_backfill_toggle_isolates_sites_and_mteam_backfill_only(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container
    client = TestClient(app)

    # ubits: chase=True, backfill=False (should NEVER be queried during backfill!)
    r_ub = client.post(
        "/api/rss/feeds",
        json={
            "name": "ubits",
            "url": "https://ubits.club/torrentrss.php?passkey=u1&rows=50&linktype=dl",
            "for_chase": True,
            "for_backfill": False,
        },
    )
    assert r_ub.status_code == 200
    assert r_ub.json()["for_chase"] is True
    assert r_ub.json()["for_backfill"] is False
    assert r_ub.json()["site_type"] == "nexusphp"

    # mteam: chase=False, backfill=True (ONLY used for backfill, never pollutes home wall!)
    r_mt = client.post(
        "/api/rss/feeds",
        json={
            "name": "mteam",
            "url": "https://rss.m-team.cc/api/rss/fetch?uid=1&sign=abc",
            "for_chase": False,
            "for_backfill": True,
            "site_cookie": "mt_api_key_12345",
        },
    )
    assert r_mt.status_code == 200
    mt_body = r_mt.json()
    assert mt_body["for_chase"] is False
    assert mt_body["for_backfill"] is True
    assert mt_body["site_type"] == "mteam"
    assert mt_body["has_cookie"] is True
    assert "site_cookie" not in mt_body
    mt_fid = int(mt_body["id"])

    # Seed catalog & active subscription for 冰之城墙
    c.catalog_repo.upsert(
        {
            "tmdb_id": 283428,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "冰之城墙",
            "original_title": "氷の城壁",
            "aliases": ["冰之城墙", "氷の城壁"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 283428,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "冰之城墙",
            "target_spec_key": "NF:1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "status": "active",
        }
    )
    c.tmdb_resolver.refresh_indexes()

    # Regular RSS item on mteam (for_chase=False) must NOT enter wall groups
    c.rss_items_repo.upsert_items(
        mt_fid,
        "mteam",
        [
            {
                "guid_key": "mt-untracked-rss",
                "raw_title": "Random.Untracked.Show.S01E01.2026.2160p.WEB-DL.HDR-MTWEB",
                "rss_category": "剧集",
                "pub_date": "",
                "download_url": "https://rss.m-team.cc/dl/1",
                "enclosure_bytes": 3_000_000_000,
                "tmdb_id": None,
                "tmdb_kind": "",
            }
        ],
    )
    groups_before, unrec_before = c.wall_service._collect_media_groups()
    assert groups_before == {}
    assert unrec_before == []

    # Backfill search: must ONLY call mteam_search, NEVER touch ubits (for_backfill=False)!
    rss_called: list[str] = []
    mt_called: list[str] = []

    def _fail_if_ubits(url: str, **kw: Any) -> list[RssItem]:
        rss_called.append(url)
        return []

    def _fake_mt_search(origin: str, kw: str, **kwargs: Any) -> list[RssItem]:
        mt_called.append(f"{origin}:{kw}")
        return [
            RssItem(
                guid_key="mt-backfill-e02",
                title="The.Ramparts.of.Ice.2026.S01E02.1080p.NF.WEB-DL.H264.AAC-MTWEB[冰之城墙 第02集]",
                category="动漫",
                pub_date="2026-04-12 20:15:00",
                download_url="https://api.m-team.cc/api/torrent/genDlToken?id=998877",
                enclosure_bytes=950_000_000,
                seeders=25,
            )
        ]

    monkeypatch.setattr(c.rss_client, "fetch_feed", _fail_if_ubits)
    monkeypatch.setattr(c.wall_service.rss_ingest.mteam_search, "search", _fake_mt_search)
    c.wall_service.rss_ingest._run_auto_download_cb = lambda **kw: {"pushed": 0}

    res = c.wall_service.search_missing_via_rss(283428, "冰之城墙", force=True)
    assert res["searched_feeds"] == 1
    assert res["fetched"] == 1
    assert rss_called == []
    assert len(mt_called) == 1

    # Now mteam's backfilled item for tracked subscription 283428 IS visible in _collect_media_groups
    groups_after, unrec_after = c.wall_service._collect_media_groups()
    assert (283428, "tv") in groups_after
    assert len(groups_after[(283428, "tv")]["items"]) == 1
    assert unrec_after == []

    # Test /test-search endpoint routes to M-Team client
    r_test = client.post(f"/api/rss/feeds/{mt_fid}/test-search", json={"keyword": "冰之城墙"})
    assert r_test.status_code == 200
    assert r_test.json()["count"] == 1
    assert r_test.json()["live_count"] == 1

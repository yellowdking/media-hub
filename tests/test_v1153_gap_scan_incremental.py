"""Tests for incremental missing-episode scan and auto-archiving completed shows."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.main import create_app


class _FakeTmdbGapClient:
    """Stub TMDB client recording get_tv_details call counts."""

    def __init__(self, shows: dict[int, dict[str, Any]]) -> None:
        self.shows = shows
        self.calls: list[int] = []

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        self.calls.append(int(tmdb_id))
        info = self.shows[int(tmdb_id)]
        return {
            "id": int(tmdb_id),
            "name": info["title"],
            "original_name": info["title"],
            "first_air_date": info.get("first_air_date", "2025-01-01"),
            "genres": [{"id": 18}],
            "status": info["status"],
            "number_of_seasons": max(info["seasons"].keys(), default=1),
            "seasons": [{"season_number": s} for s in sorted(info["seasons"])],
            "alternative_titles": {"results": []},
        }

    def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
        info = self.shows[int(tmdb_id)]
        return list(info["seasons"].get(int(season_number), []))


def _ep(s: int, e: int, air_date: str) -> dict[str, Any]:
    return {"season": s, "episode": e, "air_date": air_date}


def _tmdb_ep(e: int, air_date: str) -> dict[str, Any]:
    return {"episode_number": e, "air_date": air_date}


def _emby_show(sid: str, tid: int, title: str, *, status: str = "Continuing", ep_count: int = 0) -> dict[str, Any]:
    return {
        "emby_series_id": sid,
        "tmdb_id": tid,
        "title": title,
        "library_code": "cnshow",
        "library_name": "国语剧",
        "category": "tv",
        "status": status,
        "episode_count": ep_count,
    }


def _emby_eps(sid: str, pairs: list[tuple[int, int]]) -> list[dict[str, Any]]:
    return [{"emby_series_id": sid, "season": s, "episode": e, "resolution": "2160p"} for s, e in pairs]


def test_incremental_scan_archives_completed_and_scans_only_missing_and_new(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "gap.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake_key"})

    recent_day = (date.today() - timedelta(days=2)).isoformat()
    tmdb_data = {
        80001: {
            "title": "完结已全剧A",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2024-01-01"), _tmdb_ep(2, "2024-01-02"), _tmdb_ep(3, "2024-01-03")]},
        },
        80002: {
            "title": "完结缺集剧B",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2024-02-01"), _tmdb_ep(2, "2024-02-02"), _tmdb_ep(3, "2024-02-03")]},
        },
        80003: {
            "title": "连载已全剧C",
            "status": "Returning Series",
            "seasons": {1: [_tmdb_ep(1, recent_day), _tmdb_ep(2, recent_day)]},
        },
        80004: {
            "title": "连载缺集剧D",
            "status": "Returning Series",
            "seasons": {1: [_tmdb_ep(1, recent_day), _tmdb_ep(2, recent_day)]},
        },
        80005: {
            "title": "新增入库剧E",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2025-05-01"), _tmdb_ep(2, "2025-05-02")]},
        },
    }
    fake_tmdb = _FakeTmdbGapClient(tmdb_data)
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: fake_tmdb)

    series = [
        _emby_show("s1", 80001, "完结已全剧A", status="Ended", ep_count=3),
        _emby_show("s2", 80002, "完结缺集剧B", status="Ended", ep_count=2),
        _emby_show("s3", 80003, "连载已全剧C", status="Continuing", ep_count=2),
        _emby_show("s4", 80004, "连载缺集剧D", status="Continuing", ep_count=1),
    ]
    eps = [
        *_emby_eps("s1", [(1, 1), (1, 2), (1, 3)]),
        *_emby_eps("s2", [(1, 1), (1, 2)]),
        *_emby_eps("s3", [(1, 1), (1, 2)]),
        *_emby_eps("s4", [(1, 1)]),
    ]
    c.emby_repo.replace_snapshot(series, eps)

    # First scan: scans all 4 shows
    r1 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert r1["status"] == "ok"
    assert r1["synced"] == 4
    assert sorted(fake_tmdb.calls) == [80001, 80002, 80003, 80004]

    rec_map = c.gap_records_repo.get_all_map()
    assert rec_map[80001]["state"] == "completed"
    assert rec_map[80002]["state"] == "missing"
    assert rec_map[80003]["state"] == "ongoing"
    assert rec_map[80004]["state"] == "missing"

    # Add newly added show E to Emby and run second scan immediately:
    # A (completed) and C (ongoing fresh cache) must be skipped; B, D (missing) and E (new) must be scanned.
    fake_tmdb.calls.clear()
    series.append(_emby_show("s5", 80005, "新增入库剧E", status="Ended", ep_count=2))
    eps.extend(_emby_eps("s5", [(1, 1), (1, 2)]))
    c.emby_repo.replace_snapshot(series, eps)

    r2 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert r2["skipped_completed"] == 1
    assert r2["cached"] == 1
    assert r2["synced"] == 3
    assert sorted(fake_tmdb.calls) == [80002, 80004, 80005]
    assert c.gap_records_repo.get_all_map()[80005]["state"] == "completed"

    # Supplement missing S01E03 for Show B -> scan promotes B to completed, then third scan skips A, B, E
    fake_tmdb.calls.clear()
    eps.append({"emby_series_id": "s2", "season": 1, "episode": 3, "resolution": "2160p"})
    c.emby_repo.replace_snapshot(series, eps)

    r3 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert r3["skipped_completed"] == 2  # A and E skipped; B grew so verified once
    assert sorted(fake_tmdb.calls) == [80002, 80004]
    assert c.gap_records_repo.get_all_map()[80002]["state"] == "completed"

    fake_tmdb.calls.clear()
    r4 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert r4["skipped_completed"] == 3  # A, B, E all permanently skipped
    assert fake_tmdb.calls == [80004]

    # Force refresh ("全量重扫") bypasses completed archive and scans all 5 shows
    fake_tmdb.calls.clear()
    r_force = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=True)
    assert r_force["synced"] == 5
    assert sorted(fake_tmdb.calls) == [80001, 80002, 80003, 80004, 80005]


def test_gap_report_demotes_deleted_completed_show_and_avoids_specials_loop(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "safety.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake_key"})

    tmdb_data = {
        81001: {
            "title": "异常删集剧",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2024-01-01"), _tmdb_ep(2, "2024-01-02")]},
        },
        81002: {
            "title": "含SP剧",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2024-01-01"), _tmdb_ep(2, "2024-01-02"), _tmdb_ep(3, "2024-01-03")]},
        },
        81003: {
            "title": "半残快照剧",
            "status": "Ended",
            "seasons": {1: [_tmdb_ep(1, "2024-01-01"), _tmdb_ep(2, "2024-01-02")]},
        },
    }
    fake_tmdb = _FakeTmdbGapClient(tmdb_data)
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: fake_tmdb)

    # Pre-seed Show 81003 with partial air_date-less entry from planner (must NOT be treated as full scan!)
    c.catalog_repo.upsert(
        {
            "tmdb_id": 81003,
            "tmdb_kind": "tv",
            "title": "半残快照剧",
            "status": "Ended",
            "is_ended": True,
            "aired_episodes": [{"season": 1, "episode": 1}],
        }
    )

    series = [
        _emby_show("s1", 81001, "异常删集剧", status="Ended", ep_count=2),
        _emby_show("s2", 81002, "含SP剧", status="Ended", ep_count=4),
        _emby_show("s3", 81003, "半残快照剧", status="Ended", ep_count=1),
    ]
    eps = [
        *_emby_eps("s1", [(1, 1), (1, 2)]),
        # Emby has extra E04 (e.g. special) beyond TMDB's 3 aired eps -> must lock as completed, not infinite loop
        *_emby_eps("s2", [(1, 1), (1, 2), (1, 3), (1, 4)]),
        *_emby_eps("s3", [(1, 1)]),
    ]
    c.emby_repo.replace_snapshot(series, eps)

    r1 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert sorted(fake_tmdb.calls) == [81001, 81002, 81003]
    assert r1["synced"] == 3
    recs = c.gap_records_repo.get_all_map()
    assert recs[81001]["state"] == "completed"
    assert recs[81002]["state"] == "completed"
    assert recs[81003]["state"] == "missing"

    # Second scan: 81002 (extra ep count 4 > aired 3) MUST be skipped cleanly as completed; 81003 (missing) re-scanned
    fake_tmdb.calls.clear()
    r2 = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert r2["skipped_completed"] == 2
    assert fake_tmdb.calls == [81003]

    # If Emby gains S02E01 on 81002 (max_season 1 -> 2), it triggers 1 refresh then locks again
    fake_tmdb.calls.clear()
    eps.append({"emby_series_id": "s2", "season": 2, "episode": 1, "resolution": "2160p"})
    c.emby_repo.replace_snapshot(series, eps)
    c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert 81002 in fake_tmdb.calls
    assert c.gap_records_repo.get_all_map()[81002]["state"] == "completed"

    # Delete S01E02 from Show 81001 in Emby -> gap report detects missing and demotes state back to 'missing'
    eps_deleted = [e for e in eps if not (e["emby_series_id"] == "s1" and e["episode"] == 2)]
    c.emby_repo.replace_snapshot(series, eps_deleted)
    rep = c.library_service.get_gap_report(library_codes=["cnshow"], only_missing=True)
    assert any(it["tmdb_id"] == 81001 and it["missing_count"] == 1 for it in rep["items"])
    assert c.gap_records_repo.get_all_map()[81001]["state"] == "missing"

    # Next normal scan MUST re-scan 81001 since it was demoted to missing
    fake_tmdb.calls.clear()
    c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert 81001 in fake_tmdb.calls


def test_prime_scan_and_dormant_returning_series_cache_api(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "api_gap.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake_key"})

    old_day = (date.today() - timedelta(days=250)).isoformat()
    c.emby_repo.replace_snapshot(
        [_emby_show("s1", 82001, "休眠老剧", status="Continuing", ep_count=2)],
        _emby_eps("s1", [(1, 1), (1, 2)]),
    )
    # Dormant Returning Series scanned 48 hours ago (> 12h continuing TTL, < 720h dormant TTL)
    c.catalog_repo.upsert(
        {
            "tmdb_id": 82001,
            "tmdb_kind": "tv",
            "title": "休眠老剧",
            "status": "Returning Series",
            "is_ended": False,
            "aired_episodes": [_ep(1, 1, old_day), _ep(1, 2, old_day)],
        }
    )
    c.gap_records_repo.upsert(
        {
            "tmdb_id": 82001,
            "title": "休眠老剧",
            "state": "ongoing",
            "is_ended": 0,
            "aired_count": 2,
            "emby_count": 2,
            "emby_max_season": 1,
            "missing_count": 0,
            "scanned_at": (date.today() - timedelta(days=2)).isoformat() + "T00:00:00+00:00",
            "completed_at": "",
        }
    )
    fake_tmdb = _FakeTmdbGapClient({82001: {"title": "休眠老剧", "status": "Returning Series", "seasons": {1: []}}})
    monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: fake_tmdb)

    res = c.library_service.scan_missing_episodes(library_codes=["cnshow"], force_refresh=False)
    assert res["cached"] == 1
    assert fake_tmdb.calls == []

    # Verify /api/library/gaps/scan-tmdb sets running=True immediately via prime_scan()
    with TestClient(app) as client:
        monkeypatch.setattr(c.library_service, "scan_missing_episodes", lambda **kw: {"status": "ok"})
        trig = client.post("/api/library/gaps/scan-tmdb", json={"library_codes": ["cnshow"], "force_refresh": False})
        assert trig.status_code == 200
        body = trig.json()
        assert body["started"] is True
        assert body["scan_progress"]["running"] is True

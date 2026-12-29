"""Unit tests for Emby library sync subscription auto-unsubscribe and safety guards."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.container import build_container
from app.db.connection import Database


def _make_container(tmp_path: Path):
    db = Database(tmp_path / "library_sync.db")
    c = build_container(db, data_dir=tmp_path)
    c.settings_repo.set("emby", {"url": "http://emby.local:8096", "api_key": "fake_key"})
    return c


def _emby_item(
    sid: str,
    title: str,
    tmdb_id: int | None,
    *,
    lib: str = "cnshow",
    orig: str = "",
) -> dict[str, Any]:
    return {
        "Id": sid,
        "Name": title,
        "OriginalTitle": orig,
        "ProductionYear": 2026,
        "Status": "Continuing",
        "Path": f"/media/embymedia/{lib}/{title} (2026)" + (f" [tmdb={tmdb_id}]" if tmdb_id else ""),
        "ProviderIds": {"Tmdb": str(tmdb_id)} if tmdb_id is not None else {},
    }


def _mock_emby(series_items: list[dict[str, Any]], episodes: list[dict[str, Any]] | None = None):
    return SimpleNamespace(
        get_libraries=lambda: [],
        list_series=lambda: list(series_items),
        list_all_episodes_paginated=lambda: list(episodes or []),
    )


def _seed_qb_client(c, torrents: list[Any], *, fail: bool = False):
    c.qb_repo.upsert_client("local-qb1", "http://127.0.0.1:8080", "admin", "pw", enabled=True)
    c.settings_repo.set(
        "download_target",
        {"qb_client": "local-qb1", "category": "web", "save_path": "/downloads/web", "add_paused": True},
    )

    def _list_torrents(_cfg: dict[str, Any]):
        if fail:
            raise RuntimeError("qB unreachable")
        return list(torrents)

    c.qb_pool.list_torrents = _list_torrents  # type: ignore[method-assign]


def test_emby_removal_auto_unsubscribes_and_preserves_unarrived_shows(tmp_path: Path, monkeypatch) -> None:
    c = _make_container(tmp_path)
    _seed_qb_client(c, [])

    initial_items = [
        _emby_item("s1", "保留剧集", 1001, lib="cnshow"),
        _emby_item("s2", "乘风破浪的姐姐", 104716, lib="liveshow"),
        _emby_item("s3", "热播后删剧", 1003, lib="cnshow"),
        _emby_item("s4", "手动后删剧", 1004, lib="cnshow"),
    ]
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby(initial_items))
    assert c.library_service.sync_emby_library()["series_count"] == 4

    c.subs_repo.upsert({"tmdb_id": 1001, "tmdb_kind": "tv", "title": "保留剧集", "source": "auto_emby", "status": "active"})
    c.subs_repo.upsert({"tmdb_id": 104716, "tmdb_kind": "tv", "title": "乘风", "source": "auto_emby", "status": "active"})
    c.subs_repo.upsert({"tmdb_id": 1003, "tmdb_kind": "tv", "title": "热播后删剧", "source": "auto_hotlist", "status": "active"})
    c.subs_repo.upsert({"tmdb_id": 1004, "tmdb_kind": "tv", "title": "手动后删剧", "source": "manual", "status": "completed"})
    # Never entered Emby yet -> must stay active!
    c.subs_repo.upsert({"tmdb_id": 2001, "tmdb_kind": "tv", "title": "未入库热播新剧", "source": "auto_hotlist", "status": "active"})
    c.subs_repo.upsert({"tmdb_id": 2002, "tmdb_kind": "tv", "title": "未入库手动新剧", "source": "manual", "status": "active"})
    # Movie subscription -> never in Emby series snapshot, must stay active!
    c.subs_repo.upsert({"tmdb_id": 3001, "tmdb_kind": "movie", "title": "电影", "source": "manual", "status": "active"})
    # Orphan auto_emby already missing before this sync -> should also be caught!
    c.subs_repo.upsert({"tmdb_id": 1099, "tmdb_kind": "tv", "title": "遗留已删剧", "source": "auto_emby", "status": "active"})
    c.low_rating_alerts_repo.upsert_pending(
        {
            "tmdb_id": 1003,
            "tmdb_kind": "tv",
            "title": "热播后删剧",
            "douban_id": "999",
            "douban_rating": 4.5,
            "rating_count": 5000,
            "min_rating": 6.5,
        }
    )

    # Remove s2, s3, s4 from Emby; only s1 remains
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby([initial_items[0]]))
    res = c.library_service.sync_emby_library()
    assert res["status"] == "ok"
    assert res["auto_unsubscribed"] == 4

    assert c.subs_repo.get(1001, "tv")["status"] == "active"
    assert c.subs_repo.get(104716, "tv")["status"] == "ignored"
    assert c.subs_repo.get(1003, "tv")["status"] == "ignored"
    assert c.subs_repo.get(1004, "tv")["status"] == "ignored"
    assert c.subs_repo.get(1099, "tv")["status"] == "ignored"
    assert c.subs_repo.get(2001, "tv")["status"] == "active"
    assert c.subs_repo.get(2002, "tv")["status"] == "active"
    assert c.subs_repo.get(3001, "movie")["status"] == "active"
    assert c.low_rating_alerts_repo.list(status="pending") == []


def test_emby_removal_keeps_subscription_when_qb_has_live_torrent_or_qb_errors(
    tmp_path: Path, monkeypatch
) -> None:
    c = _make_container(tmp_path)
    items = [
        _emby_item("s1", "保留剧集", 1001, lib="cnshow"),
        _emby_item("s2", "升级中剧集", 1002, lib="cnshow"),
    ]
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby(items))
    c.library_service.sync_emby_library()
    c.subs_repo.upsert({"tmdb_id": 1002, "tmdb_kind": "tv", "title": "升级中剧集", "source": "auto_emby", "status": "active"})

    # Live qB torrent exists for 1002 -> must NOT cancel
    live_t = SimpleNamespace(
        hash="abc123",
        name="Upgrade.Show.S01E01.2026.2160p.WEB-DL-[tmdb=1002]",
        category="web",
        save_path="/downloads/web",
    )
    _seed_qb_client(c, [live_t])
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby([items[0]]))
    res = c.library_service.sync_emby_library()
    assert res["auto_unsubscribed"] == 0
    assert c.subs_repo.get(1002, "tv")["status"] == "active"

    # qB unreachable -> fail-safe, must NOT cancel even though 1002 is orphan auto_emby
    _seed_qb_client(c, [], fail=True)
    res2 = c.library_service.sync_emby_library()
    assert res2["auto_unsubscribed"] == 0
    assert c.subs_repo.get(1002, "tv")["status"] == "active"

    # qB healthy and torrent removed -> now cancels cleanly
    _seed_qb_client(c, [], fail=False)
    res3 = c.library_service.sync_emby_library()
    assert res3["auto_unsubscribed"] == 1
    assert c.subs_repo.get(1002, "tv")["status"] == "ignored"


def test_emby_removal_guards_metadata_refresh_and_library_outage(tmp_path: Path, monkeypatch) -> None:
    c = _make_container(tmp_path)
    _seed_qb_client(c, [])

    cn_items = [_emby_item(f"cn{i}", f"国产剧{i}", 5000 + i, lib="cnshow") for i in range(1, 11)]
    var_items = [_emby_item(f"va{i}", f"综艺{i}", 6000 + i, lib="liveshow") for i in range(1, 7)]
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby([*cn_items, *var_items]))
    c.library_service.sync_emby_library()

    for i in range(1, 7):
        c.subs_repo.upsert(
            {"tmdb_id": 6000 + i, "tmdb_kind": "tv", "title": f"综艺{i}", "source": "auto_emby", "status": "active"}
        )
    c.subs_repo.upsert(
        {"tmdb_id": 5001, "tmdb_kind": "tv", "title": "国产剧1", "source": "auto_emby", "status": "active"}
    )

    # Simulate: (1) entire liveshow library dropped (6 -> 0, >=50% drop -> suspicious_libs),
    # and (2) cn1 lost TMDB ProviderId during metadata refresh but same title still exists in Emby.
    refreshed_cn1 = _emby_item("cn1", "国产剧1", None, lib="cnshow")
    monkeypatch.setattr(c.library_service, "get_emby_client", lambda: _mock_emby([refreshed_cn1, *cn_items[1:]]))
    res = c.library_service.sync_emby_library()
    assert res["auto_unsubscribed"] == 0
    assert c.subs_repo.get(5001, "tv")["status"] == "active"
    for i in range(1, 7):
        assert c.subs_repo.get(6000 + i, "tv")["status"] == "active"

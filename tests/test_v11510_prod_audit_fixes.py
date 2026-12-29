"""Regression tests for v1.15.10 production stability, wind-control, and isolation fixes."""

import base64
import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.clients import qbittorrent as qb_mod
from app.clients.emby import EmbyClient
from app.clients.qbittorrent import PermanentTorrentError, QbClientPool, download_torrent_bytes
from app.domain.delete_rule_matcher import evaluate_delete_rule_on_torrent
from app.domain.parser import parse_torrent_title
from app.domain.target_scope import save_chase_targets
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


def _bencode(val: Any) -> bytes:
    if isinstance(val, int):
        return f"i{val}e".encode()
    if isinstance(val, bytes):
        return f"{len(val)}:".encode() + val
    if isinstance(val, str):
        return _bencode(val.encode())
    if isinstance(val, list):
        return b"l" + b"".join(_bencode(x) for x in val) + b"e"
    if isinstance(val, dict):
        items = sorted((k.encode() if isinstance(k, str) else k, v) for k, v in val.items())
        return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in items) + b"e"
    raise TypeError(type(val))


def _make_bencode_torrent(name: str = "Demo.Show.S01E01") -> tuple[bytes, str]:
    info = _bencode({"name": name, "piece length": 16384, "pieces": b"01234567890123456789"})
    raw = _bencode({"announce": "https://example.invalid/announce", "info": {"name": name, "piece length": 16384, "pieces": b"01234567890123456789"}})
    return raw, hashlib.sha1(info).hexdigest().lower()


def _make_jwt(exp: int) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{hdr}.{body}.sig"


def test_download_torrent_bytes_jwt_precheck_dead_response_and_no_qb_url_fallback(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, content: bytes) -> None:
            self.status_code = status_code
            self.content = content

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                req = httpx.Request("GET", "https://example.invalid/dl.php")
                raise httpx.HTTPStatusError(f"HTTP {self.status_code}", request=req, response=httpx.Response(self.status_code, request=req))

    responses: dict[str, _FakeResp] = {}
    valid_bytes, _ = _make_bencode_torrent("Valid.Show.S01E01")
    responses["https://example.invalid/dead200"] = _FakeResp(200, b"invalid downhash, decrpyt fail")
    responses["https://example.invalid/dead404"] = _FakeResp(404, b"not found")
    responses["https://example.invalid/good"] = _FakeResp(200, valid_bytes)

    class _FakeClient:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def get(self, url: str, **_kw: Any) -> _FakeResp:
            calls.append(url)
            return responses[url]

    monkeypatch.setattr(qb_mod.httpx, "Client", _FakeClient)

    expired_jwt = _make_jwt(int(time.time()) - 3600)
    with pytest.raises(PermanentTorrentError):
        download_torrent_bytes(f"https://example.invalid/dl.php?downhash=100|{expired_jwt}")
    assert calls == []

    with pytest.raises(PermanentTorrentError):
        download_torrent_bytes("https://example.invalid/dead200")
    with pytest.raises(PermanentTorrentError):
        download_torrent_bytes("https://example.invalid/dead404")

    got = download_torrent_bytes("https://example.invalid/good")
    assert got == valid_bytes

    pool = QbClientPool()
    fake_qb = MagicMock()
    pool._clients["main-qb"] = (("http://127.0.0.1:28080", "u", "p"), fake_qb)
    with pytest.raises(PermanentTorrentError):
        pool.add_torrent(
            {"name": "main-qb", "host": "http://127.0.0.1:28080", "username": "u", "password": "p"},
            urls="https://example.invalid/dead200",
            category="cat-alpha",
            save_path="/dl/alpha",
        )
    fake_qb.torrents_add.assert_not_called()


def test_wash_boundaries_completed_size_only_and_sdr_fallback_guard() -> None:
    sub_completed = {
        "status": "completed",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": True,
        "allow_dv": False,
        "exclude_tags": ["DV"],
        "sdr_fallback": True,
    }
    same_size_qb = {
        "tier": 5,
        "score": 5275,
        "per_episode_gb": 2.0,
        "match_level": 2,
        "is_hfr": True,
        "source": "WEB-DL",
        "label": "2160p HDR 60FPS",
        "progress": 1.0,
        "client_name": "main-qb",
    }
    act_same, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=5,
        cand_score=5425,
        cand_gb=2.0,
        cand_res="2160p",
        cand_label="2160p HDR 60FPS",
        qb_entry=same_size_qb,
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub_completed,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_same == "in_qb"

    act_bigger, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=5,
        cand_score=5425,
        cand_gb=3.6,
        cand_res="2160p",
        cand_label="2160p HDR 60FPS",
        qb_entry=same_size_qb,
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub_completed,
        cand_is_hfr=True,
        cand_source="WEB-DL",
        cand_is_hdr=True,
    )
    assert act_bigger == "upgrade"

    sub_active = {**sub_completed, "status": "active", "target_hfr": False}
    sdr_dl_rec = {
        "quality_tier": 2,
        "quality_score": 2050,
        "per_episode_gb": 1.5,
        "match_level": 1,
        "is_hfr": False,
        "raw_title": "Sample Show S01E29 2160p WEB-DL H265-TeamA",
        "resolution": "2160p",
    }
    act_sdr_hq, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=3,
        cand_score=3200,
        cand_gb=1.6,
        cand_res="2160p",
        cand_label="2160p SDR",
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec=sdr_dl_rec,
        sub=sub_active,
        cand_is_hfr=False,
        cand_source="WEB-DL",
        cand_is_hdr=False,
    )
    assert act_sdr_hq == "in_qb"


def test_planner_dead_link_eviction_cooldown_and_pack_supersede_guard(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "planner.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False})
    c.settings_repo.set("download_target", {"min_free_disk_gb": 0})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "main-qb", "category": "cat-alpha", "save_path": str(tmp_path), "add_paused": False}],
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 7701,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "样本剧集",
            "original_title": "Sample Show",
            "year": 2026,
            "number_of_seasons": 1,
            "aliases": ["样本剧集", "Sample Show"],
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 7701,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "样本剧集",
            "target_spec_key": "2160p:HDR",
            "target_resolution": "2160p",
            "target_dr": "HDR",
            "allow_dv": False,
            "exclude_tags": ["DV"],
            "sdr_fallback": True,
            "status": "active",
        }
    )
    feed = c.feeds_repo.create(name="FeedOne", url="https://example.invalid/rss.xml", interval_seconds=600, use_proxy=False, for_chase=True)
    c.rss_items_repo.upsert_items(
        feed["id"],
        "FeedOne",
        [
            {
                "guid_key": "gk_perm_dead",
                "raw_title": "[剧集]Sample Show S01E01 2026 2160p WEB-DL HDR-TeamA[样本剧集 第01集][3.20 GB]",
                "download_url": "https://example.invalid/dead",
                "enclosure_bytes": int(3.2 * 1024**3),
                "tmdb_id": 7701,
                "tmdb_kind": "tv",
            },
            {
                "guid_key": "gk_temp_fail",
                "raw_title": "[剧集]Sample Show S01E02 2026 2160p WEB-DL HDR-TeamA[样本剧集 第02集][3.20 GB]",
                "download_url": "https://example.invalid/transient",
                "enclosure_bytes": int(3.2 * 1024**3),
                "tmdb_id": 7701,
                "tmdb_kind": "tv",
            },
        ],
    )

    attempts: list[str] = []

    def _fake_add(_cfg: dict[str, Any], *, urls: str = "", **_kw: Any) -> str:
        attempts.append(urls)
        if "dead" in urls:
            raise PermanentTorrentError("expired")
        raise RuntimeError("temporary 503")

    c.qb_pool.list_torrents = MagicMock(return_value=[])
    c.qb_pool.add_torrent = _fake_add  # type: ignore[method-assign]
    c.wall_service.planner.same_site_push_delay = 0.0

    grouped, _ = c.wall_service._collect_media_groups()
    res1 = c.wall_service.planner.run_auto_download(grouped=grouped)
    assert res1["pushed"] == 0
    assert c.rss_items_repo.get("gk_perm_dead") is None
    assert "https://example.invalid/dead" in attempts
    assert "https://example.invalid/transient" in attempts

    attempts.clear()
    grouped2, _ = c.wall_service._collect_media_groups()
    c.wall_service.planner.run_auto_download(grouped=grouped2)
    assert attempts == []

    # Single episode upgrade must NEVER supersede/delete a full season pack
    pack_rec = c.downloads_repo.create(
        {
            "tmdb_id": 7701,
            "tmdb_kind": "tv",
            "title": "样本剧集",
            "season": 1,
            "episodes": [1, 2, 3, 4],
            "spec_key": "2160p:SDR",
            "match_level": 1,
            "torrent_hash": "hash_pack_keep",
            "qb_client": "main-qb",
            "category": "cat-alpha",
            "save_path": str(tmp_path),
            "raw_title": "Sample Show S01 Complete 2160p WEB-DL-TeamA",
            "resolution": "2160p",
            "status": "pushed",
            "cleanup_status": "none",
        }
    )
    ep1_row = {
        "feed_id": feed["id"],
        "feed_name": "FeedOne",
        "raw_title": "Sample Show S01E01 2026 2160p WEB-DL HDR-TeamA",
        "download_url": "https://example.invalid/ep1_hdr",
        "enclosure_bytes": int(3.0 * 1024**3),
    }
    ep1_parsed = parse_torrent_title(ep1_row["raw_title"], enclosure_bytes=ep1_row["enclosure_bytes"])
    from app.domain.spec import build_spec_profile

    ep1_sp = build_spec_profile(ep1_parsed, "tv")
    c.qb_pool.add_torrent = MagicMock(return_value="hash_ep1_hdr")
    ep1_rec = c.wall_service.planner.push_release(
        row=ep1_row,
        parsed=ep1_parsed,
        spec=ep1_sp,
        tmdb_id=7701,
        tmdb_kind="tv",
        title="样本剧集",
        season=1,
        episodes=[1],
        match_level=2,
        is_upgrade=True,
        old_rec=pack_rec,
        dry_run=False,
    )
    assert ep1_rec["supersedes_id"] is None
    assert c.downloads_repo.get(int(pack_rec["id"]))["cleanup_status"] == "none"

    # Even if an old DB row already had cleanup_status='waiting_new_complete', cleanup_superseded refuses partial ep replacement
    c.downloads_repo.update(int(pack_rec["id"]), {"cleanup_status": "waiting_new_complete"})
    c.qb_pool.list_torrents = MagicMock(
        return_value=[
            SimpleNamespace(hash="hash_pack_keep", name="Pack", progress=1.0, state="uploading"),
            SimpleNamespace(hash="hash_ep1_hdr", name="Ep1", progress=1.0, state="uploading"),
        ]
    )
    c.qb_pool.delete_torrent = MagicMock()
    c.wall_service.planner.cleanup_superseded()
    c.qb_pool.delete_torrent.assert_not_called()


def test_tmdb_12h_season_ttl_and_ended_sequel_completion(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "tmdb_ttl.db", start_scheduler=False)
    c = app.state.container
    c.catalog_repo.upsert(
        {
            "tmdb_id": 67249,
            "tmdb_kind": "tv",
            "category": "anime",
            "title": "经典一季番",
            "original_title": "Single Season Anime",
            "year": 2012,
            "status": "Ended",
            "is_ended": True,
            "number_of_seasons": 1,
            "seasons_meta": {"counts": {"1": 12}},
            "aliases": ["经典一季番", "Single Season Anime"],
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
    )
    c.emby_repo.replace_snapshot(
        [{"emby_series_id": "emby-67249", "tmdb_id": 67249, "title": "经典一季番", "category": "anime", "status": "Ended", "episode_count": 12}],
        [{"emby_series_id": "emby-67249", "season": 1, "episode": e, "resolution": "1080p", "path": f"/lib/S01E{e:02d}.strm"} for e in range(1, 13)],
    )
    c.subs_repo.upsert({"tmdb_id": 67249, "tmdb_kind": "tv", "category": "anime", "title": "经典一季番", "status": "active"})
    feed = c.feeds_repo.create(name="FeedOne", url="https://example.invalid/rss.xml", interval_seconds=600, use_proxy=False, for_chase=True)
    c.rss_items_repo.upsert_items(
        feed["id"],
        "FeedOne",
        [
            {
                "guid_key": "gk_s05_misbound",
                "raw_title": "[动漫]Single Season Anime S05E01 2026 1080p CR WEB-DL-TeamA[续作第1集][0.60 GB]",
                "download_url": "https://example.invalid/s05",
                "enclosure_bytes": int(0.6 * 1024**3),
                "tmdb_id": 67249,
                "tmdb_kind": "tv",
            }
        ],
    )

    tmdb_mock = MagicMock()
    c.tmdb_resolver.get_tmdb_client = MagicMock(return_value=tmdb_mock)
    c.qb_pool.list_torrents = MagicMock(return_value=[])
    c.wall_service.planner.same_site_push_delay = 0.0

    grouped, _ = c.wall_service._collect_media_groups()
    c.wall_service.planner.run_auto_download(grouped=grouped)
    tmdb_mock.get_tv_details.assert_not_called()

    sync_res = c.wall_service.sync_subscription_completion_states(refresh_tmdb=False, grouped=grouped)
    assert sync_res["to_completed"] == 1
    assert c.subs_repo.get(67249, "tv")["status"] == "completed"


def test_delete_rule_delay_start_exemption_and_subtraction(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    rule = {
        "categories": "cat-pack",
        "conditions": [
            {"field": "progress", "op": "<", "value": 100},
            {"field": "added_hours", "op": ">=", "value": 12},
        ],
    }

    # Paused 0% torrent at 10h inside 14h delay window -> exempt
    t_paused = SimpleNamespace(category="cat-pack", state="pausedDL", progress=0.0, added_on=int(now - 10 * 3600), time_active=0, dlspeed=0, upspeed=0, size=1024**3)
    ok_paused, _ = evaluate_delete_rule_on_torrent(t_paused, rule, now_ts=now, category_delay_hours=14.0)
    assert ok_paused is False

    # Downloading at raw 20h with 14h delay -> effective 6h < 12h -> NOT deleted yet
    t_dl_early = SimpleNamespace(category="cat-pack", state="downloading", progress=0.35, added_on=int(now - 20 * 3600), time_active=6 * 3600, dlspeed=1024, upspeed=0, size=1024**3)
    ok_early, _ = evaluate_delete_rule_on_torrent(t_dl_early, rule, now_ts=now, category_delay_hours=14.0)
    assert ok_early is False

    # Downloading at raw 27h with 14h delay -> effective 13h >= 12h -> matched
    t_dl_late = SimpleNamespace(category="cat-pack", state="downloading", progress=0.35, added_on=int(now - 27 * 3600), time_active=13 * 3600, dlspeed=1024, upspeed=0, size=1024**3)
    ok_late, m_late = evaluate_delete_rule_on_torrent(t_dl_late, rule, now_ts=now, category_delay_hours=14.0)
    assert ok_late is True
    assert m_late["added_hours"] == 13.0

    # End-to-end preview_delete_rule looks up qb_rules.delay_start_hours for each category
    app = create_app(db_path=tmp_path / "del_delay.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.qb_repo.upsert_rule({"client_name": "main-qb", "category": "cat-pack", "delay_start_hours": 14.0, "enabled": True})
    live_now = time.time()
    c.qb_pool.list_torrents = MagicMock(
        return_value=[
            SimpleNamespace(hash="h_early", name="TooEarly", category="cat-pack", state="downloading", progress=0.2, added_on=int(live_now - 20 * 3600), time_active=6 * 3600, dlspeed=1024, upspeed=0, size=1024**3),
            SimpleNamespace(hash="h_late", name="PastDelay", category="cat-pack", state="downloading", progress=0.2, added_on=int(live_now - 27 * 3600), time_active=13 * 3600, dlspeed=1024, upspeed=0, size=1024**3),
        ]
    )
    prev = c.qb_manager_service.preview_delete_rule({"client_name": "main-qb", **rule})
    assert [it["hash"] for it in prev["items"]] == ["h_late"]

    # Completed seeding torrent keeps raw added_hours intact
    seeding_rule = {
        "categories": "cat-pack",
        "conditions": [
            {"field": "progress", "op": "==", "value": 100},
            {"field": "added_hours", "op": ">=", "value": 240},
        ],
    }
    t_seed = SimpleNamespace(category="cat-pack", state="uploading", progress=1.0, added_on=int(now - 245 * 3600), completion_on=int(now - 230 * 3600), time_active=200 * 3600, dlspeed=0, upspeed=0, size=1024**3)
    ok_seed, m_seed = evaluate_delete_rule_on_torrent(t_seed, seeding_rule, now_ts=now, category_delay_hours=20.0)
    assert ok_seed is True
    assert m_seed["added_hours"] == 245.0


def test_emby_paginated_sync_retries_transient_timeout(monkeypatch) -> None:
    attempts: dict[str, int] = {}

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.status_code = 200
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    class _FakeHttpClient:
        created = 0

        def __init__(self, **_kw: Any) -> None:
            _FakeHttpClient.created += 1

        def __enter__(self) -> "_FakeHttpClient":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def get(self, _url: str, *, params: dict[str, Any]) -> _FakeResp:
            start_idx = str(params.get("StartIndex") or "0")
            attempts[start_idx] = attempts.get(start_idx, 0) + 1
            if start_idx == "2" and attempts[start_idx] == 1:
                raise httpx.ReadTimeout("emby slow")
            if start_idx == "0":
                return _FakeResp({"TotalRecordCount": 3, "Items": [{"SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 1, "Path": "/1.strm"}, {"SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 2, "Path": "/2.strm"}]})
            return _FakeResp({"TotalRecordCount": 3, "Items": [{"SeriesId": "s1", "ParentIndexNumber": 1, "IndexNumber": 3, "Path": "/3.strm"}]})

    monkeypatch.setattr("app.clients.emby.httpx.Client", _FakeHttpClient)
    monkeypatch.setattr("app.clients.emby.time.sleep", lambda _s: None)

    emby = EmbyClient("http://127.0.0.1:8096", "key")
    assert emby.timeout == 45.0
    eps = emby.list_all_episodes_paginated(page_size=2)
    assert len(eps) == 3
    assert _FakeHttpClient.created == 1
    assert attempts["2"] == 2


def test_parser_prefixes_and_clean_manual_tmdb_bindings(tmp_path: Path) -> None:
    p1 = parse_torrent_title("The First Order S02E01 2026 2160p WEB-DL HDR H265 AAC-TeamA[[连载] 第一序列 第01集][1.50 GB]")
    assert p1.title_cn == "第一序列"

    p2 = parse_torrent_title("Great Escape 2026 E01 2160p WEB-DL-TeamA[韩综 大逃脱：都市怪谈 第01期][2.10 GB]")
    assert p2.title_cn == "大逃脱：都市怪谈"

    p3 = parse_torrent_title("Hot Show E01 1080p WEB-DL-TeamA[综艺大热门 第01期][1.00 GB]")
    assert p3.title_cn == "综艺大热门"

    app = create_app(db_path=tmp_path / "mappings.db", start_scheduler=False)
    c = app.state.container
    c.tmdb_resolver.get_tmdb_client = lambda: None  # type: ignore[method-assign]

    res = c.wall_service.ident_service.resolve_identification(
        tmdb_id=297585,
        tmdb_kind="tv",
        category="variety",
        raw_text="Great Escape 2026 E01 2160p WEB-DL-TeamA[韩综 大逃脱：都市怪谈 第01期][2.10 GB]",
    )
    assert res["ok"] is True
    keys = set(c.mappings_repo.list_map().keys())
    assert "大逃脱都市怪谈" in keys
    assert "大逃脱" not in keys
    assert not any("2160p" in k or "webdl" in k or "s02e01" in k for k in keys)


def test_dual_channel_isolation_tag_strip_and_record_completion_sync(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "dual_channel.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client("main-qb", "http://127.0.0.1:28080", "u", "p")
    c.settings_repo.set("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False, "renamer_dry_run": True})
    c.settings_repo.set("download_target", {"min_free_disk_gb": 0})
    save_chase_targets(
        c.settings_repo,
        [{"id": 1, "qb_client": "main-qb", "category": "cat-alpha", "save_path": str(tmp_path), "add_paused": True}],
    )
    rule = c.rss_rules_repo.create(
        {"name": "R1", "feed_ids": [1], "qb_client": "main-qb", "category": "cat-alpha", "save_path": str(tmp_path)}
    )
    c.rss_rules_repo.upsert_history(
        rule_id=rule["id"],
        feed_id=1,
        guid_key="gk_rule_1",
        torrent_hash="hash_rule_only",
        raw_title="Unknown.Rule.Release.S01E01.2160p.WEB-DL-TeamA",
        qb_client="main-qb",
        category="cat-alpha",
        save_path=str(tmp_path),
        status="pushed",
    )
    dl = c.downloads_repo.create(
        {
            "tmdb_id": 8801,
            "tmdb_kind": "tv",
            "title": "追更剧",
            "season": 1,
            "episodes": [1],
            "spec_key": "2160p:HDR",
            "torrent_hash": "hash_chase_done",
            "qb_client": "main-qb",
            "category": "cat-alpha",
            "save_path": str(tmp_path),
            "raw_title": "Chase.Show.S01E01.2026.2160p.WEB-DL.HDR-TeamA",
            "status": "pushed",
        }
    )

    now_i = int(time.time())
    c.qb_pool.list_torrents = MagicMock(
        return_value=[
            SimpleNamespace(
                hash="hash_rule_only",
                name="Unknown.Rule.Release.S01E01.2160p.WEB-DL-TeamA",
                category="cat-alpha",
                save_path=str(tmp_path),
                state="stoppedDL",
                progress=0.0,
                total_size=5 * 1024**3,
                added_on=now_i - 300,
                completion_on=0,
                tags="",
            ),
            SimpleNamespace(
                hash="hash_chase_done",
                name="Chase.Show.S01E01.2026.2160p.WEB-DL.HDR-TeamA",
                category="cat-alpha",
                save_path=str(tmp_path),
                state="uploading",
                progress=1.0,
                total_size=4 * 1024**3,
                added_on=now_i - 300,
                completion_on=now_i - 60,
                tags="mh-add-stale123, custom",
            ),
        ]
    )
    c.qb_pool.list_torrent_trackers = MagicMock(return_value=[])
    c.qb_pool.list_tags = MagicMock(return_value=["mh-add-stale123", "custom"])
    c.qb_pool.remove_tags = MagicMock()
    c.qb_pool.delete_tags = MagicMock()
    c.qb_pool.resume_torrent = MagicMock()

    # Pure RSS-rule torrent is excluded from chase inventory
    inv = c.wall_service.planner.get_qb_inventory(force_refresh=True)
    assert all(v["hash"] != "hash_rule_only" for v in inv.values())

    # QbManager must NOT hold RSS-rule torrent on TMDB check, MUST strip aged mh-add-* tag, and MUST mark download_records completed
    c.qb_manager_service.run_cycle()
    assert c.pending_ident_repo.list(status="pending") == []
    c.qb_pool.remove_tags.assert_called_once()
    c.qb_pool.delete_tags.assert_called_once()
    assert c.downloads_repo.get(int(dl["id"]))["status"] == "completed"

"""Tests for v1.13.0 custom chase rules, 8K specs, single-qB multi-path balance, RSS stagger, CD2 post-seed cleanup, and manual gap scan."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.clients.rss import RssItem
from app.container import build_container
from app.db.connection import Database
from app.domain.parser import parse_torrent_title
from app.domain.spec import (
    build_spec_profile,
    check_auto_subscribe_eligibility,
    match_candidate_to_subscription,
    score_spec,
)
from app.domain.target_scope import (
    choose_chase_target,
    is_torrent_in_chase_scope,
    measure_target_free_bytes,
    save_chase_targets,
)
from app.domain.upgrade_policy import evaluate_episode_action
from app.main import create_app


@dataclass
class _StubTorrent:
    hash: str
    name: str
    category: str = ""
    save_path: str = ""
    state: str = "uploading"
    progress: float = 1.0
    amount_left: int = 0
    size: int = 0
    total_size: int = 0
    completion_on: int = 100
    content_path: str = ""


class _StubQbPool:
    def __init__(self, torrents: list[_StubTorrent] | None = None, free_bytes: int = 80 * 1024**3) -> None:
        self._torrents = list(torrents or [])
        self._free_bytes = free_bytes
        self.deleted: list[tuple[str, bool]] = []
        self.added: list[dict[str, Any]] = []

    def list_torrents(self, _cfg: dict[str, Any]) -> list[_StubTorrent]:
        return list(self._torrents)

    def get_free_space_bytes(self, _cfg: dict[str, Any]) -> int:
        return self._free_bytes

    def list_torrent_files(self, _cfg: dict[str, Any], _h: str) -> list[Any]:
        return [SimpleNamespace(name="Test.Show.S01E01.2026.2160p.HDR-[tmdb=9001].mkv", size=2_000_000_000)]

    def add_torrent(self, cfg: dict[str, Any], **kwargs: Any) -> str:
        self.added.append({"client": cfg["name"], **kwargs})
        return "newhash123"

    def delete_torrent(self, _cfg: dict[str, Any], h: str, *, delete_files: bool = True) -> None:
        self.deleted.append((h, delete_files))


class _StubCd2:
    def list_backups(self) -> list[dict[str, Any]]:
        return [{"source_path": "/8T/web", "dest_path": "/cloud_drive/web"}]

    def verify_file_uploaded(self, cloud_path: str, expected_size: int, **_kw: Any) -> dict[str, Any]:
        return {"verified": True, "cloud_path": cloud_path, "cloud_size": expected_size}

    def find_file_by_path(self, cloud_path: str) -> dict[str, Any] | None:
        return {"is_dir": False, "size": 2_000_000_000, "path": cloud_path}


def test_parse_8k_and_custom_spec_floor_selection() -> None:
    p_8k = parse_torrent_title("Test.Show.S01E01.2026.8K.HDR.60FPS.WEB-DL-TEST")
    assert p_8k.resolution == "8k"
    assert score_spec(p_8k)[0] > score_spec(parse_torrent_title("Test.Show.S01E01.2026.2160p.HDR.60FPS.WEB-DL-TEST"))[0]

    p_dv = parse_torrent_title("Test.Show.S01E01.2026.2160p.Dolby.Vision.WEB-DL-TEST")
    p_sdr = parse_torrent_title("Test.Show.S01E01.2026.2160p.WEB-DL-TEST")
    p_hdr = parse_torrent_title("Test.Show.S01E01.2026.2160p.HDR.WEB-DL-TEST")

    policy = {
        "min_resolution": "2160p",
        "min_tag": "SDR",
        "exclude_tags": ["DV"],
        "sdr_fallback": False,
        "anime_min_resolution": "1080p",
        "anime_min_tag": "SDR",
        "anime_exclude_tags": ["DV"],
        "anime_require_cr": True,
        "auto_ep1_tv_donghua": True,
    }
    sub_spec = check_auto_subscribe_eligibility(
        "tv",
        [(p_sdr, build_spec_profile(p_sdr, "tv"))],
        chase_policy=policy,
    )
    assert sub_spec is not None
    assert sub_spec["target_resolution"] == "2160p"
    assert sub_spec["target_dr"] == "SDR"
    assert sub_spec["exclude_tags"] == ["DV"]

    # Excluded DV -> 0; SDR & HDR -> 2; HDR scores higher than SDR
    assert match_candidate_to_subscription(build_spec_profile(p_dv, "tv"), sub_spec) == 0
    assert match_candidate_to_subscription(build_spec_profile(p_sdr, "tv"), sub_spec) == 2
    assert match_candidate_to_subscription(build_spec_profile(p_hdr, "tv"), sub_spec) == 2
    assert score_spec(p_hdr) > score_spec(p_sdr)

    # 8K upgrade over 2160p Emby episode
    sp_8k = build_spec_profile(p_8k, "tv")
    act, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_8k.tier,
        cand_score=sp_8k.score,
        cand_gb=25.0,
        cand_res=sp_8k.resolution,
        cand_label=sp_8k.label,
        qb_entry=None,
        in_emby=True,
        emby_ep={"resolution": "2160p", "is_hdr": True, "is_hfr": False, "path": "/media/Test.2160p.HDR.mkv"},
        dl_rec=None,
        sub={"status": "active", "target_resolution": "8k", "target_dr": "HDR"},
        cand_is_hfr=sp_8k.is_hfr,
        cand_source=sp_8k.source,
        cand_is_hdr=sp_8k.is_hdr,
    )
    assert act == "upgrade"


def test_multi_rss_same_domain_stagger(tmp_path: Path, monkeypatch) -> None:
    c = build_container(Database(tmp_path / "data" / "app.db"), data_dir=tmp_path / "data")
    f1 = c.feeds_repo.create(name="SiteA-1", url="https://rss.tracker-a.example/api/rss/fetch?uid=1", interval_seconds=300)
    f2 = c.feeds_repo.create(name="SiteA-2", url="https://rss.tracker-a.example/api/rss/fetch?uid=2", interval_seconds=420)
    f3 = c.feeds_repo.create(name="SiteB", url="https://tracker-b.example/torrentrss.php?passkey=abc", interval_seconds=300)

    fetched_ids: list[int] = []

    def _fake_fetch(url: str, *, feed_id: int | None = None, proxy: str | None = None) -> list[RssItem]:
        fetched_ids.append(int(feed_id or 0))
        return []

    monkeypatch.setattr(c.rss_client, "fetch_feed", _fake_fetch)
    res = c.wall_service.poll_all_feeds(force=True)
    # First SiteA feed + SiteB run immediately; second same-domain SiteA feed is staggered (60s cooldown)
    assert f1["id"] in fetched_ids
    assert f3["id"] in fetched_ids
    assert f2["id"] not in fetched_ids
    assert res["feeds_polled"] == 2
    assert res["skipped_cooldown"] >= 1


def test_cd2_cleanup_waits_for_seeding_stopped_without_qb_rule(tmp_path: Path, monkeypatch) -> None:
    c = build_container(Database(tmp_path / "data" / "app.db"), data_dir=tmp_path / "data")
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.settings_repo.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "path_mappings": [{"local_prefix": "/8t/web", "cloud_prefix": "/cloud_drive/web"}],
            "cleanup_targets": [{"client_name": "qb-primary", "category": "web"}],
            "require_seeding_stopped": True,
            "min_completed_minutes": 0,
            "delete_files": True,
        },
    )
    c.settings_repo.patch("mode", {"cd2_cleanup_dry_run": False})

    seeding_t = _StubTorrent(
        hash="h1",
        name="Test.Show.S01E01.2026.2160p.HDR-[tmdb=9001]",
        category="web",
        save_path="/8t/web",
        state="uploading",
        progress=1.0,
    )
    pool = _StubQbPool([seeding_t])
    c.cd2_cleanup_service.qb_pool = pool  # type: ignore[assignment]
    monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: _StubCd2())

    # No qb_rules configured, yet require_seeding_stopped=True must block deletion while uploading
    res1 = c.cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=False)
    assert res1["deleted"] == 0
    assert res1["items"][0]["status"] == "seeding"
    assert pool.deleted == []

    # Once seeding stopped -> CD2 verified -> deleted with files
    seeding_t.state = "stoppedUP"
    res2 = c.cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=False)
    assert res2["deleted"] == 1, res2
    assert pool.deleted == [("h1", True)]


def test_single_qb_multi_path_load_balance_and_isolation(tmp_path: Path, monkeypatch) -> None:
    c = build_container(Database(tmp_path / "data" / "app.db"), data_dir=tmp_path / "data")
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    save_chase_targets(
        c.settings_repo,
        [
            {"id": 1, "qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "size_role": "small"},
            {"id": 2, "qb_client": "qb-primary", "category": "web", "save_path": "/8t/web", "size_role": "large"},
        ],
    )
    targets = c.settings_repo.get("download_targets")["items"]

    # Same client, distinct disks / size_roles -> large goes to /8t/web, small goes to /downloads/web
    metrics = {
        "id:1": {"enabled": True, "reachable": True, "effective_free_bytes": 100 * 1024**3, "unfinished_chase_count": 0},
        "id:2": {"enabled": True, "reachable": True, "effective_free_bytes": 5000 * 1024**3, "unfinished_chase_count": 0},
    }
    small_tgt, _, _ = choose_chase_target(
        targets, required_bytes=2 * 1024**3, is_large_pack=False, large_torrent_gb=15, client_metrics=metrics
    )
    large_tgt, _, _ = choose_chase_target(
        targets, required_bytes=25 * 1024**3, is_large_pack=False, large_torrent_gb=15, client_metrics=metrics
    )
    assert small_tgt is not None and small_tgt["save_path"] == "/downloads/web"
    assert large_tgt is not None and large_tgt["save_path"] == "/8t/web"

    # Distinct /8t/ separate mount space check uses mount directly instead of QB /downloads space
    hdd_dir = tmp_path / "mnt_8t" / "web"
    hdd_dir.mkdir(parents=True)
    monkeypatch.setattr("app.domain.target_scope._probe_local_save_path", lambda _sp: hdd_dir)
    monkeypatch.setattr(
        "app.domain.target_scope.shutil.disk_usage",
        lambda _p: SimpleNamespace(free=5000 * 1024**3),
    )
    free_b, src_kind = measure_target_free_bytes("/8t/web", qb_pool=_StubQbPool(free_bytes=1024), qb_cfg={"name": "qb-primary"})
    assert src_kind == "mount"
    assert free_b == 5000 * 1024**3

    # Strict category isolation: non-chase categories like 'enc_a', 'enc_b', 'remux_c' are excluded
    t_chase = _StubTorrent(hash="c1", name="Show.S01E01", category="web", save_path="/8t/web")
    t_cata = _StubTorrent(hash="a1", name="Movie.2026.Remux", category="cat_a", save_path="/downloads/cat_a")
    assert is_torrent_in_chase_scope(targets, "qb-primary", t_chase) is True
    assert is_torrent_in_chase_scope(targets, "qb-primary", t_cata) is False


def test_manual_only_gap_scan_and_chase_policy_api(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "data" / "app.db", start_scheduler=False)
    c = app.state.container
    assert "gap_scan" not in c.scheduler._jobs

    # Empty library selection -> skips cleanly instead of scanning all Emby libraries
    c.settings_repo.set("tmdb", {"api_key": "fake_key"})
    skip_res = c.library_service.scan_missing_episodes()
    assert skip_res["status"] == "skipped"

    with TestClient(app) as client:
        pol_res = client.put(
            "/api/wall/chase-policy",
            json={
                "min_resolution": "2160p",
                "min_tag": "SDR",
                "exclude_tags": ["DV"],
                "sdr_fallback": True,
                "anime_min_resolution": "1080p",
                "anime_min_tag": "HDR",
                "anime_exclude_tags": ["DV"],
                "anime_require_cr": True,
            },
        )
        assert pol_res.status_code == 200
        pol_body = pol_res.json()
        assert pol_body["min_resolution"] == "2160p"
        assert pol_body["min_tag"] == "SDR"
        assert pol_body["exclude_tags"] == ["DV"]

        ov = client.get("/api/library/overview").json()
        assert all(j["name"] != "gap_scan" for j in ov["jobs"])


def test_complete_pack_staging_delayed_move_and_cd2_cleanup(tmp_path: Path, monkeypatch) -> None:
    import time as _time

    c = build_container(Database(tmp_path / "data" / "app.db"), data_dir=tmp_path / "data")
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.settings_repo.patch("mode", {"auto_download_dry_run": False, "qb_manager_dry_run": False, "cd2_cleanup_dry_run": False})
    c.settings_repo.patch("download_target", {"min_free_disk_gb": 50, "balance_mode": "load_balance", "large_torrent_gb": 15})
    save_chase_targets(
        c.settings_repo,
        [
            {"id": 1, "qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "size_role": "small"},
            {"id": 2, "qb_client": "qb-primary", "category": "pack", "save_path": "/8t/temp", "size_role": "pack"},
        ],
    )
    targets = c.settings_repo.get("download_targets")["items"]
    metrics = {
        "id:1": {"enabled": True, "reachable": True, "effective_free_bytes": 150 * 1024**3, "unfinished_chase_count": 0},
        "id:2": {"enabled": True, "reachable": True, "effective_free_bytes": 5000 * 1024**3, "unfinished_chase_count": 0},
    }

    # 2-episode airing premiere (6 GB) goes to SSD real-time sync path; 8 GB anime complete pack & 60 GB TV complete pack go to /8t/temp staging
    ep2_tgt, _, _ = choose_chase_target(targets, required_bytes=6 * 1024**3, is_large_pack=False, large_torrent_gb=15, client_metrics=metrics)
    pack_small_tgt, _, _ = choose_chase_target(targets, required_bytes=8 * 1024**3, is_large_pack=True, large_torrent_gb=15, client_metrics=metrics)
    pack_big_tgt, _, _ = choose_chase_target(targets, required_bytes=60 * 1024**3, is_large_pack=True, large_torrent_gb=15, client_metrics=metrics)
    assert ep2_tgt is not None and ep2_tgt["save_path"] == "/downloads/web" and ep2_tgt["category"] == "web"
    assert pack_small_tgt is not None and pack_small_tgt["save_path"] == "/8t/temp" and pack_small_tgt["category"] == "pack"
    assert pack_big_tgt is not None and pack_big_tgt["save_path"] == "/8t/temp" and pack_big_tgt["category"] == "pack"

    # Configure category rule for 'pack': delay 0h, seed fixed 0m, move_after_hours 2h -> /8t/send
    c.qb_repo.upsert_rule(
        {
            "client_name": "qb-primary",
            "category": "pack",
            "delay_start_hours": 0,
            "seed_mode": "fixed",
            "seed_fixed_minutes": 0,
            "move_after_hours": 2.0,
            "move_target_dir": "/8t/send",
            "enabled": True,
        }
    )
    c.settings_repo.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "path_mappings": [{"local_prefix": "/8t/send", "cloud_prefix": "/cloud_drive/send"}],
            "cleanup_targets": [{"client_name": "qb-primary", "category": "pack"}],
            "require_seeding_stopped": True,
            "min_completed_minutes": 0,
            "delete_files": True,
        },
    )

    now_ts = int(_time.time())
    pack_torrent = _StubTorrent(
        hash="hpack1",
        name="Big.Pack.Show.S01.2026.2160p.HDR-[tmdb=9500]",
        category="pack",
        save_path="/8t/temp",
        state="stoppedUP",
        progress=1.0,
        size=60 * 1024**3,
        total_size=60 * 1024**3,
        completion_on=now_ts - 3 * 3600,
    )
    moved_calls: list[tuple[str, str]] = []
    deleted_calls: list[tuple[str, bool]] = []
    cd2_verify_calls: list[str] = []

    class _StagePool(_StubQbPool):
        def list_torrent_trackers(self, _cfg: dict[str, Any], _h: str) -> list[dict[str, Any]]:
            return [{"url": "https://pt.example/announce", "tier": 0, "status": 2, "msg": ""}]

        def pause_torrent(self, _cfg: dict[str, Any], _h: str) -> None:
            pass

        def set_location(self, _cfg: dict[str, Any], h: str, loc: str) -> None:
            moved_calls.append((h, loc))
            pack_torrent.save_path = loc

        def list_torrent_files(self, _cfg: dict[str, Any], _h: str) -> list[Any]:
            return [
                SimpleNamespace(name="Big.Pack.S01E01-[tmdb=9500].mkv", size=2_000_000_000, priority=0),
                SimpleNamespace(name="Big.Pack.S01E02-[tmdb=9500].mkv", size=2_500_000_000, priority=1),
            ]

        def delete_torrent(self, _cfg: dict[str, Any], h: str, *, delete_files: bool = True) -> None:
            deleted_calls.append((h, delete_files))

    class _StageCd2(_StubCd2):
        def list_backups(self) -> list[dict[str, Any]]:
            return [{"source_path": "/mnt/8t/send", "dest_path": "/cloud_drive/send"}]

        def verify_file_uploaded(self, cloud_path: str, expected_size: int, **_kw: Any) -> dict[str, Any]:
            cd2_verify_calls.append(cloud_path)
            return {"verified": True, "cloud_path": cloud_path, "cloud_size": expected_size}

    pool = _StagePool([pack_torrent], free_bytes=120 * 1024**3)
    c.qb_manager_service.qb_pool = pool  # type: ignore[assignment]
    c.cd2_cleanup_service.qb_pool = pool  # type: ignore[assignment]
    monkeypatch.setattr(c.cd2_cleanup_service, "get_client", lambda: _StageCd2())

    # Step A: While still in /8t/temp, CD2 cleanup waits in 'waiting_move' without touching CD2 or deleting
    cd2_wait = c.cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=False)
    assert cd2_wait["deleted"] == 0
    assert cd2_wait["items"][0]["status"] == "waiting_move"
    assert cd2_verify_calls == []
    assert deleted_calls == []

    # Step B: qB manager moves completed pack after 2h -> /8t/send
    qb_res = c.qb_manager_service.run_cycle()
    assert moved_calls == [("hpack1", "/8t/send")]
    assert any(a["action"] == "move" for a in qb_res["actions"])

    # Step C: Now in /8t/send and stoppedUP -> CD2 verifies ONLY priority!=0 file (E02) & deletes torrent + files
    cd2_done = c.cd2_cleanup_service.check_and_cleanup(execute=True, respect_cooldown=False)
    assert cd2_done["deleted"] == 1
    assert cd2_verify_calls == ["/cloud_drive/send/Big.Pack.S01E02-[tmdb=9500].mkv"]
    assert deleted_calls == [("hpack1", True)]

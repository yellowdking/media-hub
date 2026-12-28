"""Full end-to-end isolated lifecycle simulation tests (Ep1->end, mid-season->pack, CD2 anti-risk-control, dead-tracker & hold recovery)."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.clients.clouddrive2 import CloudDrive2Client, _encode_str, _encode_varint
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


def _make_torrent(name: str, files: list[tuple[str, int]]) -> tuple[bytes, str]:
    info: dict[str, Any] = {
        "name": name,
        "piece length": 16384,
        "pieces": b"0" * 20,
    }
    if len(files) == 1 and "/" not in files[0][0]:
        info["length"] = files[0][1]
    else:
        info["files"] = [{"length": sz, "path": p.split("/")} for p, sz in files]
    info_bytes = _bencode(info)
    t_bytes = _bencode({"announce": "https://pt.sim/announce", "info": info})
    return t_bytes, hashlib.sha1(info_bytes).hexdigest().lower()


def _wrap_pb(field_no: int, inner: bytes) -> bytes:
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(inner)) + inner


class _StatefulSimEnv:
    """Isolated deterministic simulator for PT RSS, qBittorrent, TMDB, Emby, and CloudDrive2."""

    def __init__(self, tmdb_client: Any) -> None:
        self.now_ts = int(time.time())
        self.rss_items: dict[str, list[dict[str, Any]]] = {"PT1": []}
        self.torrent_blobs: dict[str, tuple[bytes, str, str, list[tuple[str, int]]]] = {}

        # Stateful QB
        self.torrents: dict[str, dict[str, Any]] = {}
        self.trackers: dict[str, list[dict[str, Any]]] = {}

        # Stateful TMDB
        self.tmdb = tmdb_client

        # Stateful Emby (LAN only)
        self.emby_series: dict[str, dict[str, Any]] = {}
        self.emby_episodes: dict[str, list[dict[str, Any]]] = {}

        # Stateful CloudDrive2 + RPC call telemetry
        self.cd2_files: dict[str, int] = {}
        self.cd2_uploading: list[str] = []
        self.cd2_rpc_counts = {
            "BackupGetAll": 0,
            "GetUploadFileList": 0,
            "FindFileByPath": 0,
            "list_sub_files": 0,
            "list_sub_files_force": 0,
            "discover_cloud_folders": 0,
        }

    def publish_rss(
        self,
        *,
        guid: str,
        raw_title: str,
        files: list[tuple[str, int]],
        dl_url: str,
        feed: str = "PT1",
    ) -> str:
        t_name = files[0][0].split("/", 1)[0] if "/" in files[0][0] else raw_title
        t_bytes, t_hash = _make_torrent(t_name, files)
        self.torrent_blobs[dl_url] = (t_bytes, t_hash, t_name, files)
        total_bytes = sum(sz for _, sz in files)
        self.rss_items.setdefault(feed, []).append(
            {
                "guid_key": guid,
                "title": raw_title,
                "category": "",
                "pub_date": "2026-12-14",
                "download_url": dl_url,
                "enclosure_bytes": total_bytes,
            }
        )
        return t_hash

    def install_mocks(self, container: Any, monkeypatch: Any) -> None:
        from app.clients import qbittorrent as qb_mod
        from app.clients.emby import EmbyClient
        from app.clients.rss import RssClient

        env = self

        # RSS fetch mock
        def fake_fetch_feed(_self: Any, url: str, *, feed_id: int, proxy: str | None = None) -> list[Any]:
            return [SimpleNamespace(**it) for it in env.rss_items.get("PT1", [])]

        monkeypatch.setattr(RssClient, "fetch_feed", fake_fetch_feed)

        # .torrent download mock
        def fake_dl_torrent(url: str, *, proxy: str = "", timeout: float = 20.0) -> bytes | None:
            blob = env.torrent_blobs.get(url)
            return blob[0] if blob else None

        monkeypatch.setattr(qb_mod, "download_torrent_bytes", fake_dl_torrent)

        # TMDB client mock
        monkeypatch.setattr(container.tmdb_resolver, "get_tmdb_client", lambda: env.tmdb)

        # QB Pool mocks
        def fake_add_torrent(
            cfg: dict[str, Any],
            *,
            urls: str = "",
            torrent_bytes: bytes | None = None,
            proxy: str = "",
            fetch_url: bool = True,
            category: str = "",
            save_path: str = "",
            is_paused: bool = True,
            tags: list[str] | None = None,
            poll_attempts: int = 25,
            poll_interval: float = 0.3,
        ) -> str:
            blob = env.torrent_blobs[urls]
            _, t_hash, t_name, files = blob
            env.torrents[t_hash] = {
                "hash": t_hash,
                "name": t_name,
                "category": category,
                "save_path": save_path.rstrip("/"),
                "state": "stoppedDL" if is_paused else "downloading",
                "progress": 0.0,
                "total_size": sum(sz for _, sz in files),
                "added_on": env.now_ts - 7200,
                "completion_on": 0,
                "tags": "",
                "files": [{"name": fn, "size": sz} for fn, sz in files],
            }
            env.trackers[t_hash] = [{"tier": 0, "status": 2, "url": "https://pt.sim/announce", "msg": ""}]
            return t_hash

        def fake_list_torrents(_cfg: dict[str, Any], status_filter: str | None = None) -> list[SimpleNamespace]:
            return [SimpleNamespace(**{k: v for k, v in td.items() if k != "files"}) for td in env.torrents.values()]

        def fake_list_files(_cfg: dict[str, Any], t_hash: str) -> list[SimpleNamespace]:
            td = env.torrents.get(t_hash)
            return [SimpleNamespace(**f) for f in (td["files"] if td else [])]

        def fake_list_trackers(_cfg: dict[str, Any], t_hash: str) -> list[dict[str, Any]]:
            return env.trackers.get(t_hash, [])

        def fake_rename_file(_cfg: dict[str, Any], t_hash: str, old_p: str, new_p: str) -> None:
            td = env.torrents[t_hash]
            for f in td["files"]:
                if f["name"] == old_p:
                    f["name"] = new_p

        def fake_rename_folder(_cfg: dict[str, Any], t_hash: str, old_p: str, new_p: str) -> None:
            td = env.torrents[t_hash]
            prefix = old_p + "/"
            for f in td["files"]:
                if f["name"].startswith(prefix):
                    f["name"] = new_p + "/" + f["name"][len(prefix) :]
            if td["name"] == old_p:
                td["name"] = new_p

        def fake_resume(_cfg: dict[str, Any], t_hash: str) -> None:
            td = env.torrents[t_hash]
            td["state"] = "downloading"

        def fake_pause(_cfg: dict[str, Any], t_hash: str) -> None:
            td = env.torrents[t_hash]
            td["state"] = "stoppedUP" if td["progress"] >= 1.0 else "stoppedDL"

        def fake_delete(_cfg: dict[str, Any], t_hash: str, delete_files: bool = True) -> None:
            env.torrents.pop(t_hash, None)
            env.trackers.pop(t_hash, None)

        monkeypatch.setattr(container.qb_pool, "add_torrent", fake_add_torrent)
        monkeypatch.setattr(container.qb_pool, "list_torrents", fake_list_torrents)
        monkeypatch.setattr(container.qb_pool, "list_torrent_files", fake_list_files)
        monkeypatch.setattr(container.qb_pool, "list_torrent_trackers", fake_list_trackers)
        monkeypatch.setattr(container.qb_pool, "rename_file", fake_rename_file)
        monkeypatch.setattr(container.qb_pool, "rename_folder", fake_rename_folder)
        monkeypatch.setattr(container.qb_pool, "resume_torrent", fake_resume)
        monkeypatch.setattr(container.qb_pool, "pause_torrent", fake_pause)
        monkeypatch.setattr(container.qb_pool, "delete_torrent", fake_delete)

        # Emby mocks
        monkeypatch.setattr(EmbyClient, "get_libraries", lambda self: [{"Name": "剧集", "Locations": ["/media/embymedia/cnshow"], "CollectionType": "tvshows"}])
        monkeypatch.setattr(EmbyClient, "list_series", lambda self: list(env.emby_series.values()))
        monkeypatch.setattr(
            EmbyClient,
            "list_series_episodes",
            lambda self, sid: [
                {
                    "emby_series_id": sid,
                    "season": ep["ParentIndexNumber"],
                    "episode": ep["IndexNumber"],
                    "path": ep["Path"],
                    "resolution": "2160p" if "2160p" in ep["Path"] else "1080p",
                    "is_hdr": "HDR" in ep["Path"],
                    "is_hfr": False,
                }
                for ep in env.emby_episodes.get(sid, [])
            ],
        )

        def fake_list_all_eps(self: Any, page_size: int = 2000) -> list[dict[str, Any]]:
            out = []
            for sid, eps in env.emby_episodes.items():
                for ep in eps:
                    out.append(
                        {
                            "emby_series_id": sid,
                            "season": ep["ParentIndexNumber"],
                            "episode": ep["IndexNumber"],
                            "path": ep["Path"],
                            "resolution": "2160p" if "2160p" in ep["Path"] else "1080p",
                            "is_hdr": "HDR" in ep["Path"],
                            "is_hfr": False,
                        }
                    )
            return out

        monkeypatch.setattr(EmbyClient, "list_all_episodes_paginated", fake_list_all_eps)

        # CD2 real protobuf BackupGetAll + GetUploadFileList + FindFileByPath + strict traversal telemetry
        fake_cd2 = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")

        def fake_call(method: str, payload: bytes = b"") -> list[bytes]:
            if method == "BackupGetAll":
                env.cd2_rpc_counts["BackupGetAll"] += 1
                dest = _encode_str(1, "/cloud_drive/media_tidy") + _encode_varint((2 << 3) | 0) + _encode_varint(1)
                backup = _encode_str(1, "/media/web") + _wrap_pb(2, dest)
                b_status = _wrap_pb(1, backup) + _encode_varint((4 << 3) | 0) + _encode_varint(1)
                return [_wrap_pb(1, b_status)]
            if method == "GetUploadFileList":
                env.cd2_rpc_counts["GetUploadFileList"] += 1
                if not env.cd2_uploading:
                    return [b""]
                msg = b""
                for up in env.cd2_uploading:
                    msg += _wrap_pb(1, _encode_str(1, up))
                return [msg]
            return []

        def fake_find_by_path(cpath: str) -> dict[str, Any] | None:
            env.cd2_rpc_counts["FindFileByPath"] += 1
            norm = "/" + cpath.lstrip("/")
            if norm in env.cd2_files:
                return {
                    "id": "fid",
                    "name": norm.rsplit("/", 1)[-1],
                    "full_path": norm,
                    "size": env.cd2_files[norm],
                    "file_type": 1,
                    "is_dir": False,
                }
            return None

        def fake_list_sub(cdir: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
            env.cd2_rpc_counts["list_sub_files"] += 1
            if force_refresh:
                env.cd2_rpc_counts["list_sub_files_force"] += 1
            return []

        def fake_discover() -> dict[str, Any]:
            env.cd2_rpc_counts["discover_cloud_folders"] += 1
            return {"cloud_roots": ["/cloud_drive"], "cloud_dirs": ["/cloud_drive", "/cloud_drive/media_tidy", "/cloud_drive/embymedia"]}

        monkeypatch.setattr(fake_cd2, "_call", fake_call)
        monkeypatch.setattr(fake_cd2, "find_file_by_path", fake_find_by_path)
        monkeypatch.setattr(fake_cd2, "list_sub_files", fake_list_sub)
        monkeypatch.setattr(fake_cd2, "discover_cloud_folders", fake_discover)
        monkeypatch.setattr(container.cd2_cleanup_service, "get_client", lambda: fake_cd2)

    def complete_torrent(self, t_hash: str) -> None:
        td = self.torrents[t_hash]
        td["progress"] = 1.0
        td["state"] = "uploading"
        td["completion_on"] = self.now_ts - 600


class _SimTmdbClient:
    def __init__(self) -> None:
        self.ended_ids: set[int] = set()
        self.season_eps: dict[tuple[int, int], list[int]] = {}

    def search_tv(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        db = {
            "新星传说": [{"id": 91001, "name": "新星传说", "original_name": "Nova Legend", "first_air_date": "2026-01-01", "genre_ids": [18], "popularity": 90.0}],
            "Nova Legend": [{"id": 91001, "name": "新星传说", "original_name": "Nova Legend", "first_air_date": "2026-01-01", "genre_ids": [18], "popularity": 90.0}],
            "异界迷途": [{"id": 92002, "name": "异界迷途", "original_name": "Isekai Stray", "first_air_date": "2026-04-01", "genre_ids": [16], "origin_country": ["JP"], "original_language": "ja", "popularity": 85.0}],
            "Isekai Stray": [{"id": 92002, "name": "异界迷途", "original_name": "Isekai Stray", "first_air_date": "2026-04-01", "genre_ids": [16], "origin_country": ["JP"], "original_language": "ja", "popularity": 85.0}],
            "歧义双生": [
                {"id": 93001, "name": "歧义双生", "original_name": "Dual A", "first_air_date": "2026-01-01", "genre_ids": [18], "popularity": 30.0},
                {"id": 93002, "name": "歧义双生", "original_name": "Dual B", "first_air_date": "2026-01-01", "genre_ids": [18], "popularity": 28.0},
            ],
        }
        return list(db.get(query, []))

    def search_movie(self, query: str, year: int | None = None) -> list[dict[str, Any]]:
        return []

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        status = "Ended" if tmdb_id in self.ended_ids else "Returning Series"
        if tmdb_id == 91001:
            return {"id": 91001, "name": "新星传说", "original_name": "Nova Legend", "first_air_date": "2026-01-01", "genres": [{"id": 18}], "status": status, "number_of_seasons": 1}
        if tmdb_id == 92002:
            return {"id": 92002, "name": "异界迷途", "original_name": "Isekai Stray", "first_air_date": "2026-04-01", "genres": [{"id": 16}], "origin_country": ["JP"], "original_language": "ja", "status": status, "number_of_seasons": 2}
        return {"id": tmdb_id, "name": "歧义双生", "original_name": "Dual B", "first_air_date": "2026-01-01", "genres": [{"id": 18}], "status": "Returning Series", "number_of_seasons": 1}

    def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
        return [{"episode_number": n} for n in self.season_eps.get((tmdb_id, season_number), [])]


def test_full_isolated_e2e_lifecycle_simulation(tmp_path: Path, monkeypatch: Any) -> None:
    app = create_app(db_path=tmp_path / "sim.db", start_scheduler=False)
    c = app.state.container
    tmdb = _SimTmdbClient()
    env = _StatefulSimEnv(tmdb)
    env.install_mocks(c, monkeypatch)

    with TestClient(app) as client:
        # Configure live system settings (zero dry-run) via real REST endpoints
        client.put(
            "/api/library/mode",
            json={
                "auto_download_dry_run": False,
                "qb_manager_dry_run": False,
                "renamer_dry_run": False,
                "cd2_cleanup_dry_run": False,
            },
        )
        client.put(
            "/api/library/settings",
            json={
                "tmdb": {"api_key": "sim_key"},
                "emby": {"url": "http://127.0.0.1:8096", "api_key": "emby_key"},
                "clouddrive2": {
                    "enabled": True,
                    "url": "http://127.0.0.1:19798",
                    "api_token": "cd2_tok",
                    "require_seeding_stopped": True,
                    "min_completed_minutes": 1,
                    "delete_files": True,
                    "cleanup_targets": [{"client_name": "QB1", "category": "web"}],
                },
            },
        )
        client.post("/api/downloader/clients", json={"name": "QB1", "host": "http://127.0.0.1:8080"})
        client.put("/api/downloader/target", json={"qb_client": "QB1", "category": "web", "save_path": "/downloads/web", "add_paused": True})
        c.settings_repo.patch("hotlist", {"enabled": False})
        c.settings_repo.patch("chase_policy", {"auto_ep1_tv_donghua": True})
        client.post(
            "/api/downloader/rules",
            json={"client_name": "QB1", "category": "web", "delay_start_hours": 0.5, "seed_mode": "fixed", "seed_fixed_minutes": 0},
        )
        feed = client.post("/api/rss/feeds", json={"name": "PT1", "url": "https://pt.sim/rss.xml", "interval_seconds": 600}).json()

        def poll_next() -> dict[str, Any]:
            # Simulate >= 5 min PT RSS polling tick without tripping 300s cooldown guard
            with c.db.transaction() as conn:
                conn.execute("UPDATE rss_feeds SET last_fetched_at = NULL WHERE id = ?", (feed["id"],))
            return c.wall_service.poll_feed(feed["id"], force=True)

        # =========================================================================
        # LIFECYCLE A: Show starts from Ep 1 -> chase -> SDR->HDR wash -> CD2 tier-2 -> finale skips same-spec pack -> Ended -> BluRay REMUX pack upgrade
        # =========================================================================
        # A1: S01E01 2160p HDR appears -> auto-subscribes -> pushed paused -> pre-renamed -> resumed
        h_a1 = env.publish_rss(
            guid="a1",
            raw_title="[电视剧]Nova Legend S01E01 2026 2160p WEB-DL H265 HDR-PTWEB[新星传说 第01集][4.0 GB]",
            files=[("Nova.Legend.S01.2026.2160p.WEB-DL.H265.HDR-PTWEB/Nova.Legend.S01E01.2026.2160p.WEB-DL.H265.HDR-PTWEB.mkv", 4_000_000_000)],
            dl_url="https://pt.sim/dl/a1.torrent",
        )
        res = poll_next()
        assert res["auto_download"]["pushed"] == 1
        assert h_a1 in env.torrents
        # Verify pre-download rename stamped -[tmdb=91001] BEFORE download started
        assert "[tmdb=91001]" in env.torrents[h_a1]["files"][0]["name"]

        # QBManager starts paused torrent
        qb_rep = c.qb_manager_service.run_cycle()
        assert qb_rep["clients"]["QB1"]["started"] == 1
        assert env.torrents[h_a1]["state"] == "downloading"

        # A1 completes -> CD2 upload queue shows it's still uploading -> MUST skip cleanup without touching cloud
        env.complete_torrent(h_a1)
        c.qb_manager_service.run_cycle()  # fixed 0 min stops seeding immediately -> stoppedUP
        assert env.torrents[h_a1]["state"] == "stoppedUP"
        env.cd2_uploading = [f"/downloads/web/{env.torrents[h_a1]['files'][0]['name']}"]
        cd2_up = c.cd2_cleanup_service.check_and_cleanup(execute=True)
        assert cd2_up["items"][0]["status"] == "uploading"
        assert h_a1 in env.torrents

        # Upload finishes, AND CMS already moved the file from /cloud_drive/media_tidy into /cloud_drive/embymedia/cnshow/... & created .strm!
        env.cd2_uploading = []
        env.emby_series["sid_91001"] = {
            "Id": "sid_91001",
            "Name": "新星传说",
            "ProviderIds": {"Tmdb": "91001"},
            "Path": "/media/embymedia/cnshow/X-新星传说 (2026) [tmdb=91001]",
            "Status": "Continuing",
            "ProductionYear": 2026,
        }
        env.emby_episodes["sid_91001"] = [
            {
                "ParentIndexNumber": 1,
                "IndexNumber": 1,
                "Path": "/media/embymedia/cnshow/X-新星传说 (2026) [tmdb=91001]/Season 01/新星传说 (2026) - S01E01 - 2160p - WEB-DL - H265.strm",
            }
        ]
        # Only the organized cloud video exists on 115 (media_tidy no longer has it!)
        env.cd2_files["/cloud_drive/embymedia/cnshow/X-新星传说 (2026) [tmdb=91001]/Season 01/新星传说 (2026) - S01E01 - 2160p - WEB-DL - H265.mkv"] = 4_000_000_000

        cd2_ok = c.cd2_cleanup_service.check_and_cleanup(execute=True)
        assert cd2_ok["verified"] == 1 and cd2_ok["deleted"] == 1
        assert h_a1 not in env.torrents
        # Zero 115 directory traversals (zero GetSubFiles, zero force_refresh, zero discover_cloud_folders!)
        assert env.cd2_rpc_counts["list_sub_files"] == 0
        assert env.cd2_rpc_counts["list_sub_files_force"] == 0
        assert env.cd2_rpc_counts["discover_cloud_folders"] == 0

        # A2: S01E02 arrives first as 2160p SDR fallback (paused 0%), then upgrades to 2160p HDR -> immediate deletion saves bandwidth!
        c.library_service.sync_emby_library()
        h_a2_sdr = env.publish_rss(
            guid="a2_sdr",
            raw_title="[电视剧]Nova Legend S01E02 2026 2160p WEB-DL H265-PTWEB[新星传说 第02集][2.5 GB]",
            files=[("Nova.Legend.S01.2026.2160p.WEB-DL.H265-PTWEB/Nova.Legend.S01E02.2026.2160p.WEB-DL.H265-PTWEB.mkv", 2_500_000_000)],
            dl_url="https://pt.sim/dl/a2_sdr.torrent",
        )
        assert poll_next()["auto_download"]["pushed"] == 1
        h_a2_hdr = env.publish_rss(
            guid="a2_hdr",
            raw_title="[电视剧]Nova Legend S01E02 2026 2160p WEB-DL H265 HDR-PTWEB[新星传说 第02集][4.1 GB]",
            files=[("Nova.Legend.S01.2026.2160p.WEB-DL.H265.HDR-PTWEB/Nova.Legend.S01E02.2026.2160p.WEB-DL.H265.HDR-PTWEB.mkv", 4_100_000_000)],
            dl_url="https://pt.sim/dl/a2_hdr.torrent",
        )
        assert poll_next()["auto_download"]["upgraded"] == 1
        assert h_a2_sdr not in env.torrents
        env.complete_torrent(h_a2_hdr)
        c.wall_service.cleanup_superseded()

        # Sync A2 HDR into Emby; now E01 & E02 are in Emby as 2160p HDR
        env.emby_episodes["sid_91001"].append(
            {
                "ParentIndexNumber": 1,
                "IndexNumber": 2,
                "Path": "/media/embymedia/cnshow/X-新星传说 (2026) [tmdb=91001]/Season 01/新星传说 (2026) - S01E02 - 2160p - WEB-DL - HDR - H265.strm",
            }
        )
        env.torrents.clear()
        c.library_service.sync_emby_library()

        # A3: Finale S01E03 2160p HDR + same-spec S01 Complete 2160p HDR [全3集] -> MUST download ONLY E03 (skip pack!)
        h_a3 = env.publish_rss(
            guid="a3",
            raw_title="[电视剧]Nova Legend S01E03 2026 2160p WEB-DL H265 HDR-PTWEB[新星传说 第03集][4.2 GB]",
            files=[("Nova.Legend.S01.2026.2160p.WEB-DL.H265.HDR-PTWEB/Nova.Legend.S01E03.mkv", 4_200_000_000)],
            dl_url="https://pt.sim/dl/a3.torrent",
        )
        h_apack_same = env.publish_rss(
            guid="apack_same",
            raw_title="[电视剧]Nova Legend S01 Complete 2026 2160p WEB-DL H265 HDR-PTWEB[新星传说 全3集][12.3 GB]",
            files=[
                (f"Nova.Legend.S01.2026.2160p.WEB-DL.H265.HDR-PTWEB/Nova.Legend.S01E0{i}.mkv", 4_100_000_000)
                for i in (1, 2, 3)
            ],
            dl_url="https://pt.sim/dl/apack_same.torrent",
        )
        res_a3 = poll_next()
        assert res_a3["auto_download"]["pushed"] == 1
        assert h_a3 in env.torrents and h_apack_same not in env.torrents

        # Mark E03 in Emby + TMDB Ended -> moves to completed
        env.emby_episodes["sid_91001"].append(
            {
                "ParentIndexNumber": 1,
                "IndexNumber": 3,
                "Path": "/media/embymedia/cnshow/X-新星传说 (2026) [tmdb=91001]/Season 01/新星传说 (2026) - S01E03 - 2160p - WEB-DL - HDR - H265.strm",
            }
        )
        env.torrents.clear()
        tmdb.ended_ids.add(91001)
        c.library_service.sync_emby_library()
        # Expire catalog cache slightly to trigger TMDB status refresh -> Ended
        with c.db.transaction() as conn:
            conn.execute("UPDATE tmdb_catalog SET fetched_at = '2020-01-01T00:00:00+00:00' WHERE tmdb_id = 91001")
        c.wall_service.sync_subscription_completion_states(refresh_tmdb=True)
        assert c.subs_repo.get(91001, "tv")["status"] == "completed"

        # A4: Superior BluRay REMUX HDR Complete Pack appears -> completed show MUST upgrade!
        h_apack_remux = env.publish_rss(
            guid="apack_remux",
            raw_title="[电视剧]Nova Legend S01 Complete 2026 2160p UHD BluRay REMUX H265 HDR-PTWEB[新星传说 全3集][45.0 GB]",
            files=[
                (f"Nova.Legend.S01.REMUX/Nova.Legend.S01E0{i}.mkv", 15_000_000_000)
                for i in (1, 2, 3)
            ],
            dl_url="https://pt.sim/dl/apack_remux.torrent",
        )
        res_remux = poll_next()
        assert res_remux["auto_download"]["upgraded"] == 1
        assert h_apack_remux in env.torrents

        # =========================================================================
        # LIFECYCLE B: Mid-season anime subscription -> chases Ep 5-6 -> season pack completes missing E01-E04 -> next season revives
        # =========================================================================
        # Subscribed mid-season at E05 (E01..E04 never downloaded!)
        h_b5 = env.publish_rss(
            guid="b5",
            raw_title="[动漫]Isekai Stray S01E05 2026 1080p CR WEB-DL H264 AAC-PTWEB[异界迷途 第05集][1.2 GB]",
            files=[("Isekai.Stray.S01/Isekai.Stray.S01E05.mkv", 1_200_000_000)],
            dl_url="https://pt.sim/dl/b5.torrent",
        )
        poll_next()
        assert h_b5 in env.torrents
        env.emby_series["sid_92002"] = {
            "Id": "sid_92002",
            "Name": "异界迷途",
            "ProviderIds": {"Tmdb": "92002"},
            "Path": "/media/embymedia/anime/Y-异界迷途 (2026) [tmdb=92002]",
            "Status": "Continuing",
            "ProductionYear": 2026,
        }
        env.emby_episodes["sid_92002"] = [
            {"ParentIndexNumber": 1, "IndexNumber": 5, "Path": "/media/embymedia/anime/Y-异界迷途 (2026) [tmdb=92002]/Season 01/S01E05.strm"}
        ]
        env.torrents.clear()
        c.library_service.sync_emby_library()

        # Both S01E06 AND unnumbered S01 Complete [全集] appear (TMDB season has 6 eps!) -> MUST download Complete Pack to backfill E01-E04!
        tmdb.season_eps[(92002, 1)] = [1, 2, 3, 4, 5, 6]
        h_b6 = env.publish_rss(
            guid="b6",
            raw_title="[动漫]Isekai Stray S01E06 2026 1080p CR WEB-DL H264 AAC-PTWEB[异界迷途 第06集][1.2 GB]",
            files=[("Isekai.Stray.S01/Isekai.Stray.S01E06.mkv", 1_200_000_000)],
            dl_url="https://pt.sim/dl/b6.torrent",
        )
        h_bpack = env.publish_rss(
            guid="bpack",
            raw_title="[动漫]Isekai Stray S01 Complete 2026 1080p CR WEB-DL H264 AAC-PTWEB[异界迷途 全集][7.2 GB]",
            files=[(f"Isekai.Stray.S01/Isekai.Stray.S01E0{i}.mkv", 1_200_000_000) for i in range(1, 7)],
            dl_url="https://pt.sim/dl/bpack.torrent",
        )
        res_b = poll_next()
        assert res_b["auto_download"]["pushed"] == 1
        assert h_bpack in env.torrents and h_b6 not in env.torrents

        # Mark season 1 complete & Ended in Emby/TMDB, then next year S02E01 Baha arrives -> revives to active & grabs Baha, then CR upgrades!
        for i in range(1, 7):
            env.emby_episodes["sid_92002"].append(
                {"ParentIndexNumber": 1, "IndexNumber": i, "Path": f"/media/embymedia/anime/Y-异界迷途 (2026) [tmdb=92002]/Season 01/S01E0{i}.strm"}
            )
        env.torrents.clear()
        tmdb.ended_ids.add(92002)
        c.library_service.sync_emby_library()
        with c.db.transaction() as conn:
            conn.execute("UPDATE tmdb_catalog SET fetched_at = '2020-01-01T00:00:00+00:00' WHERE tmdb_id = 92002")
        c.wall_service.sync_subscription_completion_states(refresh_tmdb=True)
        assert c.subs_repo.get(92002, "tv")["status"] == "completed"

        tmdb.ended_ids.discard(92002)
        h_bs2_baha = env.publish_rss(
            guid="bs2_baha",
            raw_title="[动漫]Isekai Stray S02E01 2027 1080p Baha WEB-DL H264 AAC-PTWEB[异界迷途 第二季 第01集][0.6 GB]",
            files=[("Isekai.Stray.S02/Isekai.Stray.S02E01.mkv", 600_000_000)],
            dl_url="https://pt.sim/dl/bs2_baha.torrent",
        )
        res_bs2 = poll_next()
        assert c.subs_repo.get(92002, "tv")["status"] == "active"
        assert res_bs2["auto_download"]["pushed"] == 1 and h_bs2_baha in env.torrents

        # =========================================================================
        # LIFECYCLE C: Dead tracker auto-cleanup & ambiguous torrent pause-hold -> manual resolve -> pre-rename & resume
        # =========================================================================
        # Simulate torrent started downloading and receiving dead tracker error -> QbManager auto-cleans
        env.torrents[h_bs2_baha]["state"] = "stalledDL"
        env.trackers[h_bs2_baha] = [{"tier": 0, "status": 4, "url": "https://pt.sim/announce", "msg": "torrent not exists"}]
        dead_rep = c.qb_manager_service.run_cycle()
        assert dead_rep["clients"]["QB1"]["cleaned_dead"] == 1
        assert h_bs2_baha not in env.torrents

        # Ambiguous show added directly to QB paused -> QbManager holds it -> manual resolve renames + resumes
        h_amb = "a" * 40
        env.torrents[h_amb] = {
            "hash": h_amb,
            "name": "Dual.Title.S01.2026.2160p.WEB-DL-PTWEB",
            "category": "web",
            "save_path": "/downloads/web",
            "state": "stoppedDL",
            "progress": 0.0,
            "total_size": 3_000_000_000,
            "added_on": env.now_ts - 7200,
            "completion_on": 0,
            "tags": "",
            "files": [{"name": "Dual.Title.S01.2026.2160p.WEB-DL-PTWEB/Dual.Title.S01E01.2160p.WEB-DL-PTWEB.mkv", "size": 3_000_000_000}],
        }
        hold_rep = c.qb_manager_service.run_cycle()
        assert hold_rep["clients"]["QB1"]["held"] == 1
        pends = client.get("/api/wall").json()["pending_qb"]
        assert len(pends) == 1

        res_manual = client.post(
            "/api/wall/identify/resolve",
            json={
                "ident_id": pends[0]["id"],
                "tmdb_id": 93002,
                "tmdb_kind": "tv",
                "category": "tv",
                "resume_now": True,
            },
        ).json()
        assert res_manual["resumed"] == 1
        assert "[tmdb=93002]" in env.torrents[h_amb]["files"][0]["name"]
        assert env.torrents[h_amb]["state"] == "downloading"

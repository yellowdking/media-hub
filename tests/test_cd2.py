"""CloudDrive2 protobuf encoder/decoder, path mapping, and cleanup service tests."""

import struct
import time
from pathlib import Path
from types import SimpleNamespace

from app.clients.clouddrive2 import (
    CloudDrive2Client,
    _encode_str,
    _encode_varint,
    parse_cloud_file,
    parse_grpc_web_response,
)
from app.db.connection import Database
from app.db.repos import (
    DownloadsRepo,
    EmbyRepo,
    QbRepo,
    RenamerRepo,
    SettingsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.services.cd2_cleanup_service import Cd2CleanupService
from app.services.cd2_emby_verifier import align_emby_dir_to_cloud_dirs, map_local_to_cloud
from app.services.tmdb_resolver import TmdbResolver


class _FakeCd2Client:
    def verify_file_uploaded(
        self,
        cloud_path: str,
        expected_size: int,
        *,
        dir_cache: dict[str, list[dict]] | None = None,
    ) -> dict:
        if cloud_path == "/cloud/media/Show.S01E01/Show.S01E01.mkv":
            return {
                "verified": True,
                "cloud_path": cloud_path,
                "cloud_size": expected_size,
                "expected_size": expected_size,
                "reason": "已秒传完成",
            }
        return {
            "verified": False,
            "cloud_path": cloud_path,
            "cloud_size": 0,
            "expected_size": expected_size,
            "reason": "网盘未找到该文件",
        }


class _FakeQbPool:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, bool]] = []

    def list_torrents(self, cfg: dict) -> list[SimpleNamespace]:
        if cfg.get("name") == "QBKeep":
            return [
                SimpleNamespace(
                    hash="t_other_client",
                    name="Show.S01E01.mkv",
                    category="web",
                    state="stoppedUP",
                    progress=1.0,
                    completion_on=int(time.time()) - 600,
                    save_path="/downloads/tv/Show.S01E01",
                )
            ]
        return [
            SimpleNamespace(
                hash="t_ready",
                name="Show.S01E01.mkv",
                category="web",
                state="stoppedUP",
                progress=1.0,
                completion_on=int(time.time()) - 600,
                save_path="/downloads/tv/Show.S01E01",
            ),
            SimpleNamespace(
                hash="t_missing",
                name="Missing.S01E01.mkv",
                category="web",
                state="stoppedUP",
                progress=1.0,
                completion_on=int(time.time()) - 600,
                save_path="/downloads/tv/Missing.S01E01",
            ),
            SimpleNamespace(
                hash="t_keep_cat",
                name="Keep.S01E01.mkv",
                category="keep",
                state="stoppedUP",
                progress=1.0,
                completion_on=int(time.time()) - 600,
                save_path="/downloads/tv/Show.S01E01",
            ),
        ]

    def list_torrent_files(self, cfg: dict, t_hash: str) -> list[SimpleNamespace]:
        if t_hash in ("t_ready", "t_keep_cat", "t_other_client"):
            return [SimpleNamespace(name="Show.S01E01.mkv", size=4_000_000_000)]
        return [SimpleNamespace(name="Missing.S01E01.mkv", size=2_000_000_000)]

    def delete_torrent(self, cfg: dict, t_hash: str, *, delete_files: bool = True) -> None:
        self.deleted.append((t_hash, delete_files))


def test_cd2_grpc_web_protobuf_roundtrip() -> None:
    msg = (
        _encode_str(1, "fid-1")
        + _encode_str(2, "Movie.mkv")
        + _encode_str(3, "/cloud/media/Movie.mkv")
        + _encode_varint((4 << 3) | 0)
        + _encode_varint(123456789)
        + _encode_varint((5 << 3) | 0)
        + _encode_varint(1)
    )
    frame = b"\x00" + struct.pack(">I", len(msg)) + msg
    trailer = b"grpc-status: 0\r\ngrpc-message: OK\r\n"
    raw = frame + b"\x80" + struct.pack(">I", len(trailer)) + trailer

    msgs, status, _ = parse_grpc_web_response(raw)
    assert status == 0
    assert len(msgs) == 1
    cf = parse_cloud_file(msgs[0])
    assert cf["name"] == "Movie.mkv"
    assert cf["size"] == 123456789
    assert cf["is_dir"] is False
    # Ensure CloudDrive2Client exposes safe read-only verification RPCs
    assert hasattr(CloudDrive2Client, "find_file_by_path")
    assert hasattr(CloudDrive2Client, "list_sub_files")
    assert hasattr(CloudDrive2Client, "verify_file_uploaded")


def test_map_local_to_cloud_and_safe_cleanup(tmp_path: Path, monkeypatch) -> None:
    mappings = [
        {"local_prefix": "/downloads/tv", "cloud_prefix": "/cloud/media"},
        {"local_prefix": "/downloads/upload", "cloud_prefix": "/cloud/upload"},
    ]
    assert map_local_to_cloud("/downloads/tv/Sub", "ep01.mkv", mappings) == "/cloud/media/Sub/ep01.mkv"
    assert map_local_to_cloud("/downloads/upload", "ep02.mkv", mappings) == "/cloud/upload/ep02.mkv"
    assert map_local_to_cloud("/other/path", "ep03.mkv", mappings) is None

    db = Database(tmp_path / "cd2.db")
    sr = SettingsRepo(db)
    sr.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "require_seeding_stopped": True,
            "min_completed_minutes": 1,
            "delete_files": True,
            "path_mappings": mappings,
            "cleanup_targets": [{"client_name": "QBTest", "category": "web"}],
        },
    )
    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    qb_repo.upsert_client(name="QBKeep", host="http://127.0.0.1:8081")
    pool = _FakeQbPool()
    svc = Cd2CleanupService(sr, qb_repo, DownloadsRepo(db), pool)
    monkeypatch.setattr(svc, "get_client", lambda: _FakeCd2Client())

    # Dry-run verifies ready item without deleting
    dry = svc.check_and_cleanup(execute=True)
    assert dry["dry_run"] is True
    assert dry["verified"] == 1
    assert dry["deleted"] == 0
    assert pool.deleted == []

    # Live mode deletes only verified item
    sr.patch("mode", {"cd2_cleanup_dry_run": False})
    live = svc.check_and_cleanup(execute=True)
    assert live["dry_run"] is False
    assert live["verified"] == 1
    assert live["deleted"] == 1
    assert pool.deleted == [("t_ready", True)]


def test_cd2_cloud_api_parse_and_discover(monkeypatch) -> None:
    def _wrap_msg(field_no: int, inner: bytes) -> bytes:
        return _encode_varint((field_no << 3) | 2) + _encode_varint(len(inner)) + inner

    # In proto3, Directory = 0 omits field 5 on wire; File = 1 serializes field 5
    root_cloud = (
        _encode_str(1, "r1")
        + _encode_str(2, "cloud")
        + _encode_str(3, "/cloud")
        + _wrap_msg(9, _encode_str(1, "clouddrive"))
    )
    root_local = (
        _encode_str(1, "r2")
        + _encode_str(2, "media")
        + _encode_str(3, "/media")
        + _wrap_msg(9, _encode_str(1, "LocalFsAPI"))
    )
    file_item = (
        _encode_str(1, "f1")
        + _encode_str(2, "video.mkv")
        + _encode_str(3, "/cloud/tv/video.mkv")
        + _encode_varint((4 << 3) | 0)
        + _encode_varint(987654321)
        + _encode_varint((5 << 3) | 0)
        + _encode_varint(1)
    )
    parsed_cloud = parse_cloud_file(root_cloud)
    parsed_local = parse_cloud_file(root_local)
    parsed_file = parse_cloud_file(file_item)
    assert parsed_cloud["is_dir"] is True
    assert parsed_local["is_dir"] is True
    assert parsed_file["is_dir"] is False
    assert parsed_cloud["cloud_api"] == "clouddrive"
    assert parsed_local["cloud_api"] == "LocalFsAPI"

    client = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")

    def fake_list_sub_files(cloud_dir: str, *, force_refresh: bool = False):
        if cloud_dir == "/":
            return [parsed_cloud, parsed_local]
        if cloud_dir == "/cloud":
            return [
                {"id": "d1", "name": "tv", "full_path": "/cloud/tv", "is_dir": True, "cloud_api": "clouddrive"},
                {"id": "d2", "name": "anime", "full_path": "/cloud/anime", "is_dir": True, "cloud_api": "clouddrive"},
                {"id": "s1", "name": "[Search].mkv", "full_path": "/cloud/[Search].mkv", "is_dir": True, "cloud_api": "clouddrive"},
                {"id": "f1", "name": "readme.txt", "full_path": "/cloud/readme.txt", "is_dir": False},
            ]
        return []

    monkeypatch.setattr(client, "list_sub_files", fake_list_sub_files)
    res = client.discover_cloud_folders()
    assert res["cloud_roots"] == ["/cloud"]
    assert res["cloud_dirs"] == ["/cloud", "/cloud/anime", "/cloud/tv"]


def test_cd2_zero_config_auto_cleanup_without_mappings(tmp_path: Path, monkeypatch) -> None:
    db = Database(tmp_path / "cd2_auto.db")
    sr = SettingsRepo(db)
    sr.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "require_seeding_stopped": True,
            "min_completed_minutes": 1,
            "delete_files": True,
            "path_mappings": [],
            "cleanup_targets": [{"client_name": "QBTest", "category": "web"}],
        },
    )
    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    qb_repo.upsert_client(name="QBKeep", host="http://127.0.0.1:8081")
    pool = _FakeQbPool()
    svc = Cd2CleanupService(sr, qb_repo, DownloadsRepo(db), pool)

    auto_client = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")
    monkeypatch.setattr(auto_client, "list_backups", lambda: [])
    monkeypatch.setattr(auto_client, "list_upload_tasks", lambda: [])
    monkeypatch.setattr(
        auto_client,
        "discover_cloud_folders",
        lambda: {"cloud_roots": ["/cloud"], "cloud_dirs": ["/cloud", "/cloud/tv", "/cloud/upload"]},
    )

    def fake_list_sub(cdir: str, *, force_refresh: bool = False):
        if cdir == "/cloud/tv":
            return [{"name": "Show.S01E01", "full_path": "/cloud/tv/Show.S01E01", "is_dir": True}]
        if cdir == "/cloud/upload":
            return []
        return []

    def fake_verify(cloud_path: str, expected_size: int, *, dir_cache=None):
        if cloud_path == "/cloud/tv/Show.S01E01/Show.S01E01.mkv":
            return {
                "verified": True,
                "cloud_path": cloud_path,
                "cloud_size": expected_size,
                "expected_size": expected_size,
                "reason": "已秒传完成",
            }
        return {
            "verified": False,
            "cloud_path": cloud_path,
            "cloud_size": 0,
            "expected_size": expected_size,
            "reason": "网盘未找到该文件",
        }

    monkeypatch.setattr(auto_client, "list_sub_files", fake_list_sub)
    monkeypatch.setattr(auto_client, "verify_file_uploaded", fake_verify)
    monkeypatch.setattr(svc, "get_client", lambda: auto_client)

    dry = svc.check_and_cleanup(execute=True)
    assert dry["dry_run"] is True
    assert dry["verified"] == 1
    assert dry["deleted"] == 0

    sr.patch("mode", {"cd2_cleanup_dry_run": False})
    live = svc.check_and_cleanup(execute=True)
    assert live["dry_run"] is False
    assert live["verified"] == 1
    assert live["deleted"] == 1
    assert pool.deleted == [("t_ready", True)]


def test_cd2_empty_cleanup_targets_blocks_all_deletions(tmp_path: Path, monkeypatch) -> None:
    db = Database(tmp_path / "cd2_empty_targets.db")
    sr = SettingsRepo(db)
    sr.patch("mode", {"cd2_cleanup_dry_run": False})
    sr.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "require_seeding_stopped": True,
            "min_completed_minutes": 1,
            "delete_files": True,
            "path_mappings": [],
            "cleanup_targets": [],
        },
    )
    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    pool = _FakeQbPool()
    svc = Cd2CleanupService(sr, qb_repo, DownloadsRepo(db), pool)
    monkeypatch.setattr(svc, "get_client", lambda: _FakeCd2Client())

    res = svc.check_and_cleanup(execute=True)
    assert res["enabled"] is True
    assert res["cleanup_targets"] == []
    assert res["checked"] == 0
    assert res["verified"] == 0
    assert res["deleted"] == 0
    assert pool.deleted == []


def test_cd2_tier2_emby_organized_cleanup_and_guards(tmp_path: Path, monkeypatch) -> None:
    assert align_emby_dir_to_cloud_dirs(
        "/media/embymedia/cnshow/Y-云初令 (2026) [tmdb=310818]/Season 01",
        ["/cloud_drive", "/cloud_drive/embymedia", "/cloud_drive/media_tidy"],
        ["/cloud_drive"],
    ) == ["/cloud_drive/embymedia/cnshow/Y-云初令 (2026) [tmdb=310818]/Season 01"]

    db = Database(tmp_path / "cd2_tier2.db")
    sr = SettingsRepo(db)
    sr.patch("mode", {"cd2_cleanup_dry_run": False})
    sr.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "require_seeding_stopped": True,
            "min_completed_minutes": 1,
            "delete_files": True,
            "path_mappings": [{"local_prefix": "/downloads/web", "cloud_prefix": "/cloud_drive/media_tidy"}],
            "cleanup_targets": [{"client_name": "QB1", "category": "web"}],
        },
    )
    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QB1", host="http://127.0.0.1:8080")
    emby_repo = EmbyRepo(db)
    emby_repo.replace_snapshot(
        [
            {
                "emby_series_id": "s_yunchu",
                "tmdb_id": 310818,
                "title": "云初令",
                "path": "/media/embymedia/cnshow/Y-云初令 (2026) [tmdb=310818]",
                "episode_count": 1,
            },
            {
                "emby_series_id": "s_mushen",
                "tmdb_id": 236534,
                "title": "牧神记",
                "path": "/media/embymedia/cnanime/M-牧神记 (2024) [tmdb=236534]",
                "episode_count": 1,
            },
            {
                "emby_series_id": "s_fire",
                "tmdb_id": 254480,
                "title": "火场追凶",
                "path": "/media/embymedia/cnshow/H-火场追凶 (2026) [tmdb=254480]",
                "episode_count": 1,
            },
        ],
        [
            {
                "emby_series_id": "s_yunchu",
                "season": 1,
                "episode": 12,
                "resolution": "2160p",
                "is_hdr": True,
                "path": "/media/embymedia/cnshow/Y-云初令 (2026) [tmdb=310818]/Season 01/云初令 (2026) - S01E12 - 2160p - WEB-DL - H265 - DDP.strm",
            }
        ],
    )
    cat_repo = TmdbCatalogRepo(db)
    map_repo = TmdbMappingsRepo(db)
    resolver = TmdbResolver(
        settings_repo=sr,
        catalog_repo=cat_repo,
        mappings_repo=map_repo,
        emby_repo=emby_repo,
        posters_dir=tmp_path / "posters",
    )
    map_repo.upsert(norm_key="云初令", tmdb_id=310818, tmdb_kind="tv", category="tv", tmdb_name="云初令", source="auto")
    map_repo.upsert(norm_key="牧神记", tmdb_id=236534, tmdb_kind="tv", category="donghua", tmdb_name="牧神记", source="auto")
    resolver.refresh_indexes()

    class _Tier2QbPool:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        def list_torrents(self, _cfg: dict) -> list[SimpleNamespace]:
            done_ts = int(time.time()) - 600
            return [
                # Case 1: 云初令 S01E12 moved from media_tidy -> embymedia with exact 5074995293 bytes -> SHOULD CLEAN
                SimpleNamespace(
                    hash="h_ok",
                    name="云初令.Yunchu's.Vengeance.S01.2026.2160p.WEB-DL.H265.HDR-TeamWebA",
                    category="web",
                    state="stoppedUP",
                    progress=1.0,
                    completion_on=done_ts,
                    save_path="/downloads/web",
                ),
                # Case 2: 云初令 S01E13 upgraded version with 4_999_999_999 bytes vs old 2_000_000_000 in cloud -> MUST NOT CLEAN
                SimpleNamespace(
                    hash="h_size_diff",
                    name="云初令.Yunchu's.Vengeance.S01.2026.2160p.HDR-TeamWebA",
                    category="web",
                    state="stoppedUP",
                    progress=1.0,
                    completion_on=done_ts,
                    save_path="/downloads/web",
                ),
                # Case 3: 牧神记 tagged erroneously with [tmdb=254480] -> safety guard MUST BLOCK
                SimpleNamespace(
                    hash="h_tag_conflict",
                    name="牧神记.Tales.of.Herding.Gods.S01.2024.2160p.HDR-TeamWebA",
                    category="web",
                    state="stoppedUP",
                    progress=1.0,
                    completion_on=done_ts,
                    save_path="/downloads/web",
                ),
            ]

        def list_torrent_files(self, _cfg: dict, t_hash: str) -> list[SimpleNamespace]:
            if t_hash == "h_ok":
                return [
                    SimpleNamespace(
                        name="云初令.Yunchu's.Vengeance.S01-[tmdb=310818]/云初令.S01E12-[tmdb=310818].mkv",
                        size=5074995293,
                    )
                ]
            if t_hash == "h_size_diff":
                return [
                    SimpleNamespace(
                        name="云初令.Yunchu's.Vengeance.S01-[tmdb=310818]/云初令.S01E13-[tmdb=310818].mkv",
                        size=4999999999,
                    )
                ]
            return [
                SimpleNamespace(
                    name="牧神记.S01-[tmdb=254480]/牧神记.S01E113.2024.2160p-[tmdb=254480].mp4",
                    size=2029161900,
                )
            ]

        def delete_torrent(self, _cfg: dict, t_hash: str, *, delete_files: bool = True) -> None:
            self.deleted.append(t_hash)

    pool = _Tier2QbPool()
    cd2 = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")
    monkeypatch.setattr(cd2, "list_backups", lambda: [])
    monkeypatch.setattr(cd2, "list_upload_tasks", lambda: [])
    monkeypatch.setattr(
        cd2,
        "discover_cloud_folders",
        lambda: {"cloud_roots": ["/cloud_drive"], "cloud_dirs": ["/cloud_drive", "/cloud_drive/embymedia", "/cloud_drive/media_tidy"]},
    )
    monkeypatch.setattr(
        cd2,
        "verify_file_uploaded",
        lambda cloud_path, expected_size, dir_cache=None: {
            "verified": False,
            "cloud_path": cloud_path,
            "cloud_size": 0,
            "expected_size": expected_size,
            "reason": "网盘未找到该文件",
        },
    )

    def fake_list_sub(cdir: str, *, force_refresh: bool = False):
        if cdir == "/cloud_drive/embymedia/cnshow/Y-云初令 (2026) [tmdb=310818]/Season 01":
            return [
                {"name": "云初令 (2026) - S01E12 - 2160p - WEB-DL.mkv", "is_dir": False, "size": 5074995293},
                {"name": "云初令 (2026) - S01E13 - 1080p - WEB-DL.mkv", "is_dir": False, "size": 2000000000},
            ]
        return []

    monkeypatch.setattr(cd2, "list_sub_files", fake_list_sub)

    svc = Cd2CleanupService(
        sr,
        qb_repo,
        DownloadsRepo(db),
        pool,  # type: ignore[arg-type]
        emby_repo=emby_repo,
        renamer_repo=RenamerRepo(db),
        tmdb_resolver=resolver,
    )
    monkeypatch.setattr(svc, "get_client", lambda: cd2)

    res = svc.check_and_cleanup(execute=True)
    assert res["checked"] == 3
    assert res["verified"] == 1
    assert res["deleted"] == 1
    assert pool.deleted == ["h_ok"]

    by_hash = {x["hash"]: x for x in res["items"]}
    assert by_hash["h_ok"]["status"] == "deleted"
    assert by_hash["h_size_diff"]["status"] == "not_uploaded"
    assert by_hash["h_tag_conflict"]["status"] == "not_uploaded"
    assert "不一致" in by_hash["h_tag_conflict"]["detail"]


def test_cd2_elevated_backup_proto_upload_queue_and_cooldown(tmp_path: Path, monkeypatch) -> None:
    def _wrap(fno: int, data: bytes) -> bytes:
        return _encode_varint((fno << 3) | 2) + _encode_varint(len(data)) + data

    # Decode real 3-level BackupStatusList protobuf (/media/web -> /cloud_drive/media_tidy)
    dest = _encode_str(1, "/cloud_drive/media_tidy") + _encode_varint((2 << 3) | 0) + _encode_varint(1)
    backup = _encode_str(1, "/media/web") + _wrap(2, dest)
    b_status = _wrap(1, backup) + _encode_varint((4 << 3) | 0) + _encode_varint(1)
    raw_msg = _wrap(1, b_status)

    client = CloudDrive2Client(url="http://127.0.0.1:19798", api_token="tok")
    monkeypatch.setattr(client, "_call", lambda method, payload=b"": [raw_msg] if method == "BackupGetAll" else [])
    backups = client.list_backups()
    assert backups == [{"source_path": "/media/web", "dest_path": "/cloud_drive/media_tidy", "status": 1, "last_finish_ts": 0}]

    # Verify cooldown skips repeat CD2 calls when local Emby episode count hasn't changed
    db = Database(tmp_path / "cd2_cool.db")
    sr = SettingsRepo(db)
    sr.patch("mode", {"cd2_cleanup_dry_run": False})
    sr.set(
        "clouddrive2",
        {
            "enabled": True,
            "url": "http://127.0.0.1:19798",
            "api_token": "tok",
            "require_seeding_stopped": False,
            "min_completed_minutes": 0,
            "delete_files": True,
            "path_mappings": [],
            "cleanup_targets": [{"client_name": "QB1", "category": "web"}],
        },
    )
    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QB1", host="http://127.0.0.1:8080")
    done_ts = int(time.time()) - 600

    class _CoolPool:
        def list_torrents(self, _cfg: dict) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    hash="h_wait",
                    name="Show.S01E01.mkv",
                    category="web",
                    state="stoppedUP",
                    progress=1.0,
                    completion_on=done_ts,
                    save_path="/downloads/web",
                )
            ]

        def list_torrent_files(self, _cfg: dict, _hash: str) -> list[SimpleNamespace]:
            return [SimpleNamespace(name="Show.S01E01.mkv", size=1_000_000_000)]

    probe_calls = 0
    uploading_flag = True

    def fake_list_uploads() -> list[str]:
        return ["/media/web/Show.S01E01.mkv"] if uploading_flag else []

    def fake_find(_path: str):
        nonlocal probe_calls
        probe_calls += 1
        return None

    monkeypatch.setattr(client, "list_upload_tasks", fake_list_uploads)
    monkeypatch.setattr(client, "find_file_by_path", fake_find)

    svc = Cd2CleanupService(sr, qb_repo, DownloadsRepo(db), _CoolPool())  # type: ignore[arg-type]
    monkeypatch.setattr(svc, "get_client", lambda: client)

    # First check: CD2 local upload queue shows uploading -> 0 FindFileByPath cloud calls
    r1 = svc.check_and_cleanup(execute=True, respect_cooldown=True)
    assert r1["items"][0]["status"] == "uploading"
    assert probe_calls == 0

    # Upload finished locally, cloud not visible yet -> 1 probe, then cached by cooldown
    uploading_flag = False
    r2 = svc.check_and_cleanup(execute=True, respect_cooldown=True)
    assert r2["items"][0]["status"] == "not_uploaded"
    assert probe_calls == 1

    r3 = svc.check_and_cleanup(execute=True, respect_cooldown=True)
    assert r3["items"][0]["status"] == "not_uploaded"
    assert probe_calls == 1



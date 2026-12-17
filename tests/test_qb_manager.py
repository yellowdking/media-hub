"""QbManagerService delayed start, TMDB pause-hold gate, seeding timer, and post-complete move tests."""

import time
from pathlib import Path
from types import SimpleNamespace

from app.db.connection import Database
from app.db.repositories import (
    DownloadsRepo,
    EmbyRepo,
    PendingIdentRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.services.qb_manager_service import QbManagerService, detect_dead_tracker_message
from app.services.renamer_service import RenamerService
from app.services.tmdb_resolver import TmdbResolver


class _FakeQbPool:
    def __init__(
        self,
        torrents: list[SimpleNamespace],
        trackers_by_hash: dict[str, list[dict]] | None = None,
        files_by_hash: dict[str, list[SimpleNamespace]] | None = None,
    ) -> None:
        self.torrents = torrents
        self.trackers_by_hash = trackers_by_hash or {}
        self.files_by_hash = files_by_hash or {}
        self.call_seq: list[tuple[str, str]] = []
        self.resumed: list[str] = []
        self.paused: list[str] = []
        self.moved: list[tuple[str, str]] = []
        self.deleted: list[tuple[str, bool]] = []

    def list_torrents(self, client_cfg: dict) -> list[SimpleNamespace]:
        return self.torrents

    def list_torrent_files(self, client_cfg: dict, t_hash: str) -> list[SimpleNamespace]:
        return self.files_by_hash.get(t_hash, [])

    def list_torrent_trackers(self, client_cfg: dict, t_hash: str) -> list[dict]:
        return self.trackers_by_hash.get(t_hash, [{"tier": 0, "status": 2, "url": "https://t/ann", "msg": ""}])

    def rename_file(self, client_cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
        self.call_seq.append(("rename_file", f"{old_path}->{new_path}"))

    def rename_folder(self, client_cfg: dict, t_hash: str, old_path: str, new_path: str) -> None:
        self.call_seq.append(("rename_folder", f"{old_path}->{new_path}"))

    def resume_torrent(self, client_cfg: dict, t_hash: str) -> None:
        self.call_seq.append(("resume", t_hash))
        self.resumed.append(t_hash)

    def pause_torrent(self, client_cfg: dict, t_hash: str) -> None:
        self.paused.append(t_hash)

    def set_location(self, client_cfg: dict, t_hash: str, location: str) -> None:
        self.moved.append((t_hash, location))

    def delete_torrent(self, client_cfg: dict, t_hash: str, *, delete_files: bool = True) -> None:
        self.deleted.append((t_hash, delete_files))


def test_qb_manager_holds_unidentified_and_respects_dry_run_vs_live(tmp_path: Path) -> None:
    db = Database(tmp_path / "qb.db")
    settings_repo = SettingsRepo(db)
    qb_repo = QbRepo(db)
    pending_repo = PendingIdentRepo(db)
    mappings_repo = TmdbMappingsRepo(db)

    resolver = TmdbResolver(
        settings_repo=settings_repo,
        catalog_repo=TmdbCatalogRepo(db),
        mappings_repo=mappings_repo,
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )
    mappings_repo.upsert(
        norm_key="knownshow",
        tmdb_id=555,
        tmdb_kind="tv",
        category="tv",
        tmdb_name="Known Show",
    )

    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    settings_repo.set(
        "download_target",
        {"qb_client": "QBTest", "category": "web", "save_path": "/downloads/tv", "add_paused": True},
    )
    qb_repo.upsert_rule(
        {
            "client_name": "QBTest",
            "category": "web",
            "delay_start_hours": 1.0,
            "seed_mode": "fixed",
            "seed_fixed_minutes": 10,
            "move_after_hours": 1.0,
            "move_target_dir": "/downloads/done",
            "enabled": True,
        }
    )

    old_ts = int(time.time()) - 7200
    torrents = [
        SimpleNamespace(
            hash="h_unknown",
            name="Unknown Mystery S01E01 2026 2160p WEB-DL-TeamWebA",
            category="web",
            state="pausedDL",
            progress=0.0,
            added_on=old_ts,
            completion_on=0,
            save_path="/downloads/tv",
        ),
        SimpleNamespace(
            hash="h_known",
            name="Known Show S01E01 2026 2160p WEB-DL-TeamWebA",
            category="web",
            state="stoppedDL",
            progress=0.0,
            added_on=old_ts,
            completion_on=0,
            save_path="/downloads/tv",
        ),
        SimpleNamespace(
            hash="h_done",
            name="Done Show S01E01-[tmdb=555].mkv",
            category="web",
            state="uploading",
            progress=1.0,
            added_on=old_ts - 3600,
            completion_on=old_ts,
            save_path="/downloads/tv",
        ),
    ]
    pool = _FakeQbPool(torrents)
    svc = QbManagerService(
        settings_repo,
        qb_repo,
        pool,
        pending_ident_repo=pending_repo,
        tmdb_resolver=resolver,
    )

    # Dry-run cycle must simulate without calling resume/set_location
    dry_report = svc.run_cycle()
    assert dry_report["dry_run"] is True
    assert pool.resumed == []
    assert pool.moved == []
    assert any(a["action"] == "hold_identify" for a in dry_report["actions"])
    assert any(a["action"] == "start" for a in dry_report["actions"])
    assert any(a["action"] == "move" for a in dry_report["actions"])
    assert pending_repo.is_hash_held("h_unknown") is True

    # Live mode executes resume & move for known, still holds h_unknown
    settings_repo.patch("mode", {"qb_manager_dry_run": False})
    live_report = svc.run_cycle()
    assert live_report["dry_run"] is False
    assert pool.resumed == ["h_known"]
    assert pool.moved == [("h_done", "/downloads/done")]
    assert any(a["action"] == "hold_identify" for a in live_report["actions"])


def test_dead_tracker_cleanup_dry_run_and_live(tmp_path: Path) -> None:
    # Pseudo-trackers (**[DHT]**, tier=-1) and transient network errors must be ignored
    assert detect_dead_tracker_message(
        [{"tier": -1, "status": 0, "url": "** [DHT] **", "msg": "这是私有 torrent"}]
    ) is None
    assert detect_dead_tracker_message(
        [{"tier": 0, "status": 3, "url": "https://tracker.site/ann", "msg": "stream truncated"}]
    ) is None
    assert detect_dead_tracker_message(
        [
            {"tier": 0, "status": 4, "url": "https://t1/ann", "msg": "Torrent not exists"},
            {"tier": 1, "status": 2, "url": "https://t2/ann", "msg": ""},
        ]
    ) is None
    assert detect_dead_tracker_message(
        [
            {"tier": -1, "status": 0, "url": "** [DHT] **", "msg": "这是私有 torrent"},
            {"tier": 0, "status": 4, "url": "https://t1/ann", "msg": "Torrent not exists"},
        ]
    ) == "Torrent not exists"
    assert detect_dead_tracker_message(
        [{"tier": 0, "status": 4, "url": "https://t1/ann", "msg": "unregistered torrent"}]
    ) == "unregistered torrent"

    db = Database(tmp_path / "dead.db")
    settings_repo = SettingsRepo(db)
    qb_repo = QbRepo(db)
    dl_repo = DownloadsRepo(db)
    pending_repo = PendingIdentRepo(db)
    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    dl_rec = dl_repo.create(
        {
            "tmdb_id": 123,
            "tmdb_kind": "tv",
            "title": "Dead Show",
            "season": 1,
            "episodes": [1],
            "torrent_hash": "h_dead",
            "qb_client": "QBTest",
            "raw_title": "Dead.Show.S01E01",
            "status": "pushed",
        }
    )

    old_ts = int(time.time()) - 600
    pool = _FakeQbPool(
        [
            SimpleNamespace(hash="h_dead", name="Dead.Show.S01E01", category="web", state="stalledDL", progress=0.0, added_on=old_ts, completion_on=0, save_path="/downloads/tv"),
            SimpleNamespace(hash="h_trunc", name="Transient.S01E01", category="web", state="stalledUP", progress=1.0, added_on=old_ts, completion_on=old_ts, save_path="/downloads/tv"),
        ],
        trackers_by_hash={
            "h_dead": [
                {"tier": -1, "status": 0, "url": "** [DHT] **", "msg": "这是私有 torrent"},
                {"tier": 0, "status": 4, "url": "https://t/ann", "msg": "Torrent not exists"},
            ],
            "h_trunc": [
                {"tier": 0, "status": 3, "url": "https://t/ann", "msg": "stream truncated"},
            ],
        },
    )
    svc = QbManagerService(
        settings_repo,
        qb_repo,
        pool,
        pending_ident_repo=pending_repo,
        downloads_repo=dl_repo,
    )

    dry = svc.run_cycle()
    assert dry["dry_run"] is True
    assert pool.deleted == []
    assert [a["name"] for a in dry["actions"]] == ["Dead.Show.S01E01"]
    assert dry["actions"][0]["action"] == "delete_dead_tracker"

    settings_repo.patch("mode", {"qb_manager_dry_run": False})
    live = svc.run_cycle()
    assert live["dry_run"] is False
    assert pool.deleted == [("h_dead", True)]
    updated_dl = dl_repo.find_by_hash("h_dead")
    assert updated_dl is not None and updated_dl["status"] == "cleaned" and int(updated_dl["id"]) == int(dl_rec["id"])


def test_qb_manager_runs_pre_download_rename_before_resume(tmp_path: Path) -> None:
    db = Database(tmp_path / "prerename.db")
    settings_repo = SettingsRepo(db)
    qb_repo = QbRepo(db)
    dl_repo = DownloadsRepo(db)
    rss_repo = RssItemsRepo(db)
    ren_repo = RenamerRepo(db)
    pending_repo = PendingIdentRepo(db)
    mappings_repo = TmdbMappingsRepo(db)

    resolver = TmdbResolver(
        settings_repo=settings_repo,
        catalog_repo=TmdbCatalogRepo(db),
        mappings_repo=mappings_repo,
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )
    mappings_repo.upsert(
        norm_key="knownshow",
        tmdb_id=77711,
        tmdb_kind="tv",
        category="tv",
        tmdb_name="Known Show",
    )
    qb_repo.upsert_client(name="QBTest", host="http://127.0.0.1:8080")
    settings_repo.set(
        "download_target",
        {"qb_client": "QBTest", "category": "tv", "save_path": "/downloads/tv", "add_paused": True},
    )
    qb_repo.upsert_rule(
        {
            "client_name": "QBTest",
            "category": "tv",
            "delay_start_hours": 1.0,
            "enabled": True,
        }
    )

    old_ts = int(time.time()) - 7200
    t_obj = SimpleNamespace(
        hash="h_pre",
        name="Known Show S01E01 2026 2160p WEB-DL-TeamWebA",
        category="tv",
        state="stoppedDL",
        progress=0.0,
        added_on=old_ts,
        completion_on=0,
        save_path="/downloads/tv",
    )
    pool = _FakeQbPool(
        [t_obj],
        files_by_hash={
            "h_pre": [
                SimpleNamespace(name="Known.Show.S01.2026-TeamWebA/Known.Show.S01E01.2026.2160p.WEB-DL-TeamWebA.mkv"),
            ]
        },
    )
    renamer = RenamerService(
        settings_repo,
        ren_repo,
        qb_repo,
        pool,
        tmdb_resolver=resolver,
        rss_items_repo=rss_repo,
        downloads_repo=dl_repo,
        tmdb_mappings_repo=mappings_repo,
    )
    svc = QbManagerService(
        settings_repo,
        qb_repo,
        pool,
        pending_ident_repo=pending_repo,
        tmdb_resolver=resolver,
        downloads_repo=dl_repo,
        renamer_service=renamer,
    )
    settings_repo.patch("mode", {"qb_manager_dry_run": False, "renamer_dry_run": False})

    report = svc.run_cycle()
    assert [a["action"] for a in report["actions"]] == ["pre_rename", "start"]
    assert pool.call_seq == [
        ("rename_file", "Known.Show.S01.2026-TeamWebA/Known.Show.S01E01.2026.2160p.WEB-DL-TeamWebA.mkv->Known.Show.S01.2026-TeamWebA/Known.Show.S01E01.2026.2160p.WEB-DL-[tmdb=77711].mkv"),
        ("rename_folder", "Known.Show.S01.2026-TeamWebA->Known.Show.S01.2026-[tmdb=77711]"),
        ("resume", "h_pre"),
    ]


def test_unconfigured_client_runs_category_rules_only_without_tmdb_or_rename(tmp_path: Path) -> None:
    db = Database(tmp_path / "rules_only.db")
    settings_repo = SettingsRepo(db)
    qb_repo = QbRepo(db)
    dl_repo = DownloadsRepo(db)
    rss_repo = RssItemsRepo(db)
    ren_repo = RenamerRepo(db)
    pending_repo = PendingIdentRepo(db)
    mappings_repo = TmdbMappingsRepo(db)

    resolver = TmdbResolver(
        settings_repo=settings_repo,
        catalog_repo=TmdbCatalogRepo(db),
        mappings_repo=mappings_repo,
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )
    mappings_repo.upsert(
        norm_key="knownshow",
        tmdb_id=77711,
        tmdb_kind="tv",
        category="tv",
        tmdb_name="Known Show",
    )

    # No download_targets / download_target configured for QBSeed -> must run rules only
    qb_repo.upsert_client(name="QBSeed", host="http://127.0.0.1:8081")
    qb_repo.upsert_rule(
        {
            "client_name": "QBSeed",
            "category": "cat_a",
            "delay_start_hours": 1.0,
            "seed_mode": "fixed",
            "seed_fixed_minutes": 10,
            "move_after_hours": 1.0,
            "move_target_dir": "/downloads/send",
            "enabled": True,
        }
    )

    old_ts = int(time.time()) - 7200
    torrents = [
        SimpleNamespace(
            hash="h_ambig_seed",
            name="Unknown.Seed.Show.S01E01.2026.2160p.WEB-DL-GroupE",
            category="cat_a",
            state="stoppedDL",
            progress=0.0,
            added_on=old_ts,
            completion_on=0,
            save_path="/downloads/cat_a",
        ),
        SimpleNamespace(
            hash="h_known_seed",
            name="Known Show S01E01 2026 2160p WEB-DL-GroupE",
            category="cat_a",
            state="pausedDL",
            progress=0.0,
            added_on=old_ts,
            completion_on=0,
            save_path="/downloads/cat_a",
        ),
        SimpleNamespace(
            hash="h_move_seed",
            name="Finished.Pack.2026-GroupE",
            category="cat_a",
            state="uploading",
            progress=1.0,
            added_on=old_ts - 7200,
            completion_on=old_ts,
            save_path="/downloads/cat_a",
        ),
        SimpleNamespace(
            hash="h_dead_seed",
            name="Dead.Seed.S01E01-GroupE",
            category="cat_a",
            state="stalledDL",
            progress=0.0,
            added_on=old_ts,
            completion_on=0,
            save_path="/downloads/cat_a",
        ),
    ]
    pool = _FakeQbPool(
        torrents,
        files_by_hash={
            "h_ambig_seed": [SimpleNamespace(name="Unknown.Seed.Show.S01/Unknown.Seed.Show.S01E01.mkv")],
            "h_known_seed": [SimpleNamespace(name="Known.Show.S01/Known.Show.S01E01.mkv")],
        },
        trackers_by_hash={
            "h_dead_seed": [{"tier": 0, "status": 4, "url": "https://t/ann", "msg": "Torrent not exists"}],
        },
    )
    renamer = RenamerService(
        settings_repo,
        ren_repo,
        qb_repo,
        pool,
        tmdb_resolver=resolver,
        rss_items_repo=rss_repo,
        downloads_repo=dl_repo,
        tmdb_mappings_repo=mappings_repo,
    )
    svc = QbManagerService(
        settings_repo,
        qb_repo,
        pool,
        pending_ident_repo=pending_repo,
        tmdb_resolver=resolver,
        downloads_repo=dl_repo,
        renamer_service=renamer,
    )
    settings_repo.patch("mode", {"qb_manager_dry_run": False, "renamer_dry_run": False})

    # Direct pre-download rename sweep must ignore QBSeed completely
    assert renamer.preview_qb_pre_download() == []
    pre_run = renamer.run_qb_pre_download(dry_run=False)
    assert pre_run["matched"] == 0 and pre_run["executed"] == 0

    report = svc.run_cycle()
    actions = [a["action"] for a in report["actions"]]
    assert "hold_identify" not in actions
    assert "pre_rename" not in actions
    assert pending_repo.list(status="pending") == []
    assert set(pool.resumed) == {"h_ambig_seed", "h_known_seed"}
    assert pool.moved == [("h_move_seed", "/downloads/send")]
    assert pool.deleted == [("h_dead_seed", True)]
    assert not any(op in ("rename_file", "rename_folder") for op, _ in pool.call_seq)


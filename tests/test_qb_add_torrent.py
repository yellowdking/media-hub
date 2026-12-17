"""Tests for race-free QbClientPool.add_torrent infohash/tag matching and pre-download TMDB cross-check."""

import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.clients.qbittorrent import QbClientPool, extract_magnet_btih, extract_torrent_info_hashes
from app.db.connection import Database
from app.db.repositories import (
    DownloadsRepo,
    EmbyRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    TmdbCatalogRepo,
    TmdbMappingsRepo,
)
from app.services.renamer_service import RenamerService
from app.services.tmdb_resolver import TmdbResolver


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


def _make_sample_torrent(name: str = "Demo.Show.S01E01") -> tuple[bytes, str]:
    info_dict = _bencode({"name": name, "piece length": 16384, "pieces": b"01234567890123456789"})
    torrent_bytes = _bencode({"announce": "http://tracker/ann", "info": {"name": name, "piece length": 16384, "pieces": b"01234567890123456789"}})
    expected_v1 = hashlib.sha1(info_dict).hexdigest().lower()
    return torrent_bytes, expected_v1


def test_extract_torrent_info_hashes_and_magnet_btih() -> None:
    data, v1 = _make_sample_torrent("Tales.of.Herding.Gods.S01")
    hashes = extract_torrent_info_hashes(data)
    assert v1 in hashes
    assert extract_torrent_info_hashes(b"not-a-torrent") == set()

    hex_hash = "8327DBAA2DDF21B2E5EFD257DB3D0E05DC6751CA"
    assert hex_hash.lower() in extract_magnet_btih(f"magnet:?xt=urn:btih:{hex_hash}&dn=test")
    # 32-char base32 representation of 20-byte all-zero hash -> 40 '0's
    b32_zero = "A" * 32
    assert ("0" * 40) in extract_magnet_btih(f"magnet:?xt=urn:btih:{b32_zero}")


def test_add_torrent_never_hijacks_concurrent_untagged_torrent() -> None:
    t_bytes, true_hash = _make_sample_torrent("MuShenJi.S01")
    other_delayed_hash = "1" * 40
    added_payloads: list[dict[str, Any]] = []
    removed_tags: list[tuple[str, list[str]]] = []
    poll_count = 0

    class _FakeQbClient:
        def torrents_add(self, **kwargs: Any) -> str:
            added_payloads.append(kwargs)
            return "Ok."

        def torrents_info(self, **_kwargs: Any) -> list[SimpleNamespace]:
            nonlocal poll_count
            poll_count += 1
            # First poll: unrelated delayed torrent from an earlier push appears WITHOUT our corr_tag/hash
            if poll_count == 1:
                return [SimpleNamespace(hash=other_delayed_hash, name="Tensei.Kizoku", tags="")]
            # Second poll: our own torrent appears with true_hash & correlation tag
            corr = added_payloads[0]["tags"][-1]
            return [
                SimpleNamespace(hash=other_delayed_hash, name="Tensei.Kizoku", tags=""),
                SimpleNamespace(hash=true_hash, name="MuShenJi.S01", tags=corr),
            ]

        def torrents_remove_tags(self, *, tags: list[str], torrent_hashes: str) -> None:
            removed_tags.append((torrent_hashes, tags))

    pool = QbClientPool()
    fake_client = _FakeQbClient()
    pool._call = lambda _cfg, fn: fn(fake_client)  # type: ignore[method-assign]

    got_hash = pool.add_torrent(
        {"name": "QB1", "host": "http://127.0.0.1:8080"},
        urls="https://example.com/dl.php?id=99",
        torrent_bytes=t_bytes,
        fetch_url=False,
        poll_attempts=5,
        poll_interval=0.0,
    )
    assert got_hash == true_hash
    assert added_payloads[0].get("torrent_files") == t_bytes
    assert removed_tags and removed_tags[0][0] == true_hash


def test_pre_download_rename_cross_check_blocks_mismatched_tmdb_id(tmp_path: Path) -> None:
    db = Database(tmp_path / "ren_guard.db")
    sr = SettingsRepo(db)
    sr.patch("mode", {"renamer_dry_run": False})
    sr.patch("tmdb_rename", {"enabled": True, "scan_dirs": [], "tag_style": "replace_group"})

    qb_repo = QbRepo(db)
    qb_repo.upsert_client(name="QB1", host="http://127.0.0.1:8080")
    dl_repo = DownloadsRepo(db)
    cat_repo = TmdbCatalogRepo(db)
    map_repo = TmdbMappingsRepo(db)
    resolver = TmdbResolver(
        settings_repo=sr,
        catalog_repo=cat_repo,
        mappings_repo=map_repo,
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )
    cat_repo.upsert({"tmdb_id": 237150, "tmdb_kind": "tv", "category": "anime", "title": "转生贵族凭鉴定技能扭转人生"})
    cat_repo.upsert({"tmdb_id": 236534, "tmdb_kind": "tv", "category": "donghua", "title": "牧神记"})
    map_repo.upsert(
        norm_key="tenseikizokukanteiskilldenariagaru",
        tmdb_id=237150,
        tmdb_kind="tv",
        category="anime",
        tmdb_name="转生贵族凭鉴定技能扭转人生",
        source="auto",
    )
    map_repo.upsert(
        norm_key="牧神记",
        tmdb_id=236534,
        tmdb_kind="tv",
        category="donghua",
        tmdb_name="牧神记",
        source="auto",
    )
    resolver.refresh_indexes()

    # Poisoned download_record pointing Tensei Kizoku hash to 牧神记 (236534)
    dl_repo.create(
        {
            "tmdb_id": 236534,
            "tmdb_kind": "tv",
            "title": "牧神记",
            "torrent_hash": "hash_tensei",
            "qb_client": "QB1",
            "raw_title": "[动漫]Tales of Herding Gods S01[牧神记]",
            "status": "pushed",
        }
    )

    renamed_calls: list[tuple[str, str]] = []

    class _FakePool:
        def list_torrent_files(self, _cfg: dict, _hash: str) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    name="Tensei.Kizoku.Kantei.Skill.de.Nariagaru.S01.2026.1080p.CR.WEB-DL.H264.AAC-TeamWebB/"
                    "Tensei.Kizoku.Kantei.Skill.de.Nariagaru.S01E36.2026.1080p.CR.WEB-DL.H264.AAC-TeamWebB.mkv"
                )
            ]

        def rename_file(self, _cfg: dict, _h: str, old_p: str, new_p: str) -> None:
            renamed_calls.append((old_p, new_p))

        def rename_folder(self, _cfg: dict, _h: str, old_p: str, new_p: str) -> None:
            renamed_calls.append((old_p, new_p))

    svc = RenamerService(
        sr,
        RenamerRepo(db),
        qb_repo,
        _FakePool(),  # type: ignore[arg-type]
        tmdb_resolver=resolver,
        rss_items_repo=RssItemsRepo(db),
        downloads_repo=dl_repo,
        tmdb_mappings_repo=map_repo,
    )
    t_obj = SimpleNamespace(
        hash="hash_tensei",
        name="Tensei.Kizoku.Kantei.Skill.de.Nariagaru.S01.2026.1080p.CR.WEB-DL.H264.AAC-TeamWebB",
        save_path="/downloads/web",
    )

    # Even if wrong known_tmdb_id=236534 OR poisoned dl_rec is present, guard resolves back to 237150
    res = svc.rename_torrent_pre_download(qb_repo.get_client("QB1"), t_obj, known_tmdb_id=236534, dry_run=False)
    assert res["tmdb_id"] == 237150
    assert any("[tmdb=237150]" in new_p for _, new_p in renamed_calls)
    assert not any("[tmdb=236534]" in new_p for _, new_p in renamed_calls)

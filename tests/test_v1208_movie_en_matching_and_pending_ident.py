"""Tests for v1.20.8 English movie matching (the Movie / token similarity / tail fallback) and renamer pending identification surfacing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.domain.parser import parse_torrent_title
from app.main import create_app
from app.services.tmdb_scoring import latin_movie_token_similarity as _latin_movie_token_similarity
from app.services.tmdb_scoring import norm_movie_no_filler as _norm_movie_no_filler


class _FakeTmdbMovie:
    def __init__(
        self,
        zh_db: dict[tuple[str, int | None], list[dict[str, Any]]],
        en_db: dict[tuple[str, int | None], list[dict[str, Any]]],
        details_db: dict[int, dict[str, Any]],
    ) -> None:
        self.zh_db = zh_db
        self.en_db = en_db
        self.details_db = details_db

    def search_tv(self, query: str, year: int | None = None, *, language: str | None = None) -> list[dict[str, Any]]:
        return []

    def search_movie(self, query: str, year: int | None = None, *, language: str | None = None) -> list[dict[str, Any]]:
        db = self.en_db if language == "en-US" else self.zh_db
        if (query, year) in db:
            return db[(query, year)]
        if (query, None) in db:
            return db[(query, None)]
        return []

    def get_movie_details(self, tmdb_id: int) -> dict[str, Any]:
        return self.details_db.get(tmdb_id, {"id": tmdb_id, "title": f"Movie {tmdb_id}"})

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return self.details_db.get(tmdb_id, {"id": tmdb_id, "name": f"TV {tmdb_id}"})


def test_movie_filler_and_token_similarity_helpers() -> None:
    assert _norm_movie_no_filler("Crayon Shin chan Unkokusai's Ambition") == _norm_movie_no_filler(
        "Crayon Shinchan the Movie: Unkokusai's Ambition"
    )
    inter, ov, jac = _latin_movie_token_similarity(
        "Crayon Shin chan Action Mask vs Leotard Devil",
        "Crayon Shinchan the Movie: Action Kamen VS Leotard Devil",
    )
    assert inter >= 4 and ov >= 0.72 and jac >= 0.50

    # Different Crayon Shin-chan movies from adjacent years must have low similarity
    inter2, ov2, jac2 = _latin_movie_token_similarity(
        "Crayon Shin chan Fierceness That Invites Storm Operation Golden Spy",
        "Crayon Shinchan the Movie: The Storm Called: Me and the Space Princess",
    )
    assert inter2 < 4 or jac2 < 0.50


def test_resolver_matches_english_movie_with_the_movie_and_tail_fallback(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "m1.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake", "language": "zh-CN"})

    zh_db = {
        ("Crayon Shin chan Unkokusai's Ambition", 1995): [
            {
                "id": 104154,
                "title": "蜡笔小新：云黑斋的野心",
                "original_title": "クレヨンしんちゃん 雲黒斎の野望",
                "release_date": "1995-04-05",
                "genre_ids": [16, 35],
                "popularity": 20.0,
            }
        ],
        ("the Buri Buri Kingdom", 1994): [
            {
                "id": 109526,
                "title": "蜡笔小新：布里布里王国的宝藏",
                "original_title": "クレヨンしんちゃん ブリブリ王国の秘宝",
                "release_date": "1994-04-23",
                "genre_ids": [16, 12],
                "popularity": 18.0,
            }
        ],
        # Wrong movie from 2012 returned when 2011 full title misses
        ("Crayon Shin chan Fierceness That Invites Storm Operation Golden Spy", 2011): [
            {
                "id": 163772,
                "title": "蜡笔小新：呼风唤雨！我与宇宙公主",
                "original_title": "クレヨンしんちゃん 嵐を呼ぶ！オラと宇宙のプリンセス",
                "release_date": "2012-04-14",
                "genre_ids": [16],
                "popularity": 15.0,
            }
        ],
    }
    en_db = {
        ("Crayon Shin chan Unkokusai's Ambition", 1995): [
            {
                "id": 104154,
                "title": "Crayon Shinchan the Movie: Unkokusai's Ambition",
                "original_title": "クレヨンしんちゃん 雲黒斎の野望",
                "release_date": "1995-04-05",
            }
        ],
        ("the Buri Buri Kingdom", 1994): [
            {
                "id": 109526,
                "title": "Crayon Shinchan the Movie: The Secret Treasure of Buri Buri Kingdom",
                "original_title": "クレヨンしんちゃん ブリブリ王国の秘宝",
                "release_date": "1994-04-23",
            }
        ],
        ("Crayon Shin chan Fierceness That Invites Storm Operation Golden Spy", 2011): [
            {
                "id": 163772,
                "title": "Crayon Shinchan the Movie: The Storm Called: Me and the Space Princess",
                "original_title": "クレヨンしんちゃん 嵐を呼ぶ！オラと宇宙のプリンセス",
                "release_date": "2012-04-14",
            }
        ],
    }
    details_db = {
        104154: {
            "id": 104154,
            "title": "蜡笔小新：云黑斋的野心",
            "original_title": "クレヨンしんちゃん 雲黒斎の野望",
            "release_date": "1995-04-05",
            "genres": [{"id": 16}],
            "alternative_titles": {"titles": []},
        },
        109526: {
            "id": 109526,
            "title": "蜡笔小新：布里布里王国的宝藏",
            "original_title": "クレヨンしんちゃん ブリブリ王国の秘宝",
            "release_date": "1994-04-23",
            "genres": [{"id": 16}],
            "alternative_titles": {"titles": []},
        },
    }
    fake_tmdb = _FakeTmdbMovie(zh_db, en_db, details_db)
    c.tmdb_resolver.get_tmdb_client = lambda: fake_tmdb

    p1 = parse_torrent_title("Crayon.Shin.chan.Unkokusai's.Ambition.1995.1080p.NF.WEB-DL.x264.DDP.2.0-ADWeb")
    r1 = c.tmdb_resolver.resolve_parsed(replace(p1, media_type="movie"), allow_api=True)
    assert r1["confident"] is True and r1["tmdb_id"] == 104154

    p2 = parse_torrent_title("Crayon.Shin.Chan.The.Hidden.Treasure.of.the.Buri.Buri.Kingdom.1994.1080p.NF.WEB-DL-ADWeb")
    r2 = c.tmdb_resolver.resolve_parsed(replace(p2, media_type="movie"), allow_api=True)
    assert r2["confident"] is True and r2["tmdb_id"] == 109526

    # Must NOT misbind 2011 Operation Golden Spy to 2012 Space Princess
    p3 = parse_torrent_title("Crayon.Shin.chan.Fierceness.That.Invites.Storm.Operation.Golden.Spy.2011.1080p.NF.WEB-DL-ADWeb")
    r3 = c.tmdb_resolver.resolve_parsed(replace(p3, media_type="movie"), allow_api=True)
    assert r3["confident"] is False


def test_watch_new_torrents_surfaces_unidentified_active_torrent_and_renames_on_manual_resolve(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "m2.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.set("tmdb", {"api_key": "fake", "language": "zh-CN"})
    c.settings_repo.patch("mode", {"renamer_dry_run": False, "qb_manager_dry_run": False})
    c.settings_repo.patch(
        "tmdb_rename",
        {"enabled": True, "scan_dirs": ["/8t/webtemp"], "tag_style": "hyphen_append", "rename_folder": True, "rename_files": True},
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", username="u", password="p", enabled=True)
    c.settings_repo.set(
        "download_targets",
        {"next_id": 2, "items": [{"id": 1, "qb_client": "qb1", "category": "web-big", "save_path": "/8t/webtemp", "size_role": "large", "add_paused": True}]},
    )

    h1 = "a" * 40
    t_name = "Crayon.Shin.chan.Dengeki.Buta.no.Hizume.Daisakusen.1998.1080p.NF.WEB-DL-ADWeb"
    torrents = [
        SimpleNamespace(
            hash=h1,
            name=t_name,
            category="web-big",
            save_path="/8t/webtemp",
            content_path=f"/8t/webtemp/{t_name}",
            state="downloading",
            progress=0.3,
        )
    ]
    renamed_calls: list[tuple[str, str, str]] = []

    class _FakePool:
        def list_torrents(self, cfg: dict[str, Any]) -> list[Any]:
            return list(torrents)

        def list_torrent_files(self, cfg: dict[str, Any], th: str) -> list[Any]:
            cur = next((x for x in torrents if x.hash == th), None)
            nm = cur.name if cur is not None else t_name
            return [SimpleNamespace(name=f"{nm}/{nm}.mkv")]

        def rename_file(self, cfg: dict[str, Any], th: str, old_p: str, new_p: str) -> None:
            renamed_calls.append(("file", old_p, new_p))

        def rename_folder(self, cfg: dict[str, Any], th: str, old_p: str, new_p: str) -> None:
            renamed_calls.append(("folder", old_p, new_p))

        def resume_torrent(self, cfg: dict[str, Any], th: str) -> None:
            renamed_calls.append(("resume", th, ""))

    fake_pool = _FakePool()
    c.renamer_service.qb_pool = fake_pool
    c.wall_service.ident_service.qb_pool = fake_pool
    fake_tmdb = _FakeTmdbMovie(
        {},
        {},
        {
            128875: {
                "id": 128875,
                "title": "蜡笔小新：电击！猪蹄大作战",
                "original_title": "クレヨンしんちゃん 電撃！ブタのヒヅメ大作戦",
                "release_date": "1998-04-18",
                "genres": [{"id": 16}],
                "alternative_titles": {"titles": []},
            }
        },
    )
    c.tmdb_resolver.get_tmdb_client = lambda: fake_tmdb

    # 1. Active downloading torrent fails TMDB auto-match -> surfaced in pending_identifications
    c.renamer_service.watch_new_torrents()
    pending = c.pending_ident_repo.list(status="pending")
    assert len(pending) == 1
    assert pending[0]["torrent_hash"] == h1
    assert pending[0]["category"] == "movie"
    assert pending[0]["year"] == 1998

    # 2. Manual confirm (even with resume_now=False) immediately renames the active torrent without calling resume
    c.wall_service.resolve_identification(
        tmdb_id=128875,
        tmdb_kind="movie",
        category="movie",
        ident_id=pending[0]["id"],
        resume_now=False,
    )
    assert any(kind == "file" and "-[tmdb=128875]" in new_p for kind, _, new_p in renamed_calls)
    assert any(kind == "folder" and "-[tmdb=128875]" in new_p for kind, _, new_p in renamed_calls)
    assert not any(kind == "resume" for kind, _, _ in renamed_calls)
    assert c.pending_ident_repo.list(status="pending") == []

    # 3. Dismissed torrent must not re-appear in pending_identifications
    h2 = "b" * 40
    t2_name = "Unknown.Obscure.Film.1999.1080p.WEB-DL-ADWeb"
    torrents[:] = [
        SimpleNamespace(
            hash=h2,
            name=t2_name,
            category="web-big",
            save_path="/8t/webtemp",
            content_path=f"/8t/webtemp/{t2_name}",
            state="stalledUP",
            progress=1.0,
        )
    ]
    c.renamer_service.invalidate_cache()
    c.renamer_service.watch_new_torrents()
    p2_rows = c.pending_ident_repo.list(status="pending")
    assert len(p2_rows) == 1 and p2_rows[0]["torrent_hash"] == h2
    c.pending_ident_repo.dismiss(p2_rows[0]["id"])
    c.renamer_service.invalidate_cache()
    c.renamer_service.watch_new_torrents()
    assert c.pending_ident_repo.list(status="pending") == []

    # 4. Deleted torrent's pending item is automatically pruned by watch_new_torrents
    h3 = "c" * 40
    t3_name = "Another.Obscure.Film.2000.1080p.WEB-DL-ADWeb"
    torrents[:] = [
        SimpleNamespace(
            hash=h3,
            name=t3_name,
            category="web-big",
            save_path="/8t/webtemp",
            content_path=f"/8t/webtemp/{t3_name}",
            state="downloading",
            progress=0.1,
        )
    ]
    c.renamer_service.invalidate_cache()
    c.renamer_service.watch_new_torrents()
    assert len(c.pending_ident_repo.list(status="pending")) == 1
    torrents.clear()
    c.renamer_service.watch_new_torrents()
    assert c.pending_ident_repo.list(status="pending") == []

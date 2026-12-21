"""Tests for v1.19.1 RSS search filter inheritance, S02 E01-02 parsing, and same-title TMDB disambiguation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.clients.mteam_search import extract_mteam_search_teams, parse_mteam_search_payload
from app.clients.nexusphp_search import NexusPhpSearchClient, extract_nexusphp_search_filters
from app.domain.parser import parse_torrent_title
from app.main import create_app


def test_nexusphp_search_inherits_team_and_tag_filters() -> None:
    ad_url = "https://audiences.me/torrentrss.php?rows=50&tea20=1&icat=1&torrent_type=0&linktype=dl&rsskey=abc"
    assert extract_nexusphp_search_filters(ad_url) == [("team20", "1")]

    ub_url = "https://ubits.club/torrentrss.php?passkey=k&rows=50&tea6=1&tag3=1&spstate=2&linktype=dl"
    assert extract_nexusphp_search_filters(ub_url) == [("team6", "1"), ("tag3", "1")]

    hh_url = "https://hhanclub.net/torrentrss.php?passkey=k&rows=100&icat=1&linktype=dl"
    assert extract_nexusphp_search_filters(hh_url) == []

    built = NexusPhpSearchClient.build_search_url(
        "https://audiences.me",
        "泰迪熊",
        extra_params=extract_nexusphp_search_filters(ad_url),
    )
    assert "team20=1" in built
    assert "incldead=0" in built


def test_mteam_search_inherits_teams_and_filters_non_cn_when_unscoped() -> None:
    mt_url = "https://rss.m-team.cc/api/rss/fetch?categories=402&dl=1&pageSize=50&teams=44&uid=1&sign=s"
    assert extract_mteam_search_teams(mt_url) == ["44"]
    assert extract_mteam_search_teams("https://rss.m-team.cc/api/rss/fetch?teams=44,45") == ["44", "45"]
    assert extract_mteam_search_teams("https://rss.m-team.cc/api/rss/fetch?categories=402") == []

    payload = {
        "code": "0",
        "data": {
            "data": [
                {
                    "id": "1314787",
                    "name": "ted the animated series 2026 S01E01-S01E08 1080p AMZN WEB-DL DDP 5.1 H.264-NTb",
                    "smallDescr": "泰迪熊：动画版 [第一季] | 类型：喜剧 动画",
                    "category": "405",
                    "size": "5065093652",
                    "createdDate": "2026-12-17 23:29:09",
                    "labels": "0",
                    "labelsNew": [],
                    "status": {"seeders": "65"},
                },
                {
                    "id": "1314790",
                    "name": "The Ramparts of Ice S02E26 1080p NF WEB-DL AAC2.0 H.264-MWeb",
                    "smallDescr": "冰之城墙 第26集",
                    "category": "405",
                    "size": "900000000",
                    "createdDate": "2026-12-18 00:10:00",
                    "labels": "0",
                    "labelsNew": ["中字"],
                    "status": {"seeders": "30"},
                },
            ]
        },
    }
    kept = parse_mteam_search_payload(payload, api_origin="https://api.m-team.cc", feed_id=9, require_cn_sub=True)
    assert len(kept) == 1
    assert "MWeb" in kept[0].title


def test_parser_handles_spaced_season_and_bare_end_episode_range() -> None:
    title = (
        "Happy Kanakos Killer Life 2025 S02 E01-02 1080p DMM WEB-DL AAC2.0 H.264-DepWeb"
        "[幸福伽菜子的快乐杀手生活 第2季 第1-2集]"
    )
    parsed = parse_torrent_title(title, site_name="mteam", enclosure_bytes=int(1.353 * 1024**3))
    assert parsed.season == 2
    assert parsed.episodes == [1, 2]
    assert parsed.per_episode_gb < 0.7


def test_renamer_keeps_known_tmdb_on_same_name_collision_but_still_catches_real_mismatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("mode", {"renamer_dry_run": False})

    # Two distinct 2026 shows sharing English alias "Gift": KR 302987 (天赋) vs JP 314647 (礼物)
    c.catalog_repo.upsert(
        {
            "tmdb_id": 302987,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "天赋",
            "original_title": "기프트",
            "aliases": ["天赋", "기프트", "Gift"],
            "year": 2026,
        }
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 314647,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "礼物",
            "original_title": "GIFT",
            "aliases": ["礼物", "GIFT"],
            "year": 2026,
        }
    )
    c.mappings_repo.upsert(
        norm_key="gift",
        title_cn="礼物",
        title_en="GIFT",
        tmdb_id=314647,
        tmdb_kind="tv",
        category="tv",
        tmdb_name="礼物",
        source="auto",
    )
    c.tmdb_resolver.refresh_indexes()

    renamed_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        c.qb_pool,
        "list_torrent_files",
        lambda cfg, h: [SimpleNamespace(name="Gift.S01.2026.1080p.NF.WEB-DL-HHWEB/Gift.S01E06.2026.1080p.NF.WEB-DL-HHWEB.mkv")],
    )
    monkeypatch.setattr(c.qb_pool, "rename_file", lambda cfg, h, old, new: renamed_calls.append((old, new)))
    monkeypatch.setattr(c.qb_pool, "rename_folder", lambda cfg, h, old, new: renamed_calls.append((old, new)))

    qb_cfg = {"name": "qb1", "host": "http://127.0.0.1:8080"}
    torrent = SimpleNamespace(
        hash="h1",
        name="Gift.S01.2026.1080p.NF.WEB-DL-HHWEB",
        save_path="/downloads/web",
        category="web",
        state="stoppedDL",
        progress=0.0,
    )

    # Case 1: known_tmdb_id=302987 legitimately shares alias "Gift" -> must NOT be overwritten to 314647
    c.renamer_service.rename_torrent_pre_download(qb_cfg, torrent, known_tmdb_id=302987, dry_run=False)
    assert any("tmdb=302987" in new for _, new in renamed_calls)
    assert not any("tmdb=314647" in new for _, new in renamed_calls)

    # Case 2: unrelated known_tmdb_id=999999 -> genuine mismatch -> must still be corrected to 314647
    c.catalog_repo.upsert(
        {
            "tmdb_id": 999999,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "完全无关剧",
            "original_title": "Totally Different Show",
            "aliases": ["完全无关剧", "Totally Different Show"],
            "year": 2026,
        }
    )
    renamed_calls.clear()
    torrent2 = SimpleNamespace(
        hash="h2",
        name="Gift.S01.2026.1080p.NF.WEB-DL-HHWEB",
        save_path="/downloads/web",
        category="web",
        state="stoppedDL",
        progress=0.0,
    )
    c.renamer_service.rename_torrent_pre_download(qb_cfg, torrent2, known_tmdb_id=999999, dry_run=False)
    assert any("tmdb=314647" in new for _, new in renamed_calls)

"""Tests for v1.20.0 M-Team multi-official-group WEB/REMUX filter, HHanClub Tailwind search, and immediate backfill start."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from app.clients.mteam_search import (
    MTeamSearchClient,
    is_allowed_mteam_official_group,
    is_allowed_mteam_source,
    parse_mteam_search_payload,
)
from app.clients.nexusphp_search import extract_nexusphp_search_filters, parse_nexusphp_torrents_html
from app.clients.rss import RssItem
from app.main import create_app


def test_mteam_official_group_and_non_raw_disc_filtering() -> None:
    # Allowed official groups (including sub@group)
    for ok_name in (
        "FROM S04 2026 1080p AMZN WEB-DL H.264 DDP 5.1-ADWeb",
        "The Ramparts of Ice S01E02 1080p NF WEB-DL H.264-AnimeS@ADWeb",
        "Gift S01E01-E02 2026 1080p NF WEB-DL H.264 AAC2.0-HHWEB",
        "From 2026 S04 Complete 1080p AMZN WEB-DL DDP5.1 H.264-UBWEB",
        "kiDnap GAME S01 2026 2160p HamiVideo WEB-DL H.264 AAC2.0-CHDWEB",
        "Verity 2026 UHD BluRay 2160p REMUX DV HDR HEVC Atmos TrueHD 7.1-UBits",
        "The Last Boy Scout 1991 2160p UHD BluRay REMUX HEVC DoVi HDR10-CHD",
        "Sparks of Tomorrow S01 2026 1080p BluRay x265 10bit FLAC 2.0-ADE",
        "Renegade Immortal S01E172 2160p TX WEB-DL AAC2.0 H.265-MWeb",
    ):
        assert is_allowed_mteam_official_group(ok_name), ok_name

    # Rejected groups (non-official P2P & DIY raw-disc tags)
    for bad_group in (
        "ted the animated series 2026 S01E01 1080p AMZN WEB-DL H.264-NTb",
        "Honey.S01E04.1080p.HDTV.H264-ORGANiC.mkv",
        "Show S01E01 2026 1080p NF WEB-DL H.264-FLUX",
        "Movie 2026 2160p UHD Blu-ray HEVC TrueHD-DIY@CHD",
        "Anime 2026 1080p Blu-ray AVC LPCM-DIY@MTeam",
    ):
        assert not is_allowed_mteam_official_group(bad_group), bad_group

    # Allowed sources: WEB, REMUX (including smallDescr mentioning 原盘REMUX), official BluRay x264/x265 encode
    assert is_allowed_mteam_source("FROM S04 2026 1080p AMZN WEB-DL H.264-ADWeb", "", "402")
    assert is_allowed_mteam_source(
        "Verity 2026 UHD BluRay 2160p REMUX DV HDR HEVC TrueHD 7.1-UBits",
        "不存在的罪人 4K UHD原盘 REMUX 官方简繁",
        "439",
    )
    assert is_allowed_mteam_source(
        "The Last Boy Scout 1991 2160p UHD BluRay REMUX HEVC-CHD",
        "终极尖兵 美版原盘REMUX",
        "439",
    )
    assert is_allowed_mteam_source("Sparks of Tomorrow S01 2026 1080p BluRay x265 10bit FLAC 2.0-ADE", "", "405")

    # Blocked raw Blu-ray / DVD discs and HDTV
    assert not is_allowed_mteam_source("Movie 2026 2160p UHD Blu-ray HEVC TrueHD 7.1 Atmos-CHD", "4K UHD原盘", "421")
    assert not is_allowed_mteam_source("Show S01 2026 1080p Blu-ray AVC DTS-HD MA 5.1-UBits", "蓝光原盘", "438")
    assert not is_allowed_mteam_source("Anime S01 2026 1080p Blu-ray AVC LPCM 2.0-MTeam", "蓝光原盘", "405")
    assert not is_allowed_mteam_source("Movie 2026 1080p BDMV-CHD", "", "401")
    assert not is_allowed_mteam_source("Movie 2026 2160p UHD ISO-UBits", "", "401")
    assert not is_allowed_mteam_source("Show S01E01 1080p HDTV H.264-ADWeb", "", "402")


def test_mteam_search_drops_rss_team_lock_and_accepts_empty_labels_for_official_groups(monkeypatch: Any) -> None:
    captured_body: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kw: Any) -> None:
            pass

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> Any:
            captured_body.update(json)
            payload = {
                "code": "0",
                "data": {
                    "data": [
                        {
                            "id": "101",
                            "name": "FROM S04 2026 1080p AMZN WEB-DL H.264 DDP 5.1-ADWeb",
                            "smallDescr": "梦魇绝镇 第四季",
                            "category": "402",
                            "size": "12000000000",
                            "createdDate": "2026-12-18 10:00:00",
                            "labels": "0",
                            "labelsNew": [],
                            "status": {"seeders": "12"},
                        },
                        {
                            "id": "102",
                            "name": "FROM S04 2026 1080p AMZN WEB-DL H.264 DDP 5.1-NTb",
                            "smallDescr": "梦魇绝镇 第四季",
                            "category": "402",
                            "size": "12000000000",
                            "createdDate": "2026-12-18 10:00:00",
                            "labels": "0",
                            "labelsNew": [],
                            "status": {"seeders": "99"},
                        },
                        {
                            "id": "103",
                            "name": "FROM S04 2026 2160p UHD Blu-ray HEVC TrueHD-CHD",
                            "smallDescr": "梦魇绝镇 第四季 4K 原盘",
                            "category": "438",
                            "size": "85000000000",
                            "createdDate": "2026-12-18 10:00:00",
                            "labels": "0",
                            "labelsNew": ["中字"],
                            "status": {"seeders": "20"},
                        },
                        {
                            "id": "104",
                            "name": "FROM S04 2026 2160p UHD BluRay REMUX HEVC TrueHD-UBits",
                            "smallDescr": "梦魇绝镇 第四季 4K UHD原盘 REMUX",
                            "category": "439",
                            "size": "55000000000",
                            "createdDate": "2026-12-18 10:00:00",
                            "labels": "0",
                            "labelsNew": [],
                            "status": {"seeders": "15"},
                        },
                        {
                            "id": "105",
                            "name": "FROM S04E01 2026 1080p AMZN WEB-DL H.264-HHWEB",
                            "smallDescr": "梦魇绝镇 第01集 无中字",
                            "category": "402",
                            "size": "2000000000",
                            "createdDate": "2026-12-18 10:00:00",
                            "labels": "0",
                            "labelsNew": [],
                            "status": {"seeders": "10"},
                        },
                    ]
                },
            }
            return httpx.Response(200, json=payload, request=httpx.Request("POST", url))

    monkeypatch.setattr("app.clients.mteam_search.httpx.Client", _FakeClient)

    items = MTeamSearchClient().search(
        "https://m-team.cc",
        "梦魇绝镇",
        api_key="test-key",
        feed_id=9,
        feed_url="https://rss.m-team.cc/api/rss/fetch?categories=402&teams=44&uid=1&sign=s",
        tmdb_kind="tv",
    )
    assert "teams" not in captured_body
    assert "438" not in captured_body["categories"]
    assert "439" in captured_body["categories"]
    assert len(items) == 2
    assert "ADWeb" in items[0].title
    assert "UBits" in items[1].title


def test_parse_mteam_payload_keeps_explicit_no_cn_rejection() -> None:
    payload = {
        "code": "0",
        "data": {
            "data": [
                {
                    "id": "501",
                    "name": "Test.Show.S01E01.2026.1080p.NF.WEB-DL.H264-ADWeb",
                    "smallDescr": "测试剧 暂无中字",
                    "category": "402",
                    "size": "1500000000",
                    "status": {"seeders": "8"},
                }
            ]
        },
    }
    assert parse_mteam_search_payload(payload, api_origin="https://api.m-team.cc", feed_id=9) == []


def test_hhanclub_tailwind_html_parser_and_default_hhweb_filter() -> None:
    hh_url = "https://hhanclub.net/torrentrss.php?passkey=k&rows=100&icat=1&linktype=dl"
    assert extract_nexusphp_search_filters(hh_url, site_origin="https://hhanclub.net") == [("team[]", "1")]
    assert extract_nexusphp_search_filters(
        "https://hhanclub.net/torrentrss.php?tea5=1",
        site_origin="https://hhanclub.net",
    ) == [("team[]", "5")]
    assert extract_nexusphp_search_filters(
        "https://audiences.me/torrentrss.php?tea20=1",
        site_origin="https://audiences.me",
    ) == [("team20", "1")]

    hhan_html = """
    <html><body>
    <div class="w-full bg-[#FFFFFF] flex z-10 !rounded-[3px] torrent-table-sub-info">
        <div class="torrent-cat">
            <a href='?cat[]=402'><img src='styles/HHan/icons/icon-tv.svg' alt='类型'></a>
        </div>
        <div class="flex torrent-table-for-spider-info torrent-title">
            <div class="flex-col flex">
                <a href='details.php?id=230151&hit=1' class='font-bold torrent-info-text-name'>Gift S01 2026 1080p NF WEB-DL H.264 AAC2.0-HHWEB</a>
                <div class="flex items-center">
                    <div class='truncate torrent-info-text-small_name'>天赋 / 礼物 | 第06集 | 1080p SDR</div>
                </div>
            </div>
        </div>
        <div class="torrent-info">
            <div class="torrent-info-text torrent-info-text-size"> 2.36 GB </div>
            <div class="torrent-info-text torrent-info-text-added">
                <span title="2026-12-20 21:51:53">20时32分钟</span>
            </div>
            <div class="torrent-info-text torrent-info-text-seeders">
                <a href="details.php?id=230151&amp;hit=1&amp;dllist=1#seeders">53</a>
            </div>
        </div>
        <div class="torrent-manage">
            <a href="download.php?id=230151&passkey=abc123">下载</a>
        </div>
    </div>
    </body></html>
    """
    items = parse_nexusphp_torrents_html(hhan_html, site_origin="https://hhanclub.net", feed_id=2)
    assert len(items) == 1
    it = items[0]
    assert it.title == "Gift S01 2026 1080p NF WEB-DL H.264 AAC2.0-HHWEB[天赋 / 礼物 | 第06集 | 1080p SDR]"
    assert it.category == "剧集"
    assert it.seeders == 53
    assert it.pub_date == "2026-12-20 21:51:53"
    assert it.enclosure_bytes == int(2.36 * 1024**3)
    assert it.download_url == "https://hhanclub.net/download.php?id=230151&passkey=abc123"


def test_backfill_search_pushes_and_resumes_immediately_bypassing_delay(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AUTH_PASSWORD", "")
    app = create_app(start_scheduler=False)
    c = app.state.container

    c.settings_repo.patch(
        "mode",
        {
            "auto_download_dry_run": False,
            "qb_manager_dry_run": False,
            "renamer_dry_run": False,
        },
    )
    c.qb_repo.upsert_client(name="qb1", host="http://127.0.0.1:8080", username="admin", password="pw", enabled=True)
    c.qb_repo.upsert_rule(
        {
            "client_name": "qb1",
            "category": "web",
            "delay_start_hours": 4.0,
            "enabled": True,
        }
    )
    c.settings_repo.set(
        "download_target",
        {
            "qb_client": "qb1",
            "category": "web",
            "save_path": "/downloads/web",
            "add_paused": True,
            "min_free_disk_gb": 10,
        },
    )

    feed = c.feeds_repo.create(
        name="mteam",
        url="https://rss.m-team.cc/api/rss/fetch?uid=1&sign=s",
        site_origin="https://m-team.cc",
        for_chase=False,
        for_backfill=True,
        site_cookie="mt_key_ok",
    )
    c.catalog_repo.upsert(
        {
            "tmdb_id": 302987,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "天赋",
            "original_title": "Gift",
            "aliases": ["天赋", "Gift"],
            "year": 2026,
        }
    )
    c.subs_repo.upsert(
        {
            "tmdb_id": 302987,
            "tmdb_kind": "tv",
            "category": "tv",
            "title": "天赋",
            "target_spec_key": "1080p:SDR",
            "target_resolution": "1080p",
            "target_dr": "SDR",
            "status": "active",
        }
    )
    c.tmdb_resolver.refresh_indexes()

    added_hashes: list[tuple[str, bool]] = []
    resumed_hashes: list[str] = []
    renamed_calls: list[str] = []

    monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg: [])
    monkeypatch.setattr(c.qb_pool, "get_free_space_bytes", lambda cfg, path=None: 500 * 1024**3)
    monkeypatch.setattr(
        "app.services.auto_download_planner.check_disk_space_ok",
        lambda *a, **kw: (True, 500.0),
    )

    def _fake_add(cfg: dict[str, Any], **kw: Any) -> str:
        h = f"hash_{len(added_hashes) + 1}"
        added_hashes.append((h, bool(kw.get("is_paused"))))
        return h

    monkeypatch.setattr(c.qb_pool, "add_torrent", _fake_add)
    monkeypatch.setattr(c.qb_pool, "resume_torrent", lambda cfg, h: resumed_hashes.append(h))
    monkeypatch.setattr(
        c.renamer_service,
        "rename_torrent_pre_download",
        lambda cfg, t, known_tmdb_id=None: renamed_calls.append(f"{t.hash}:{known_tmdb_id}"),
    )

    # 1) Regular auto-download (immediate_start=False) respects delay_start_hours=4.0 -> stays paused
    c.rss_items_repo.upsert_items(
        int(feed["id"]),
        "mteam",
        [
            {
                "guid_key": "g-e01",
                "raw_title": "Gift S01E01 2026 1080p NF WEB-DL H.264-HHWEB[天赋 第01集]",
                "rss_category": "剧集",
                "pub_date": "2026-12-20 10:00:00",
                "download_url": "https://api.m-team.cc/api/torrent/genDlToken?id=1",
                "enclosure_bytes": 1_500_000_000,
                "seeders": 20,
                "tmdb_id": 302987,
                "tmdb_kind": "tv",
            }
        ],
    )
    res_regular = c.wall_service.run_auto_download(only_tmdb=(302987, "tv"), immediate_start=False)
    assert res_regular["pushed"] == 1
    assert added_hashes == [("hash_1", True)]
    assert renamed_calls == ["hash_1:302987"]
    assert resumed_hashes == []

    # 2) Backfill search (search_missing_via_rss) -> adds paused, pre-renames, and IMMEDIATELY resumes
    monkeypatch.setattr(
        c.wall_service.rss_ingest.mteam_search,
        "search",
        lambda *a, **kw: [
            RssItem(
                guid_key="g-e02",
                title="Gift S01E02 2026 1080p NF WEB-DL H.264-HHWEB[天赋 第02集]",
                category="剧集",
                pub_date="2026-12-20 10:00:00",
                download_url="https://api.m-team.cc/api/torrent/genDlToken?id=2",
                enclosure_bytes=1_500_000_000,
                seeders=25,
            )
        ],
    )
    res_bf = c.wall_service.search_missing_via_rss(302987, "天赋", force=True)
    assert res_bf["auto_download"]["pushed"] == 1
    assert added_hashes[-1] == ("hash_2", True)
    assert renamed_calls[-1] == "hash_2:302987"
    assert resumed_hashes == ["hash_2"]

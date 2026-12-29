"""FastAPI v4 integration tests covering poster wall, RSS icons/no-URL privacy, global proxy, downloader, and library."""

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.clients.clouddrive2 import CloudDrive2Client
from app.main import create_app


def test_fresh_zero_config_defaults_and_cd2_discover(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "fresh.db", start_scheduler=False)
    with TestClient(app) as client:
        st = client.get("/api/library/settings").json()
        assert st["proxy"]["url"] == ""
        assert st["tmdb"]["has_api_key"] is False
        assert st["emby"]["url"] == ""
        assert st["emby"]["has_api_key"] is False
        assert st["clouddrive2"]["enabled"] is False
        assert st["clouddrive2"]["url"] == ""
        assert st["clouddrive2"]["has_api_token"] is False
        assert st["clouddrive2"]["path_mappings"] == []
        assert st["clouddrive2"]["cleanup_targets"] == []

        # Persist and deduplicate cleanup_targets via settings PUT
        upd_cd2 = client.put(
            "/api/library/settings",
            json={
                "clouddrive2": {
                    "cleanup_targets": [
                        {"client_name": "QB1", "category": "tv"},
                        {"client_name": "QB1", "category": "TV"},
                        {"client_name": "QB2", "category": "anime"},
                    ]
                }
            },
        ).json()
        assert upd_cd2["clouddrive2"]["cleanup_targets"] == [
            {"client_name": "QB1", "category": "tv"},
            {"client_name": "QB2", "category": "anime"},
        ]

        assert client.get("/api/library/gaps/config").json()["libraries"] == []
        assert client.get("/api/downloader/clients").json() == []
        tgt = client.get("/api/downloader/target").json()
        assert tgt["qb_client"] == ""
        assert tgt["category"] == ""
        assert client.get("/api/downloader/tmdb-rename").json()["scan_dirs"] == []
        assert client.get("/api/rss/feeds").json() == []

        disc_empty = client.post("/api/library/cd2/discover", json={}).json()
        assert disc_empty["ok"] is False

        monkeypatch.setattr(
            CloudDrive2Client,
            "discover_cloud_folders",
            lambda self: {"cloud_roots": ["/cloud"], "cloud_dirs": ["/cloud", "/cloud/tv"]},
        )
        disc_ok = client.post(
            "/api/library/cd2/discover",
            json={"url": "http://127.0.0.1:19798", "api_token": "tok"},
        ).json()
        assert disc_ok["ok"] is True
        assert disc_ok["cloud_dirs"] == ["/cloud", "/cloud/tv"]
        assert isinstance(disc_ok["local_dirs"], list) and len(disc_ok["local_dirs"]) >= 1


def test_v4_api_end_to_end(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "api_v4.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        # Health & Overview
        assert client.get("/api/library/health").json()["status"] == "ok"
        idx_resp = client.get("/")
        assert idx_resp.status_code == 200
        assert "media-hub" in idx_resp.text or "首页" in idx_resp.text
        assert "no-cache" in idx_resp.headers.get("cache-control", "")
        for js_name in (
            "core.js",
            "wall.js",
            "detail.js",
            "identify.js",
            "rss.js",
            "downloader_rules.js",
            "downloader_ops.js",
            "library.js",
        ):
            assert f"/static/js/{js_name}?v={app.version}" in idx_resp.text
            assert client.get(f"/static/js/{js_name}").status_code == 200
        assert f"/static/app.css?v={app.version}" in idx_resp.text

        # RSS create enforces >= 300s interval
        bad_rss = client.post(
            "/api/rss/feeds",
            json={"name": "TooFast", "url": "https://example.com/rss", "interval_seconds": 120},
        )
        assert bad_rss.status_code == 400

        # RSS create returns sanitized feed without exposing secret URL
        ok_rss = client.post(
            "/api/rss/feeds",
            json={
                "name": "SiteA",
                "url": "https://example.com/torrentrss.xml",
                "interval_seconds": 600,
                "use_proxy": True,
            },
        )
        assert ok_rss.status_code == 200
        feed_data = ok_rss.json()
        assert "url" not in feed_data
        assert bool(feed_data["use_proxy"]) is True

        # Feed list omits URL and icon endpoint serves fallback SVG cleanly
        feeds = client.get("/api/rss/feeds").json()
        assert len(feeds) == 1
        assert "url" not in feeds[0]
        icon_resp = client.get(f"/api/rss/feeds/{feeds[0]['id']}/icon")
        assert icon_resp.status_code == 200
        assert "image/" in icon_resp.headers["content-type"]

        # Seed catalog & RSS items: 88888 (Ep1 2160p HDR -> auto-enrolled to Following),
        # and 88889 (Ep5 2160p HDR -> shown on Home wall for manual decision)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 88888,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "测试风华录",
                "original_title": "Test Record",
                "year": 2026,
                "poster_path": "/test.jpg",
                "overview": "剧情简介",
                "aliases": ["测试风华录", "Test Record"],
            }
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 88889,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "半途新剧",
                "original_title": "Mid Show",
                "year": 2026,
                "poster_path": "/mid.jpg",
                "overview": "剧情简介2",
                "aliases": ["半途新剧", "Mid Show"],
            }
        )
        c.rss_items_repo.upsert_items(
            feeds[0]["id"],
            "SiteA",
            [
                {
                    "guid_key": "g_1",
                    "raw_title": "Test Record S01E01 2026 2160p WEB-DL HDR-TeamWebA [测试风华录]",
                    "rss_category": "TV Series",
                    "pub_date": "2026-12-13T10:00:00Z",
                    "download_url": "https://example.com/dl/1",
                    "enclosure_bytes": 4_500_000_000,
                    "tmdb_id": 88888,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "g_2",
                    "raw_title": "[剧集]Mid Show S01E05 2026 2160p WEB-DL HDR-TeamWebA[半途新剧 第05集][4.10 GB]",
                    "rss_category": "TV Series",
                    "pub_date": "2026-12-13T10:00:00Z",
                    "download_url": "https://example.com/dl/2",
                    "enclosure_bytes": 4_400_000_000,
                    "tmdb_id": 88889,
                    "tmdb_kind": "tv",
                },
            ],
        )

        # Home wall is read-only on GET; sync_wall_state() auto-enrolls 88888 into Following
        c.settings_repo.patch("hotlist", {"enabled": False})
        c.settings_repo.patch("chase_policy", {"auto_ep1_tv_donghua": True})
        assert c.subs_repo.get(88888, "tv") is None
        _ = client.get("/api/wall?category=tv").json()
        assert c.subs_repo.get(88888, "tv") is None
        sync_res = c.wall_service.sync_wall_state(refresh_tmdb=False)
        assert sync_res["auto_subscribed"] >= 1
        wall = client.get("/api/wall?category=tv").json()
        assert len(wall["cards"]) == 1
        card = wall["cards"][0]
        assert card["tmdb_id"] == 88889
        assert card["spec_count"] >= 1
        assert card["rss_item_count"] == 1

        fol_act = client.get("/api/wall/following?state=active").json()
        assert any(x["tmdb_id"] == 88888 for x in fol_act["cards"])

        detail = client.get("/api/wall/media/tv/88888").json()
        assert detail["title"] == "测试风华录"
        assert len(detail["specs"]) >= 1
        assert len(detail["episodes"]) == 1

        # Subscribe to 88889 manually and verify persistence + unsubscribe
        sub_res = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 88889,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "半途新剧",
                "target_spec_key": "2160p:HDR",
                "target_resolution": "2160p",
                "target_dr": "HDR",
                "sdr_fallback": True,
                "allow_dv": False,
                "run_now": False,
            },
        )
        assert sub_res.status_code == 200
        assert len(client.get("/api/library/subscriptions").json()) == 2
        client.delete("/api/wall/subscribe/tv/88889")
        assert len(client.get("/api/library/subscriptions").json()) == 1

        # QB client create & delete CRUD
        qbc = client.post(
            "/api/downloader/clients",
            json={"name": "QBTemp", "host": "http://127.0.0.1:8080", "username": "u", "password": "p"},
        )
        assert qbc.status_code == 200
        assert any(x["name"] == "QBTemp" for x in client.get("/api/downloader/clients").json())
        assert client.delete("/api/downloader/clients/QBTemp").status_code == 200
        assert not any(x["name"] == "QBTemp" for x in client.get("/api/downloader/clients").json())

        # Global proxy settings & downloader rules / TMDB test endpoint
        upd = client.put(
            "/api/library/settings",
            json={"proxy": {"url": "http://127.0.0.1:7890"}},
        ).json()
        assert upd["proxy"]["url"] == "http://127.0.0.1:7890"

        rr = client.post(
            "/api/downloader/rename-rules",
            json={
                "name": "OffsetTest",
                "scan_dir": "/downloads/tv",
                "match_pattern": "Demo Show",
                "mode": "offset",
                "source_code": "S04E01",
                "target_code": "S01E186",
            },
        ).json()
        assert rr["source_season"] == 4
        assert rr["target_season"] == 1
        assert rr["episode_offset"] == 185

        tag_res = client.post(
            "/api/downloader/tmdb-rename/test",
            json={
                "sample_text": "Test Record S01E01 2026 2160p WEB-DL-TeamWebA",
                "sample_file": "Test.Record.S01E01.2026.2160p.WEB-DL-TeamWebA.mkv",
            },
        )
        assert tag_res.status_code == 200
        assert tag_res.json()["matched"] is True
        assert tag_res.json()["tmdb_id"] == 88888
        assert tag_res.json()["file_out"].endswith("-[tmdb=88888].mkv")

        # CD2 status disabled safely returns dry_run=True
        cd2_st = client.get("/api/downloader/cd2/status").json()
        assert cd2_st["enabled"] is False
        assert cd2_st["dry_run"] is True


def test_wall_visibility_pending_category_short_drama_and_completed_wash(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "v4_filter.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "SiteA", "url": "https://example.com/rss2.xml", "interval_seconds": 600},
        ).json()

        # Ended TV show already subscribed with a 3.5 GB download record
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "完结洗版剧",
                "original_title": "Ended Wash Show",
                "year": 2026,
                "status": "Ended",
                "is_ended": True,
                "aliases": ["完结洗版剧", "Ended Wash Show"],
            }
        )
        # Non-Emby 1080p SDR & 2160p SDR TV (must be hidden from wall)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1002,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "礼物",
                "original_title": "Gift",
                "year": 2026,
                "aliases": ["礼物", "Gift"],
            }
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1003,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "你却爱着一个他",
                "original_title": "Knot",
                "year": 2026,
                "aliases": ["你却爱着一个他", "Knot"],
            }
        )
        # In-Emby 1080p SDR TV (must auto-enroll into Following and NOT stay on Home)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1004,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "库内标清剧",
                "original_title": "Emby 1080p",
                "year": 2026,
                "aliases": ["库内标清剧", "Emby 1080p"],
            }
        )
        # Non-Emby Ep5 2160p HDR TV (must stay on Home wall for manual decision)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1005,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "半途4K剧",
                "original_title": "Mid 4K Show",
                "year": 2026,
                "aliases": ["半途4K剧", "Mid 4K Show"],
            }
        )
        c.emby_repo.replace_snapshot(
            [
                {
                    "emby_series_id": "emby-1004",
                    "tmdb_id": 1004,
                    "title": "库内标清剧",
                    "original_title": "Emby 1080p",
                    "year": 2026,
                    "category": "tv",
                    "status": "Continuing",
                    "episode_count": 3,
                }
            ],
            [],
        )

        c.rss_items_repo.upsert_items(
            feed["id"],
            "SiteA",
            [
                {
                    "guid_key": "k_ended_wash",
                    "raw_title": "[剧集]Ended Wash Show S01E01 2026 2160p WEB-DL HDR-TeamWebA[完结洗版剧 第01集][5.20 GB]",
                    "enclosure_bytes": int(5.2 * 1024**3),
                    "tmdb_id": 1001,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "k_1080_hide",
                    "raw_title": "[剧集]Gift S01E04 2026 1080p WEB-DL-TeamWebA[礼物 第04集][1.60 GB]",
                    "enclosure_bytes": int(1.6 * 1024**3),
                    "tmdb_id": 1002,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "k_2160sdr_hide",
                    "raw_title": "[剧集]Knot S01E20 2026 2160p WEB-DL-TeamWebA[你却爱着一个他 第20集][2.90 GB]",
                    "enclosure_bytes": int(2.9 * 1024**3),
                    "tmdb_id": 1003,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "k_emby_1080_show",
                    "raw_title": "[剧集]Emby 1080p S01E04 2026 1080p WEB-DL-TeamWebA[库内标清剧 第04集][1.50 GB]",
                    "enclosure_bytes": int(1.5 * 1024**3),
                    "tmdb_id": 1004,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "k_mid_4k_home",
                    "raw_title": "[剧集]Mid 4K Show S01E05 2026 2160p WEB-DL HDR-TeamWebA[半途4K剧 第05集][4.30 GB]",
                    "enclosure_bytes": int(4.3 * 1024**3),
                    "tmdb_id": 1005,
                    "tmdb_kind": "tv",
                },
                # Unrecognized items: short_drama (exclude), Baha anime (exclude), 2160p HDR TV (only under tv), CR anime (only under anime)
                {
                    "guid_key": "k_short_skip",
                    "raw_title": "[短剧]Lin Doctor S01 1080p WEB-DL-TeamWebA[林医生 | 全90集][420 MB]",
                },
                {
                    "guid_key": "k_baha_skip",
                    "raw_title": "[剧集]Mahou no Shimai LuluttoLilly Part 2 S01E23 2026 1080p Baha WEB-DL x264 AAC-AnimeS@TeamWebB[2026年10月新番 | 魔法姊妹露露特莉莉 | 第23集][450 MB]",
                },
                {
                    "guid_key": "k_unrec_tv_hdr",
                    "raw_title": "[剧集]Unknown FourK Show S01E01 2026 2160p WEB-DL HDR-TeamWebA[未知4K剧 第01集][4.10 GB]",
                },
                {
                    "guid_key": "k_unrec_anime_cr",
                    "raw_title": "[动漫]Unknown CR Anime S01E02 2026 1080p CR WEB-DL-TeamWebA[未知CR番剧 第02集][1.10 GB]",
                },
            ],
        )

        # Subscribe to ended show 1001 and create an earlier 3.5 GB dry-run/pushed record
        sub_resp = client.post(
            "/api/wall/subscribe",
            json={
                "tmdb_id": 1001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "完结洗版剧",
                "target_spec_key": "2160p:HDR",
                "target_resolution": "2160p",
                "target_dr": "HDR",
                "run_now": False,
            },
        )
        assert sub_resp.status_code == 200
        assert sub_resp.json()["subscription"]["status"] == "completed"

        c.downloads_repo.create(
            {
                "tmdb_id": 1001,
                "tmdb_kind": "tv",
                "title": "完结洗版剧",
                "season": 1,
                "episodes": [1],
                "spec_key": "2160p:HDR",
                "match_level": 2,
                "raw_title": "Ended Wash Show S01E01 Old",
                "resolution": "2160p",
                "is_hdr": True,
                "per_episode_gb": 3.5,
                "quality_tier": 4,
                "quality_score": 4087,
                "status": "dry_run",
            }
        )

        wall_tv = client.get("/api/wall?category=tv").json()
        tv_titles = {x["title"] for x in wall_tv["cards"]}
        assert "礼物" not in tv_titles
        assert "你却爱着一个他" in tv_titles  # 2160p SDR visible when sdr_fallback=True
        assert "库内标清剧" not in tv_titles  # auto-enrolled into Following
        assert "完结洗版剧" not in tv_titles  # already subscribed (completed)
        assert "半途4K剧" in tv_titles

        # When sdr_fallback is turned off, 2160p SDR is hidden again
        c.settings_repo.patch("chase_policy", {"sdr_fallback": False})
        wall_tv_strict = client.get("/api/wall?category=tv").json()
        assert "你却爱着一个他" not in {x["title"] for x in wall_tv_strict["cards"]}
        c.settings_repo.patch("chase_policy", {"sdr_fallback": True})

        # Pending RSS under category=tv only includes 2160p HDR TV (no short_drama, no Baha, no CR anime)
        pend_tv_titles = [r["title_guess"] for r in wall_tv["pending_rss"]]
        assert pend_tv_titles == ["未知4K剧"]

        wall_anime = client.get("/api/wall?category=anime").json()
        pend_anime_titles = [r["title_guess"] for r in wall_anime["pending_rss"]]
        assert pend_anime_titles == ["未知CR番剧"]

        # Following wall separates active (in-Emby 1004) vs completed (1001) and counts upgrades
        run_res = client.post("/api/wall/run").json()
        assert run_res["upgraded"] == 1

        fol_act = client.get("/api/wall/following?state=active").json()
        assert any(c["title"] == "库内标清剧" for c in fol_act["cards"])

        fol_comp = client.get("/api/wall/following?state=completed").json()
        assert fol_comp["state_counts"]["completed"] == 1
        assert fol_comp["cards"][0]["title"] == "完结洗版剧"
        assert fol_comp["cards"][0]["upgrade_count"] == 1

        # Cancelling an auto-enrolled show keeps it paused so it does not re-enroll automatically
        client.delete("/api/wall/subscribe/tv/1004")
        fol_act_after = client.get("/api/wall/following?state=active").json()
        assert not any(c["title"] == "库内标清剧" for c in fol_act_after["cards"])

        # Empty library_codes in gap report must return 0 items while listing available libraries
        gaps_empty = client.get("/api/library/gaps/report?library_codes=").json()
        assert gaps_empty["items"] == []
        assert len(gaps_empty["libraries"]) >= 1


def test_in_library_new_season_auto_revives_and_donghua_tab(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "revive.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "SiteA", "url": "https://example.com/rss3.xml", "interval_seconds": 600},
        ).json()

        # Ended anime S01 in Emby + ended donghua in Emby
        c.catalog_repo.upsert(
            {
                "tmdb_id": 60761,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "钻石王牌",
                "original_title": "Daiya no A",
                "year": 2013,
                "status": "Ended",
                "is_ended": True,
                "aliases": ["钻石王牌", "Daiya no A"],
            }
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 236534,
                "tmdb_kind": "tv",
                "category": "donghua",
                "title": "牧神记",
                "original_title": "Tales of Herding Gods",
                "year": 2024,
                "status": "Returning Series",
                "is_ended": False,
                "aliases": ["牧神记", "Tales of Herding Gods"],
            }
        )
        c.emby_repo.replace_snapshot(
            [
                {
                    "emby_series_id": "emby-an-1",
                    "tmdb_id": 60761,
                    "title": "钻石王牌",
                    "category": "anime",
                    "status": "Ended",
                    "episode_count": 51,
                },
                {
                    "emby_series_id": "emby-dh-1",
                    "tmdb_id": 236534,
                    "title": "牧神记",
                    "category": "donghua",
                    "library_code": "cnanime",
                    "status": "Continuing",
                    "episode_count": 112,
                },
            ],
            [
                {"emby_series_id": "emby-an-1", "season": 1, "episode": 51},
                {"emby_series_id": "emby-dh-1", "season": 1, "episode": 112},
            ],
        )

        # Subscribe anime as completed from long ago
        c.subs_repo.upsert(
            {
                "tmdb_id": 60761,
                "tmdb_kind": "tv",
                "category": "anime",
                "title": "钻石王牌",
                "target_spec_key": "CR:1080p:SDR",
                "target_resolution": "1080p",
                "target_dr": "SDR",
                "target_platform": "CR",
                "sdr_fallback": True,
                "status": "completed",
            }
        )

        # New season S04E23 drops on Baha (no CR available) + donghua S01E113 drops
        c.rss_items_repo.upsert_items(
            feed["id"],
            "SiteA",
            [
                {
                    "guid_key": "g_an_new",
                    "raw_title": "[剧集]Daiya no A S04E23 2026 1080p Baha WEB-DL x264 AAC-AnimeS@TeamWebB[钻石王牌 第23集][490 MB]",
                    "enclosure_bytes": 500_000_000,
                    "tmdb_id": 60761,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "g_dh_new",
                    "raw_title": "[动漫]Tales of Herding Gods S01E113 2024 2160p WEB-DL H.265 HDR AAC-TeamWebA[牧神记 第113集 [内嵌中字]][1.89 GB]",
                    "enclosure_bytes": 1_950_000_000,
                    "tmdb_id": 236534,
                    "tmdb_kind": "tv",
                },
            ],
        )

        # New season automatically revives completed -> active and grabs non-CR Baha fallback
        run_res = client.post("/api/wall/run").json()
        assert run_res["pushed"] == 2

        fol_act = client.get("/api/wall/following?state=active").json()
        assert fol_act["counts"]["donghua"] == 1
        assert fol_act["counts"]["anime"] == 1
        dh_card = next(x for x in fol_act["cards"] if x["category"] == "donghua")
        assert dh_card["best_spec_badge"] == "2160p HDR"


def test_identify_inspect_override_and_year_isolation(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "inspect.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "SiteA", "url": "https://example.com/rss2", "interval_seconds": 600},
        ).json()

        # Seed two different shows sharing the same title across years
        c.catalog_repo.upsert(
            {
                "tmdb_id": 1001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "同一片名",
                "original_title": "Same Title",
                "year": 2015,
                "aliases": ["Same Title", "同一片名"],
            }
        )
        c.catalog_repo.upsert(
            {
                "tmdb_id": 2002,
                "tmdb_kind": "tv",
                "category": "donghua",
                "title": "同一片名",
                "original_title": "Same Title",
                "year": 2026,
                "aliases": ["Same Title", "同一片名"],
            }
        )
        # Wrong initial mapping binds bare title -> 1001
        c.mappings_repo.upsert(
            norm_key="sametitle",
            tmdb_id=1001,
            tmdb_kind="tv",
            category="tv",
            tmdb_name="同一片名",
            source="auto",
        )
        c.tmdb_resolver.refresh_indexes()

        raw_2026 = "Same.Title.S01E01.2026.2160p.WEB-DL-TeamWebA[同一片名].mkv"
        c.rss_items_repo.upsert_items(
            feed["id"],
            "SiteA",
            [
                {
                    "guid_key": "gk_wrong",
                    "raw_title": f"[剧集]{raw_2026}",
                    "enclosure_bytes": 4_000_000_000,
                    "tmdb_id": 1001,
                    "tmdb_kind": "tv",
                }
            ],
        )

        # Correct 2026 release via inspect -> resolve (override_existing=True)
        res_corr = client.post(
            "/api/wall/identify/resolve",
            json={
                "tmdb_id": 2002,
                "tmdb_kind": "tv",
                "category": "donghua",
                "raw_text": raw_2026,
                "override_existing": True,
                "resume_now": False,
            },
        )
        assert res_corr.status_code == 200
        assert res_corr.json()["tmdb_id"] == 2002

        # Cached RSS item was rebound to corrected 2002
        rebound = c.rss_items_repo.get("gk_wrong")
        assert rebound is not None and rebound["tmdb_id"] == 2002

        # Inspecting subsequent 2026 episode returns manual correction & donghua category
        insp_2026 = client.post(
            "/api/wall/identify/inspect",
            json={"raw_text": "Same.Title.S01E02.2026.2160p.WEB-DL-TeamWebA[同一片名].mkv"},
        ).json()
        assert insp_2026["matched"] is True
        assert insp_2026["tmdb_id"] == 2002
        assert insp_2026["category"] == "donghua"
        assert insp_2026["source"] == "mapping:manual"
        assert insp_2026["rename_preview"].endswith("-[tmdb=2002].mkv")

        # Inspecting 2015 remake still resolves to 1001 without colliding with 2026 correction
        insp_2015 = client.post(
            "/api/wall/identify/inspect",
            json={"raw_text": "Same.Title.S01E01.2015.1080p.WEB-DL-TeamWebA[同一片名].mkv"},
        ).json()
        assert insp_2015["matched"] is True
        assert insp_2015["tmdb_id"] == 1001

        # Clear manual mapping reverts cleanly
        cleared = client.post(
            "/api/wall/identify/clear-mapping",
            json={"raw_text": raw_2026},
        ).json()
        assert cleared["ok"] is True
        assert cleared["deleted"] >= 1


def test_rename_qb_client_cascades_all_references(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "qb_rename.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        assert client.post(
            "/api/downloader/clients",
            json={"name": "QB1", "host": "http://127.0.0.1:8081", "username": "u1", "password": "secret"},
        ).status_code == 200
        assert client.post(
            "/api/downloader/clients",
            json={"name": "QB2", "host": "http://127.0.0.1:8082", "username": "u2", "password": "p2"},
        ).status_code == 200

        # Populate references across rules, seeding states, download records, pending_identifications, and settings
        c.qb_repo.upsert_rule({"client_name": "QB1", "category": "tv", "delay_start_hours": 1.0})
        c.qb_repo.upsert_seeding_state(
            state_key="QB1:abc123",
            client_name="QB1",
            torrent_hash="abc123",
            elapsed_minutes=12.5,
            target_minutes=60,
            last_active_ts=1000.0,
        )
        dl = c.downloads_repo.create(
            {
                "tmdb_id": 12345,
                "tmdb_kind": "tv",
                "title": "Demo",
                "torrent_hash": "abc123",
                "qb_client": "QB1",
                "category": "tv",
                "raw_title": "Demo.S01E01.2160p",
                "status": "pushed",
            }
        )
        pending = c.pending_ident_repo.upsert_pending(
            {
                "norm_key": "demo",
                "torrent_hash": "def456",
                "qb_client": "QB1",
                "raw_title": "Unknown.S01E01.2160p",
                "category": "tv",
            }
        )
        client.put("/api/downloader/target", json={"qb_client": "QB1", "category": "tv", "save_path": "/dl", "add_paused": True})
        client.put(
            "/api/library/settings",
            json={
                "clouddrive2": {
                    "cleanup_targets": [
                        {"client_name": "QB1", "category": "tv"},
                        {"client_name": "QB2", "category": "anime"},
                    ]
                }
            },
        )
        c.qb_pool._clients["QB1"] = (("http://127.0.0.1:8081", "u1", "secret"), object())  # type: ignore[assignment]

        # Rename QB1 -> 主下载 with blank password (must preserve existing password and cascade)
        res = client.post(
            "/api/downloader/clients",
            json={
                "original_name": "QB1",
                "name": "主下载",
                "host": "http://127.0.0.1:8081/",
                "username": "u1",
                "password": "",
                "enabled": True,
            },
        )
        assert res.status_code == 200
        assert res.json()["name"] == "主下载"
        assert res.json()["has_password"] is True

        assert c.qb_repo.get_client("QB1") is None
        renamed = c.qb_repo.get_client("主下载")
        assert renamed is not None and renamed["password"] == "secret"
        assert "QB1" not in c.qb_pool._clients

        rules = c.qb_repo.list_rules(client_name="主下载")
        assert len(rules) == 1 and rules[0]["category"] == "tv"
        assert c.qb_repo.get_seeding_state("QB1:abc123") is None
        ss = c.qb_repo.get_seeding_state("主下载:abc123")
        assert ss is not None and ss["client_name"] == "主下载"

        dl_after = c.downloads_repo.get(dl["id"])
        assert dl_after is not None and dl_after["qb_client"] == "主下载"
        pending_after = c.pending_ident_repo.get(pending["id"])
        assert pending_after is not None and pending_after["qb_client"] == "主下载"

        assert client.get("/api/downloader/target").json()["qb_client"] == "主下载"
        cd2_targets = client.get("/api/library/settings").json()["clouddrive2"]["cleanup_targets"]
        assert cd2_targets == [
            {"client_name": "主下载", "category": "tv"},
            {"client_name": "QB2", "category": "anime"},
        ]

        # Reject renaming to an already-existing client name
        dup_res = client.post(
            "/api/downloader/clients",
            json={"original_name": "主下载", "name": "QB2", "host": "http://127.0.0.1:8081"},
        )
        assert dup_res.status_code == 400
        assert "已存在" in dup_res.json()["detail"]


def test_complete_pack_auto_download_dedup_and_upgrade(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "packs.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("hotlist", {"enabled": False})
    c.settings_repo.patch("chase_policy", {"auto_ep1_tv_donghua": True})

    with TestClient(app) as client:
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "SiteB", "url": "https://example.com/packs.xml", "interval_seconds": 600},
        ).json()

        # Case 1: Brand-new TV show with S01 Complete 2160p HDR [全8集] + loose S01E01 -> pushes ONLY Complete Pack
        c.catalog_repo.upsert(
            {
                "tmdb_id": 70001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "全集新剧",
                "original_title": "Brand New Pack Show",
                "year": 2026,
                "status": "Ended",
                "is_ended": True,
            }
        )
        # Case 2: Weekly show in Emby (S01E01..E11 at 2160p HDR) with both S01E12 and S01 Complete [全12集] -> pushes ONLY S01E12
        c.catalog_repo.upsert(
            {
                "tmdb_id": 70002,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "追更剧",
                "original_title": "Weekly Chase Show",
                "year": 2026,
                "status": "Returning Series",
                "is_ended": False,
            }
        )
        # Case 3: Existing show in Emby (S01E01..E08 at 1080p SDR) receives S01 Complete 2160p HDR [全8集] -> pushes Pack upgrade
        c.catalog_repo.upsert(
            {
                "tmdb_id": 70003,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "洗版剧",
                "original_title": "Upgrade Pack Show",
                "year": 2026,
                "status": "Ended",
                "is_ended": True,
            }
        )
        c.emby_repo.replace_snapshot(
            [
                {"emby_series_id": "em_70002", "tmdb_id": 70002, "title": "追更剧", "category": "tv", "status": "Continuing"},
                {"emby_series_id": "em_70003", "tmdb_id": 70003, "title": "洗版剧", "category": "tv", "status": "Ended"},
            ],
            [
                *[
                    {"emby_series_id": "em_70002", "season": 1, "episode": ep, "resolution": "2160p", "is_hdr": True, "is_hfr": False}
                    for ep in range(1, 12)
                ],
                *[
                    {"emby_series_id": "em_70003", "season": 1, "episode": ep, "resolution": "1080p", "is_hdr": False, "is_hfr": False}
                    for ep in range(1, 9)
                ],
            ],
        )

        c.rss_items_repo.upsert_items(
            feed["id"],
            "SiteB",
            [
                {
                    "guid_key": "gk_pack_new",
                    "raw_title": "[剧集]Brand New Pack Show S01 Complete 2026 2160p WEB-DL H265 HDR-TeamWebC[全集新剧 全8集][28.0 GB]",
                    "enclosure_bytes": 28 * 1024**3,
                    "tmdb_id": 70001,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_ep1_new",
                    "raw_title": "[剧集]Brand New Pack Show S01E01 2026 2160p WEB-DL H265 HDR-TeamWebC[全集新剧 第01集][3.5 GB]",
                    "enclosure_bytes": int(3.5 * 1024**3),
                    "tmdb_id": 70001,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_pack_weekly",
                    "raw_title": "[剧集]Weekly Chase Show S01 Complete 2026 2160p WEB-DL H265 HDR-TeamWebC[追更剧 全12集][42.0 GB]",
                    "enclosure_bytes": 42 * 1024**3,
                    "tmdb_id": 70002,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_ep12_weekly",
                    "raw_title": "[剧集]Weekly Chase Show S01E12 2026 2160p WEB-DL H265 HDR-TeamWebC[追更剧 第12集][3.5 GB]",
                    "enclosure_bytes": int(3.5 * 1024**3),
                    "tmdb_id": 70002,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "gk_pack_upgrade",
                    "raw_title": "[剧集]Upgrade Pack Show S01 Complete 2026 2160p WEB-DL H265 HDR-TeamWebC[洗版剧 全8集][30.0 GB]",
                    "enclosure_bytes": 30 * 1024**3,
                    "tmdb_id": 70003,
                    "tmdb_kind": "tv",
                },
            ],
        )

        dl_res = c.wall_service.run_auto_download()
        assert dl_res["pushed"] == 2
        assert dl_res["upgraded"] == 1
        assert dl_res["errors"] == []

        recs = c.downloads_repo.list_with_tmdb()
        by_tid = {int(r["tmdb_id"]): r for r in recs}
        assert set(by_tid) == {70001, 70002, 70003}
        assert "Complete" in by_tid[70001]["raw_title"]
        assert by_tid[70001]["episodes"] == list(range(1, 9))
        assert "S01E12" in by_tid[70002]["raw_title"]
        assert by_tid[70002]["episodes"] == [12]
        assert "Complete" in by_tid[70003]["raw_title"]
        assert by_tid[70003]["is_upgrade"] == 1
        assert by_tid[70003]["episodes"] == list(range(1, 9))

        # Re-running must be strictly idempotent (no duplicate pushes)
        dl_res2 = c.wall_service.run_auto_download()
        assert dl_res2["pushed"] == 0
        assert dl_res2["upgraded"] == 0


def test_multi_download_targets_crud_routing_and_client_isolation(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "targets.db", start_scheduler=False)
    c = app.state.container
    c.settings_repo.patch("hotlist", {"enabled": False})
    c.settings_repo.patch("chase_policy", {"auto_ep1_tv_donghua": True})

    with TestClient(app) as client:
        client.post("/api/downloader/clients", json={"name": "QBMain", "host": "http://127.0.0.1:8080"})
        client.post("/api/downloader/clients", json={"name": "QBAnime", "host": "http://127.0.0.1:8081"})
        client.post("/api/downloader/clients", json={"name": "QBSeedOnly", "host": "http://127.0.0.1:8082"})

        # Must fail when creating without a client name
        bad = client.post("/api/downloader/targets", json={"qb_client": "", "category": "tv"})
        assert bad.status_code == 400

        # Add default catch-all target on QBMain and anime-specific target on QBAnime; QBSeedOnly is unconfigured
        t_tv = client.post(
            "/api/downloader/targets",
            json={"qb_client": "QBMain", "category": "tv", "save_path": "/downloads/tv", "media_types": [], "add_paused": True},
        )
        assert t_tv.status_code == 200
        t_anime = client.post(
            "/api/downloader/targets",
            json={"qb_client": "QBAnime", "category": "anime", "save_path": "/downloads/anime", "media_types": ["anime", "donghua"], "add_paused": False},
        )
        assert t_anime.status_code == 200

        targets = client.get("/api/downloader/targets").json()
        assert len(targets) == 2
        assert client.get("/api/downloader/target").json()["qb_client"] == "QBMain"

        # Patch t_tv to restrict to tv/variety
        patched = client.patch(f"/api/downloader/targets/{t_tv.json()['id']}", json={"media_types": ["tv", "variety"]})
        assert patched.status_code == 200
        assert patched.json()["media_types"] == ["tv", "variety"]

        # Seed catalog + RSS + QB torrents across QBMain (in chase scope) and QBSeedOnly (excluded!)
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "Feed1", "url": "https://example.com/feed.xml", "interval_seconds": 600},
        ).json()
        c.catalog_repo.upsert(
            {"tmdb_id": 81001, "tmdb_kind": "tv", "category": "tv", "title": "剧集路由", "original_title": "Route TV", "year": 2026}
        )
        c.catalog_repo.upsert(
            {"tmdb_id": 81002, "tmdb_kind": "tv", "category": "anime", "title": "番剧路由", "original_title": "Route Anime", "year": 2026}
        )
        c.catalog_repo.upsert(
            {"tmdb_id": 81003, "tmdb_kind": "tv", "category": "tv", "title": "纯保种剧", "original_title": "Seed Only Show", "year": 2026}
        )
        c.mappings_repo.upsert(norm_key="seedonlyshow", tmdb_id=81003, tmdb_kind="tv", category="tv", tmdb_name="纯保种剧")

        # Mock QbPool.list_torrents & add_torrent
        torrents_by_client = {
            "QBMain": [
                SimpleNamespace(hash="h_m1", name="Other.Category.S01E01", category="other_cat", state="uploading", progress=1.0, save_path="/downloads/other", total_size=1024**3),
            ],
            "QBAnime": [],
            "QBSeedOnly": [
                SimpleNamespace(hash="h_seed", name="Seed Only Show S01E01 2026 2160p WEB-DL HDR-GroupE", category="cat_a", state="uploading", progress=1.0, save_path="/downloads/cat_a", total_size=2 * 1024**3),
            ],
        }
        pushed_calls: list[tuple[str, str, str]] = []
        monkeypatch.setattr(c.qb_pool, "list_torrents", lambda cfg, status_filter=None: torrents_by_client.get(cfg["name"], []))

        def fake_add(cfg, *, urls="", torrent_bytes=None, proxy="", category="", save_path="", is_paused=True):
            pushed_calls.append((cfg["name"], category, save_path))
            return f"hash_{cfg['name']}_{len(pushed_calls)}"

        monkeypatch.setattr(c.qb_pool, "add_torrent", fake_add)

        # Unconfigured QBSeedOnly and unrelated category on QBMain must stay completely out of chase QB inventory
        inv = c.wall_service.get_qb_inventory(force_refresh=True)
        assert inv == {}

        # Live auto-download routes tv -> QBMain/tv and anime -> QBAnime/anime
        c.rss_items_repo.upsert_items(
            feed["id"],
            "Feed1",
            [
                {"guid_key": "rt_tv", "raw_title": "Route TV S01E01 2026 2160p WEB-DL HDR-PTWEB [剧集路由 第01集]", "download_url": "https://example.com/tv.torrent", "tmdb_id": 81001, "tmdb_kind": "tv"},
                {"guid_key": "rt_ani", "raw_title": "Route Anime S01E01 2026 1080p CR WEB-DL-PTWEB [番剧路由 第01集]", "download_url": "https://example.com/ani.torrent", "tmdb_id": 81002, "tmdb_kind": "tv"},
            ],
        )
        c.settings_repo.patch("mode", {"auto_download_dry_run": False})
        dl_res = c.wall_service.run_auto_download()
        assert dl_res["errors"] == []
        assert dl_res["pushed"] == 2
        assert ("QBMain", "tv", "/downloads/tv") in pushed_calls
        assert ("QBAnime", "anime", "/downloads/anime") in pushed_calls

        # Deleting a client removes its chase targets and dismisses its pending identifications
        c.pending_ident_repo.upsert_pending({"norm_key": "tmp", "torrent_hash": "hx", "qb_client": "QBAnime", "raw_title": "Tmp"})
        assert client.delete("/api/downloader/clients/QBAnime").status_code == 200
        assert [t["qb_client"] for t in client.get("/api/downloader/targets").json()] == ["QBMain"]
        assert c.pending_ident_repo.list(status="pending") == []

        # Deleting last target leaves no fallback client; live push errors explicitly instead of picking QBSeedOnly
        assert client.delete(f"/api/downloader/targets/{t_tv.json()['id']}").status_code == 200
        assert client.get("/api/downloader/targets").json() == []
        c.rss_items_repo.upsert_items(
            feed["id"],
            "Feed1",
            [{"guid_key": "rt_tv2", "raw_title": "Route TV S01E02 2026 2160p WEB-DL HDR-PTWEB [剧集路由 第02集]", "download_url": "https://example.com/tv2.torrent", "tmdb_id": 81001, "tmdb_kind": "tv"}],
        )
        no_tgt = client.post("/api/wall/download", json={"guid_key": "rt_tv2"})
        assert no_tgt.status_code == 404
        assert "未配置追更下载路径与分类" in no_tgt.json()["detail"]


def test_hotlist_ep1_mutual_exclusion_and_chase_policy_tmdb_backfill(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "hotlist_mutex.db", start_scheduler=False)
    c = app.state.container

    with TestClient(app) as client:
        feed = client.post(
            "/api/rss/feeds",
            json={"name": "SiteMGTV", "url": "https://example.com/mgtv.xml", "interval_seconds": 600},
        ).json()

        # 1. Seed a 2160p HDR Ep1 show (must NOT auto-subscribe while hotlist is enabled)
        c.catalog_repo.upsert(
            {
                "tmdb_id": 92001,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": "热播互斥测试剧",
                "original_title": "Hotlist Mutex Show",
                "year": 2026,
                "aliases": ["热播互斥测试剧", "Hotlist Mutex Show"],
            }
        )
        # 2. Seed an unresolved 2160p SDR show (like MGTV 美顺与长生) with tmdb_id=None
        c.rss_items_repo.upsert_items(
            feed["id"],
            "SiteMGTV",
            [
                {
                    "guid_key": "mutex_ep1",
                    "raw_title": "[剧集]Hotlist Mutex Show S01E01 2026 2160p WEB-DL HDR-ADWeb[热播互斥测试剧 第01集][4.20 GB]",
                    "enclosure_bytes": int(4.2 * 1024**3),
                    "tmdb_id": 92001,
                    "tmdb_kind": "tv",
                },
                {
                    "guid_key": "mgtv_sdr_e01",
                    "raw_title": "[剧集]Whispers of Time S01E01 2026 2160p MGTV WEB-DL H265 AAC-ADWeb[美顺与长生 第01集][2.24 GB]",
                    "enclosure_bytes": int(2.24 * 1024**3),
                    "tmdb_id": None,
                    "tmdb_kind": "",
                },
                {
                    "guid_key": "mgtv_sdr_e02",
                    "raw_title": "[剧集]Whispers of Time S01E02 2026 2160p MGTV WEB-DL H265 AAC-ADWeb[美顺与长生 第02集][2.10 GB]",
                    "enclosure_bytes": int(2.10 * 1024**3),
                    "tmdb_id": None,
                    "tmdb_kind": "",
                },
            ],
        )

        # Hotlist is enabled by default -> GET chase-policy reports hotlist_enabled=True & auto_ep1=False
        pol_get = client.get("/api/wall/chase-policy").json()
        assert pol_get["hotlist_enabled"] is True
        assert pol_get["auto_ep1_tv_donghua"] is False

        # Mock TMDB resolver to verify chase-policy update backfills unresolved historical RSS items (only 1 API call for 2 episodes)
        api_calls: list[str] = []
        monkeypatch.setattr(c.tmdb_resolver, "get_tmdb_client", lambda: object())
        orig_resolve = c.tmdb_resolver.resolve_parsed

        def _fake_resolve(parsed, *, allow_api: bool = True):
            if parsed.title_cn == "美顺与长生":
                if not allow_api:
                    return {"confident": False, "tmdb_id": None, "tmdb_kind": "tv"}
                api_calls.append(parsed.title_cn)
                c.catalog_repo.upsert(
                    {
                        "tmdb_id": 286160,
                        "tmdb_kind": "tv",
                        "category": "tv",
                        "title": "美顺与长生",
                        "original_title": "美顺与长生",
                        "year": 2026,
                        "aliases": ["美顺与长生", "Whispers of Time"],
                    }
                )
                return {"confident": True, "tmdb_id": 286160, "tmdb_kind": "tv", "category": "tv", "title": "美顺与长生"}
            return orig_resolve(parsed, allow_api=allow_api)

        monkeypatch.setattr(c.tmdb_resolver, "resolve_parsed", _fake_resolve)

        # Attempting to enable auto_ep1_tv_donghua while hotlist is ON must be blocked (forced False)
        put_res = client.put(
            "/api/wall/chase-policy",
            json={
                "min_resolution": "2160p",
                "min_tag": "HDR",
                "exclude_tags": ["DV"],
                "sdr_fallback": True,
                "auto_ep1_tv_donghua": True,
                "auto_anime": True,
            },
        )
        assert put_res.status_code == 200
        pdata = put_res.json()
        assert pdata["hotlist_enabled"] is True
        assert pdata["auto_ep1_tv_donghua"] is False
        # Ep1 show must NOT have been auto-subscribed while hotlist is active
        assert c.subs_repo.get(92001, "tv") is None
        # Both episodes of 美顺与长生 were backfilled via a single deduplicated TMDB API call
        assert api_calls == ["美顺与长生"]
        assert c.rss_items_repo.get("mgtv_sdr_e01")["tmdb_id"] == 286160
        assert c.rss_items_repo.get("mgtv_sdr_e02")["tmdb_id"] == 286160

        wall_tv = client.get("/api/wall?category=tv").json()
        assert "美顺与长生" in {x["title"] for x in wall_tv["cards"]}
        assert wall_tv["pending_rss"] == []

        # Turning hotlist OFF allows enabling auto_ep1_tv_donghua; turning hotlist back ON resets it to False
        assert client.put("/api/wall/hotlist", json={"enabled": False}).status_code == 200
        put_ep1 = client.put(
            "/api/wall/chase-policy",
            json={"min_resolution": "2160p", "min_tag": "HDR", "exclude_tags": ["DV"], "sdr_fallback": True, "auto_ep1_tv_donghua": True},
        ).json()
        assert put_ep1["hotlist_enabled"] is False
        assert put_ep1["auto_ep1_tv_donghua"] is True
        assert c.subs_repo.get(92001, "tv") is not None

        assert client.put("/api/wall/hotlist", json={"enabled": True}).status_code == 200
        pol_after = client.get("/api/wall/chase-policy").json()
        assert pol_after["hotlist_enabled"] is True
        assert pol_after["auto_ep1_tv_donghua"] is False







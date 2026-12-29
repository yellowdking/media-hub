"""Tests for v1.14.0 built-in RSS rules, for_chase isolation, dynamic stagger, and single-qB fixes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.clients.rss import RssItem
from app.container import build_container
from app.db.connection import Database
from app.domain.rss_rule_matcher import matches_rss_rule
from app.domain.target_scope import save_chase_targets
from app.main import create_app


def test_rss_rule_matcher_qbittorrent_semantics() -> None:
    group_rule = {
        "must_contain": "GroupA@SiteA|GroupB@SiteA|Pure@SiteWeb",
        "must_not_contain": "分集|动漫",
        "use_regex": False,
        "min_size_gb": 5.0,
        "max_size_gb": 80.0,
    }
    assert matches_rss_rule("Some.Movie.2026.BluRay.1080p-Pure@SiteWeb", 20 * 1024**3, group_rule) is True
    assert matches_rss_rule("Some.Show.分集.1080p-Pure@SiteWeb", 20 * 1024**3, group_rule) is False
    assert matches_rss_rule("Some.Movie.2026.1080p-Pure@SiteWeb", 2 * 1024**3, group_rule) is False
    assert matches_rss_rule("Some.Movie.2026.Remux-Pure@SiteWeb", 95 * 1024**3, group_rule) is False

    # Space = unordered AND tokens, * = wildcard, | = OR branches
    pack_rule = {
        "must_contain": "GroupX@SiteWeb 全*集|GroupX@SiteWeb 电影",
        "must_not_contain": "",
        "use_regex": False,
    }
    assert matches_rss_rule("[全24集] 某剧 2026 WEB-DL GroupX@SiteWeb", 0, pack_rule) is True
    assert matches_rss_rule("某电影 2026 GroupX@SiteWeb", 0, pack_rule) is True
    assert matches_rss_rule("某剧 S01E01 GroupX@SiteWeb", 0, pack_rule) is False

    # Empty must_contain matches everything (e.g. generic encode feed rules)
    enc_rule = {"must_contain": "", "must_not_contain": "DV", "use_regex": False}
    assert matches_rss_rule("[Enc] Random.Encode.1080p", 0, enc_rule) is True
    assert matches_rss_rule("[Enc] Random.Encode.DV.2160p", 0, enc_rule) is False

    regex_rule = {"must_contain": r"S01E(?:0[1-9]|1[0-2])", "must_not_contain": "", "use_regex": True}
    assert matches_rss_rule("Show.S01E05.2160p", 0, regex_rule) is True
    assert matches_rss_rule("Show.S01E20.2160p", 0, regex_rule) is False


def test_for_chase_false_isolates_wall_and_tmdb_while_feeding_rules(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "app.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.settings_repo.patch("mode", {"auto_download_dry_run": False})

    site_feed = c.feeds_repo.create(
        name="SiteA-Enc",
        url="https://tracker-a.example/torrentrss.php?cat=1",
        for_chase=False,
    )
    tmdb_calls: list[str] = []
    monkeypatch.setattr(c.tmdb_resolver, "resolve_parsed", lambda *a, **kw: tmdb_calls.append("called") or {})

    items = [
        RssItem(
            guid_key="gk_enc_1",
            title="[电影]Some.Old.Film.2020.BluRay.x265-GroupA[18.0 GB]",
            category="Movie",
            pub_date="",
            download_url="https://tracker-a.example/download.php?id=1",
            enclosure_bytes=18 * 1024**3,
        )
    ]
    monkeypatch.setattr(c.rss_client, "fetch_feed", lambda *a, **kw: items)
    c.wall_service.poll_feed(int(site_feed["id"]), force=True, run_after=False)

    # 0 TMDB resolution, 0 poster cards, 0 search backfill hits
    assert tmdb_calls == []
    wall = c.wall_service.build_wall(category="all")
    assert wall["cards"] == []
    assert wall["pending_ident_count"] == 0
    assert c.feeds_repo.get(int(site_feed["id"]))["last_item_count"] == 1
    assert len(c.rss_items_repo.list(feed_ids=[int(site_feed["id"])])) == 1

    # Excluded from gap RSS search
    search_hits: list[str] = []
    monkeypatch.setattr(c.rss_client, "fetch_feed", lambda url, **kw: search_hits.append(url) or [])
    c.catalog_repo.upsert({"tmdb_id": 8888, "tmdb_kind": "tv", "category": "tv", "title": "Test"})
    c.wall_service.search_missing_via_rss(8888, "Test", force=True)
    assert search_hits == []


def test_rss_rule_dual_state_baseline_and_api(tmp_path: Path, monkeypatch) -> None:
    app = create_app(db_path=tmp_path / "app.db", start_scheduler=False)
    c = app.state.container
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.settings_repo.patch("mode", {"auto_download_dry_run": False})

    # Feed 1: already fetched once with 1 historical item
    f_fetched = c.feeds_repo.create(name="SiteA-Fetched", url="https://tracker-a.example/rss1", for_chase=False)
    c.rss_items_repo.upsert_items(
        int(f_fetched["id"]),
        "SiteA-Fetched",
        [
            {
                "guid_key": "hist_1",
                "raw_title": "Historical.Movie.2022.1080p-GroupA",
                "download_url": "https://tracker-a.example/dl/hist_1.torrent",
                "enclosure_bytes": 10 * 1024**3,
            }
        ],
    )
    c.feeds_repo.record_fetch(int(f_fetched["id"]), status="ok", item_count=1)

    # Feed 2: never fetched yet
    f_unfetched = c.feeds_repo.create(name="SiteB-New", url="https://tracker-b.example/rss1", for_chase=False)

    with TestClient(app) as client:
        bad_rx = client.post(
            "/api/rss/rules",
            json={
                "name": "BadRegex",
                "feed_ids": [int(f_fetched["id"])],
                "must_contain": "[unclosed",
                "use_regex": True,
                "qb_client": "qb-primary",
            },
        )
        assert bad_rx.status_code == 400

        res = client.post(
            "/api/rss/rules",
            json={
                "name": "SiteA+SiteB",
                "feed_ids": [int(f_fetched["id"]), int(f_unfetched["id"])],
                "must_contain": "",
                "must_not_contain": "分集",
                "qb_client": "qb-primary",
                "category": "enc",
                "save_path": "/8t/enc",
                "add_paused": False,
                "skip_existing": True,
            },
        )
        assert res.status_code == 200
        rule = res.json()
        assert int(f_fetched["id"]) in rule["baseline_feeds"]
        assert int(f_unfetched["id"]) not in rule["baseline_feeds"]

        prev = client.post(
            "/api/rss/rules/preview",
            json={"id": rule["id"], "feed_ids": [int(f_fetched["id"])], "must_contain": "", "use_regex": False},
        ).json()
        assert prev["matched_count"] == 1
        assert prev["items"][0]["handled"] is True
        assert "download_url" not in prev["items"][0]

    pushed: list[dict[str, Any]] = []
    c.qb_pool.list_torrents = lambda _cfg: []  # type: ignore[method-assign]
    c.qb_pool.get_free_space_bytes = lambda _cfg, **kw: 2000 * 1024**3  # type: ignore[method-assign]
    c.qb_pool.add_torrent = lambda cfg, **kw: pushed.append(kw) or f"h_{len(pushed)}"  # type: ignore[method-assign]
    c.rss_rule_service.same_site_push_delay = 0.0

    # Historical item on fetched feed is skipped
    r1 = c.rss_rule_service.run_rules()
    assert r1["pushed"] == 0

    # Simulate initial fetch on unfetched feed -> marked as baseline, NOT pushed
    monkeypatch.setattr(
        c.rss_client,
        "fetch_feed",
        lambda *a, **kw: [
            RssItem("site_b_init_1", "Initial.SiteB.Movie.1080p-Pure", "", "", "https://tracker-b.example/dl/s1", 15 * 1024**3)
        ],
    )
    c.wall_service.poll_feed(int(f_unfetched["id"]), force=True, run_after=True)
    assert pushed == []

    # Subsequent new item on fetched feed -> pushed once, isolated from download_records
    c.rss_items_repo.upsert_items(
        int(f_fetched["id"]),
        "SiteA-Fetched",
        [
            {
                "guid_key": "new_2",
                "raw_title": "Fresh.Movie.2026.2160p.x265-GroupA",
                "download_url": "https://tracker-a.example/dl/new_2.torrent",
                "enclosure_bytes": 22 * 1024**3,
            }
        ],
    )
    r2 = c.rss_rule_service.run_rules()
    assert r2["pushed"] == 1
    assert len(pushed) == 1
    assert pushed[0]["category"] == "enc"
    assert pushed[0]["save_path"] == "/8t/enc"
    assert pushed[0]["is_paused"] is False
    # Must NOT pollute chase downloads_repo dedup table
    assert c.downloads_repo.has_title_pushed("Fresh.Movie.2026.2160p.x265-GroupA", include_dry_run=True) is False


def test_dynamic_persistent_stagger_and_round_robin(tmp_path: Path, monkeypatch) -> None:
    db = Database(tmp_path / "stagger.db")
    c = build_container(db, data_dir=tmp_path / "data")
    f1 = c.feeds_repo.create(name="SiteA-1", url="https://tracker-a.example/torrentrss.php?cat=20", interval_seconds=600)
    f2 = c.feeds_repo.create(name="SiteA-2", url="https://rss.tracker-a.example/torrentrss.php?cat=21", interval_seconds=900)

    # Simulate f1 fetched 120s ago in a previous process lifetime (fresh service has empty _domain_last_fetch)
    past_120s = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
    past_2000s = (datetime.now(timezone.utc) - timedelta(seconds=2000)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE rss_feeds SET last_fetched_at = ? WHERE id = ?", (past_120s, int(f1["id"])))
        conn.execute("UPDATE rss_feeds SET last_fetched_at = ? WHERE id = ?", (past_2000s, int(f2["id"])))

    fetched: list[int] = []
    monkeypatch.setattr(c.rss_client, "fetch_feed", lambda url, feed_id=None, proxy=None: fetched.append(int(feed_id or 0)) or [])

    # Scheduled poll: 2 feeds on normalized 'tracker-a.example', min_int=600 -> dynamic gap=300s. Since f1 ran 120s ago (<300s), f2 is skipped!
    res1 = c.wall_service.poll_all_feeds(force=False)
    assert fetched == []
    assert res1["skipped_cooldown"] == 2

    # Move f1 to 700s ago and f2 to 2000s ago -> f2 is more overdue so Round-Robin picks f2 first, then f1 is staggered!
    past_700s = (datetime.now(timezone.utc) - timedelta(seconds=700)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute("UPDATE rss_feeds SET last_fetched_at = ? WHERE id = ?", (past_700s, int(f1["id"])))
    c.wall_service.rss_ingest._domain_last_fetch.clear()
    res2 = c.wall_service.poll_all_feeds(force=False)
    assert fetched == [int(f2["id"])]
    assert res2["feeds_polled"] == 1
    assert res2["skipped_cooldown"] == 1


def test_single_qb_ssd_isolation_0delay_start_and_renamer_dir_guard(tmp_path: Path) -> None:
    c = build_container(Database(tmp_path / "iso.db"), data_dir=tmp_path / "data")
    c.qb_repo.upsert_client(name="qb-primary", host="http://127.0.0.1:8080")
    c.settings_repo.patch("mode", {"qb_manager_dry_run": False, "renamer_dry_run": True})
    c.settings_repo.patch("download_target", {"min_free_disk_gb": 50})
    save_chase_targets(
        c.settings_repo,
        [
            {"id": 1, "qb_client": "qb-primary", "category": "web", "save_path": "/downloads/web", "size_role": "small"},
            {"id": 2, "qb_client": "qb-primary", "category": "pack", "save_path": "/8t/temp", "size_role": "pack"},
        ],
    )

    # Bug #1 check: 80 GB paused/downloading 'cat_a' in /8t/cat_a MUST NOT consume /downloads/web SSD free bytes!
    t_cata_dl = SimpleNamespace(
        hash="h_cata_dl",
        name="Huge.Encode.2026-GroupE",
        category="cat_a",
        save_path="/8t/cat_a",
        state="downloading",
        progress=0.1,
        amount_left=80 * 1024**3,
        total_size=90 * 1024**3,
        added_on=100,
        completion_on=0,
    )
    # Bug #3 check: paused 'cat_a' torrent with delay_start_hours=0 in qb_rules MUST auto-start without TMDB hold!
    t_cata_paused = SimpleNamespace(
        hash="h_cata_p",
        name="Unknown.Encode.2026-GroupE",
        category="cat_a",
        save_path="/8t/cat_a",
        state="pausedDL",
        progress=0.0,
        amount_left=5 * 1024**3,
        total_size=5 * 1024**3,
        added_on=100,
        completion_on=0,
    )
    c.qb_repo.upsert_rule({"client_name": "qb-primary", "category": "cat_a", "delay_start_hours": 0, "seed_mode": "none", "enabled": True})

    resumed: list[str] = []
    c.qb_pool.list_torrents = lambda _cfg: [t_cata_dl, t_cata_paused]  # type: ignore[method-assign]
    c.qb_pool.get_free_space_bytes = lambda _cfg, **kw: 92 * 1024**3  # type: ignore[method-assign]
    c.qb_pool.list_torrent_trackers = lambda _cfg, _h: [{"url": "https://t", "tier": 0, "status": 2, "msg": ""}]  # type: ignore[method-assign]
    c.qb_pool.resume_torrent = lambda _cfg, h: resumed.append(h)  # type: ignore[method-assign]

    metrics = c.wall_service.planner._collect_client_metrics(c.settings_repo.get("download_targets")["items"])
    # /downloads/web has 92 GB free, NOT 92 - 80 = 12 GB!
    assert metrics["id:1"]["effective_free_bytes"] == 92 * 1024**3

    # Ensure /8t has plenty of free space when resuming paused /8t/cat_a task alongside 80 GB active dl
    c.qb_pool.get_free_space_bytes = lambda _cfg, **kw: 200 * 1024**3  # type: ignore[method-assign]
    qb_res = c.qb_manager_service.run_cycle()
    assert "h_cata_p" in resumed
    assert qb_res["clients"]["qb-primary"]["held"] == 0
    assert c.pending_ident_repo.list(status="pending") == []

    # Bug #4 check: Renamer scanning parent dir '/8t' must ignore '/8t/cat_a' and '/8t/other'
    root_8t = tmp_path / "root_8t"
    (root_8t / "cat_a").mkdir(parents=True)
    (root_8t / "cat_a" / "Old.Film.2020.mkv").write_bytes(b"123")
    (root_8t / "web").mkdir(parents=True)
    (root_8t / "web" / "Chase.Show.S01E01.2026.mkv").write_bytes(b"123")
    c.catalog_repo.upsert({"tmdb_id": 7771, "tmdb_kind": "movie", "category": "movie", "title": "CatA"})
    c.catalog_repo.upsert({"tmdb_id": 7772, "tmdb_kind": "tv", "category": "tv", "title": "Chase Show"})
    c.tmdb_resolver.refresh_indexes()
    c.settings_repo.patch("tmdb_rename", {"scan_dirs": [str(root_8t)]})
    t_nonchase_fs = SimpleNamespace(
        hash="h_fs_cata",
        name="Old.Film.2020.mkv",
        category="cat_a",
        save_path=(root_8t / "cat_a").as_posix(),
        content_path=(root_8t / "cat_a" / "Old.Film.2020.mkv").as_posix(),
        state="uploading",
        progress=1.0,
    )
    c.qb_pool.list_torrents = lambda _cfg: [t_nonchase_fs]  # type: ignore[method-assign]

    ops = c.renamer_service.preview_tmdb_tag(include_qb=False)
    assert all("cat_a" not in op["old_path"].replace("\\", "/").split("/") for op in ops)



def test_rss_rule_history_filter_exhausted_pagination_and_retry(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "rss_hist_filter.db", start_scheduler=False)
    c = app.state.container
    feed = c.feeds_repo.create(name="SiteH", url="https://example.com/rss")
    rule = c.rss_rules_repo.create(
        {"name": "RuleH", "feed_ids": [int(feed["id"])], "qb_client": "qb1", "category": "movies"}
    )
    rid = int(rule["id"])
    fid = int(feed["id"])

    # Seed 108 history entries: oldest 2 failed with retry_count=3 (exhausted), newest 106 pushed
    for idx in range(2):
        c.rss_rules_repo.upsert_history(
            rule_id=rid,
            feed_id=fid,
            guid_key=f"gk_fail_{idx}",
            raw_title=f"Failed Movie {idx}",
            status="failed",
            error_msg="qBittorrent 拒绝添加种子: Fails.",
            retry_delta=3,
        )
    for idx in range(106):
        c.rss_rules_repo.upsert_history(
            rule_id=rid,
            feed_id=fid,
            guid_key=f"gk_ok_{idx}",
            raw_title=f"Pushed Movie {idx}",
            status="pushed",
        )

    with TestClient(app) as client:
        # Filter exhausted immediately surfaces both buried failed records without paging all 108
        ex_res = client.get("/api/rss/rule-history?status=exhausted&with_meta=true").json()
        assert ex_res["total"] == 2
        assert len(ex_res["items"]) == 2
        target_id = int(ex_res["items"][0]["id"])

        # Pagination check
        p1 = client.get("/api/rss/rule-history?limit=50&offset=0&with_meta=true").json()
        assert p1["total"] == 108 and len(p1["items"]) == 50 and p1["has_more"] is True

        # Reset retry count manually
        rst = client.post(f"/api/rss/rule-history/{target_id}/retry")
        assert rst.status_code == 200
        assert rst.json()["item"]["retry_count"] == 0
        ex_after = client.get("/api/rss/rule-history?status=exhausted&with_meta=true").json()
        assert ex_after["total"] == 1

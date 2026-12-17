"""Combined CN + EN + Year TMDB recognition and manual mapping persistence tests."""

from pathlib import Path

from app.db.connection import Database
from app.db.repositories import EmbyRepo, SettingsRepo, TmdbCatalogRepo, TmdbMappingsRepo
from app.domain.parser import parse_torrent_title
from app.services.tmdb_resolver import TmdbResolver, classify_tmdb_category


class _FakeTmdbClient:
    def __init__(self, tv_results: dict[str, list[dict]], details: dict[int, dict]) -> None:
        self.tv_results = tv_results
        self.details = details
        self.queries: list[tuple[str, int | None]] = []

    def search_tv(self, query: str, year: int | None = None) -> list[dict]:
        self.queries.append((query, year))
        return list(self.tv_results.get(query, []))

    def search_movie(self, query: str, year: int | None = None) -> list[dict]:
        return []

    def get_tv_details(self, tmdb_id: int) -> dict:
        return dict(self.details.get(tmdb_id, {}))

    def get_movie_details(self, tmdb_id: int) -> dict:
        return {}


def _make_resolver(tmp_path: Path) -> TmdbResolver:
    db = Database(tmp_path / "test.db")
    return TmdbResolver(
        settings_repo=SettingsRepo(db),
        catalog_repo=TmdbCatalogRepo(db),
        mappings_repo=TmdbMappingsRepo(db),
        emby_repo=EmbyRepo(db),
        posters_dir=tmp_path / "posters",
    )


def test_combined_cn_en_year_season2_disambiguates_remake(tmp_path: Path, monkeypatch) -> None:
    resolver = _make_resolver(tmp_path)
    fake = _FakeTmdbClient(
        tv_results={
            "夜樱家的大作战": [
                {
                    "id": 999999,
                    "name": "夜樱家的大作战 (真人版)",
                    "original_name": "Other Live Action",
                    "first_air_date": "2020-04-01",
                    "genre_ids": [18],
                    "popularity": 50.0,
                },
                {
                    "id": 216467,
                    "name": "夜樱家的大作战",
                    "original_name": "Yozakura-san Chi no Daisakusen",
                    "first_air_date": "2024-04-07",
                    "genre_ids": [16],
                    "popularity": 120.0,
                },
            ],
            "Yozakura-san Chi no Daisakusen": [
                {
                    "id": 216467,
                    "name": "夜樱家的大作战",
                    "original_name": "Yozakura-san Chi no Daisakusen",
                    "first_air_date": "2024-04-07",
                    "genre_ids": [16],
                    "popularity": 120.0,
                }
            ],
        },
        details={
            216467: {
                "id": 216467,
                "name": "夜樱家的大作战",
                "original_name": "Yozakura-san Chi no Daisakusen",
                "first_air_date": "2024-04-07",
                "genres": [{"id": 16}],
                "poster_path": "/yozakura.jpg",
            }
        },
    )
    monkeypatch.setattr(resolver, "get_tmdb_client", lambda: fake)

    parsed = parse_torrent_title(
        "[动漫]Yozakura-san Chi no Daisakusen S02E22 2026 1080p CR WEB-DL-TeamWebB[夜樱家的大作战 第22集][1.2 GB]"
    )
    res = resolver.resolve_parsed(parsed, allow_api=True)
    assert res["confident"] is True
    assert res["tmdb_id"] == 216467
    assert res["category"] == "anime"
    # Season >= 2 must NOT filter TMDB API search with 2026 as first_air_date_year
    assert all(yr is None for _, yr in fake.queries)


def test_ambiguous_candidate_falls_back_to_manual_and_learns_mapping(tmp_path: Path, monkeypatch) -> None:
    resolver = _make_resolver(tmp_path)
    fake = _FakeTmdbClient(
        tv_results={
            "神秘新剧": [
                {
                    "id": 111,
                    "name": "同名剧A",
                    "original_name": "Same A",
                    "first_air_date": "2026-01-01",
                    "genre_ids": [18],
                    "popularity": 10.0,
                },
                {
                    "id": 222,
                    "name": "同名剧B",
                    "original_name": "Same B",
                    "first_air_date": "2026-02-01",
                    "genre_ids": [18],
                    "popularity": 9.0,
                },
            ],
            "Mystery Title": [],
        },
        details={
            222: {
                "id": 222,
                "name": "同名剧B",
                "original_name": "Same B",
                "first_air_date": "2026-02-01",
                "genres": [{"id": 18}],
                "poster_path": "/b.jpg",
            }
        },
    )
    monkeypatch.setattr(resolver, "get_tmdb_client", lambda: fake)

    parsed = parse_torrent_title("[剧集]Mystery Title S01E01 2026 2160p WEB-DL[神秘新剧 第01集][3.5 GB]")
    res1 = resolver.resolve_parsed(parsed, allow_api=True)
    assert res1["confident"] is False
    assert len(res1["candidates"]) == 2

    # User confirms 222 manually -> subsequent resolution uses learned mapping without ambiguity
    resolver.learn_manual_mapping(
        norm_keys=["mysterytitle", "神秘新剧"],
        tmdb_id=222,
        tmdb_kind="tv",
        category="tv",
        title_cn="神秘新剧",
        title_en="Mystery Title",
    )
    res2 = resolver.resolve_parsed(parsed, allow_api=False)
    assert res2["confident"] is True
    assert res2["tmdb_id"] == 222
    assert res2["source"].startswith("mapping:")


def test_classify_donghua_vs_anime_by_origin_and_language() -> None:
    assert classify_tmdb_category("tv", [16, 14], "", origin_country=["CN"], original_language="zh") == "donghua"
    assert classify_tmdb_category("tv", [16], "", origin_country=["JP"], original_language="ja") == "anime"
    assert classify_tmdb_category("tv", [16], "donghua") == "donghua"


def test_empty_original_name_never_triggers_english_substring_bonus(tmp_path: Path, monkeypatch) -> None:
    resolver = _make_resolver(tmp_path)
    fake = _FakeTmdbClient(
        tv_results={
            "长篇动画": [
                {
                    "id": 777,
                    "name": "长篇",
                    "original_name": "",
                    "first_air_date": "2026-01-01",
                    "genre_ids": [16],
                    "popularity": 50.0,
                }
            ],
            "Some Very Long English Title": [],
        },
        details={},
    )
    monkeypatch.setattr(resolver, "get_tmdb_client", lambda: fake)
    parsed = parse_torrent_title("[动漫]Some Very Long English Title S01E01 2026 1080p WEB-DL[长篇动画 第01集][1.0 GB]")
    res = resolver.resolve_parsed(parsed, allow_api=True)
    # Must NOT become confident from empty original_name == "" + partial CN match alone
    assert res["confident"] is False



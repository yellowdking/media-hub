"""Combined CN + EN + Year TMDB recognition and manual mapping persistence tests."""

from pathlib import Path

from app.db.connection import Database
from app.db.repos import EmbyRepo, SettingsRepo, TmdbCatalogRepo, TmdbMappingsRepo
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


def test_resolve_diacritics_latin_orig_en_verify_prefix_movie_fallback_and_year_season(
    tmp_path: Path, monkeypatch
) -> None:
    from app.domain.episode_mapping import normalize_tmdb_season_episode
    from app.domain.models import norm_title

    # Diacritic folding only affects Latin letters (Japanese dakuten stays distinct)
    assert norm_title("15: A Quinceañera Story") == norm_title("15 A Quinceanera Story")
    assert norm_title("El niño") == norm_title("El nino")
    assert norm_title("が") != norm_title("か")

    # Year-season S2026 / S2027 maps to TMDB season via air_dates
    meta = {
        "counts": {"5": 50, "6": 3},
        "air_dates": {"1": "2022-01-01", "5": "2026-01-03", "6": "2027-01-02"},
    }
    assert normalize_tmdb_season_episode(2026, 0, meta) == (5, 0)
    assert normalize_tmdb_season_episode(2027, 1, meta) == (6, 1)

    class _RichFakeTmdb:
        def search_tv(self, query: str, year: int | None = None, language: str | None = None) -> list[dict]:
            if query == "How To Lose It All":
                if language == "en-US":
                    return [{"id": 345598, "name": "How To Lose It All", "original_name": "Cómo perderlo todo", "first_air_date": "2027-01-01", "genre_ids": [18]}]
                return [{"id": 345598, "name": "Cómo perderlo todo", "original_name": "Cómo perderlo todo", "first_air_date": "2027-01-01", "genre_ids": [18]}]
            if query == "15 A Quinceanera Story":
                return [{"id": 85607, "name": "拉美裔少女的十五岁成人礼", "original_name": "15: A Quinceañera Story", "first_air_date": "2017-12-19", "genre_ids": [99]}]
            if query == "One Night in Idaho The College Murders":
                return [{"id": 293691, "name": "爱达荷惊魂夜：校园谋杀案", "original_name": "One Night in Idaho", "first_air_date": "2025-07-11", "genre_ids": [99]}]
            if query == "你好，星期六" and year is None:
                return [{"id": 154770, "name": "你好，星期六", "original_name": "你好，星期六", "first_air_date": "2022-01-01", "genre_ids": [10764]}]
            return []

        def search_movie(self, query: str, year: int | None = None, language: str | None = None) -> list[dict]:
            if query in ("三国第一部：争洛阳", "Three Kingdoms The Beginning"):
                return [{"id": 1671541, "title": "三国第一部：争洛阳", "original_title": "三国第一部：争洛阳", "release_date": "2026-07-01", "genre_ids": [16, 36]}]
            if query in ("逝去的孩子", "El niño", "The Child"):
                return [{"id": 1506401, "title": "逝去的孩子", "original_title": "El niño", "release_date": "2026-05-01", "genre_ids": [18]}]
            return []

        def get_tv_details(self, tmdb_id: int) -> dict:
            return {}

        def get_movie_details(self, tmdb_id: int) -> dict:
            return {}

    resolver = _make_resolver(tmp_path)
    monkeypatch.setattr(resolver, "get_tmdb_client", lambda: _RichFakeTmdb())

    # 1. Animated movie uploaded under [动漫] with "第一部：争洛阳"
    r_tk = resolver.resolve_parsed(
        parse_torrent_title(
            "[动漫(Animations)]Three Kingdoms The Beginning 2026 2160p WEB-DL 60Fps HQ H265-UBWEB"
            "[三国第一部：争洛阳 | 导演: 谢君伟][19.24 GB]"
        ),
        allow_api=True,
    )
    assert r_tk["confident"] is True and r_tk["tmdb_id"] == 1671541 and r_tk["tmdb_kind"] == "movie"

    # 2. Variety year-season pack S2026
    r_h6 = resolver.resolve_parsed(
        parse_torrent_title(
            "[综艺]H!6 S2026 2026 1080p WEB-DL H265 AAC-ADWeb[你好，星期六 2026年度 全40期 共193集 / H!6][243.14 GB]"
        ),
        allow_api=True,
    )
    assert r_h6["confident"] is True and r_h6["tmdb_id"] == 154770 and r_h6["tmdb_kind"] == "tv"

    # 3. Non-English Latin original_name verified via en-US
    r_es = resolver.resolve_parsed(
        parse_torrent_title("[电视剧]How To Lose It All S01 2027 2160p NF WEB-DL-HHWEB[人生崩坏指南 | 全12集]"),
        allow_api=True,
    )
    assert r_es["confident"] is True and r_es["tmdb_id"] == 345598

    # 4. Diacritic folding (Quinceañera == Quinceanera)
    r_q = resolver.resolve_parsed(
        parse_torrent_title(
            "[纪录片(Documentaries)]15 A Quinceanera Story 2017 S01 Complete 1080p HMAX WEB-DL-UBWEB"
            "[15：一个少女的成人礼故事/甜蜜15岁 | 全4集]"
        ),
        allow_api=True,
    )
    assert r_q["confident"] is True and r_q["tmdb_id"] == 85607

    # 5. Word-boundary prefix match with subtitle-appended English title
    r_idaho = resolver.resolve_parsed(
        parse_torrent_title(
            "[纪录片(Documentaries)]One Night in Idaho The College Murders 2026 S02 Complete 1080p AMZN WEB-DL-UBWEB"
            "[爱达荷州的一夜：校园谋杀案 第二季 | 全3集]"
        ),
        allow_api=True,
    )
    assert r_idaho["confident"] is True and r_idaho["tmdb_id"] == 293691

    # 6. Bilingual CN + Latin movie subtitle
    r_child = resolver.resolve_parsed(
        parse_torrent_title("[电影]The Child 2026 2160p NF WEB-DL-ADWeb[逝去的孩子 El niño | 类型: 剧情]"),
        allow_api=True,
    )
    assert r_child["confident"] is True and r_child["tmdb_id"] == 1506401 and r_child["tmdb_kind"] == "movie"




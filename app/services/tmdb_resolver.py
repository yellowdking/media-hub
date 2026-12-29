"""Combined Chinese + English + Year TMDB dual-scoring resolver and poster cache."""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.clients.tmdb import TmdbClient
from app.db.repos import EmbyRepo, SettingsRepo, TmdbCatalogRepo, TmdbMappingsRepo
from app.domain.models import ParsedTorrent, norm_title
from app.domain.parser import is_valid_title_alias
from app.services.tmdb_scoring import (
    CN_DUB_RELEASE_RE,
    CN_DUB_SUFFIX_RE,
    build_tv_seasons_meta,
    classify_tmdb_category,
    is_pure_latin_title,
    is_same_show_dub_variant,
    latin_title_conflicts,
    pick_by_year,
    resolve_local_indexes,
    search_and_score,
    strip_latin_article,
)

logger = logging.getLogger(__name__)

__all__ = [
    "TmdbResolver",
    "classify_tmdb_category",
    "is_same_show_dub_variant",
]


class TmdbResolver:
    """Resolve PT titles & filenames to TMDB using CN+EN+Year dual verification."""

    _MISS_TTL_SEC = 21600.0

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        catalog_repo: TmdbCatalogRepo,
        mappings_repo: TmdbMappingsRepo,
        emby_repo: EmbyRepo,
        posters_dir: Path,
    ) -> None:
        self.settings_repo = settings_repo
        self.catalog_repo = catalog_repo
        self.mappings_repo = mappings_repo
        self.emby_repo = emby_repo
        self.posters_dir = posters_dir

        self._lock = threading.RLock()
        self._loaded = False
        self._mappings: dict[str, dict[str, Any]] = {}
        self._catalog: dict[tuple[int, str], dict[str, Any]] = {}
        self._catalog_by_norm: dict[str, list[dict[str, Any]]] = {}
        self._emby_by_norm: dict[str, list[dict[str, Any]]] = {}
        self._emby_by_tmdb: dict[int, dict[str, Any]] = {}
        self._emby_cn_dub_by_base: dict[str, list[dict[str, Any]]] = {}
        self._miss_cache: dict[tuple[str, str, int | None], tuple[float, dict[str, Any]]] = {}
        self._seasons_meta_attempted: set[int] = set()
        self._s1_eps_attempted: dict[int, float] = {}
        self._poster_sem = threading.BoundedSemaphore(6)

    def clear_miss_cache(self) -> None:
        with self._lock:
            self._miss_cache.clear()
            self._seasons_meta_attempted.clear()
            self._s1_eps_attempted.clear()

    def get_proxy_url(self) -> str:
        return (self.settings_repo.get("proxy").get("url") or "").strip()

    def get_tmdb_client(self) -> TmdbClient | None:
        cfg = self.settings_repo.get("tmdb")
        key = (cfg.get("api_key") or "").strip()
        if not key:
            return None
        return TmdbClient(
            api_key=key,
            proxy=self.get_proxy_url(),
            language=cfg.get("language", "zh-CN"),
        )

    def ensure_loaded(self) -> None:
        with self._lock:
            if not self._loaded:
                self.refresh_indexes()

    def refresh_indexes(self) -> None:
        raw_mappings = self.mappings_repo.list_map()
        mappings = {
            k: v
            for k, v in raw_mappings.items()
            if (v.get("source") == "manual") or is_valid_title_alias(k.split(":", 1)[0])
        }
        cat_rows = self.catalog_repo.list_all()
        emby_rows = self.emby_repo.list_series()

        catalog: dict[tuple[int, str], dict[str, Any]] = {}
        cat_by_norm: dict[str, list[dict[str, Any]]] = {}
        for row in cat_rows:
            key = (int(row["tmdb_id"]), row["tmdb_kind"])
            catalog[key] = row
            seen_nk: set[str] = set()
            valid_aliases = [a for a in (row.get("aliases") or []) if is_valid_title_alias(a)]
            for nm in (row.get("title"), row.get("original_title"), *valid_aliases):
                nk = norm_title(nm or "")
                if nk and nk not in seen_nk:
                    seen_nk.add(nk)
                    cat_by_norm.setdefault(nk, []).append(row)

        emby_by_tmdb: dict[int, dict[str, Any]] = {}
        emby_by_norm: dict[str, list[dict[str, Any]]] = {}
        emby_cn_dub_by_base: dict[str, list[dict[str, Any]]] = {}
        for s in emby_rows:
            tid = s.get("tmdb_id")
            if tid is not None and int(tid) not in emby_by_tmdb:
                emby_by_tmdb[int(tid)] = s
            seen_emby_nk: set[str] = set()
            for nm in (s.get("title"), s.get("original_title")):
                nk = norm_title(nm or "")
                if nk and nk not in seen_emby_nk:
                    seen_emby_nk.add(nk)
                    emby_by_norm.setdefault(nk, []).append(s)
            if tid is not None:
                raw_emby_title = str(s.get("title") or "").strip()
                if CN_DUB_SUFFIX_RE.search(raw_emby_title):
                    base_title = CN_DUB_SUFFIX_RE.sub("", raw_emby_title).strip()
                    base_nk = norm_title(base_title)
                    if base_nk:
                        emby_cn_dub_by_base.setdefault(base_nk, []).append(s)

        with self._lock:
            self._mappings = mappings
            self._catalog = catalog
            self._catalog_by_norm = cat_by_norm
            self._emby_by_norm = emby_by_norm
            self._emby_by_tmdb = emby_by_tmdb
            self._emby_cn_dub_by_base = emby_cn_dub_by_base
            self._loaded = True

    @staticmethod
    def _is_pure_latin_title(text: str) -> bool:
        return is_pure_latin_title(text)

    @classmethod
    def _strip_latin_article(cls, norm_text: str) -> str:
        return strip_latin_article(norm_text)

    @classmethod
    def _latin_title_conflicts(cls, norm_en: str, cat_row: dict[str, Any] | None) -> bool:
        return latin_title_conflicts(norm_en, cat_row)

    def _pick_by_year(
        self,
        rows: list[dict[str, Any]],
        year: int | None,
        *,
        season: int = 1,
        max_ep: int = 0,
    ) -> dict[str, Any] | None:
        return pick_by_year(rows, year, season=season, max_ep=max_ep)

    def _maybe_route_to_emby_cn_dub(
        self,
        res: dict[str, Any],
        parsed: ParsedTorrent,
    ) -> dict[str, Any]:
        """Route explicit CN-dub/bilingual or CN-numbered releases to a matching Emby CN-dub TMDB entry."""
        if not res.get("confident") or res.get("tmdb_kind") != "tv" or not res.get("tmdb_id"):
            return res
        matched_title = str(res.get("title") or "").strip()
        if CN_DUB_SUFFIX_RE.search(matched_title):
            return res
        with self._lock:
            if not self._emby_cn_dub_by_base:
                return res
            main_tid = int(res["tmdb_id"])
            main_cat = self._catalog.get((main_tid, "tv"))
            probe_names = [
                matched_title,
                (main_cat or {}).get("title"),
                parsed.title_cn,
                *(parsed.cn_aliases or []),
            ]
            cand_rows: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for nm in probe_names:
                nk = norm_title(str(nm or ""))
                if not nk:
                    continue
                for er in self._emby_cn_dub_by_base.get(nk) or []:
                    etid = int(er["tmdb_id"])
                    if etid == main_tid or etid in seen_ids:
                        continue
                    seen_ids.add(etid)
                    cand_rows.append(er)
            if not cand_rows:
                return res

            main_yr = (main_cat or {}).get("year") or parsed.year
            dub_er = next(
                (er for er in cand_rows if not (main_yr and er.get("year") and abs(int(main_yr) - int(er["year"])) > 1)),
                None,
            )
            if dub_er is None:
                return res

            dub_tid = int(dub_er["tmdb_id"])
            dub_cat = self._catalog.get((dub_tid, "tv"))

        has_dub_signal = bool(CN_DUB_RELEASE_RE.search(parsed.raw_title or ""))
        has_ep_overflow = False
        if not has_dub_signal:
            season = int(parsed.season or 1)
            max_ep = max(parsed.episodes or [0])
            if max_ep > 0:
                main_meta = (main_cat or {}).get("seasons_meta") or {}
                main_counts = main_meta.get("counts") if isinstance(main_meta, dict) else {}
                main_cnt = int((main_counts or {}).get(str(season)) or 0)
                dub_meta = (dub_cat or {}).get("seasons_meta") or {}
                dub_counts = dub_meta.get("counts") if isinstance(dub_meta, dict) else {}
                dub_cnt = max(
                    int((dub_counts or {}).get(str(season)) or 0),
                    int(dub_er.get("episode_count") or 0) if season == 1 else 0,
                )
                if main_cnt > 0 and max_ep > main_cnt + 5 and dub_cnt >= main_cnt + 5:
                    has_ep_overflow = True

        if not (has_dub_signal or has_ep_overflow):
            return res

        routed = dict(res)
        routed["tmdb_id"] = dub_tid
        routed["category"] = (dub_cat or {}).get("category") or dub_er.get("category") or res.get("category") or "tv"
        routed["title"] = (dub_cat or {}).get("title") or dub_er.get("title") or matched_title
        routed["poster_path"] = (dub_cat or {}).get("poster_path") or res.get("poster_path") or ""
        routed["source"] = f"{res.get('source') or 'local'}:cn_dub"
        return routed

    def resolve_parsed(
        self,
        parsed: ParsedTorrent,
        *,
        allow_api: bool = True,
    ) -> dict[str, Any]:
        """Resolve parsed PT item to TMDB using CN aliases, EN filename title, and year."""
        res = self._resolve_parsed_core(parsed, allow_api=allow_api)
        return self._maybe_route_to_emby_cn_dub(res, parsed)

    def _resolve_local_indexes(
        self,
        parsed: ParsedTorrent,
        *,
        queries: list[str],
        norm_all: list[str],
        norm_en: str,
        season: int,
        tmdb_kind: str,
        is_movie: bool,
        has_tv_signals: bool,
        has_movie_signal: bool,
    ) -> dict[str, Any] | None:
        with self._lock:
            return resolve_local_indexes(
                parsed,
                mappings=self._mappings,
                catalog=self._catalog,
                catalog_by_norm=self._catalog_by_norm,
                emby_by_norm=self._emby_by_norm,
                queries=queries,
                norm_all=norm_all,
                norm_en=norm_en,
                season=season,
                tmdb_kind=tmdb_kind,
                is_movie=is_movie,
                has_tv_signals=has_tv_signals,
                has_movie_signal=has_movie_signal,
            )

    def _resolve_parsed_core(
        self,
        parsed: ParsedTorrent,
        *,
        allow_api: bool = True,
    ) -> dict[str, Any]:
        self.ensure_loaded()
        cn_list = [x.strip() for x in parsed.cn_aliases if x and x.strip()]
        if parsed.title_cn and parsed.title_cn not in cn_list:
            cn_list.insert(0, parsed.title_cn)
        en_title = (parsed.title_en or "").strip()
        if not en_title and not cn_list and parsed.main_title:
            en_title = parsed.main_title.strip()

        queries = [q for q in dict.fromkeys([*cn_list, en_title]) if q]
        if not queries:
            return {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": "tv",
                "category": "tv",
                "title": parsed.raw_title,
                "poster_path": "",
                "source": "none",
                "reason": "缺少可识别片名",
                "candidates": [],
            }

        norm_cn = {norm_title(c) for c in cn_list if norm_title(c) and is_valid_title_alias(c)}
        norm_en = norm_title(en_title)
        norm_all = [nk for q in queries for nk in (norm_title(q),) if nk and is_valid_title_alias(q)]
        season = int(parsed.season or 1)
        is_movie = parsed.media_type == "movie"
        tmdb_kind = "movie" if is_movie else "tv"
        has_tv_signals = bool(
            parsed.season is not None
            or parsed.episodes
            or parsed.is_complete_pack
            or parsed.media_type in ("tv", "anime", "donghua", "variety")
        )
        has_movie_signal = bool(is_movie and parsed.season is None and not parsed.episodes and not parsed.is_complete_pack)

        local_hit = self._resolve_local_indexes(
            parsed,
            queries=queries,
            norm_all=norm_all,
            norm_en=norm_en,
            season=season,
            tmdb_kind=tmdb_kind,
            is_movie=is_movie,
            has_tv_signals=has_tv_signals,
            has_movie_signal=has_movie_signal,
        )
        if local_hit is not None:
            return local_hit

        fallback_title = cn_list[0] if cn_list else en_title
        fallback_cat = parsed.media_type if parsed.media_type != "unknown" else "tv"
        if not allow_api:
            return {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": tmdb_kind,
                "category": fallback_cat,
                "title": fallback_title,
                "poster_path": "",
                "source": "local_miss",
                "reason": "待联网识别",
                "candidates": [],
            }

        miss_key = (norm_title(fallback_title) or "|".join(norm_all), tmdb_kind, parsed.year)
        now_m = time.monotonic()
        with self._lock:
            cached_miss = self._miss_cache.get(miss_key)
            if cached_miss and (now_m - cached_miss[0]) < self._MISS_TTL_SEC:
                return dict(cached_miss[1])

        tmdb = self.get_tmdb_client()
        if tmdb is None:
            return {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": tmdb_kind,
                "category": fallback_cat,
                "title": fallback_title,
                "poster_path": "",
                "source": "no_tmdb",
                "reason": "未配置 TMDB API Key",
                "candidates": [],
            }

        confident, scored = self._search_and_score(
            tmdb,
            parsed,
            target_kind=tmdb_kind,
            cn_list=cn_list,
            en_title=en_title,
            norm_cn=norm_cn,
            norm_en=norm_en,
            season=season,
        )
        if not confident and tmdb_kind == "tv" and parsed.season is None and not parsed.episodes and not parsed.is_complete_pack:
            m_conf, m_scored = self._search_and_score(
                tmdb,
                parsed,
                target_kind="movie",
                cn_list=cn_list,
                en_title=en_title,
                norm_cn=norm_cn,
                norm_en=norm_en,
                season=1,
            )
            if m_conf:
                tmdb_kind = "movie"
                confident = True
                scored = m_scored
            elif m_scored:
                scored = sorted([*scored, *m_scored], key=lambda x: (x[0], float(x[3].get("popularity") or 0.0)), reverse=True)

        if not scored:
            miss_res = {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": tmdb_kind,
                "category": fallback_cat,
                "title": fallback_title,
                "poster_path": "",
                "source": "tmdb",
                "reason": "TMDB 无匹配结果",
                "candidates": [],
            }
            with self._lock:
                self._miss_cache[miss_key] = (time.monotonic(), miss_res)
            return dict(miss_res)

        top_score, _, top_cand, top_raw = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else -999
        if not confident:
            ambig_res = {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": tmdb_kind,
                "category": fallback_cat,
                "title": fallback_title,
                "poster_path": "",
                "source": "tmdb_ambiguous",
                "reason": f"TMDB 候选分值接近 ({top_score} vs {second_score})，需人工确认",
                "candidates": [c for _, _, c, _ in scored[:5]],
            }
            with self._lock:
                self._miss_cache[miss_key] = (time.monotonic(), ambig_res)
            return dict(ambig_res)

        safe_extra_aliases = [q for q in queries if is_valid_title_alias(q)]
        saved = self._fetch_and_store_catalog(
            tmdb=tmdb,
            tmdb_id=int(top_cand["tmdb_id"]),
            tmdb_kind=tmdb_kind,
            parsed_media_type=parsed.media_type,
            fallback_raw=top_raw,
            extra_aliases=safe_extra_aliases,
        )
        saved_yr = saved.get("year")
        for q in [cn_list[0] if cn_list else "", en_title, saved["title"], saved["original_title"]]:
            if not is_valid_title_alias(q):
                continue
            nk = norm_title(q)
            if nk:
                keys_to_save = [nk]
                if saved["tmdb_kind"] == "movie" and saved_yr:
                    keys_to_save.append(f"{nk}:{saved_yr}")
                for save_k in keys_to_save:
                    self.mappings_repo.upsert(
                        norm_key=save_k,
                        tmdb_id=saved["tmdb_id"],
                        tmdb_kind=saved["tmdb_kind"],
                        category=saved["category"],
                        tmdb_name=saved["title"],
                        title_cn=cn_list[0] if cn_list else saved["title"],
                        title_en=en_title or saved["original_title"],
                        source="auto",
                    )
        self.refresh_indexes()
        return {
            "confident": True,
            "tmdb_id": saved["tmdb_id"],
            "tmdb_kind": saved["tmdb_kind"],
            "category": saved["category"],
            "title": saved["title"],
            "poster_path": saved["poster_path"],
            "source": "tmdb",
            "reason": "",
            "candidates": [c for _, _, c, _ in scored[:5]],
        }

    def _search_and_score(
        self,
        tmdb: TmdbClient,
        parsed: ParsedTorrent,
        *,
        target_kind: str,
        cn_list: list[str],
        en_title: str,
        norm_cn: set[str],
        norm_en: str,
        season: int,
    ) -> tuple[bool, list[tuple[int, int, dict[str, Any], dict[str, Any]]]]:
        return search_and_score(
            tmdb,
            parsed,
            target_kind=target_kind,
            cn_list=cn_list,
            en_title=en_title,
            norm_cn=norm_cn,
            norm_en=norm_en,
            season=season,
        )

    def _fetch_and_store_catalog(
        self,
        *,
        tmdb: TmdbClient | None,
        tmdb_id: int,
        tmdb_kind: str,
        parsed_media_type: str = "",
        fallback_raw: dict[str, Any] | None = None,
        extra_aliases: list[str] | None = None,
    ) -> dict[str, Any]:
        is_movie = tmdb_kind == "movie"
        details: dict[str, Any] = {}
        if tmdb is not None:
            try:
                details = tmdb.get_movie_details(tmdb_id) if is_movie else tmdb.get_tv_details(tmdb_id)
            except Exception as exc:
                logger.debug("TMDB 详情拉取失败 (%s/%s): %s", tmdb_kind, tmdb_id, exc)

        fb = fallback_raw or {}
        existing = self.catalog_repo.get(tmdb_id, tmdb_kind)
        if not details and not fb and existing is not None:
            return existing
        title = details.get("title" if is_movie else "name") or fb.get("title" if is_movie else "name") or f"TMDB {tmdb_id}"
        orig = details.get("original_title" if is_movie else "original_name") or fb.get("original_title" if is_movie else "original_name") or ""
        air = details.get("release_date" if is_movie else "first_air_date") or fb.get("release_date" if is_movie else "first_air_date") or ""
        year = int(air[:4]) if air[:4].isdigit() else None
        genres = [int(g["id"]) for g in (details.get("genres") or []) if g.get("id")]
        if not genres and fb.get("genre_ids"):
            genres = [int(x) for x in fb["genre_ids"]]
        origin_country = details.get("origin_country") or fb.get("origin_country") or []
        original_language = details.get("original_language") or fb.get("original_language") or ""
        category = classify_tmdb_category(
            tmdb_kind,
            genres,
            parsed_media_type,
            origin_country=origin_country,
            original_language=original_language,
        )
        alt_block = details.get("alternative_titles") or {}
        alt_items = (alt_block.get("titles") or []) if is_movie else (alt_block.get("results") or [])
        alt = [a.get("title") for a in alt_items if a.get("title")]
        safe_extra = [a for a in (extra_aliases or []) if is_valid_title_alias(a)]
        aliases = [a for a in dict.fromkeys([title, orig, *safe_extra, *alt]) if a]
        status = details.get("status") or ""
        seasons_meta = build_tv_seasons_meta(details, fb, origin_country, existing) if not is_movie else {}

        return self.catalog_repo.upsert(
            {
                "tmdb_id": tmdb_id,
                "tmdb_kind": tmdb_kind,
                "category": category,
                "title": title,
                "original_title": orig,
                "aliases": aliases,
                "year": year,
                "poster_path": details.get("poster_path") or fb.get("poster_path") or "",
                "overview": details.get("overview") or fb.get("overview") or "",
                "status": status,
                "is_ended": status in ("Ended", "Canceled") or is_movie,
                "genres": genres,
                "number_of_seasons": int(details.get("number_of_seasons") or (1 if is_movie else 0)),
                "seasons_meta": seasons_meta or ((existing or {}).get("seasons_meta") or {}),
                "aired_episodes": existing.get("aired_episodes", []) if existing else [],
            }
        )

    def ensure_seasons_meta(
        self,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        parsed_media_type: str = "",
    ) -> dict[str, Any] | None:
        cat_row = self.catalog_repo.get(int(tmdb_id), tmdb_kind)
        if tmdb_kind != "tv":
            return cat_row
        meta = (cat_row or {}).get("seasons_meta") or {}
        if isinstance(meta, dict) and meta.get("counts"):
            return cat_row
        tid_int = int(tmdb_id)
        with self._lock:
            if tid_int in self._seasons_meta_attempted:
                return cat_row
            self._seasons_meta_attempted.add(tid_int)
        tmdb = self.get_tmdb_client()
        if tmdb is None:
            return cat_row
        try:
            return self._fetch_and_store_catalog(
                tmdb=tmdb,
                tmdb_id=tid_int,
                tmdb_kind="tv",
                parsed_media_type=parsed_media_type,
            )
        except Exception:
            return cat_row

    def ensure_s1_episodes_meta(
        self,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        parsed_media_type: str = "",
    ) -> dict[str, Any] | None:
        cat_row = self.ensure_seasons_meta(tmdb_id, tmdb_kind, parsed_media_type)
        if tmdb_kind != "tv" or not cat_row:
            return cat_row
        meta = cat_row.get("seasons_meta") or {}
        if not isinstance(meta, dict):
            meta = {}
        n_seasons = int(cat_row.get("number_of_seasons") or 0)
        counts = meta.get("counts") or {}
        if n_seasons != 1 and not (n_seasons == 0 and isinstance(counts, dict) and {str(k) for k in counts} == {"1"}):
            return cat_row

        fetched_at = str(meta.get("s1_episodes_fetched_at") or "").strip()
        if meta.get("s1_episodes") and fetched_at:
            try:
                dt = datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - dt).total_seconds() < 43200.0:
                    return cat_row
            except ValueError:
                pass

        tid_int = int(tmdb_id)
        now_mono = time.monotonic()
        with self._lock:
            last_try = self._s1_eps_attempted.get(tid_int)
            if last_try is not None and (now_mono - last_try) < 1800.0:
                return cat_row
            self._s1_eps_attempted[tid_int] = now_mono

        tmdb = self.get_tmdb_client()
        if tmdb is None:
            return cat_row
        try:
            eps = tmdb.get_season_episodes(tid_int, 1)
        except Exception as exc:
            logger.debug("TMDB S01 分集列表拉取失败 (%s): %s", tid_int, exc)
            return cat_row

        compact = [
            {"episode_number": int(e["episode_number"]), "air_date": str(e.get("air_date") or "")}
            for e in (eps or [])
            if int(e.get("episode_number") or 0) > 0
        ]
        if not compact:
            return cat_row

        new_meta = dict(meta)
        new_meta["s1_episodes"] = compact
        new_meta["s1_episodes_fetched_at"] = datetime.now(timezone.utc).isoformat()
        updated = self.catalog_repo.upsert({**cat_row, "seasons_meta": new_meta})
        with self._lock:
            self._catalog[(tid_int, "tv")] = updated
        return updated

    def learn_manual_mapping(
        self,
        *,
        norm_keys: list[str],
        tmdb_id: int,
        tmdb_kind: str = "tv",
        category: str = "",
        title_cn: str = "",
        title_en: str = "",
        tmdb_name: str = "",
        year: int | None = None,
    ) -> dict[str, Any]:
        """Persist manual user TMDB binding so all future RSS & torrents match automatically."""
        tmdb = self.get_tmdb_client()
        saved = self._fetch_and_store_catalog(
            tmdb=tmdb,
            tmdb_id=int(tmdb_id),
            tmdb_kind=tmdb_kind,
            parsed_media_type=category,
            fallback_raw={"name": tmdb_name or title_cn, "title": tmdb_name or title_cn, "original_name": title_en},
            extra_aliases=[title_cn, title_en],
        )
        eff_cat = category or saved["category"]
        if category and saved["category"] != category:
            saved = self.catalog_repo.upsert({**saved, "category": category})

        raw_base = [k for k in [*norm_keys, norm_title(saved["title"]), norm_title(saved["original_title"])] if k]
        clean_base = [k for k in raw_base if is_valid_title_alias(k)]
        base_keys = clean_base or raw_base
        year_keys = [f"{k}:{int(year)}" for k in base_keys if ":" not in k] if year else []
        all_keys = list(dict.fromkeys([*year_keys, *base_keys]))
        for nk in all_keys:
            self.mappings_repo.upsert(
                norm_key=nk,
                tmdb_id=int(tmdb_id),
                tmdb_kind=tmdb_kind,
                category=eff_cat,
                tmdb_name=saved["title"],
                title_cn=title_cn or saved["title"],
                title_en=title_en or saved["original_title"],
                source="manual",
            )
        self.clear_miss_cache()
        self.refresh_indexes()
        return {
            "tmdb_id": int(tmdb_id),
            "tmdb_kind": tmdb_kind,
            "category": eff_cat,
            "title": saved["title"],
            "poster_path": saved["poster_path"],
        }

    def clear_manual_mappings(self, norm_keys: list[str]) -> int:
        deleted = self.mappings_repo.delete_by_norm_keys(norm_keys)
        self.clear_miss_cache()
        self.refresh_indexes()
        return deleted

    def get_cached_poster(self, poster_path: str) -> tuple[bytes, str] | None:
        clean = "/" + (poster_path or "").lstrip("/")
        if clean == "/" or ".." in clean:
            return None
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", clean.lstrip("/"))
        self.posters_dir.mkdir(parents=True, exist_ok=True)
        cache_file = self.posters_dir / safe_name
        if cache_file.exists() and cache_file.stat().st_size > 100:
            ct = "image/png" if safe_name.lower().endswith(".png") else "image/jpeg"
            return cache_file.read_bytes(), ct
        tmdb = self.get_tmdb_client()
        if tmdb is None:
            return None
        acquired = self._poster_sem.acquire(timeout=4.0)
        if not acquired:
            return None
        try:
            res = tmdb.fetch_poster_bytes(clean)
        finally:
            self._poster_sem.release()
        if not res:
            return None
        data, ct = res
        tmp_file = self.posters_dir / f".{safe_name}.tmp"
        tmp_file.write_bytes(data)
        tmp_file.replace(cache_file)
        return data, ct

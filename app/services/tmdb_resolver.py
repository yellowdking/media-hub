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
from app.db.repositories import EmbyRepo, SettingsRepo, TmdbCatalogRepo, TmdbMappingsRepo
from app.domain.models import ParsedTorrent, norm_title
from app.domain.parser import is_valid_title_alias

logger = logging.getLogger(__name__)

_MOVIE_FILLER_RE = re.compile(r"\b(?:the|a|an|movie|film)\b", re.IGNORECASE)
_LATIN_STOP_WORDS = frozenset(
    {"the", "a", "an", "of", "in", "on", "at", "to", "for", "and", "or", "by", "with", "from", "movie", "film"}
)
_LATIN_WORD_RE = re.compile(r"[a-z0-9]+")
_CN_DUB_SUFFIX_RE = re.compile(
    r"(?:\s*[（(]\s*(?:中配|国配|国语|普通话|中文配音)(?:版)?\s*[）)]|\s*(?:中配版|国配版|国语版|普通话版))\s*$",
    re.IGNORECASE,
)
_CN_DUB_RELEASE_RE = re.compile(
    r"(?:中配|国配|国语|普通话|中日双语|国日双语|国\s*\|\s*日音轨|日\s*\|\s*国配|bilibili大陆)",
    re.IGNORECASE,
)


def is_same_show_dub_variant(row_a: dict[str, Any] | None, row_b: dict[str, Any] | None) -> bool:
    """Return True if two TMDB TV catalog rows represent the same show differing only by a CN-dub qualifier."""
    if not row_a or not row_b:
        return False
    ya, yb = row_a.get("year"), row_b.get("year")
    if ya and yb and abs(int(ya) - int(yb)) > 1:
        return False
    bases_a = {
        norm_title(_CN_DUB_SUFFIX_RE.sub("", str(x or "")).strip())
        for x in (row_a.get("title"), row_a.get("original_title"))
        if x
    }
    bases_b = {
        norm_title(_CN_DUB_SUFFIX_RE.sub("", str(x or "")).strip())
        for x in (row_b.get("title"), row_b.get("original_title"))
        if x
    }
    bases_a.discard("")
    bases_b.discard("")
    return bool(bases_a & bases_b)


def _norm_movie_no_filler(text: str) -> str:
    """Normalize a movie title after stripping English articles and 'movie'/'film' fillers."""
    if not text:
        return ""
    stripped = _MOVIE_FILLER_RE.sub(" ", text)
    return norm_title(stripped)


def _latin_content_tokens(text: str) -> list[str]:
    """Extract lowercase alphanumeric content tokens excluding common English stop words."""
    clean = (text or "").lower().replace("'", "").replace("\u2019", "")
    return [w for w in _LATIN_WORD_RE.findall(clean) if w and w not in _LATIN_STOP_WORDS]


def _latin_movie_token_similarity(q_text: str, cand_text: str) -> tuple[int, float, float]:
    """Compute content-token overlap between two Latin movie titles, merging adjacent split compounds."""
    q_list = _latin_content_tokens(q_text)
    c_list = _latin_content_tokens(cand_text)
    if not q_list or not c_list:
        return 0, 0.0, 0.0

    def _align_compounds(src: list[str], ref_set: set[str]) -> set[str]:
        out: set[str] = set()
        i = 0
        while i < len(src):
            if i + 1 < len(src) and (src[i] + src[i + 1]) in ref_set:
                out.add(src[i] + src[i + 1])
                i += 2
            else:
                out.add(src[i])
                i += 1
        return out

    c_raw = set(c_list)
    q_raw = set(q_list)
    q_set = _align_compounds(q_list, c_raw)
    c_set = _align_compounds(c_list, q_raw)
    inter = len(q_set & c_set)
    union = len(q_set | c_set)
    min_len = min(len(q_set), len(c_set))
    if min_len == 0 or union == 0:
        return 0, 0.0, 0.0
    return inter, inter / min_len, inter / union


def classify_tmdb_category(
    tmdb_kind: str,
    genre_ids: list[int],
    parsed_media_type: str = "",
    *,
    origin_country: list[str] | None = None,
    original_language: str = "",
) -> str:
    """Classify media into one of tv | anime | donghua | variety | doc | movie."""
    if tmdb_kind == "movie" or parsed_media_type == "movie":
        return "movie"
    gset = {int(g) for g in genre_ids if str(g).isdigit()}
    if 16 in gset or parsed_media_type in ("anime", "donghua"):
        countries = {str(c).upper() for c in (origin_country or []) if c}
        lang = (original_language or "").strip().lower()
        if (countries & {"CN", "TW", "HK"}) or lang in ("zh", "cn"):
            return "donghua"
        if "JP" in countries or lang == "ja":
            return "anime"
        if parsed_media_type == "donghua":
            return "donghua"
        return "anime"
    if parsed_media_type == "doc" or 99 in gset:
        return "doc"
    if parsed_media_type == "variety" or (10764 in gset or 10767 in gset):
        return "variety"
    return "tv"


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
                if _CN_DUB_SUFFIX_RE.search(raw_emby_title):
                    base_title = _CN_DUB_SUFFIX_RE.sub("", raw_emby_title).strip()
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
        s = (text or "").strip()
        if not s or not re.search(r"[A-Za-z]", s):
            return False
        return not bool(re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\u0400-\u04ff]", s))

    @classmethod
    def _strip_latin_article(cls, norm_text: str) -> str:
        for pref in ("the", "an", "a"):
            if norm_text.startswith(pref) and len(norm_text) > len(pref) + 3:
                return norm_text[len(pref) :]
        return norm_text

    @classmethod
    def _latin_title_conflicts(cls, norm_en: str, cat_row: dict[str, Any] | None) -> bool:
        """Return True if a Western show's Latin original_title clearly disagrees with parsed English title."""
        if not norm_en or len(norm_en) < 4 or not cat_row:
            return False
        orig = str(cat_row.get("original_title") or "").strip()
        if not cls._is_pure_latin_title(orig):
            return False
        latin_norms: set[str] = set()
        for cand in (orig, cat_row.get("title"), *(cat_row.get("aliases") or [])):
            s = str(cand or "").strip()
            if cls._is_pure_latin_title(s):
                nk = norm_title(s)
                if nk:
                    latin_norms.add(nk)
                    latin_norms.add(cls._strip_latin_article(nk))
        if not latin_norms:
            return False
        en_variants = {norm_en, cls._strip_latin_article(norm_en)}
        for ev in en_variants:
            for ln in latin_norms:
                if ev == ln or (
                    len(ev) >= 4
                    and len(ln) >= 4
                    and min(len(ev), len(ln)) / max(len(ev), len(ln)) >= 0.7
                    and (ev in ln or ln in ev)
                ):
                    return False
        return True

    def _pick_by_year(
        self,
        rows: list[dict[str, Any]],
        year: int | None,
        *,
        season: int = 1,
        max_ep: int = 0,
    ) -> dict[str, Any] | None:
        if len(rows) == 1:
            row = rows[0]
            if year and row.get("year"):
                row_yr = int(row["year"])
                if year <= row_yr - 2:
                    return None
                if (year - row_yr) >= 3 and season == 1 and max_ep < 25:
                    return None
            return row
        if year:
            exact_yr = [r for r in rows if r.get("year") and abs(int(r["year"]) - year) <= 1]
            if len(exact_yr) == 1:
                return exact_yr[0]
            near_yr = [
                r
                for r in rows
                if r.get("year") and int(r["year"]) <= year + 1 and (year - int(r["year"])) <= 2
            ]
            if len(near_yr) == 1:
                return near_yr[0]
            if season >= 2:
                prior = [r for r in rows if r.get("year") and int(r["year"]) <= year]
                if len(prior) == 1:
                    return prior[0]
        return None

    def _maybe_route_to_emby_cn_dub(
        self,
        res: dict[str, Any],
        parsed: ParsedTorrent,
    ) -> dict[str, Any]:
        """Route explicit CN-dub/bilingual or CN-numbered releases to a matching Emby CN-dub TMDB entry."""
        if not res.get("confident") or res.get("tmdb_kind") != "tv" or not res.get("tmdb_id"):
            return res
        matched_title = str(res.get("title") or "").strip()
        if _CN_DUB_SUFFIX_RE.search(matched_title):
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
            dub_er: dict[str, Any] | None = None
            for er in cand_rows:
                er_yr = er.get("year")
                if main_yr and er_yr and abs(int(main_yr) - int(er_yr)) > 1:
                    continue
                dub_er = er
                break
            if dub_er is None:
                return res

            dub_tid = int(dub_er["tmdb_id"])
            dub_cat = self._catalog.get((dub_tid, "tv"))

        has_dub_signal = bool(_CN_DUB_RELEASE_RE.search(parsed.raw_title or ""))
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
        norm_all = [
            nk
            for q in queries
            for nk in (norm_title(q),)
            if nk and is_valid_title_alias(q)
        ]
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

        def _kind_incompatible(mk: str, *, is_manual: bool = False) -> bool:
            if mk == "movie" and has_tv_signals:
                return True
            if mk == "tv" and has_movie_signal and not is_manual:
                return True
            return False

        def _season_count_conflicts(cat_row: dict[str, Any] | None) -> bool:
            if not cat_row or season < 2 or parsed.year is not None:
                return False
            if cat_row.get("tmdb_kind") != "tv":
                return False
            if (cat_row.get("category") or "") in ("anime", "donghua", "variety"):
                return False
            n_seasons = int(cat_row.get("number_of_seasons") or 0)
            return n_seasons >= 1 and season > n_seasons

        with self._lock:
            # 1. Learned mappings (year-qualified key first with ±2 year tolerance, then bare normalized title)
            if parsed.year:
                for dy in (0, -1, 1, -2, 2):
                    probe_yr = int(parsed.year) + dy
                    for nq in norm_all:
                        mp = self._mappings.get(f"{nq}:{probe_yr}")
                        if mp and mp.get("tmdb_id"):
                            tid = int(mp["tmdb_id"])
                            mk = mp.get("tmdb_kind") or tmdb_kind
                            is_manual = mp.get("source") == "manual"
                            if _kind_incompatible(mk, is_manual=is_manual):
                                continue
                            cat_row = self._catalog.get((tid, mk))
                            if (
                                dy != 0
                                and not is_manual
                                and nq != norm_en
                                and self._latin_title_conflicts(norm_en, cat_row)
                            ):
                                continue
                            eff_cat = (
                                mp["category"]
                                if is_manual and mp.get("category")
                                else (cat_row or {}).get("category") or mp.get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv")
                            )
                            return {
                                "confident": True,
                                "tmdb_id": tid,
                                "tmdb_kind": mk,
                                "category": eff_cat,
                                "title": (cat_row or {}).get("title") or mp.get("tmdb_name") or mp.get("title_cn") or queries[0],
                                "poster_path": (cat_row or {}).get("poster_path") or "",
                                "source": f"mapping:{mp.get('source', 'manual')}",
                                "reason": "",
                                "candidates": [],
                            }
            max_ep = max(parsed.episodes or [0])
            for nq in norm_all:
                mp = self._mappings.get(nq)
                if mp and mp.get("tmdb_id"):
                    tid = int(mp["tmdb_id"])
                    mk = mp.get("tmdb_kind") or tmdb_kind
                    is_manual = mp.get("source") == "manual"
                    if _kind_incompatible(mk, is_manual=is_manual):
                        continue
                    cat_row = self._catalog.get((tid, mk))
                    cat_year = (cat_row or {}).get("year")
                    if (
                        not is_manual
                        and nq != norm_en
                        and self._latin_title_conflicts(norm_en, cat_row)
                    ):
                        continue
                    if not is_manual and _season_count_conflicts(cat_row):
                        continue
                    if (
                        parsed.year
                        and cat_year
                        and abs(int(cat_year) - int(parsed.year)) > 2
                        and (
                            mk == "movie"
                            or is_movie
                            or (
                                not (is_manual and int(cat_year) <= int(parsed.year))
                                and not (season >= 2 and int(cat_year) <= int(parsed.year))
                                and not (season == 1 and max_ep >= 25 and int(cat_year) <= int(parsed.year))
                            )
                        )
                    ):
                        continue
                    eff_cat = (
                        mp["category"]
                        if is_manual and mp.get("category")
                        else (cat_row or {}).get("category") or mp.get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv")
                    )
                    return {
                        "confident": True,
                        "tmdb_id": tid,
                        "tmdb_kind": mk,
                        "category": eff_cat,
                        "title": (cat_row or {}).get("title") or mp.get("tmdb_name") or mp.get("title_cn") or queries[0],
                        "poster_path": (cat_row or {}).get("poster_path") or "",
                        "source": f"mapping:{mp.get('source', 'manual')}",
                        "reason": "",
                        "candidates": [],
                    }

            # 2. Local TMDB catalog cache
            for nq in norm_all:
                hits = self._catalog_by_norm.get(nq) or []
                if hits:
                    hits = [
                        h
                        for h in hits
                        if not _kind_incompatible(str(h.get("tmdb_kind") or "tv"))
                        and not _season_count_conflicts(h)
                    ]
                    if nq != norm_en and norm_en:
                        hits = [h for h in hits if not self._latin_title_conflicts(norm_en, h)]
                    picked = self._pick_by_year(hits, parsed.year, season=season, max_ep=max_ep)
                    if picked:
                        return {
                            "confident": True,
                            "tmdb_id": int(picked["tmdb_id"]),
                            "tmdb_kind": picked["tmdb_kind"],
                            "category": picked.get("category") or "tv",
                            "title": picked.get("title") or queries[0],
                            "poster_path": picked.get("poster_path") or "",
                            "source": "catalog",
                            "reason": "",
                            "candidates": [],
                        }

            # 3. Emby library snapshot (TV series only)
            if not has_movie_signal:
                for nq in norm_all:
                    rows = [r for r in (self._emby_by_norm.get(nq) or []) if r.get("tmdb_id") is not None]
                    if rows:
                        rows = [
                            r
                            for r in rows
                            if not _season_count_conflicts(self._catalog.get((int(r["tmdb_id"]), "tv")))
                        ]
                        if nq != norm_en and norm_en:
                            rows = [
                                r
                                for r in rows
                                if not self._latin_title_conflicts(
                                    norm_en,
                                    self._catalog.get((int(r["tmdb_id"]), tmdb_kind)) or r,
                                )
                            ]
                        picked = self._pick_by_year(rows, parsed.year, season=season, max_ep=max_ep)
                        if picked:
                            tid = int(picked["tmdb_id"])
                            cat_row = self._catalog.get((tid, tmdb_kind))
                            return {
                                "confident": True,
                                "tmdb_id": tid,
                                "tmdb_kind": tmdb_kind,
                                "category": (cat_row or {}).get("category") or picked.get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv"),
                                "title": (cat_row or {}).get("title") or picked["title"],
                                "poster_path": (cat_row or {}).get("poster_path") or "",
                                "source": "emby",
                                "reason": "",
                                "candidates": [],
                            }

        if not allow_api:
            return {
                "confident": False,
                "tmdb_id": None,
                "tmdb_kind": tmdb_kind,
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
                "title": cn_list[0] if cn_list else en_title,
                "poster_path": "",
                "source": "local_miss",
                "reason": "待联网识别",
                "candidates": [],
            }

        miss_key = (
            norm_title(cn_list[0] if cn_list else en_title) or "|".join(norm_all),
            tmdb_kind,
            parsed.year,
        )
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
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
                "title": cn_list[0] if cn_list else en_title,
                "poster_path": "",
                "source": "no_tmdb",
                "reason": "未配置 TMDB API Key",
                "candidates": [],
            }

        # 4. Dual-query TMDB (Chinese + Year AND English filename title)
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
        if (
            not confident
            and tmdb_kind == "tv"
            and parsed.season is None
            and not parsed.episodes
            and not parsed.is_complete_pack
        ):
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
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
                "title": cn_list[0] if cn_list else en_title,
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
                "category": parsed.media_type if parsed.media_type != "unknown" else "tv",
                "title": cn_list[0] if cn_list else en_title,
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
        is_movie = target_kind == "movie"
        pool: dict[int, dict[str, Any]] = {}
        en_hit_ids: set[int] = set()
        en_query_by_id: dict[int, tuple[str, int | None]] = {}
        search_queries: list[tuple[str, int | None]] = []
        is_long_donghua = (not is_movie) and season == 1 and max(parsed.episodes or [0]) >= 25
        search_year = parsed.year if (is_movie or (season == 1 and not is_long_donghua)) else None
        for q in cn_list[:2]:
            search_queries.append((q, search_year))
        if en_title and en_title not in cn_list:
            search_queries.append((en_title, search_year))

        def _run_queries(
            q_list: list[tuple[str, int | None]],
            *,
            strict_year_only: bool = False,
            force_en_hit: bool = False,
        ) -> None:
            for q, yr in q_list:
                try:
                    raw_res = tmdb.search_movie(q, year=yr) if is_movie else tmdb.search_tv(q, year=yr)
                except Exception as exc:
                    logger.warning("TMDB 搜索失败 (%s/%s): %s", target_kind, q, exc)
                    continue
                is_en_q = force_en_hit or (q == en_title and q not in cn_list)
                for r in raw_res[:6]:
                    if strict_year_only and yr is not None:
                        air = (r.get("release_date" if is_movie else "first_air_date") or "")[:4]
                        if not air.isdigit() or abs(int(air) - int(yr)) > 1:
                            continue
                    rid = int(r["id"])
                    if is_en_q:
                        en_hit_ids.add(rid)
                        en_query_by_id.setdefault(rid, (q, yr))
                    if rid not in pool:
                        pool[rid] = r
                if len(pool) == 1 and q in cn_list:
                    only_r = next(iter(pool.values()))
                    only_name = (only_r.get("title" if is_movie else "name") or "").strip()
                    if norm_title(only_name) == norm_title(q):
                        break

        _run_queries(search_queries)

        # For long English movie titles whose full subtitle translation misses TMDB's exact AND search
        # (e.g. "Crayon Shin chan ... The Buri Buri Kingdom"), retry tail subtitle words strictly with year.
        if is_movie and search_year is not None and en_title and self._is_pure_latin_title(en_title):
            has_year_match = any(
                (r.get("release_date") or "")[:4].isdigit()
                and abs(int((r.get("release_date") or "")[:4]) - int(search_year)) <= 1
                for r in pool.values()
            )
            if not has_year_match:
                en_words = [w for w in re.findall(r"[A-Za-z0-9']+", en_title) if len(w) >= 2]
                if len(en_words) >= 6:
                    tail_qs = list(dict.fromkeys([" ".join(en_words[-4:]), " ".join(en_words[-3:])]))
                    _run_queries([(tq, search_year) for tq in tail_qs], strict_year_only=True, force_en_hit=True)

        if not pool and is_movie and search_year is not None:
            _run_queries([(q, None) for q, _ in search_queries])

        if not pool:
            return False, []

        # When an English filename hits non-Latin-origin TMDB entries (e.g. Eat Drink Man Woman -> 饮食男女/飲食男女),
        # zh-CN search only returns localized Chinese + native script titles. Fetch en-US localized titles once to verify.
        en_localized_by_id: dict[int, str] = {}
        if norm_en and en_hit_ids and self._is_pure_latin_title(en_title):
            verify_queries: list[tuple[str, int | None]] = []
            for rid in en_hit_ids:
                if rid not in pool:
                    continue
                r_obj = pool[rid]
                if (
                    not self._is_pure_latin_title(
                        (r_obj.get("original_title" if is_movie else "original_name") or "").strip()
                    )
                    and norm_title((r_obj.get("title" if is_movie else "name") or "").strip()) != norm_en
                ):
                    q_pair = en_query_by_id.get(rid) or (en_title, search_year)
                    if q_pair not in verify_queries:
                        verify_queries.append(q_pair)
            for vq, vyr in verify_queries[:3]:
                try:
                    en_res = (
                        tmdb.search_movie(vq, year=vyr, language="en-US")
                        if is_movie
                        else tmdb.search_tv(vq, year=vyr, language="en-US")
                    )
                    for er in en_res[:8]:
                        er_id = int(er["id"])
                        er_name = (er.get("title" if is_movie else "name") or "").strip()
                        if er_name and er_id not in en_localized_by_id:
                            en_localized_by_id[er_id] = er_name
                except TypeError:
                    break
                except Exception as exc:
                    logger.debug("TMDB en-US 标题复核失败 (%s/%s): %s", target_kind, vq, exc)

        scored: list[tuple[int, int, dict[str, Any], dict[str, Any]]] = []
        for rid, r in pool.items():
            name = (r.get("title" if is_movie else "name") or "").strip()
            orig = (r.get("original_title" if is_movie else "original_name") or "").strip()
            air = (r.get("release_date" if is_movie else "first_air_date") or "")[:4]
            cand_yr = int(air) if air.isdigit() else None
            gids = list(r.get("genre_ids") or [])

            n_name = norm_title(name)
            n_orig = norm_title(orig)
            n_en_loc = norm_title(en_localized_by_id.get(rid, ""))
            pts = 0
            title_pts = 0

            if n_name and n_name in norm_cn:
                title_pts += 65
            elif any(
                len(nq) >= 2
                and len(n_name) >= 2
                and (min(len(nq), len(n_name)) >= 3 or min(len(nq), len(n_name)) / max(len(nq), len(n_name)) >= 0.5)
                and (nq in n_name or n_name in nq)
                for nq in norm_cn
            ):
                title_pts += 30

            if norm_en:
                en_loc_raw = en_localized_by_id.get(rid, "")
                nf_en = _norm_movie_no_filler(en_title) if is_movie else ""
                nf_cands = (
                    {_norm_movie_no_filler(x) for x in (orig, name, en_loc_raw) if x}
                    if is_movie
                    else set()
                )
                if (
                    norm_en == n_orig
                    or norm_en == n_name
                    or (n_en_loc and norm_en == n_en_loc)
                    or (is_movie and nf_en and len(nf_en) >= 6 and nf_en in nf_cands)
                ):
                    title_pts += 60
                elif len(norm_en) >= 4 and (
                    (
                        len(n_orig) >= 4
                        and min(len(norm_en), len(n_orig)) / max(len(norm_en), len(n_orig)) >= 0.5
                        and (norm_en in n_orig or n_orig in norm_en)
                    )
                    or (
                        len(n_name) >= 4
                        and min(len(norm_en), len(n_name)) / max(len(norm_en), len(n_name)) >= 0.5
                        and (norm_en in n_name or n_name in norm_en)
                    )
                    or (
                        len(n_en_loc) >= 4
                        and min(len(norm_en), len(n_en_loc)) / max(len(norm_en), len(n_en_loc)) >= 0.7
                        and (norm_en in n_en_loc or n_en_loc in norm_en)
                    )
                ):
                    title_pts += 25
                elif (
                    is_movie
                    and parsed.year
                    and cand_yr
                    and abs(int(cand_yr) - int(parsed.year)) <= 1
                    and self._is_pure_latin_title(en_title)
                ):
                    for cand_en in (en_loc_raw, orig, name):
                        if not cand_en or not self._is_pure_latin_title(cand_en):
                            continue
                        inter, overlap, jaccard = _latin_movie_token_similarity(en_title, cand_en)
                        if inter >= 4 and overlap >= 0.72 and jaccard >= 0.50:
                            title_pts += 55
                            break

            if rid in en_hit_ids and 0 < title_pts < 55:
                title_pts += 30

            pts += title_pts

            if parsed.year and cand_yr:
                if (season == 1 or is_movie) and not is_long_donghua:
                    yr_diff = abs(cand_yr - parsed.year)
                    if yr_diff <= 1:
                        pts += 30
                    elif yr_diff == 2:
                        pts += 15
                    elif yr_diff >= 3:
                        pts -= 15
                else:
                    if cand_yr <= parsed.year:
                        pts += 15
                    else:
                        pts -= 25

            est_cat = classify_tmdb_category(
                target_kind,
                gids,
                parsed.media_type,
                origin_country=r.get("origin_country"),
                original_language=r.get("original_language") or "",
            )
            if parsed.media_type != "unknown" and est_cat == parsed.media_type:
                pts += 15

            cand_summary = {
                "tmdb_id": rid,
                "tmdb_kind": target_kind,
                "category": est_cat,
                "name": name,
                "original_name": orig,
                "year": cand_yr,
                "poster_path": r.get("poster_path") or "",
                "overview": (r.get("overview") or "")[:120],
            }
            scored.append((pts, title_pts, cand_summary, r))

        scored.sort(key=lambda x: (x[0], float(x[3].get("popularity") or 0.0)), reverse=True)
        top_score, top_title_pts, top_summary, _ = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else -999
        top_cand_yr = top_summary.get("year")
        movie_year_mismatch = bool(
            is_movie and parsed.year and top_cand_yr and abs(int(top_cand_yr) - int(parsed.year)) > 2
        )
        confident = (
            not movie_year_mismatch
            and top_title_pts >= 55
            and (
                top_score >= 85
                or (top_score >= 60 and (len(scored) == 1 or top_score - second_score >= 25))
            )
        )
        return confident, scored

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

        seasons_meta: dict[str, Any] = {}
        if not is_movie and details:
            s_counts: dict[str, int] = {}
            s_dates: dict[str, str] = {}
            for s_item in details.get("seasons") or []:
                sn = int(s_item.get("season_number") or 0)
                ec = int(s_item.get("episode_count") or 0)
                if sn >= 1 and ec > 0:
                    s_counts[str(sn)] = ec
                    if s_item.get("air_date"):
                        s_dates[str(sn)] = str(s_item["air_date"])
            if s_counts:
                seasons_meta["counts"] = s_counts
                if s_dates:
                    seasons_meta["air_dates"] = s_dates
            last_ep = details.get("last_episode_to_air") or {}
            if int(last_ep.get("season_number") or 0) >= 1 and int(last_ep.get("episode_number") or 0) >= 1:
                seasons_meta["last_aired"] = {
                    "season": int(last_ep["season_number"]),
                    "episode": int(last_ep["episode_number"]),
                }
            next_ep = details.get("next_episode_to_air") or {}
            if int(next_ep.get("season_number") or 0) >= 1 and int(next_ep.get("episode_number") or 0) >= 1:
                seasons_meta["next_aired"] = {
                    "season": int(next_ep["season_number"]),
                    "episode": int(next_ep["episode_number"]),
                }
            ep_runtimes = [int(x) for x in (details.get("episode_run_time") or []) if str(x).isdigit() and int(x) > 0]
            runtime_min = max(ep_runtimes) if ep_runtimes else 0
            if runtime_min <= 0:
                for ep_obj in (last_ep, next_ep):
                    if isinstance(ep_obj, dict) and str(ep_obj.get("runtime") or "").isdigit():
                        rv = int(ep_obj["runtime"])
                        if rv > 0:
                            runtime_min = rv
                            break
            seasons_meta["runtime_min"] = runtime_min
            seasons_meta["first_air_date"] = str(details.get("first_air_date") or fb.get("first_air_date") or "")[:10]
            seasons_meta["last_air_date"] = str(
                (last_ep.get("air_date") if isinstance(last_ep, dict) else "")
                or details.get("last_air_date")
                or ""
            )[:10]
            seasons_meta["next_air_date"] = str(
                (next_ep.get("air_date") if isinstance(next_ep, dict) else "") or ""
            )[:10]
            seasons_meta["origin_country"] = [str(c).upper() for c in origin_country if c]
            if int(details.get("number_of_seasons") or 0) == 1:
                prev_meta = (existing or {}).get("seasons_meta") or {}
                if isinstance(prev_meta, dict) and prev_meta.get("s1_episodes"):
                    seasons_meta["s1_episodes"] = prev_meta["s1_episodes"]
                    if prev_meta.get("s1_episodes_fetched_at"):
                        seasons_meta["s1_episodes_fetched_at"] = prev_meta["s1_episodes_fetched_at"]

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
            {
                "episode_number": int(e["episode_number"]),
                "air_date": str(e.get("air_date") or ""),
            }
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
        return {"tmdb_id": int(tmdb_id), "tmdb_kind": tmdb_kind, "category": eff_cat, "title": saved["title"], "poster_path": saved["poster_path"]}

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

"""TMDB API v3 client with global proxy support and poster fetcher."""

import time
from typing import Any

import httpx


class TmdbClient:
    """Read-only TMDB v3 metadata & poster client."""

    BASE_URL = "https://api.themoviedb.org/3"
    IMAGE_BASE = "https://image.tmdb.org/t/p"

    def __init__(self, api_key: str, proxy: str = "", language: str = "zh-CN", timeout: float = 15.0) -> None:
        self.api_key = api_key.strip()
        self.proxy = proxy.strip()
        self.language = language or "zh-CN"
        self.timeout = timeout

    def _client_kwargs(self) -> dict[str, Any]:
        kw: dict[str, Any] = {"timeout": self.timeout, "trust_env": False, "follow_redirects": True}
        if self.proxy:
            kw["proxy"] = self.proxy
        return kw

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.api_key:
            raise ValueError("未配置 TMDB API Key")
        query = {"api_key": self.api_key, "language": self.language}
        if params:
            query.update(params)
        with httpx.Client(**self._client_kwargs()) as client:
            resp = client.get(f"{self.BASE_URL}{path}", params=query)
            resp.raise_for_status()
            return resp.json()

    def ping(self) -> tuple[bool, int, str]:
        start = time.monotonic()
        try:
            self._get("/configuration")
            ms = int((time.monotonic() - start) * 1000)
            return True, ms, "已连通"
        except Exception as exc:
            return False, 0, str(exc)

    def search_tv(
        self,
        query: str,
        year: int | None = None,
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query, "include_adult": "false"}
        if language:
            params["language"] = language
        if year:
            params["first_air_date_year"] = year
        results = (self._get("/search/tv", params)).get("results") or []
        if not results and year:
            params.pop("first_air_date_year", None)
            results = (self._get("/search/tv", params)).get("results") or []
        return results

    def search_movie(
        self,
        query: str,
        year: int | None = None,
        *,
        language: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query, "include_adult": "false"}
        if language:
            params["language"] = language
        if year:
            params["primary_release_year"] = year
        results = (self._get("/search/movie", params)).get("results") or []
        if not results and year:
            params.pop("primary_release_year", None)
            results = (self._get("/search/movie", params)).get("results") or []
        return results

    def search_multi(self, query: str) -> list[dict[str, Any]]:
        data = self._get("/search/multi", {"query": query, "include_adult": "false"})
        out: list[dict[str, Any]] = []
        for r in data.get("results") or []:
            mt = r.get("media_type")
            if mt not in ("tv", "movie"):
                continue
            air = r.get("first_air_date") or r.get("release_date") or ""
            out.append(
                {
                    "tmdb_id": int(r["id"]),
                    "tmdb_kind": mt,
                    "name": r.get("name") or r.get("title") or "",
                    "original_name": r.get("original_name") or r.get("original_title") or "",
                    "year": int(air[:4]) if air[:4].isdigit() else None,
                    "genre_ids": list(r.get("genre_ids") or []),
                    "poster_path": r.get("poster_path") or "",
                    "overview": (r.get("overview") or "")[:140],
                }
            )
        return out

    def get_tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return self._get(f"/tv/{tmdb_id}", {"append_to_response": "alternative_titles"})

    def get_movie_details(self, tmdb_id: int) -> dict[str, Any]:
        return self._get(f"/movie/{tmdb_id}", {"append_to_response": "alternative_titles"})

    def get_season_episodes(self, tmdb_id: int, season_number: int) -> list[dict[str, Any]]:
        data = self._get(f"/tv/{tmdb_id}/season/{season_number}")
        return data.get("episodes") or []

    def fetch_poster_bytes(self, poster_path: str, *, size: str = "w342") -> tuple[bytes, str] | None:
        clean = "/" + (poster_path or "").lstrip("/")
        if clean == "/":
            return None
        kw = {**self._client_kwargs(), "timeout": min(float(self.timeout), 6.0)}
        with httpx.Client(**kw) as client:
            resp = client.get(f"{self.IMAGE_BASE}/{size}{clean}")
            if resp.status_code != 200 or not resp.content:
                return None
            ct = resp.headers.get("content-type") or "image/jpeg"
            return resp.content, ct

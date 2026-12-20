"""Multi-client qBittorrent API wrapper with deterministic torrent hash/tag matching and session recovery."""

import base64
import hashlib
import json
import re
import threading
import time
import uuid
from typing import Any

import httpx
from qbittorrentapi import APIConnectionError, Client, Forbidden403Error

from app.clients.mteam_search import MTeamAuthError, is_mteam_dl_token_url, resolve_mteam_download_url
from app.domain.target_scope import logical_mount_root

_MAGNET_BTIH_RE = re.compile(r"xt=urn:btih:([A-Za-z0-9]{32,40})", re.IGNORECASE)
_MAGNET_BTMH_RE = re.compile(r"xt=urn:btmh:1220([A-Fa-f0-9]{64})", re.IGNORECASE)
_JWT_TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_DEAD_LINK_MARKERS = (
    "invalid downhash",
    "decrpyt fail",
    "decrypt fail",
    "invalid passkey",
    "expired",
    "not exist",
    "not found",
    "no torrent",
    "种子不存在",
    "已删除",
    "<html",
    "<!doctype",
)
_PERMANENT_HTTP_CODES = {401, 403, 404, 410}


class PermanentTorrentError(RuntimeError):
    """Raised when a torrent download link is permanently expired, invalid, or removed."""


def _scan_bencode(buf: bytes, pos: int) -> int:
    token = buf[pos : pos + 1]
    if token == b"i":
        return buf.index(b"e", pos + 1) + 1
    if token == b"l":
        p = pos + 1
        while buf[p : p + 1] != b"e":
            p = _scan_bencode(buf, p)
        return p + 1
    if token == b"d":
        p = pos + 1
        while buf[p : p + 1] != b"e":
            p = _scan_bencode(buf, p)
            p = _scan_bencode(buf, p)
        return p + 1
    if b"0" <= token <= b"9":
        colon = buf.index(b":", pos)
        length = int(buf[pos:colon])
        if length < 0:
            raise ValueError("negative bencode string length")
        end = colon + 1 + length
        if end > len(buf):
            raise ValueError("truncated bencode string")
        return end
    raise ValueError(f"invalid bencode token at {pos}")


def extract_torrent_info_hashes(data: bytes) -> set[str]:
    """Extract lowercase v1 SHA-1 and v2 truncated SHA-256 infohashes from raw .torrent bytes."""
    if not data or not data.startswith(b"d"):
        return set()
    try:
        pos = 1
        n = len(data)
        while pos < n and data[pos : pos + 1] != b"e":
            colon = data.index(b":", pos)
            klen = int(data[pos:colon])
            kstart = colon + 1
            kend = kstart + klen
            key = data[kstart:kend]
            val_start = kend
            val_end = _scan_bencode(data, val_start)
            if key == b"info":
                info_slice = data[val_start:val_end]
                if not info_slice.startswith(b"d"):
                    return set()
                v1 = hashlib.sha1(info_slice).hexdigest().lower()
                v2 = hashlib.sha256(info_slice).hexdigest()[:40].lower()
                return {v1, v2}
            pos = val_end
    except Exception:
        return set()
    return set()


def extract_magnet_btih(url: str) -> set[str]:
    """Extract lowercase expected hash(es) from magnet xt parameters."""
    hashes: set[str] = set()
    for m in _MAGNET_BTIH_RE.finditer(url or ""):
        raw = m.group(1)
        if len(raw) == 40 and re.fullmatch(r"[A-Fa-f0-9]{40}", raw):
            hashes.add(raw.lower())
        elif len(raw) == 32:
            try:
                hashes.add(base64.b32decode(raw.upper()).hex().lower())
            except Exception:
                pass
    for m in _MAGNET_BTMH_RE.finditer(url or ""):
        hashes.add(m.group(1)[:40].lower())
    return hashes


_TORRENT_CACHE_LOCK = threading.Lock()
_TORRENT_BYTES_CACHE: dict[str, tuple[float, bytes]] = {}
_TORRENT_BYTES_TTL_SEC = 1800.0


def is_url_jwt_expired(url: str, skew_seconds: int = 60) -> bool:
    """Return True if any embedded JWT token in the URL has already expired."""
    now_ts = time.time()
    for m in _JWT_TOKEN_RE.finditer(url or ""):
        parts = m.group(0).split(".")
        if len(parts) != 3:
            continue
        seg = parts[1]
        try:
            padded = seg + "=" * (-len(seg) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except Exception:
            continue
        exp = payload.get("exp") if isinstance(payload, dict) else None
        if isinstance(exp, (int, float)) and exp > 0 and float(exp) < (now_ts - skew_seconds):
            return True
    return False


def _check_expired_url_jwt(url: str, skew_seconds: int = 60) -> None:
    """Reject expired JWT download tokens locally before touching upstream tracker endpoints."""
    if is_url_jwt_expired(url, skew_seconds=skew_seconds):
        raise PermanentTorrentError("种子下载链接签名已过期")


def download_torrent_bytes(
    url: str,
    *,
    proxy: str = "",
    cookie: str = "",
    timeout: float = 20.0,
) -> bytes:
    """Download .torrent file bytes locally so InfoHash is known before pushing to qBittorrent."""
    if not url:
        raise PermanentTorrentError("种子下载链接为空")
    _check_expired_url_jwt(url)
    clean_cookie = (cookie or "").strip()
    if clean_cookie.lower().startswith("cookie:"):
        clean_cookie = clean_cookie[7:].strip()
    clean_cookie = clean_cookie.replace("\r", "").replace("\n", "").strip()
    cookie_sig = hashlib.sha1(clean_cookie.encode("utf-8")).hexdigest()[:12] if clean_cookie else ""
    cache_key = f"{proxy}|{cookie_sig}|{url}"
    now = time.monotonic()
    with _TORRENT_CACHE_LOCK:
        hit = _TORRENT_BYTES_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _TORRENT_BYTES_TTL_SEC:
            return hit[1]

    fetch_url = url
    send_cookie = clean_cookie
    if is_mteam_dl_token_url(url):
        try:
            fetch_url = resolve_mteam_download_url(url, api_key=clean_cookie, proxy=proxy or None, timeout=timeout)
        except MTeamAuthError as exc:
            raise PermanentTorrentError(str(exc)) from exc
        send_cookie = ""

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            if (send_cookie or is_mteam_dl_token_url(url))
            else "Mozilla/5.0 (compatible; media-hub/1.0)"
        )
    }
    if send_cookie:
        headers["Cookie"] = send_cookie
    with httpx.Client(timeout=timeout, follow_redirects=True, proxy=proxy or None, trust_env=False) as client:
        resp = client.get(fetch_url, headers=headers)
        if resp.status_code in _PERMANENT_HTTP_CODES:
            raise PermanentTorrentError(f"种子下载链接不可用 (HTTP {resp.status_code})")
        resp.raise_for_status()
        data = resp.content

    if len(data) >= 20 and data.startswith(b"d") and extract_torrent_info_hashes(data):
        with _TORRENT_CACHE_LOCK:
            if len(_TORRENT_BYTES_CACHE) >= 64:
                oldest_k = min(_TORRENT_BYTES_CACHE.items(), key=lambda x: x[1][0])[0]
                _TORRENT_BYTES_CACHE.pop(oldest_k, None)
            _TORRENT_BYTES_CACHE[cache_key] = (now, data)
        return data

    head = data[:512].decode("utf-8", errors="ignore").lower()
    if any(marker in head for marker in _DEAD_LINK_MARKERS):
        if clean_cookie and any(m in head for m in ("login.php", "takelogin", "<html", "<!doctype")):
            raise PermanentTorrentError("站点 Cookie 已失效或种子链接不可用")
        raise PermanentTorrentError("种子下载链接已失效或过期")
    raise RuntimeError("下载响应非有效种子文件")


class QbClientPool:
    """Manage authenticated qbittorrent-api Client instances with per-client thread isolation."""

    def __init__(self) -> None:
        self._clients: dict[str, tuple[tuple[str, str, str], Client]] = {}
        self._lock = threading.RLock()
        self._client_locks: dict[str, threading.RLock] = {}
        self._free_space_cache: dict[str, tuple[float, int | None]] = {}

    def _lock_for(self, name: str) -> threading.RLock:
        with self._lock:
            lk = self._client_locks.get(name)
            if lk is None:
                lk = threading.RLock()
                self._client_locks[name] = lk
            return lk

    def evict_client(self, name: str) -> None:
        """Drop cached authenticated session for a renamed or removed client."""
        with self._lock_for(name):
            with self._lock:
                old = self._clients.pop(name, None)
                self._free_space_cache.pop(name, None)
            if old is not None:
                try:
                    old[1].auth_log_out()
                except Exception:
                    pass

    def _get_or_connect(self, cfg: dict[str, Any]) -> Client:
        name = cfg["name"]
        with self._lock_for(name):
            sig = (cfg["host"], cfg.get("username", ""), cfg.get("password", ""))
            with self._lock:
                cached = self._clients.get(name)
            if cached and cached[0] == sig:
                return cached[1]
            if cached is not None:
                try:
                    cached[1].auth_log_out()
                except Exception:
                    pass
            client = Client(
                host=cfg["host"],
                username=cfg.get("username", ""),
                password=cfg.get("password", ""),
                FORCE_SCHEME_FROM_HOST=str(cfg.get("host") or "").lower().startswith(("http://", "https://")),
                HTTPADAPTER_ARGS={"max_retries": 0},
                REQUESTS_ARGS={"timeout": (1.5, 12)},
            )
            client.auth_log_in()
            with self._lock:
                self._clients[name] = (sig, client)
            return client

    def _call(self, cfg: dict[str, Any], fn: Any) -> Any:
        name = cfg["name"]
        with self._lock_for(name):
            client = self._get_or_connect(cfg)
            try:
                return fn(client)
            except (Forbidden403Error, APIConnectionError):
                self.evict_client(name)
                client = self._get_or_connect(cfg)
                return fn(client)

    def test_connection(self, cfg: dict[str, Any]) -> tuple[bool, int, str]:
        start = time.monotonic()
        try:
            self.evict_client(cfg["name"])
            version = self._call(cfg, lambda c: c.app.version)
            ms = int((time.monotonic() - start) * 1000)
            return True, ms, f"qBittorrent {version}"
        except Exception as exc:
            return False, 0, str(exc)

    def list_torrents(self, cfg: dict[str, Any], status_filter: str | None = None) -> list[Any]:
        def _op(c: Client) -> list[Any]:
            if status_filter:
                return list(c.torrents_info(status_filter=status_filter))
            return list(c.torrents_info())

        return self._call(cfg, _op)

    def add_torrent(
        self,
        cfg: dict[str, Any],
        *,
        urls: str = "",
        torrent_bytes: bytes | None = None,
        proxy: str = "",
        cookie: str = "",
        fetch_url: bool = True,
        category: str = "",
        save_path: str = "",
        is_paused: bool = True,
        tags: list[str] | None = None,
        poll_attempts: int = 25,
        poll_interval: float = 0.3,
    ) -> str:
        corr_tag = f"mh-add-{uuid.uuid4().hex[:12]}"
        merged_tags = [*(tags or []), corr_tag]

        if torrent_bytes is None and fetch_url and urls.lower().startswith(("http://", "https://")):
            # Ensure local qBittorrent is reachable BEFORE hitting PT tracker download endpoints
            self._get_or_connect(cfg)
            torrent_bytes = download_torrent_bytes(urls, proxy=proxy, cookie=cookie)

        expected_hashes = extract_torrent_info_hashes(torrent_bytes) if torrent_bytes else set()
        if not expected_hashes and urls:
            expected_hashes = extract_magnet_btih(urls)

        def _op(c: Client) -> Any:
            kwargs: dict[str, Any] = {"is_paused": is_paused, "tags": merged_tags}
            if category:
                kwargs["category"] = category
            if save_path:
                kwargs["save_path"] = save_path
            dl_kwargs: dict[str, Any] = {}
            if save_path and logical_mount_root(save_path) == "/8t":
                dl_kwargs = {"use_download_path": True, "download_path": "/8t/incomplete"}

            def _submit(payload_kwargs: dict[str, Any]) -> Any:
                try:
                    return c.torrents_add(**payload_kwargs, **dl_kwargs)
                except TypeError:
                    return c.torrents_add(**payload_kwargs)

            if torrent_bytes and expected_hashes:
                try:
                    return _submit({"torrent_files": torrent_bytes, **kwargs})
                except Exception:
                    if not urls or (fetch_url and urls.lower().startswith(("http://", "https://"))):
                        raise
            elif fetch_url and urls.lower().startswith(("http://", "https://")):
                raise RuntimeError("下载响应缺少有效种子元数据")
            return _submit({"urls": urls, **kwargs})

        add_res = self._call(cfg, _op)
        try:
            if isinstance(add_res, str) and "fails" in add_res.lower():
                raise RuntimeError(f"qBittorrent 拒绝添加种子: {add_res}")
            attempts = max(1, int(poll_attempts))
            for idx in range(attempts):
                try:
                    after = self._call(cfg, lambda c: list(c.torrents_info(tag=corr_tag)))
                except Exception:
                    after = []
                if not after:
                    after = self.list_torrents(cfg)
                for t in after:
                    t_hash = str(getattr(t, "hash", "") or "")
                    t_tags = {x.strip() for x in str(getattr(t, "tags", "") or "").split(",") if x.strip()}
                    if (t_hash and t_hash.lower() in expected_hashes) or (corr_tag in t_tags):
                        if t_hash:
                            self.remove_tags(cfg, t_hash, [corr_tag])
                        return t_hash
                if idx + 1 < attempts and poll_interval > 0:
                    time.sleep(poll_interval)
            return ""
        finally:
            self.delete_tags(cfg, [corr_tag])

    def remove_tags(self, cfg: dict[str, Any], torrent_hash: str, tags: list[str]) -> None:
        if not torrent_hash or not tags:
            return
        try:
            self._call(cfg, lambda c: c.torrents_remove_tags(tags=tags, torrent_hashes=torrent_hash))
        except Exception:
            pass

    def list_tags(self, cfg: dict[str, Any]) -> list[str]:
        raw = self._call(cfg, lambda c: list(c.torrents_tags() or []))
        return [str(t).strip() for t in raw if str(t).strip()]

    def delete_tags(self, cfg: dict[str, Any], tags: list[str]) -> None:
        clean = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if not clean:
            return
        try:
            self._call(cfg, lambda c: c.torrents_delete_tags(tags=clean))
        except Exception:
            pass

    def resume_torrent(self, cfg: dict[str, Any], torrent_hash: str) -> None:
        self._call(cfg, lambda c: c.torrents_resume(torrent_hashes=torrent_hash))

    def pause_torrent(self, cfg: dict[str, Any], torrent_hash: str) -> None:
        self._call(cfg, lambda c: c.torrents_pause(torrent_hashes=torrent_hash))

    def set_location(self, cfg: dict[str, Any], torrent_hash: str, location: str) -> None:
        def _op(c: Client) -> None:
            try:
                c.torrents_set_location(location=location, torrent_hashes=torrent_hash)
            except TypeError:
                c.torrents_set_location(location, torrent_hash)

        self._call(cfg, _op)

    def delete_torrent(self, cfg: dict[str, Any], torrent_hash: str, delete_files: bool = True) -> None:
        self._call(cfg, lambda c: c.torrents_delete(delete_files=delete_files, torrent_hashes=torrent_hash))

    def list_torrent_files(self, cfg: dict[str, Any], torrent_hash: str) -> list[Any]:
        return self._call(cfg, lambda c: list(c.torrents_files(torrent_hash=torrent_hash)))

    def list_categories(self, cfg: dict[str, Any]) -> list[str]:
        cats = self._call(cfg, lambda c: c.torrents_categories())
        if not isinstance(cats, dict):
            return []
        return sorted({str(k).strip() for k in cats.keys() if str(k).strip()})

    def list_torrent_trackers(self, cfg: dict[str, Any], torrent_hash: str) -> list[Any]:
        return self._call(cfg, lambda c: list(c.torrents_trackers(torrent_hash=torrent_hash)))

    def rename_file(self, cfg: dict[str, Any], torrent_hash: str, old_path: str, new_path: str) -> None:
        self._call(
            cfg,
            lambda c: c.torrents_rename_file(torrent_hash=torrent_hash, old_path=old_path, new_path=new_path),
        )

    def rename_folder(self, cfg: dict[str, Any], torrent_hash: str, old_path: str, new_path: str) -> None:
        self._call(
            cfg,
            lambda c: c.torrents_rename_folder(torrent_hash=torrent_hash, old_path=old_path, new_path=new_path),
        )

    def set_file_priority(self, cfg: dict[str, Any], torrent_hash: str, file_ids: list[int], priority: int) -> None:
        if not torrent_hash or not file_ids:
            return
        self._call(
            cfg,
            lambda c: c.torrents_file_priority(torrent_hash=torrent_hash, file_ids=file_ids, priority=int(priority)),
        )

    def has_session(self, name: str) -> bool:
        with self._lock:
            return name in self._clients

    def get_free_space_bytes(self, cfg: dict[str, Any], *, max_age: float = 30.0) -> int | None:
        if "list_torrents" in self.__dict__ and "_call" not in self.__dict__ and "_get_or_connect" not in self.__dict__:
            return None
        name = cfg.get("name", "")
        if max_age > 0 and name:
            with self._lock:
                hit = self._free_space_cache.get(name)
            if hit is not None:
                ttl = max_age if hit[1] is not None else min(max_age, 5.0)
                if (time.monotonic() - hit[0]) < ttl:
                    return hit[1]
        try:
            data = self._call(cfg, lambda c: c.sync_maindata())
            if isinstance(data, dict):
                free_val = (data.get("server_state") or {}).get("free_space_on_disk")
                if free_val is not None:
                    free_int = int(free_val)
                    if name:
                        with self._lock:
                            self._free_space_cache[name] = (time.monotonic(), free_int)
                    return free_int
        except Exception:
            pass
        if name:
            with self._lock:
                self._free_space_cache[name] = (time.monotonic(), None)
        return None

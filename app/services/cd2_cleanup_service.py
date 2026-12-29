"""Verify torrent files have uploaded to CloudDrive2 cloud drive before deleting QB task & files."""

from __future__ import annotations

import logging
import posixpath
import re
import threading
import time
from typing import Any

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.qbittorrent import QbClientPool
from app.db.repositories import DownloadsRepo, EmbyRepo, QbRepo, RenamerRepo, SettingsRepo
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import VIDEO_EXTS
from app.domain.spec import map_episode_with_offset_rules
from app.domain.target_scope import is_torrent_in_chase_scope, list_chase_targets

logger = logging.getLogger(__name__)
_TMDB_TAG_ID_RE = re.compile(r"(?:\[tmdb=|\{tmdb-|\[tmdbid=|tmdb[=-])(\d+)", re.IGNORECASE)
_TMDB_TAG_RE = re.compile(r"[-.\s]*(?:\[tmdb=\d+\]|\{tmdb-\d+\}|\[tmdbid=\d+\])", re.IGNORECASE)
_MEDIA_DIR_NAMES = {"embymedia", "media", "emby", "video", "library"}


def normalize_media_library_dir(raw: str) -> str:
    """Normalize a CloudDrive2 media library root path (rejecting traversal segments)."""
    text = (raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    raw_parts = [p for p in text.split("/") if p]
    if not raw_parts or any(p in (".", "..") for p in raw_parts):
        return ""
    return "/" + "/".join(raw_parts)


def is_safe_media_delete_path(
    cloud_path: str,
    media_library_dir: str,
    tmdb_id: int,
    expected_emby_basename: str = "",
) -> tuple[bool, str]:
    """Enforce strict safety redlines before calling CloudDrive2 DeleteFile on a show directory."""
    norm_root = normalize_media_library_dir(media_library_dir)
    if not norm_root:
        return False, "未配置有效的媒体库目录"
    root_parts = [p for p in norm_root.split("/") if p]
    if len(root_parts) < 2:
        return False, "媒体库目录至少需包含两级路径"

    raw_cloud = (cloud_path or "").strip().replace("\\", "/")
    if not raw_cloud:
        return False, "网盘目录为空"
    raw_parts = [p for p in raw_cloud.split("/") if p]
    if not raw_parts or any(p in (".", "..") for p in raw_parts):
        return False, "网盘目录包含非法路径段"
    norm_cloud = "/" + "/".join(raw_parts)

    if not norm_cloud.startswith(norm_root + "/"):
        return False, "目标目录不在已配置的媒体库目录下"

    rel_parts = [p for p in norm_cloud[len(norm_root) + 1 :].split("/") if p]
    if len(rel_parts) < 2:
        return False, "拒绝删除根目录或一级媒体库分类目录"

    base = rel_parts[-1]
    tag_m = _TMDB_TAG_ID_RE.search(base)
    if tag_m:
        if int(tag_m.group(1)) != int(tmdb_id):
            return False, f"目录 TMDB 编号 ({tag_m.group(1)}) 与目标 ({tmdb_id}) 不一致"
        return True, norm_cloud

    exp_base = (expected_emby_basename or "").strip()
    if len(exp_base) >= 2 and base == exp_base:
        return True, norm_cloud
    return False, "目录名缺少匹配的 TMDB 编号或 Emby 剧集目录名"


def map_local_to_cloud(save_path: str, rel_file: str, mappings: list[dict[str, Any]]) -> str | None:
    norm_save = (save_path or "").replace("\\", "/").rstrip("/")
    norm_rel = (rel_file or "").replace("\\", "/").lstrip("/")
    if not norm_save or not norm_rel:
        return None

    best_match: tuple[int, str, str] | None = None
    for m in mappings:
        lp = (m.get("local_prefix") or "").replace("\\", "/").rstrip("/")
        cp = (m.get("cloud_prefix") or "").replace("\\", "/").rstrip("/")
        if not lp or not cp:
            continue
        if norm_save == lp or norm_save.startswith(lp + "/"):
            if best_match is None or len(lp) > best_match[0]:
                best_match = (len(lp), lp, cp)

    if best_match is None:
        return None
    _, lp, cp = best_match
    sub = norm_save[len(lp) :].lstrip("/")
    parts = [cp]
    if sub:
        parts.append(sub)
    parts.append(norm_rel)
    return posixpath.normpath("/".join(parts))


def _align_backup_mappings(backups: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Build local->cloud prefix pairs from CloudDrive2 BackupGetAll rules."""
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(lp: str, cp: str) -> None:
        key = (lp, cp)
        if lp and cp and key not in seen:
            seen.add(key)
            out.append({"local_prefix": lp, "cloud_prefix": cp})

    for b in backups:
        src = (b.get("source_path") or "").replace("\\", "/").rstrip("/")
        dst = "/" + (b.get("dest_path") or "").replace("\\", "/").strip("/")
        if not src or dst == "/":
            continue
        _add(src, dst)
        src_low = src.lower()
        marker = "/downloads/"
        idx = src_low.find(marker)
        if idx >= 0:
            aligned = "/downloads/" + src[idx + len(marker) :].lstrip("/")
            _add(aligned.rstrip("/"), dst)
        for prefix in ("/media/", "/mnt/", "/8t/", "/data/"):
            if src_low.startswith(prefix):
                sub = src[len(prefix) :].lstrip("/")
                if sub:
                    _add(f"/downloads/{sub}".rstrip("/"), dst)
                    if prefix == "/8t/":
                        _add(f"/8t/{sub}".rstrip("/"), dst)
                        _add(f"/8T/{sub}".rstrip("/"), dst)
                        _add(f"/mnt/8t/{sub}".rstrip("/"), dst)
                    elif prefix == "/mnt/" and src_low.startswith("/mnt/8t/"):
                        sub_8t = src[len("/mnt/8t/") :].lstrip("/")
                        if sub_8t:
                            _add(f"/8t/{sub_8t}".rstrip("/"), dst)
                            _add(f"/8T/{sub_8t}".rstrip("/"), dst)
                            _add(f"/downloads/{sub_8t}".rstrip("/"), dst)
    return out


def align_emby_dir_to_cloud_dirs(
    emby_dir: str,
    cloud_dirs: list[str],
    cloud_roots: list[str] | None = None,
) -> list[str]:
    """Map an Emby library directory (e.g. /media/embymedia/cnshow/Show) to candidate CD2 cloud paths."""
    norm = "/" + (emby_dir or "").replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return []

    cd_by_base: dict[str, str] = {}
    for raw_cd in cloud_dirs or []:
        cd = "/" + (raw_cd or "").replace("\\", "/").strip("/")
        base = posixpath.basename(cd).lower()
        if cd != "/" and base and base not in cd_by_base:
            cd_by_base[base] = cd

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(path: str) -> None:
        cleaned = "/" + path.replace("\\", "/").strip("/")
        if cleaned != "/" and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    for idx, seg in enumerate(parts):
        matched_cd = cd_by_base.get(seg.lower())
        if matched_cd:
            _add(posixpath.join(matched_cd, *parts[idx + 1 :]))

    tmdb_seg_idx = next((i for i, p in enumerate(parts) if _TMDB_TAG_ID_RE.search(p)), None)
    if not candidates and tmdb_seg_idx is not None:
        for base, cd in cd_by_base.items():
            if base in _MEDIA_DIR_NAMES:
                if tmdb_seg_idx >= 1:
                    _add(posixpath.join(cd, parts[tmdb_seg_idx - 1], *parts[tmdb_seg_idx:]))
                _add(posixpath.join(cd, *parts[tmdb_seg_idx:]))

    if not candidates and cloud_roots:
        for root in cloud_roots:
            cr = "/" + (root or "").replace("\\", "/").strip("/")
            if cr == "/" or posixpath.basename(cr).startswith("[Search]"):
                continue
            if parts[0].lower() in {"media", "mnt", "data", "vol1", "vol2"} and len(parts) >= 2:
                _add(posixpath.join(cr, *parts[1:]))
            if tmdb_seg_idx is not None and tmdb_seg_idx >= 1:
                _add(posixpath.join(cr, parts[tmdb_seg_idx - 1], *parts[tmdb_seg_idx:]))
    return candidates


class Cd2CleanupService:
    """Check completed torrents against CloudDrive2 and clean local tasks/files once uploaded."""

    _DISCOVERY_TTL_SEC = 21600.0
    _PROBE_COOLDOWN_SEC = 2700.0

    def __init__(
        self,
        settings_repo: SettingsRepo,
        qb_repo: QbRepo,
        downloads_repo: DownloadsRepo,
        qb_pool: QbClientPool,
        *,
        emby_repo: EmbyRepo | None = None,
        renamer_repo: RenamerRepo | None = None,
        tmdb_resolver: Any = None,
        library_service: Any = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.qb_repo = qb_repo
        self.downloads_repo = downloads_repo
        self.qb_pool = qb_pool
        self.emby_repo = emby_repo
        self.renamer_repo = renamer_repo
        self.tmdb_resolver = tmdb_resolver
        self.library_service = library_service
        self._lock = threading.Lock()
        self._cached_cloud_disc: tuple[float, dict[str, Any]] | None = None
        self._probe_cache: dict[str, tuple[float, int, str, int]] = {}
        self.last_error: str = ""

    @staticmethod
    def _cooldown_for_miss(miss_count: int) -> float:
        if miss_count <= 1:
            return 2700.0
        if miss_count == 2:
            return 7200.0
        return 21600.0

    def get_client(self) -> CloudDrive2Client | None:
        cfg = self.settings_repo.get("clouddrive2")
        url = (cfg.get("url") or "").strip()
        tok = (cfg.get("api_token") or "").strip()
        if not url or not tok:
            return None
        return CloudDrive2Client(url=url, api_token=tok)

    def _select_target_files(self, raw_files: list[Any]) -> list[tuple[str, int]]:
        videos: list[tuple[str, int]] = []
        large_files: list[tuple[str, int]] = []
        for f in raw_files:
            prio = getattr(f, "priority", None)
            if prio is not None and int(prio) == 0:
                continue
            fn = str(getattr(f, "name", "") or "").replace("\\", "/").lstrip("/")
            sz = int(getattr(f, "size", 0) or 0)
            if not fn or sz <= 0:
                continue
            ext = posixpath.splitext(fn)[1].lower()
            if ext in VIDEO_EXTS:
                videos.append((fn, sz))
            elif sz >= 1_048_576:
                large_files.append((fn, sz))
        return videos or large_files

    def _title_tokens(self, text: str) -> set[str]:
        clean = _TMDB_TAG_RE.sub("", text or "").strip()
        if not clean:
            return set()
        parsed = parse_torrent_title(clean)
        return {
            nk
            for c in [parsed.title_cn, parsed.title_en, parsed.main_title, *parsed.cn_aliases]
            if (nk := norm_title(c or ""))
        }

    def _get_cached_cloud_disc(self, cd2: CloudDrive2Client) -> dict[str, Any]:
        now = time.monotonic()
        if self._cached_cloud_disc and (now - self._cached_cloud_disc[0]) < self._DISCOVERY_TTL_SEC:
            return self._cached_cloud_disc[1]
        disc = cd2.discover_cloud_folders() if hasattr(cd2, "discover_cloud_folders") else {"cloud_roots": [], "cloud_dirs": []}
        self._cached_cloud_disc = (now, disc)
        return disc

    def _verify_organized_via_emby(
        self,
        cd2: CloudDrive2Client,
        *,
        rel_fn: str,
        expected_size: int,
        t_name: str,
        t_hash: str,
        state: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Tier-2 verification: locate organized cloud file via Emby .strm path and exact FindFileByPath byte check."""
        if self.emby_repo is None and self.library_service is None:
            return None

        tag_m = _TMDB_TAG_ID_RE.search(rel_fn) or _TMDB_TAG_ID_RE.search(t_name)
        tag_tid = int(tag_m.group(1)) if tag_m else None

        clean_file_base = _TMDB_TAG_RE.sub("", posixpath.basename(rel_fn)).strip()
        clean_t_name = _TMDB_TAG_RE.sub("", t_name).strip()
        p_file = parse_torrent_title(clean_file_base)
        p_torrent = parse_torrent_title(clean_t_name)

        local_tid: int | None = None
        if self.tmdb_resolver is not None:
            cands = [clean_file_base, clean_t_name]
            if "/" in rel_fn:
                cands.append(_TMDB_TAG_RE.sub("", rel_fn.split("/", 1)[0]).strip())
            for cand in cands:
                if not cand:
                    continue
                res = self.tmdb_resolver.resolve_parsed(parse_torrent_title(cand), allow_api=False)
                if res.get("confident") and res.get("tmdb_id"):
                    local_tid = int(res["tmdb_id"])
                    break

        if tag_tid is not None and local_tid is not None and tag_tid != local_tid:
            return {
                "verified": False,
                "cloud_path": "",
                "cloud_size": 0,
                "expected_size": expected_size,
                "reason": f"标签 [tmdb={tag_tid}] 与片名识别 [tmdb={local_tid}] 不一致",
            }

        target_tid = local_tid or tag_tid
        if target_tid is None and t_hash:
            dl_rec = self.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                t_toks = self._title_tokens(clean_file_base) | self._title_tokens(clean_t_name)
                r_toks = self._title_tokens(str(dl_rec.get("raw_title") or "")) | self._title_tokens(str(dl_rec.get("title") or ""))
                if t_toks and r_toks and (t_toks & r_toks):
                    target_tid = int(dl_rec["tmdb_id"])
        if target_tid is None:
            if not (p_file.episodes or p_torrent.episodes):
                movie_res = self._verify_organized_movie_via_emby(
                    cd2,
                    rel_fn=rel_fn,
                    expected_size=expected_size,
                    t_name=t_name,
                    p_file=p_file,
                    p_torrent=p_torrent,
                    target_tid=None,
                    state=state,
                )
                if movie_res is not None:
                    return movie_res
            return None

        if not (p_file.episodes or p_torrent.episodes):
            movie_res = self._verify_organized_movie_via_emby(
                cd2,
                rel_fn=rel_fn,
                expected_size=expected_size,
                t_name=t_name,
                p_file=p_file,
                p_torrent=p_torrent,
                target_tid=target_tid,
                state=state,
            )
            if movie_res is not None:
                return movie_res

        raw_s = int(p_file.season or p_torrent.season or 1)
        raw_eps = p_file.episodes or p_torrent.episodes or []
        offset_rules: list[dict[str, Any]] = state["offset_rules"]
        mapped_pairs = [
            map_episode_with_offset_rules([p_file.main_title, clean_file_base, clean_t_name], raw_s, int(ep), offset_rules, tmdb_id=target_tid)
            for ep in raw_eps
        ]
        mapped_s = mapped_pairs[0][0] if mapped_pairs else raw_s
        mapped_eps = [ep for _, ep in mapped_pairs]

        series_row = state["emby_series_by_tmdb"].get(target_tid)
        if series_row is None and not state["live_emby_fetched"] and self.library_service is not None:
            state["live_emby_fetched"] = True
            try:
                emby_client = self.library_service.get_emby_client()
                if emby_client is not None:
                    for item in emby_client.list_series():
                        pid = (item.get("ProviderIds") or {}).get("Tmdb")
                        if pid and str(pid).isdigit() and item.get("Path"):
                            state["emby_series_by_tmdb"].setdefault(
                                int(pid),
                                {
                                    "emby_series_id": str(item.get("Id") or ""),
                                    "tmdb_id": int(pid),
                                    "path": str(item["Path"]),
                                },
                            )
                    series_row = state["emby_series_by_tmdb"].get(target_tid)
            except Exception as exc:
                logger.debug("按需查询 Emby 剧集目录失败: %s", exc)

        ep_map = state["emby_eps_by_tmdb"].setdefault(target_tid, {})
        emby_sid = str((series_row or {}).get("emby_series_id") or "")
        if (
            emby_sid
            and emby_sid not in state["live_ep_fetched_sids"]
            and self.library_service is not None
            and mapped_pairs
            and any((s_num, e_num) not in ep_map for s_num, e_num in mapped_pairs)
        ):
            state["live_ep_fetched_sids"].add(emby_sid)
            try:
                emby_client = self.library_service.get_emby_client()
                if emby_client is not None and hasattr(emby_client, "list_series_episodes"):
                    for lep in emby_client.list_series_episodes(emby_sid):
                        ek = (int(lep["season"]), int(lep["episode"]))
                        ep_map[ek] = lep
            except Exception as exc:
                logger.debug("按需查询 Emby 剧集集数路径失败 (%s): %s", emby_sid, exc)

        emby_dirs: list[str] = []
        seen_edirs: set[str] = set()
        exact_strm_paths: list[str] = []

        def _add_edir(d: str) -> None:
            nd = (d or "").replace("\\", "/").rstrip("/")
            if nd and nd not in seen_edirs:
                seen_edirs.add(nd)
                emby_dirs.append(nd)

        for s_num, e_num in mapped_pairs:
            ep_info = ep_map.get((s_num, e_num))
            if ep_info and ep_info.get("path"):
                sp = str(ep_info["path"]).replace("\\", "/")
                exact_strm_paths.append(sp)
                _add_edir(posixpath.dirname(sp))

        series_path = str((series_row or {}).get("path") or "").replace("\\", "/").rstrip("/")
        if series_path:
            _add_edir(f"{series_path}/Season {mapped_s:02d}")
            _add_edir(f"{series_path}/Season {mapped_s}")
            _add_edir(series_path)

        if not emby_dirs:
            return None

        roots_hint: list[str] = list(state.get("cloud_roots_hint") or [])
        disc = state["cloud_disc"]
        if disc is None and not roots_hint:
            try:
                disc = self._get_cached_cloud_disc(cd2)
            except Exception as exc:
                logger.debug("发现 CloudDrive2 整理目录失败: %s", exc)
                disc = {"cloud_roots": [], "cloud_dirs": []}
            state["cloud_disc"] = disc

        cloud_dirs = list((disc or {}).get("cloud_dirs") or [])
        cloud_roots = list(dict.fromkeys([*roots_hint, *list((disc or {}).get("cloud_roots") or [])]))
        if not cloud_dirs and not cloud_roots:
            return None

        file_ext = posixpath.splitext(rel_fn)[1].lower()

        # Zero-traversal fast path: FindFileByPath directly against Emby .strm stem + local video extension
        if hasattr(cd2, "find_file_by_path"):
            for sp in exact_strm_paths:
                edir = posixpath.dirname(sp)
                stem = posixpath.splitext(posixpath.basename(sp))[0]
                if not stem or not file_ext:
                    continue
                for cdir in align_emby_dir_to_cloud_dirs(edir, cloud_dirs, cloud_roots):
                    candidate_path = f"{cdir}/{stem}{file_ext}"
                    try:
                        hit = cd2.find_file_by_path(candidate_path)
                    except Exception:
                        hit = None
                    if hit and not hit.get("is_dir") and int(hit.get("size") or 0) == expected_size:
                        return {
                            "verified": True,
                            "cloud_path": candidate_path,
                            "cloud_size": expected_size,
                            "expected_size": expected_size,
                            "reason": "已秒传并整理入库",
                        }

        # Fallback: cached directory listing WITHOUT force_refresh
        dir_cache: dict[str, list[dict[str, Any]]] = state["dir_cache"]
        target_ep_set = set(mapped_eps)

        for edir in emby_dirs:
            for cdir in align_emby_dir_to_cloud_dirs(edir, cloud_dirs, cloud_roots):
                if cdir in dir_cache:
                    entries = dir_cache[cdir]
                else:
                    try:
                        entries = cd2.list_sub_files(cdir, force_refresh=False)
                    except Exception:
                        entries = []
                    dir_cache[cdir] = entries
                for entry in entries:
                    if entry.get("is_dir"):
                        continue
                    if int(entry.get("size") or 0) != expected_size:
                        continue
                    ename = str(entry.get("name") or "")
                    if file_ext and posixpath.splitext(ename)[1].lower() != file_ext:
                        continue
                    if target_ep_set:
                        e_eps = parse_torrent_title(ename).episodes
                        if e_eps and not (set(e_eps) & target_ep_set):
                            continue
                    return {
                        "verified": True,
                        "cloud_path": f"{cdir}/{ename}",
                        "cloud_size": expected_size,
                        "expected_size": expected_size,
                        "reason": "已秒传并整理入库",
                    }
        return None

    def _verify_organized_movie_via_emby(
        self,
        cd2: CloudDrive2Client,
        *,
        rel_fn: str,
        expected_size: int,
        t_name: str,
        p_file: Any,
        p_torrent: Any,
        target_tid: int | None,
        state: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Tier-2 verification for organized movies via Emby Movie search + CD2 exact byte-size check."""
        if self.library_service is None or (p_file.episodes or p_torrent.episodes):
            return None
        try:
            emby_client = self.library_service.get_emby_client()
        except Exception:
            emby_client = None
        if emby_client is None or not hasattr(emby_client, "search_movies"):
            return None

        movie_cache: dict[str, list[dict[str, Any]]] = state.setdefault("emby_movie_cache", {})
        title_cands: list[str] = []
        for raw_t in (
            p_file.title_cn,
            p_file.title_en,
            p_torrent.title_cn,
            p_torrent.title_en,
            p_file.main_title,
            p_torrent.main_title,
        ):
            t_str = str(raw_t or "").strip()
            if t_str and t_str not in title_cands:
                title_cands.append(t_str)
        want_norms = {nk for x in title_cands if (nk := norm_title(x))}
        want_year = p_file.year or p_torrent.year

        matched_paths: list[str] = []
        seen_paths: set[str] = set()

        def _collect(items: list[dict[str, Any]], *, single_query_hit: bool = False) -> None:
            for item in items:
                sp = str(item.get("Path") or "").replace("\\", "/")
                if not sp or sp in seen_paths:
                    continue
                pids = item.get("ProviderIds") or {}
                item_tid_raw = str(pids.get("Tmdb") or "").strip()
                if target_tid is not None and item_tid_raw.isdigit():
                    if int(item_tid_raw) != int(target_tid):
                        continue
                elif target_tid is None:
                    n_name = norm_title(str(item.get("Name") or ""))
                    n_orig = norm_title(str(item.get("OriginalTitle") or ""))
                    item_year = item.get("ProductionYear")
                    title_hit = (n_name in want_norms) or (n_orig in want_norms)
                    year_hit = (
                        want_year is not None
                        and item_year is not None
                        and int(item_year) == int(want_year)
                        and (
                            single_query_hit
                            or any(
                                (w in n_orig or n_orig in w)
                                for w in want_norms
                                if len(w) >= 3 and n_orig
                            )
                        )
                    )
                    if not (title_hit or year_hit):
                        continue
                seen_paths.add(sp)
                matched_paths.append(sp)

        if target_tid is not None:
            ckey = f"tmdb:{target_tid}"
            if ckey not in movie_cache:
                try:
                    movie_cache[ckey] = list(emby_client.search_movies(tmdb_id=target_tid) or [])
                except Exception as exc:
                    logger.debug("按 TMDB 查询 Emby 电影失败 (%s): %s", target_tid, exc)
                    movie_cache[ckey] = []
            _collect(movie_cache[ckey])

        if not matched_paths:
            for q in title_cands[:3]:
                ckey = f"q:{q.lower()}"
                if ckey not in movie_cache:
                    try:
                        movie_cache[ckey] = list(emby_client.search_movies(q) or [])
                    except Exception as exc:
                        logger.debug("按片名查询 Emby 电影失败 (%s): %s", q, exc)
                        movie_cache[ckey] = []
                res_items = movie_cache[ckey]
                _collect(res_items, single_query_hit=(len(res_items) == 1))
                if matched_paths:
                    break

        if not matched_paths:
            return None

        roots_hint: list[str] = list(state.get("cloud_roots_hint") or [])
        disc = state["cloud_disc"]
        if disc is None and not roots_hint:
            try:
                disc = self._get_cached_cloud_disc(cd2)
            except Exception as exc:
                logger.debug("发现 CloudDrive2 整理目录失败: %s", exc)
                disc = {"cloud_roots": [], "cloud_dirs": []}
            state["cloud_disc"] = disc

        cloud_dirs = list((disc or {}).get("cloud_dirs") or [])
        cloud_roots = list(dict.fromkeys([*roots_hint, *list((disc or {}).get("cloud_roots") or [])]))
        if not cloud_dirs and not cloud_roots:
            return None

        file_ext = posixpath.splitext(rel_fn)[1].lower()
        if hasattr(cd2, "find_file_by_path"):
            for sp in matched_paths:
                edir = posixpath.dirname(sp)
                stem = posixpath.splitext(posixpath.basename(sp))[0]
                if not stem or not file_ext:
                    continue
                for cdir in align_emby_dir_to_cloud_dirs(edir, cloud_dirs, cloud_roots):
                    candidate_path = f"{cdir}/{stem}{file_ext}"
                    try:
                        hit = cd2.find_file_by_path(candidate_path)
                    except Exception:
                        hit = None
                    if hit and not hit.get("is_dir") and int(hit.get("size") or 0) == expected_size:
                        return {
                            "verified": True,
                            "cloud_path": candidate_path,
                            "cloud_size": expected_size,
                            "expected_size": expected_size,
                            "reason": "已秒传并整理入库",
                        }

        dir_cache: dict[str, list[dict[str, Any]]] = state["dir_cache"]
        for sp in matched_paths:
            edir = posixpath.dirname(sp)
            for cdir in align_emby_dir_to_cloud_dirs(edir, cloud_dirs, cloud_roots):
                if cdir in dir_cache:
                    entries = dir_cache[cdir]
                else:
                    try:
                        entries = cd2.list_sub_files(cdir, force_refresh=False)
                    except Exception:
                        entries = []
                    dir_cache[cdir] = entries
                for entry in entries:
                    if entry.get("is_dir"):
                        continue
                    if int(entry.get("size") or 0) != expected_size:
                        continue
                    ename = str(entry.get("name") or "")
                    if file_ext and posixpath.splitext(ename)[1].lower() != file_ext:
                        continue
                    return {
                        "verified": True,
                        "cloud_path": f"{cdir}/{ename}",
                        "cloud_size": expected_size,
                        "expected_size": expected_size,
                        "reason": "已秒传并整理入库",
                    }
        return None

    @staticmethod
    def _low_rating_settings_view(cfg: dict[str, Any]) -> dict[str, Any]:
        raw_min = cfg.get("low_rating_min_score")
        min_score: float | None = None
        if raw_min is not None and str(raw_min).strip() != "":
            try:
                val = round(float(raw_min), 1)
                if val > 0:
                    min_score = val
            except (TypeError, ValueError):
                min_score = None
        return {
            "low_rating_enabled": bool(cfg.get("low_rating_enabled", True)),
            "media_library_dir": normalize_media_library_dir(str(cfg.get("media_library_dir") or "")),
            "low_rating_min_score": min_score,
            "low_rating_delete_qb": bool(cfg.get("low_rating_delete_qb", True)),
        }

    def resolve_media_cloud_path(
        self,
        tmdb_id: int,
        *,
        tmdb_kind: str = "tv",
        emby_path: str = "",
        emby_series_id: str = "",
        media_library_dir: str = "",
        allow_live_emby: bool = False,
        emby_by_tmdb: dict[int, dict[str, Any]] | None = None,
        cfg: dict[str, Any] | None = None,
    ) -> tuple[str, str, str]:
        """Map a show's Emby series path to its validated CloudDrive2 media directory path."""
        eff_cfg = cfg if cfg is not None else self.settings_repo.get("clouddrive2")
        norm_root = normalize_media_library_dir(media_library_dir or str(eff_cfg.get("media_library_dir") or ""))
        emby_sid = (emby_series_id or "").strip()
        resolved_emby = (emby_path or "").strip()

        if emby_by_tmdb is not None:
            row = emby_by_tmdb.get(int(tmdb_id))
            if row is not None:
                if not emby_sid:
                    emby_sid = str(row.get("emby_series_id") or "")
                if not resolved_emby:
                    resolved_emby = str(row.get("path") or "").strip()
        elif self.emby_repo is not None and (not resolved_emby or not emby_sid):
            for row in self.emby_repo.list_series():
                if row.get("tmdb_id") is not None and int(row["tmdb_id"]) == int(tmdb_id):
                    if not emby_sid:
                        emby_sid = str(row.get("emby_series_id") or "")
                    if not resolved_emby:
                        resolved_emby = str(row.get("path") or "").strip()
                    if resolved_emby and emby_sid:
                        break

        if not resolved_emby and allow_live_emby and self.library_service is not None:
            try:
                emby_client = self.library_service.get_emby_client()
                if emby_client is not None:
                    for item in emby_client.list_series():
                        pid = (item.get("ProviderIds") or {}).get("Tmdb")
                        if pid and str(pid).isdigit() and int(pid) == int(tmdb_id) and item.get("Path"):
                            emby_sid = str(item.get("Id") or "")
                            resolved_emby = str(item["Path"]).strip()
                            break
            except Exception as exc:
                logger.debug("实时查询 Emby 剧集路径失败 (tmdb=%s): %s", tmdb_id, exc)

        if not resolved_emby or not norm_root:
            return emby_sid, resolved_emby, ""

        norm_emby = "/" + resolved_emby.replace("\\", "/").strip("/")
        parts = [p for p in norm_emby.split("/") if p]
        if len(parts) < 2:
            return emby_sid, resolved_emby, ""

        root_base = posixpath.basename(norm_root).lower()
        low_parts = [p.lower() for p in parts]
        candidate = ""
        if root_base in low_parts:
            idx = low_parts.index(root_base)
            rel = parts[idx + 1 :]
            if len(rel) >= 2:
                candidate = norm_root + "/" + "/".join(rel)
        if not candidate:
            candidate = norm_root + "/" + "/".join(parts[-2:])

        ok, safe_or_err = is_safe_media_delete_path(
            candidate,
            norm_root,
            int(tmdb_id),
            expected_emby_basename=parts[-1],
        )
        return emby_sid, resolved_emby, (safe_or_err if ok else "")

    def _match_low_rating_torrent(
        self,
        t_name: str,
        dl_rec: dict[str, Any] | None,
        tid: int,
        tkind: str,
    ) -> tuple[bool, str]:
        """Strictly verify torrent identity by (tmdb_kind, tmdb_id); never override a conflicting record."""
        if dl_rec is not None and dl_rec.get("tmdb_id") is not None:
            rec_tid = int(dl_rec["tmdb_id"])
            rec_kind = str(dl_rec.get("tmdb_kind") or "tv")
            if rec_tid == tid and rec_kind == tkind:
                return True, "download_record"
            return False, "record_conflict"

        if not t_name:
            return False, "empty_name"

        parsed = parse_torrent_title(t_name)
        if parsed.media_type == "movie":
            parsed_kind = "movie"
        elif (
            parsed.media_type in ("tv", "anime", "donghua", "variety", "doc")
            or parsed.season is not None
            or bool(parsed.episodes)
            or bool(parsed.is_complete_pack)
        ):
            parsed_kind = "tv"
        else:
            parsed_kind = ""

        tag_m = _TMDB_TAG_ID_RE.search(t_name)
        if tag_m:
            if int(tag_m.group(1)) != tid:
                return False, "tag_id_mismatch"
            if parsed_kind and parsed_kind == tkind:
                return True, "tmdb_tag"
            return False, "tag_kind_uncertain"

        if self.tmdb_resolver is not None:
            res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=False)
            if (
                res.get("confident")
                and res.get("tmdb_id")
                and int(res["tmdb_id"]) == tid
                and str(res.get("tmdb_kind") or "tv") == tkind
                and (not parsed_kind or parsed_kind == tkind)
            ):
                return True, "resolver"
        return False, "unmatched"

    def delete_low_rating_media(
        self,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        *,
        delete_cloud: bool = True,
        delete_qb: bool | None = None,
        delete_qb_files: bool = True,
        skip_qb: bool = False,
        skip_cloud: bool = False,
        subs_repo: Any = None,
        pending_ident_repo: Any = None,
        catalog_repo: Any = None,
        cloud_path_override: str = "",
        emby_path_override: str = "",
    ) -> dict[str, Any]:
        """Drop subscription, optionally delete qB chase tasks, and move CD2 media dir to recycle bin."""
        tid = int(tmdb_id)
        tkind = str(tmdb_kind or "tv")
        cfg = self.settings_repo.get("clouddrive2")
        if delete_qb is None:
            eff_delete_qb = bool(cfg.get("low_rating_delete_qb", True)) if delete_cloud else False
        else:
            eff_delete_qb = bool(delete_qb)
        if skip_qb:
            eff_delete_qb = False
        eff_delete_cloud = bool(delete_cloud) and not skip_cloud
        norm_root = normalize_media_library_dir(str(cfg.get("media_library_dir") or ""))

        # 1. Mark subscription ignored so hotlist/auto-sub will never re-enroll it
        if subs_repo is not None:
            existing_sub = subs_repo.get(tid, tkind)
            if existing_sub is not None:
                subs_repo.set_status(tid, tkind, "ignored")
            else:
                cat_row = catalog_repo.get(tid, tkind) if catalog_repo is not None else None
                subs_repo.upsert(
                    {
                        "tmdb_id": tid,
                        "tmdb_kind": tkind,
                        "category": (cat_row or {}).get("category", "tv"),
                        "title": (cat_row or {}).get("title", f"TMDB {tid}"),
                        "poster_path": (cat_row or {}).get("poster_path", ""),
                        "status": "ignored",
                        "source": "manual",
                    }
                )

        errors: list[str] = []
        qb_deleted = 0
        qb_skipped = 0
        qb_errors: list[str] = []
        qb_status = "skipped"

        # 2. Delete active/seeding chase torrents in qBittorrent for this show
        if eff_delete_qb:
            chase_targets = list_chase_targets(self.settings_repo)
            for client_cfg in self.qb_repo.list_clients(enabled_only=True):
                cname = client_cfg["name"]
                try:
                    torrents = self.qb_pool.list_torrents(client_cfg)
                except Exception as exc:
                    qb_errors.append(f"{cname}: {exc}")
                    continue
                for t in torrents:
                    if chase_targets and not is_torrent_in_chase_scope(chase_targets, cname, t):
                        continue
                    t_hash = str(getattr(t, "hash", "") or "")
                    t_name = str(getattr(t, "name", "") or "")
                    if not t_hash:
                        continue
                    dl_rec = self.downloads_repo.find_by_hash(t_hash)
                    matched, reason = self._match_low_rating_torrent(t_name, dl_rec, tid, tkind)
                    if not matched:
                        if reason in ("record_conflict", "tag_kind_uncertain"):
                            qb_skipped += 1
                        continue
                    try:
                        self.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=bool(delete_qb_files))
                        self.qb_repo.delete_seeding_state(f"{cname}:{t_hash}")
                        if dl_rec is not None:
                            self.downloads_repo.update(
                                int(dl_rec["id"]),
                                {"status": "completed", "cleanup_status": "cleaned"},
                            )
                        if pending_ident_repo is not None:
                            pending_ident_repo.dismiss_by_hash(t_hash)
                        qb_deleted += 1
                    except Exception as exc:
                        qb_errors.append(f"{cname}/{t_name[:40]}: {exc}")
            errors.extend(qb_errors)
            qb_status = "failed" if qb_errors else "done"

        # 3. Delete cloud media directory via CloudDrive2 (recycle bin only)
        cloud_status = "skipped"
        cloud_error = ""
        final_cloud_path = ""
        if eff_delete_cloud:
            emby_sid, emby_path, resolved_cloud = self.resolve_media_cloud_path(
                tid,
                tmdb_kind=tkind,
                emby_path=emby_path_override,
                media_library_dir=norm_root,
                allow_live_emby=True,
            )
            candidate_cloud = resolved_cloud or (cloud_path_override or "").strip()
            final_cloud_path = candidate_cloud
            if not norm_root:
                cloud_status = "skipped_no_dir"
                cloud_error = "请先在网盘清理中配置媒体库目录"
                errors.append(cloud_error)
            elif not candidate_cloud:
                cloud_status = "skipped_not_found"
            else:
                exp_base = posixpath.basename(emby_path.replace("\\", "/").rstrip("/")) if emby_path else ""
                ok_safe, safe_or_reason = is_safe_media_delete_path(
                    candidate_cloud,
                    norm_root,
                    tid,
                    expected_emby_basename=exp_base,
                )
                if not ok_safe:
                    cloud_status = "blocked"
                    cloud_error = safe_or_reason
                    errors.append(cloud_error)
                else:
                    final_cloud_path = safe_or_reason
                    cd2 = self.get_client()
                    if cd2 is None:
                        cloud_status = "error"
                        cloud_error = "CloudDrive2 未配置地址或 Token"
                        errors.append(cloud_error)
                    else:
                        try:
                            hit = cd2.find_file_by_path(safe_or_reason)
                        except Exception as exc:
                            hit = None
                            cloud_status = "error"
                            cloud_error = f"查询网盘目录失败: {exc}"
                            errors.append(cloud_error)
                        if not cloud_error:
                            if hit is None:
                                cloud_status = "already_absent"
                            elif not hit.get("is_dir"):
                                cloud_status = "blocked"
                                cloud_error = "目标路径不是目录，拒绝删除"
                                errors.append(cloud_error)
                            else:
                                try:
                                    del_ok, del_msg = cd2.delete_file(safe_or_reason)
                                except Exception as exc:
                                    del_ok, del_msg = False, f"CD2 删除失败: {exc}"
                                if del_ok:
                                    cloud_status = "already_absent" if "不存在" in str(del_msg or "") else "deleted"
                                    if emby_sid and self.emby_repo is not None:
                                        self.emby_repo.delete_series(emby_sid)
                                else:
                                    cloud_status = "error"
                                    cloud_error = str(del_msg or "CD2 删除失败")
                                    errors.append(cloud_error)

        return {
            "ok": not bool(errors),
            "tmdb_id": tid,
            "tmdb_kind": tkind,
            "subscription_ignored": True,
            "qb_status": qb_status,
            "qb_deleted": qb_deleted,
            "qb_skipped": qb_skipped,
            "qb_errors": qb_errors,
            "cloud_status": cloud_status,
            "cloud_path": final_cloud_path,
            "cloud_error": cloud_error,
            "errors": errors,
        }

    def check_and_cleanup(self, *, execute: bool = True, respect_cooldown: bool = False) -> dict[str, Any]:
        with self._lock:
            return self._check_and_cleanup_locked(execute=execute, respect_cooldown=respect_cooldown)

    def _check_and_cleanup_locked(self, *, execute: bool = True, respect_cooldown: bool = False) -> dict[str, Any]:
        cfg = self.settings_repo.get("clouddrive2")
        mode_cfg = self.settings_repo.get("mode")
        dry_run = (not execute) or bool(mode_cfg.get("cd2_cleanup_dry_run", True))

        raw_targets = list(cfg.get("cleanup_targets") or [])
        cleanup_targets: list[dict[str, str]] = []
        seen_t: set[tuple[str, str]] = set()
        for t in raw_targets:
            if not isinstance(t, dict):
                continue
            cn = str(t.get("client_name") or "").strip()
            cat = str(t.get("category") or "").strip()
            if not cn or not cat:
                continue
            key = (cn, cat.lower())
            if key not in seen_t:
                seen_t.add(key)
                cleanup_targets.append({"client_name": cn, "category": cat})

        lr_view = self._low_rating_settings_view(cfg)

        if not cfg.get("enabled"):
            return {
                "enabled": False,
                "dry_run": dry_run,
                "cleanup_targets": cleanup_targets,
                **lr_view,
                "checked": 0,
                "verified": 0,
                "deleted": 0,
                "items": [],
            }

        if not cleanup_targets:
            return {
                "enabled": True,
                "dry_run": dry_run,
                "cleanup_targets": [],
                **lr_view,
                "message": "未选择清理目标",
                "checked": 0,
                "verified": 0,
                "deleted": 0,
                "items": [],
            }

        cd2 = self.get_client()
        if cd2 is None:
            return {
                "enabled": True,
                "dry_run": dry_run,
                "cleanup_targets": cleanup_targets,
                **lr_view,
                "error": "CloudDrive2 未配置地址或 Token",
                "checked": 0,
                "verified": 0,
                "deleted": 0,
                "items": [],
            }

        mappings = list(cfg.get("path_mappings") or [])
        backup_err = ""
        if hasattr(cd2, "list_backups"):
            try:
                try:
                    raw_backups = cd2.list_backups(raise_on_error=True)
                except TypeError:
                    raw_backups = cd2.list_backups()
                mappings.extend(_align_backup_mappings(raw_backups))
            except Exception as exc:
                backup_err = str(exc)
                logger.debug("读取 CloudDrive2 备份规则失败: %s", exc)

        auto_cloud_dirs: list[str] = []
        cloud_disc: dict[str, Any] | None = None
        if not mappings:
            if backup_err:
                self.last_error = f"读取 CD2 备份规则失败: {backup_err}"
                return {
                    "enabled": True,
                    "dry_run": dry_run,
                    "cleanup_targets": cleanup_targets,
                    **lr_view,
                    "error": self.last_error,
                    "checked": 0,
                    "verified": 0,
                    "deleted": 0,
                    "items": [],
                }
            try:
                cloud_disc = self._get_cached_cloud_disc(cd2)
                roots = set(cloud_disc.get("cloud_roots") or [])
                all_dirs = list(cloud_disc.get("cloud_dirs") or [])
                sub_dirs = [d for d in all_dirs if d not in roots]
                auto_cloud_dirs = sub_dirs or all_dirs
            except Exception as exc:
                logger.debug("自动扫描 CloudDrive2 网盘目录失败: %s", exc)

        cloud_roots_hint = sorted(
            {
                "/" + [seg for seg in (m.get("cloud_prefix") or "").replace("\\", "/").split("/") if seg][0]
                for m in mappings
                if (m.get("cloud_prefix") or "").strip("/")
            }
        )
        active_uploads: list[str] = []
        if hasattr(cd2, "list_upload_tasks"):
            try:
                try:
                    raw_uploads = cd2.list_upload_tasks(raise_on_error=True)
                except TypeError:
                    raw_uploads = cd2.list_upload_tasks()
                active_uploads = [u.lower() for u in raw_uploads]
            except Exception as exc:
                self.last_error = f"读取 CD2 上传队列失败: {exc}"
                return {
                    "enabled": True,
                    "dry_run": dry_run,
                    "cleanup_targets": cleanup_targets,
                    **lr_view,
                    "checked": 0,
                    "verified": 0,
                    "deleted": 0,
                    "items": [],
                    "error": self.last_error,
                }

        require_stopped = bool(cfg.get("require_seeding_stopped", True))
        raw_wait = cfg.get("min_completed_minutes")
        min_wait_sec = float(raw_wait if raw_wait is not None else 1) * 60.0
        delete_files = bool(cfg.get("delete_files", True))

        now_ts = time.time()
        now_mono = time.monotonic()
        clients = self.qb_repo.list_clients(enabled_only=True)
        dir_cache: dict[str, list[dict[str, Any]]] = {}

        emby_series_by_tmdb: dict[int, dict[str, Any]] = {}
        emby_eps_by_tmdb: dict[int, dict[tuple[int, int], dict[str, Any]]] = {}
        if self.emby_repo is not None:
            for sr in self.emby_repo.list_series():
                if sr.get("tmdb_id") is not None:
                    emby_series_by_tmdb.setdefault(int(sr["tmdb_id"]), sr)
            _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        total_emby_eps = sum(len(v) for v in emby_eps_by_tmdb.values())
        offset_rules = self.renamer_repo.list_rules(enabled_only=True) if self.renamer_repo is not None else []
        tier2_state: dict[str, Any] = {
            "emby_series_by_tmdb": emby_series_by_tmdb,
            "emby_eps_by_tmdb": emby_eps_by_tmdb,
            "emby_movie_cache": {},
            "offset_rules": offset_rules,
            "cloud_disc": cloud_disc,
            "cloud_roots_hint": cloud_roots_hint,
            "dir_cache": dir_cache,
            "live_emby_fetched": False,
            "live_ep_fetched_sids": set(),
        }

        checked = 0
        verified = 0
        deleted = 0
        items: list[dict[str, Any]] = []

        allowed_clients = {t["client_name"] for t in cleanup_targets}
        allowed_pairs = {(t["client_name"], t["category"].lower()) for t in cleanup_targets}

        for client_cfg in clients:
            cname = client_cfg["name"]
            if cname not in allowed_clients:
                continue
            rules = {r["category"].lower(): r for r in self.qb_repo.list_rules(client_name=cname, enabled_only=True)}
            try:
                torrents = self.qb_pool.list_torrents(client_cfg)
            except Exception as exc:
                logger.warning("CD2 清理读取 %s 失败: %s", cname, exc)
                continue

            for t in torrents:
                if float(getattr(t, "progress", 0.0) or 0.0) < 1.0:
                    continue
                save_path = (getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
                raw_cat = (getattr(t, "category", "") or "").strip()
                cat = raw_cat.lower()
                if (cname, cat) not in allowed_pairs:
                    continue
                rule = rules.get(cat)
                t_hash = str(getattr(t, "hash", "") or "")
                t_name = str(getattr(t, "name", "") or "")
                t_state = str(getattr(t, "state", "") or "")
                comp_on = int(getattr(t, "completion_on", 0) or 0)

                if t_state in ("moving", "checkingUP", "checkingDL", "allocating"):
                    items.append(
                        {
                            "client_name": cname,
                            "category": raw_cat,
                            "hash": t_hash,
                            "name": t_name,
                            "save_path": save_path,
                            "status": "moving",
                            "detail": f"移动/校验中 ({t_state})",
                            "file_count": 0,
                        }
                    )
                    continue

                if rule and float(rule.get("move_after_hours") or 0) > 0:
                    move_target = (rule.get("move_target_dir") or "").replace("\\", "/").rstrip("/")
                    if move_target and save_path.lower() != move_target.lower():
                        items.append(
                            {
                                "client_name": cname,
                                "category": raw_cat,
                                "hash": t_hash,
                                "name": t_name,
                                "save_path": save_path,
                                "status": "waiting_move",
                                "detail": f"等待移入 {move_target}",
                                "file_count": 0,
                            }
                        )
                        continue

                has_mapping_match = any(
                    save_path == (m.get("local_prefix") or "").replace("\\", "/").rstrip("/")
                    or save_path.startswith((m.get("local_prefix") or "").replace("\\", "/").rstrip("/") + "/")
                    for m in mappings
                    if m.get("local_prefix") and m.get("cloud_prefix")
                )
                if mappings and not has_mapping_match and not auto_cloud_dirs:
                    continue
                if not mappings and not auto_cloud_dirs:
                    continue

                checked += 1

                if require_stopped:
                    if t_state not in ("stoppedUP", "pausedUP"):
                        items.append(
                            {
                                "client_name": cname,
                                "category": raw_cat,
                                "hash": t_hash,
                                "name": t_name,
                                "save_path": save_path,
                                "status": "seeding",
                                "detail": f"做种中 ({t_state})",
                                "file_count": 0,
                            }
                        )
                        continue

                if comp_on > 0 and (now_ts - comp_on) < min_wait_sec:
                    items.append(
                        {
                            "client_name": cname,
                            "category": raw_cat,
                            "hash": t_hash,
                            "name": t_name,
                            "save_path": save_path,
                            "status": "cooling",
                            "detail": "刚完成，等待冷却",
                            "file_count": 0,
                        }
                    )
                    continue

                try:
                    raw_files = self.qb_pool.list_torrent_files(client_cfg, t_hash)
                except Exception as exc:
                    items.append(
                        {
                            "client_name": cname,
                            "category": raw_cat,
                            "hash": t_hash,
                            "name": t_name,
                            "save_path": save_path,
                            "status": "error",
                            "detail": f"读取种子文件失败: {exc}",
                            "file_count": 0,
                        }
                    )
                    continue

                target_files = self._select_target_files(raw_files)
                if not target_files:
                    continue

                if active_uploads and any(
                    posixpath.basename(rel_fn).lower() in up or rel_fn.lower() in up
                    for rel_fn, _ in target_files
                    for up in active_uploads
                ):
                    items.append(
                        {
                            "client_name": cname,
                            "category": raw_cat,
                            "hash": t_hash,
                            "name": t_name,
                            "save_path": save_path,
                            "status": "uploading",
                            "detail": "CD2 上传中",
                            "file_count": len(target_files),
                        }
                    )
                    continue

                if respect_cooldown and t_hash in self._probe_cache:
                    cached_ts, cached_marker, cached_detail, miss_cnt = self._probe_cache[t_hash]
                    if (now_mono - cached_ts) < self._cooldown_for_miss(miss_cnt) and cached_marker == total_emby_eps:
                        items.append(
                            {
                                "client_name": cname,
                                "category": raw_cat,
                                "hash": t_hash,
                                "name": t_name,
                                "save_path": save_path,
                                "status": "not_uploaded",
                                "detail": cached_detail,
                                "file_count": len(target_files),
                            }
                        )
                        continue

                all_ok = True
                fail_detail = ""
                preferred_dir = ""
                for rel_fn, sz in target_files:
                    if has_mapping_match:
                        cloud_path = map_local_to_cloud(save_path, rel_fn, mappings)
                        if not cloud_path:
                            all_ok = False
                            fail_detail = f"无路径映射: {rel_fn}"
                            break
                        try:
                            res = cd2.verify_file_uploaded(cloud_path, sz, dir_cache=dir_cache)
                        except Exception as exc:
                            all_ok = False
                            fail_detail = f"CD2 查询失败: {exc}"
                            break
                    else:
                        ordered_dirs = (
                            [preferred_dir, *[d for d in auto_cloud_dirs if d != preferred_dir]]
                            if preferred_dir
                            else auto_cloud_dirs
                        )
                        try:
                            res = cd2.find_uploaded_in_dirs(
                                rel_fn,
                                sz,
                                ordered_dirs,
                                save_path=save_path,
                                dir_cache=dir_cache,
                            )
                        except Exception as exc:
                            all_ok = False
                            fail_detail = f"CD2 查询失败: {exc}"
                            break
                        if res.get("matched_cloud_dir"):
                            preferred_dir = str(res["matched_cloud_dir"])
                    if not res.get("verified"):
                        tier2_res = self._verify_organized_via_emby(
                            cd2,
                            rel_fn=rel_fn,
                            expected_size=sz,
                            t_name=t_name,
                            t_hash=t_hash,
                            state=tier2_state,
                        )
                        if tier2_res is not None:
                            res = tier2_res
                    if not res["verified"]:
                        all_ok = False
                        fail_detail = f"{posixpath.basename(rel_fn)}: {res['reason']}"
                        break

                if all_ok:
                    self._probe_cache.pop(t_hash, None)
                    verified += 1
                    if not dry_run:
                        try:
                            self.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=delete_files)
                            self.qb_repo.delete_seeding_state(f"{cname}:{t_hash}")
                            dl_rec = self.downloads_repo.find_by_hash(t_hash)
                            if dl_rec:
                                self.downloads_repo.update(
                                    int(dl_rec["id"]),
                                    {"status": "completed", "cleanup_status": "cleaned"},
                                )
                            deleted += 1
                            st, det = "deleted", f"已删种删文件 ({len(target_files)} 文件)"
                        except Exception as exc:
                            st, det = "error", f"删除失败: {exc}"
                    else:
                        st, det = "verified_dry_run", f"已秒传 ({len(target_files)} 文件)"
                else:
                    if respect_cooldown and not fail_detail.startswith("CD2 查询失败"):
                        prev = self._probe_cache.get(t_hash)
                        prev_misses = prev[3] if (prev and prev[1] == total_emby_eps) else 0
                        self._probe_cache[t_hash] = (now_mono, total_emby_eps, fail_detail, prev_misses + 1)
                    st, det = "not_uploaded", fail_detail

                items.append(
                    {
                        "client_name": cname,
                        "category": raw_cat,
                        "hash": t_hash,
                        "name": t_name,
                        "save_path": save_path,
                        "status": st,
                        "detail": det,
                        "file_count": len(target_files),
                    }
                )

        item_errors = [
            f"{it.get('name', '')[:40]}: {it.get('detail') or '删除失败'}"
            for it in items
            if it.get("status") == "error"
        ]
        self.last_error = "; ".join(item_errors)[:240] if item_errors else ""
        return {
            "enabled": True,
            "dry_run": dry_run,
            "cleanup_targets": cleanup_targets,
            **lr_view,
            "checked": checked,
            "verified": verified,
            "deleted": deleted,
            "failed": len(item_errors),
            "errors": item_errors,
            "items": items,
        }

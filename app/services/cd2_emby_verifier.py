"""CloudDrive2 path safety rules, local->cloud mapping, and Emby-based organized file verification."""

from __future__ import annotations

import logging
import posixpath
import re
from typing import Any

from app.clients.clouddrive2 import CloudDrive2Client
from app.domain.episode_mapping import map_episode_with_offset_rules
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title

logger = logging.getLogger(__name__)
TMDB_TAG_ID_RE = re.compile(r"(?:\[tmdb=|\{tmdb-|\[tmdbid=|tmdb[=-])(\d+)", re.IGNORECASE)
TMDB_TAG_RE = re.compile(r"[-.\s]*(?:\[tmdb=\d+\]|\{tmdb-\d+\}|\[tmdbid=\d+\])", re.IGNORECASE)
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
    if len([p for p in norm_root.split("/") if p]) < 2:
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
    tag_m = TMDB_TAG_ID_RE.search(base)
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


def align_backup_mappings(backups: list[dict[str, Any]]) -> list[dict[str, str]]:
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
            _add(("/downloads/" + src[idx + len(marker) :].lstrip("/")).rstrip("/"), dst)
        for prefix in ("/media/", "/mnt/", "/8t/", "/data/"):
            if src_low.startswith(prefix):
                sub = src[len(prefix) :].lstrip("/")
                if sub:
                    _add(f"/downloads/{sub}".rstrip("/"), dst)
                    if prefix == "/8t/":
                        for pfx in ("/8t/", "/8T/", "/mnt/8t/"):
                            _add(f"{pfx}{sub}".rstrip("/"), dst)
                    elif prefix == "/mnt/" and src_low.startswith("/mnt/8t/"):
                        sub_8t = src[len("/mnt/8t/") :].lstrip("/")
                        if sub_8t:
                            for pfx in ("/8t/", "/8T/", "/downloads/"):
                                _add(f"{pfx}{sub_8t}".rstrip("/"), dst)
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

    tmdb_seg_idx = next((i for i, p in enumerate(parts) if TMDB_TAG_ID_RE.search(p)), None)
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


def _ensure_cloud_dirs_and_roots(service: Any, cd2: CloudDrive2Client, state: dict[str, Any]) -> tuple[list[str], list[str]]:
    roots_hint: list[str] = list(state.get("cloud_roots_hint") or [])
    disc = state["cloud_disc"]
    if disc is None and not roots_hint:
        try:
            disc = service._get_cached_cloud_disc(cd2)
        except Exception as exc:
            logger.debug("发现 CloudDrive2 整理目录失败: %s", exc)
            disc = {"cloud_roots": [], "cloud_dirs": []}
        state["cloud_disc"] = disc
    cloud_dirs = list((disc or {}).get("cloud_dirs") or [])
    cloud_roots = list(dict.fromkeys([*roots_hint, *list((disc or {}).get("cloud_roots") or [])]))
    return cloud_dirs, cloud_roots


def _probe_cloud_paths(
    cd2: CloudDrive2Client,
    *,
    exact_strm_paths: list[str],
    emby_dirs: list[str],
    cloud_dirs: list[str],
    cloud_roots: list[str],
    file_ext: str,
    expected_size: int,
    dir_cache: dict[str, list[dict[str, Any]]],
    target_ep_set: set[int] | None = None,
) -> dict[str, Any] | None:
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
                if entry.get("is_dir") or int(entry.get("size") or 0) != expected_size:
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


def verify_organized_movie_via_emby(
    service: Any,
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
    if service.library_service is None or (p_file.episodes or p_torrent.episodes):
        return None
    try:
        emby_client = service.library_service.get_emby_client()
    except Exception:
        emby_client = None
    if emby_client is None or not hasattr(emby_client, "search_movies"):
        return None

    movie_cache: dict[str, list[dict[str, Any]]] = state.setdefault("emby_movie_cache", {})
    title_cands: list[str] = []
    for raw_t in (
        p_file.title_cn, p_file.title_en, p_torrent.title_cn, p_torrent.title_en, p_file.main_title, p_torrent.main_title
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
            item_tid_raw = str((item.get("ProviderIds") or {}).get("Tmdb") or "").strip()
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
                    and (single_query_hit or any((w in n_orig or n_orig in w) for w in want_norms if len(w) >= 3 and n_orig))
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
    cloud_dirs, cloud_roots = _ensure_cloud_dirs_and_roots(service, cd2, state)
    if not cloud_dirs and not cloud_roots:
        return None
    return _probe_cloud_paths(
        cd2,
        exact_strm_paths=matched_paths,
        emby_dirs=[posixpath.dirname(sp) for sp in matched_paths],
        cloud_dirs=cloud_dirs,
        cloud_roots=cloud_roots,
        file_ext=posixpath.splitext(rel_fn)[1].lower(),
        expected_size=expected_size,
        dir_cache=state["dir_cache"],
    )


def verify_organized_via_emby(
    service: Any,
    cd2: CloudDrive2Client,
    *,
    rel_fn: str,
    expected_size: int,
    t_name: str,
    t_hash: str,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    """Tier-2 verification: locate organized cloud file via Emby .strm path and exact FindFileByPath byte check."""
    if service.emby_repo is None and service.library_service is None:
        return None

    tag_m = TMDB_TAG_ID_RE.search(rel_fn) or TMDB_TAG_ID_RE.search(t_name)
    tag_tid = int(tag_m.group(1)) if tag_m else None
    clean_file_base = TMDB_TAG_RE.sub("", posixpath.basename(rel_fn)).strip()
    clean_t_name = TMDB_TAG_RE.sub("", t_name).strip()
    p_file = parse_torrent_title(clean_file_base)
    p_torrent = parse_torrent_title(clean_t_name)

    local_tid: int | None = None
    if service.tmdb_resolver is not None:
        cands = [clean_file_base, clean_t_name]
        if "/" in rel_fn:
            cands.append(TMDB_TAG_RE.sub("", rel_fn.split("/", 1)[0]).strip())
        for cand in cands:
            if not cand:
                continue
            res = service.tmdb_resolver.resolve_parsed(parse_torrent_title(cand), allow_api=False)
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
        dl_rec = service.downloads_repo.find_by_hash(t_hash)
        if dl_rec and dl_rec.get("tmdb_id"):
            t_toks = service._title_tokens(clean_file_base) | service._title_tokens(clean_t_name)
            r_toks = service._title_tokens(str(dl_rec.get("raw_title") or "")) | service._title_tokens(str(dl_rec.get("title") or ""))
            if t_toks and r_toks and (t_toks & r_toks):
                target_tid = int(dl_rec["tmdb_id"])
    if not (p_file.episodes or p_torrent.episodes):
        movie_res = verify_organized_movie_via_emby(
            service, cd2, rel_fn=rel_fn, expected_size=expected_size, t_name=t_name,
            p_file=p_file, p_torrent=p_torrent, target_tid=target_tid, state=state,
        )
        if movie_res is not None or target_tid is None:
            return movie_res
    if target_tid is None:
        return None

    raw_s = int(p_file.season or p_torrent.season or 1)
    raw_eps = p_file.episodes or p_torrent.episodes or []
    mapped_pairs = [
        map_episode_with_offset_rules([p_file.main_title, clean_file_base, clean_t_name], raw_s, int(ep), state["offset_rules"], tmdb_id=target_tid)
        for ep in raw_eps
    ]
    mapped_s = mapped_pairs[0][0] if mapped_pairs else raw_s
    mapped_eps = [ep for _, ep in mapped_pairs]

    series_row = state["emby_series_by_tmdb"].get(target_tid)
    if series_row is None and not state["live_emby_fetched"] and service.library_service is not None:
        state["live_emby_fetched"] = True
        try:
            emby_client = service.library_service.get_emby_client()
            if emby_client is not None:
                for item in emby_client.list_series():
                    pid = (item.get("ProviderIds") or {}).get("Tmdb")
                    if pid and str(pid).isdigit() and item.get("Path"):
                        state["emby_series_by_tmdb"].setdefault(
                            int(pid), {"emby_series_id": str(item.get("Id") or ""), "tmdb_id": int(pid), "path": str(item["Path"])}
                        )
                series_row = state["emby_series_by_tmdb"].get(target_tid)
        except Exception as exc:
            logger.debug("按需查询 Emby 剧集目录失败: %s", exc)

    ep_map = state["emby_eps_by_tmdb"].setdefault(target_tid, {})
    emby_sid = str((series_row or {}).get("emby_series_id") or "")
    if (
        emby_sid
        and emby_sid not in state["live_ep_fetched_sids"]
        and service.library_service is not None
        and mapped_pairs
        and any((s_num, e_num) not in ep_map for s_num, e_num in mapped_pairs)
    ):
        state["live_ep_fetched_sids"].add(emby_sid)
        try:
            emby_client = service.library_service.get_emby_client()
            if emby_client is not None and hasattr(emby_client, "list_series_episodes"):
                for lep in emby_client.list_series_episodes(emby_sid):
                    ep_map[(int(lep["season"]), int(lep["episode"]))] = lep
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
    cloud_dirs, cloud_roots = _ensure_cloud_dirs_and_roots(service, cd2, state)
    if not cloud_dirs and not cloud_roots:
        return None
    return _probe_cloud_paths(
        cd2,
        exact_strm_paths=exact_strm_paths,
        emby_dirs=emby_dirs,
        cloud_dirs=cloud_dirs,
        cloud_roots=cloud_roots,
        file_ext=posixpath.splitext(rel_fn)[1].lower(),
        expected_size=expected_size,
        dir_cache=state["dir_cache"],
        target_ep_set=set(mapped_eps),
    )

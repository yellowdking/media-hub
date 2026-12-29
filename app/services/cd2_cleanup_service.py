"""Verify torrent files have uploaded to CloudDrive2 cloud drive before deleting QB task & files."""

from __future__ import annotations

import logging
import posixpath
import threading
import time
from typing import Any

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.qbittorrent import QbClientPool
from app.db.repos import DownloadsRepo, EmbyRepo, QbRepo, RenamerRepo, SettingsRepo
from app.domain.models import norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import VIDEO_EXTS
from app.domain.target_scope import is_torrent_in_chase_scope, list_chase_targets
from app.services.cd2_emby_verifier import (
    TMDB_TAG_ID_RE,
    TMDB_TAG_RE,
    align_backup_mappings,
    is_safe_media_delete_path,
    map_local_to_cloud,
    normalize_media_library_dir,
    verify_organized_via_emby,
)

logger = logging.getLogger(__name__)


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
        clean = TMDB_TAG_RE.sub("", text or "").strip()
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
                emby_sid = emby_sid or str(row.get("emby_series_id") or "")
                resolved_emby = resolved_emby or str(row.get("path") or "").strip()
        elif self.emby_repo is not None and (not resolved_emby or not emby_sid):
            for row in self.emby_repo.list_series():
                if row.get("tmdb_id") is not None and int(row["tmdb_id"]) == int(tmdb_id):
                    emby_sid = emby_sid or str(row.get("emby_series_id") or "")
                    resolved_emby = resolved_emby or str(row.get("path") or "").strip()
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

        ok, safe_or_err = is_safe_media_delete_path(candidate, norm_root, int(tmdb_id), expected_emby_basename=parts[-1])
        return emby_sid, resolved_emby, (safe_or_err if ok else "")

    def _match_low_rating_torrent(
        self, t_name: str, dl_rec: dict[str, Any] | None, tid: int, tkind: str
    ) -> tuple[bool, str]:
        if dl_rec is not None and dl_rec.get("tmdb_id") is not None:
            if int(dl_rec["tmdb_id"]) == tid and str(dl_rec.get("tmdb_kind") or "tv") == tkind:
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

        tag_m = TMDB_TAG_ID_RE.search(t_name)
        if tag_m:
            if int(tag_m.group(1)) != tid:
                return False, "tag_id_mismatch"
            return (True, "tmdb_tag") if (parsed_kind and parsed_kind == tkind) else (False, "tag_kind_uncertain")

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

    def _delete_low_rating_qb_torrents(self, tid: int, tkind: str, pending_ident_repo: Any) -> tuple[int, list[str]]:
        qb_deleted = 0
        qb_errors: list[str] = []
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
                matched, _ = self._match_low_rating_torrent(t_name, dl_rec, tid, tkind)
                if not matched:
                    continue
                try:
                    self.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=True)
                    self.qb_repo.delete_seeding_state(f"{cname}:{t_hash}")
                    if dl_rec is not None:
                        self.downloads_repo.update(int(dl_rec["id"]), {"status": "completed", "cleanup_status": "cleaned"})
                    if pending_ident_repo is not None:
                        pending_ident_repo.dismiss_by_hash(t_hash)
                    qb_deleted += 1
                except Exception as exc:
                    qb_errors.append(f"{cname}/{t_name[:40]}: {exc}")
        return qb_deleted, qb_errors

    def _delete_low_rating_cloud_dir(
        self, tid: int, tkind: str, norm_root: str, emby_path_override: str, cloud_path_override: str
    ) -> tuple[str, str, str]:
        emby_sid, emby_path, resolved_cloud = self.resolve_media_cloud_path(
            tid, tmdb_kind=tkind, emby_path=emby_path_override, media_library_dir=norm_root, allow_live_emby=True
        )
        candidate_cloud = resolved_cloud or (cloud_path_override or "").strip()
        if not norm_root:
            return "skipped_no_dir", candidate_cloud, "请先在网盘清理中配置媒体库目录"
        if not candidate_cloud:
            return "skipped_not_found", "", ""

        exp_base = posixpath.basename(emby_path.replace("\\", "/").rstrip("/")) if emby_path else ""
        ok_safe, safe_or_reason = is_safe_media_delete_path(candidate_cloud, norm_root, tid, expected_emby_basename=exp_base)
        if not ok_safe:
            return "blocked", candidate_cloud, safe_or_reason
        cd2 = self.get_client()
        if cd2 is None:
            return "error", safe_or_reason, "CloudDrive2 未配置地址或 Token"
        try:
            hit = cd2.find_file_by_path(safe_or_reason)
        except Exception as exc:
            return "error", safe_or_reason, f"查询网盘目录失败: {exc}"
        if hit is None:
            return "already_absent", safe_or_reason, ""
        if not hit.get("is_dir"):
            return "blocked", safe_or_reason, "目标路径不是目录，拒绝删除"
        try:
            del_ok, del_msg = cd2.delete_file(safe_or_reason)
        except Exception as exc:
            return "error", safe_or_reason, f"CD2 删除失败: {exc}"
        if del_ok:
            if emby_sid and self.emby_repo is not None:
                self.emby_repo.delete_series(emby_sid)
            return ("already_absent" if "不存在" in str(del_msg or "") else "deleted"), safe_or_reason, ""
        return "error", safe_or_reason, str(del_msg or "CD2 删除失败")

    def delete_low_rating_media(
        self,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        *,
        delete_cloud: bool = True,
        delete_qb: bool | None = None,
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
        eff_delete_qb = (bool(cfg.get("low_rating_delete_qb", True)) if delete_cloud else False) if delete_qb is None else bool(delete_qb)
        norm_root = normalize_media_library_dir(str(cfg.get("media_library_dir") or ""))

        if subs_repo is not None:
            if subs_repo.get(tid, tkind) is not None:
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
        qb_deleted, qb_errors = self._delete_low_rating_qb_torrents(tid, tkind, pending_ident_repo) if eff_delete_qb else (0, [])
        errors.extend(qb_errors)

        cloud_status, final_cloud_path, cloud_error = (
            self._delete_low_rating_cloud_dir(tid, tkind, norm_root, emby_path_override, cloud_path_override)
            if delete_cloud
            else ("skipped", "", "")
        )
        if cloud_error:
            errors.append(cloud_error)

        return {
            "ok": not bool(errors),
            "tmdb_id": tid,
            "tmdb_kind": tkind,
            "subscription_ignored": True,
            "qb_deleted": qb_deleted,
            "qb_errors": qb_errors,
            "cloud_status": cloud_status,
            "cloud_path": final_cloud_path,
            "cloud_error": cloud_error,
            "errors": errors,
        }

    def check_and_cleanup(self, *, execute: bool = True, respect_cooldown: bool = False) -> dict[str, Any]:
        with self._lock:
            return self._check_and_cleanup_locked(execute=execute, respect_cooldown=respect_cooldown)

    def _verify_torrent_files_uploaded(
        self,
        cd2: CloudDrive2Client,
        *,
        target_files: list[tuple[str, int]],
        has_mapping_match: bool,
        save_path: str,
        mappings: list[dict[str, Any]],
        auto_cloud_dirs: list[str],
        dir_cache: dict[str, list[dict[str, Any]]],
        t_name: str,
        t_hash: str,
        tier2_state: dict[str, Any],
    ) -> tuple[bool, str]:
        preferred_dir = ""
        for rel_fn, sz in target_files:
            if has_mapping_match:
                cloud_path = map_local_to_cloud(save_path, rel_fn, mappings)
                if not cloud_path:
                    return False, f"无路径映射: {rel_fn}"
                try:
                    res = cd2.verify_file_uploaded(cloud_path, sz, dir_cache=dir_cache)
                except Exception as exc:
                    return False, f"CD2 查询失败: {exc}"
            else:
                ordered_dirs = (
                    [preferred_dir, *[d for d in auto_cloud_dirs if d != preferred_dir]] if preferred_dir else auto_cloud_dirs
                )
                try:
                    res = cd2.find_uploaded_in_dirs(rel_fn, sz, ordered_dirs, save_path=save_path, dir_cache=dir_cache)
                except Exception as exc:
                    return False, f"CD2 查询失败: {exc}"
                if res.get("matched_cloud_dir"):
                    preferred_dir = str(res["matched_cloud_dir"])
            if not res.get("verified"):
                tier2_res = verify_organized_via_emby(
                    self, cd2, rel_fn=rel_fn, expected_size=sz, t_name=t_name, t_hash=t_hash, state=tier2_state
                )
                if tier2_res is not None:
                    res = tier2_res
            if not res["verified"]:
                return False, f"{posixpath.basename(rel_fn)}: {res['reason']}"
        return True, ""

    def _prepare_cd2_cleanup_context(
        self, cd2: CloudDrive2Client, cfg: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[str], dict[str, Any] | None, list[str], str]:
        mappings = list(cfg.get("path_mappings") or [])
        backup_err = ""
        if hasattr(cd2, "list_backups"):
            try:
                try:
                    raw_backups = cd2.list_backups(raise_on_error=True)
                except TypeError:
                    raw_backups = cd2.list_backups()
                mappings.extend(align_backup_mappings(raw_backups))
            except Exception as exc:
                backup_err = str(exc)
                logger.debug("读取 CloudDrive2 备份规则失败: %s", exc)

        auto_cloud_dirs: list[str] = []
        cloud_disc: dict[str, Any] | None = None
        if not mappings:
            if backup_err:
                return [], [], None, [], f"读取 CD2 备份规则失败: {backup_err}"
            try:
                cloud_disc = self._get_cached_cloud_disc(cd2)
                roots = set(cloud_disc.get("cloud_roots") or [])
                all_dirs = list(cloud_disc.get("cloud_dirs") or [])
                auto_cloud_dirs = [d for d in all_dirs if d not in roots] or all_dirs
            except Exception as exc:
                logger.debug("自动扫描 CloudDrive2 网盘目录失败: %s", exc)

        active_uploads: list[str] = []
        if hasattr(cd2, "list_upload_tasks"):
            try:
                try:
                    raw_uploads = cd2.list_upload_tasks(raise_on_error=True)
                except TypeError:
                    raw_uploads = cd2.list_upload_tasks()
                active_uploads = [u.lower() for u in raw_uploads]
            except Exception as exc:
                return [], [], None, [], f"读取 CD2 上传队列失败: {exc}"
        return mappings, auto_cloud_dirs, cloud_disc, active_uploads, ""

    def _evaluate_torrent_for_cleanup(
        self,
        cd2: CloudDrive2Client,
        client_cfg: dict[str, Any],
        t: Any,
        *,
        cname: str,
        raw_cat: str,
        rule: dict[str, Any] | None,
        mappings: list[dict[str, Any]],
        auto_cloud_dirs: list[str],
        active_uploads: list[str],
        require_stopped: bool,
        min_wait_sec: float,
        delete_files: bool,
        dry_run: bool,
        respect_cooldown: bool,
        now_ts: float,
        now_mono: float,
        total_emby_eps: int,
        dir_cache: dict[str, list[dict[str, Any]]],
        tier2_state: dict[str, Any],
    ) -> tuple[bool, bool, bool, dict[str, Any] | None]:
        save_path = (getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
        t_hash = str(getattr(t, "hash", "") or "")
        t_name = str(getattr(t, "name", "") or "")
        t_state = str(getattr(t, "state", "") or "")
        comp_on = int(getattr(t, "completion_on", 0) or 0)

        def _entry(st: str, det: str, fcnt: int = 0) -> dict[str, Any]:
            return {
                "client_name": cname, "category": raw_cat, "hash": t_hash, "name": t_name,
                "save_path": save_path, "status": st, "detail": det, "file_count": fcnt,
            }

        if t_state in ("moving", "checkingUP", "checkingDL", "allocating"):
            return False, False, False, _entry("moving", f"移动/校验中 ({t_state})")
        if rule and float(rule.get("move_after_hours") or 0) > 0:
            move_target = (rule.get("move_target_dir") or "").replace("\\", "/").rstrip("/")
            if move_target and save_path.lower() != move_target.lower():
                return False, False, False, _entry("waiting_move", f"等待移入 {move_target}")

        has_mapping_match = any(
            save_path == (m.get("local_prefix") or "").replace("\\", "/").rstrip("/")
            or save_path.startswith((m.get("local_prefix") or "").replace("\\", "/").rstrip("/") + "/")
            for m in mappings
            if m.get("local_prefix") and m.get("cloud_prefix")
        )
        if (mappings and not has_mapping_match and not auto_cloud_dirs) or (not mappings and not auto_cloud_dirs):
            return False, False, False, None

        if require_stopped and t_state not in ("stoppedUP", "pausedUP"):
            return True, False, False, _entry("seeding", f"做种中 ({t_state})")
        if comp_on > 0 and (now_ts - comp_on) < min_wait_sec:
            return True, False, False, _entry("cooling", "刚完成，等待冷却")

        try:
            raw_files = self.qb_pool.list_torrent_files(client_cfg, t_hash)
        except Exception as exc:
            return True, False, False, _entry("error", f"读取种子文件失败: {exc}")

        target_files = self._select_target_files(raw_files)
        if not target_files:
            return True, False, False, None

        if active_uploads and any(
            posixpath.basename(rel_fn).lower() in up or rel_fn.lower() in up
            for rel_fn, _ in target_files
            for up in active_uploads
        ):
            return True, False, False, _entry("uploading", "CD2 上传中", len(target_files))

        if respect_cooldown and t_hash in self._probe_cache:
            cached_ts, cached_marker, cached_detail, miss_cnt = self._probe_cache[t_hash]
            if (now_mono - cached_ts) < self._cooldown_for_miss(miss_cnt) and cached_marker == total_emby_eps:
                return True, False, False, _entry("not_uploaded", cached_detail, len(target_files))

        all_ok, fail_detail = self._verify_torrent_files_uploaded(
            cd2,
            target_files=target_files,
            has_mapping_match=has_mapping_match,
            save_path=save_path,
            mappings=mappings,
            auto_cloud_dirs=auto_cloud_dirs,
            dir_cache=dir_cache,
            t_name=t_name,
            t_hash=t_hash,
            tier2_state=tier2_state,
        )
        if all_ok:
            self._probe_cache.pop(t_hash, None)
            if not dry_run:
                try:
                    self.qb_pool.delete_torrent(client_cfg, t_hash, delete_files=delete_files)
                    self.qb_repo.delete_seeding_state(f"{cname}:{t_hash}")
                    dl_rec = self.downloads_repo.find_by_hash(t_hash)
                    if dl_rec:
                        self.downloads_repo.update(int(dl_rec["id"]), {"status": "completed", "cleanup_status": "cleaned"})
                    return True, True, True, _entry("deleted", f"已删种删文件 ({len(target_files)} 文件)", len(target_files))
                except Exception as exc:
                    return True, True, False, _entry("error", f"删除失败: {exc}", len(target_files))
            return True, True, False, _entry("verified_dry_run", f"已秒传 ({len(target_files)} 文件)", len(target_files))

        if respect_cooldown and not fail_detail.startswith("CD2 查询失败"):
            prev = self._probe_cache.get(t_hash)
            prev_misses = prev[3] if (prev and prev[1] == total_emby_eps) else 0
            self._probe_cache[t_hash] = (now_mono, total_emby_eps, fail_detail, prev_misses + 1)
        return True, False, False, _entry("not_uploaded", fail_detail, len(target_files))

    def _check_and_cleanup_locked(self, *, execute: bool = True, respect_cooldown: bool = False) -> dict[str, Any]:
        cfg = self.settings_repo.get("clouddrive2")
        dry_run = (not execute) or bool(self.settings_repo.get("mode").get("cd2_cleanup_dry_run", True))

        cleanup_targets: list[dict[str, str]] = []
        seen_t: set[tuple[str, str]] = set()
        for t in list(cfg.get("cleanup_targets") or []):
            if not isinstance(t, dict):
                continue
            cn, cat = str(t.get("client_name") or "").strip(), str(t.get("category") or "").strip()
            if cn and cat and (cn, cat.lower()) not in seen_t:
                seen_t.add((cn, cat.lower()))
                cleanup_targets.append({"client_name": cn, "category": cat})

        lr_view = self._low_rating_settings_view(cfg)
        base_empty = {"dry_run": dry_run, "cleanup_targets": cleanup_targets, **lr_view, "checked": 0, "verified": 0, "deleted": 0, "items": []}
        if not cfg.get("enabled"):
            return {"enabled": False, **base_empty}
        if not cleanup_targets:
            return {"enabled": True, **base_empty, "cleanup_targets": [], "message": "未选择清理目标"}
        cd2 = self.get_client()
        if cd2 is None:
            return {"enabled": True, **base_empty, "error": "CloudDrive2 未配置地址或 Token"}

        mappings, auto_cloud_dirs, cloud_disc, active_uploads, prep_err = self._prepare_cd2_cleanup_context(cd2, cfg)
        if prep_err:
            self.last_error = prep_err
            return {"enabled": True, **base_empty, "error": self.last_error}

        cloud_roots_hint = sorted(
            {
                "/" + [seg for seg in (m.get("cloud_prefix") or "").replace("\\", "/").split("/") if seg][0]
                for m in mappings
                if (m.get("cloud_prefix") or "").strip("/")
            }
        )
        require_stopped = bool(cfg.get("require_seeding_stopped", True))
        raw_wait = cfg.get("min_completed_minutes")
        min_wait_sec = float(raw_wait if raw_wait is not None else 1) * 60.0
        delete_files = bool(cfg.get("delete_files", True))
        now_ts, now_mono = time.time(), time.monotonic()
        dir_cache: dict[str, list[dict[str, Any]]] = {}

        emby_series_by_tmdb: dict[int, dict[str, Any]] = {}
        emby_eps_by_tmdb: dict[int, dict[tuple[int, int], dict[str, Any]]] = {}
        if self.emby_repo is not None:
            for sr in self.emby_repo.list_series():
                if sr.get("tmdb_id") is not None:
                    emby_series_by_tmdb.setdefault(int(sr["tmdb_id"]), sr)
            _, emby_eps_by_tmdb = self.emby_repo.get_all_episodes_map()
        total_emby_eps = sum(len(v) for v in emby_eps_by_tmdb.values())
        tier2_state: dict[str, Any] = {
            "emby_series_by_tmdb": emby_series_by_tmdb,
            "emby_eps_by_tmdb": emby_eps_by_tmdb,
            "emby_movie_cache": {},
            "offset_rules": self.renamer_repo.list_rules(enabled_only=True) if self.renamer_repo is not None else [],
            "cloud_disc": cloud_disc,
            "cloud_roots_hint": cloud_roots_hint,
            "dir_cache": dir_cache,
            "live_emby_fetched": False,
            "live_ep_fetched_sids": set(),
        }

        checked, verified, deleted = 0, 0, 0
        items: list[dict[str, Any]] = []
        allowed_clients = {t["client_name"] for t in cleanup_targets}
        allowed_pairs = {(t["client_name"], t["category"].lower()) for t in cleanup_targets}

        for client_cfg in self.qb_repo.list_clients(enabled_only=True):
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
                raw_cat = (getattr(t, "category", "") or "").strip()
                if (cname, raw_cat.lower()) not in allowed_pairs:
                    continue
                was_chk, was_ver, was_del, item = self._evaluate_torrent_for_cleanup(
                    cd2,
                    client_cfg,
                    t,
                    cname=cname,
                    raw_cat=raw_cat,
                    rule=rules.get(raw_cat.lower()),
                    mappings=mappings,
                    auto_cloud_dirs=auto_cloud_dirs,
                    active_uploads=active_uploads,
                    require_stopped=require_stopped,
                    min_wait_sec=min_wait_sec,
                    delete_files=delete_files,
                    dry_run=dry_run,
                    respect_cooldown=respect_cooldown,
                    now_ts=now_ts,
                    now_mono=now_mono,
                    total_emby_eps=total_emby_eps,
                    dir_cache=dir_cache,
                    tier2_state=tier2_state,
                )
                if was_chk:
                    checked += 1
                if was_ver:
                    verified += 1
                if was_del:
                    deleted += 1
                if item is not None:
                    items.append(item)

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

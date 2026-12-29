"""Season/episode offset, replacement, and global -[tmdb=ID] auto-renamer service."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from app.clients.qbittorrent import QbClientPool
from app.db.repos import (
    DownloadsRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    TmdbMappingsRepo,
)
from app.domain.episode_mapping import matches_offset_qualifiers
from app.domain.models import ParsedTorrent, RenameRuleConfig, norm_title
from app.domain.parser import parse_torrent_title
from app.domain.renamer_logic import (
    SUB_EXTS,
    VIDEO_EXTS,
    append_tmdb_tag_to_filename,
    append_tmdb_tag_to_folder,
    compute_new_filename,
    compute_new_foldername,
    extract_tmdb_id_from_text,
    has_tmdb_tag,
    plan_renames_from_paths,
    plan_tmdb_tag_renames,
    strip_tmdb_tag,
)
from app.domain.target_scope import is_client_in_chase_scope, is_torrent_in_chase_scope, list_chase_targets
from app.services import qb_pre_renamer
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)
_BROAD_MOUNT_ROOTS = frozenset({"", "/", "/downloads", "/8t", "/mnt", "/media"})


def canonical_dir_key(path_str: str) -> str:
    """Normalize host/container mount aliases (/8t, /8T, /mnt/8t, /media/downloads) for comparison."""
    clean = (path_str or "").replace("\\", "/").strip().rstrip("/")
    if not clean:
        return ""
    low = clean.lower()
    if low == "/8t" or low.startswith("/8t/"):
        return "/8t" + clean[3:]
    if low == "/mnt/8t" or low.startswith("/mnt/8t/"):
        return "/8t" + clean[7:]
    if low == "/media/downloads" or low.startswith("/media/downloads/"):
        return "/downloads" + clean[16:]
    return clean


class RenamerService:
    """Apply season/episode offset rules and global -[tmdb=ID] naming via QB API or disk."""

    def __init__(
        self,
        settings_repo: SettingsRepo,
        renamer_repo: RenamerRepo,
        qb_repo: QbRepo,
        qb_pool: QbClientPool,
        *,
        tmdb_resolver: TmdbResolver | None = None,
        rss_items_repo: RssItemsRepo | None = None,
        downloads_repo: DownloadsRepo | None = None,
        tmdb_mappings_repo: TmdbMappingsRepo | None = None,
        pending_ident_repo: Any = None,
        rss_rules_repo: Any = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.renamer_repo = renamer_repo
        self.qb_repo = qb_repo
        self.qb_pool = qb_pool
        self.tmdb_resolver = tmdb_resolver
        self.rss_items_repo = rss_items_repo
        self.downloads_repo = downloads_repo
        self.tmdb_mappings_repo = tmdb_mappings_repo
        self.pending_ident_repo = pending_ident_repo
        self.rss_rules_repo = rss_rules_repo
        self._run_lock = threading.RLock()
        self._verified_clean_hashes: set[str] = set()
        self._unidentified_retry_after: dict[str, float] = {}

    def invalidate_cache(self) -> None:
        self._verified_clean_hashes.clear()
        self._unidentified_retry_after.clear()

    def _explicit_scan_dir_keys(self, cfg: dict[str, Any] | None = None) -> set[str]:
        eff_cfg = cfg if cfg is not None else self._tmdb_rename_cfg()
        if not bool(eff_cfg.get("enabled", True)):
            return set()
        out: set[str] = set()
        for raw_dir in eff_cfg.get("scan_dirs") or []:
            key = canonical_dir_key(str(raw_dir))
            if key and key not in _BROAD_MOUNT_ROOTS:
                out.add(key)
        return out

    def is_client_in_rename_scope(
        self,
        chase_targets: list[dict[str, Any]],
        client_name: str,
        scan_keys: set[str] | None = None,
    ) -> bool:
        keys = self._explicit_scan_dir_keys() if scan_keys is None else scan_keys
        return is_client_in_chase_scope(chase_targets, client_name) or bool(keys)

    def is_torrent_in_rename_scope(
        self,
        chase_targets: list[dict[str, Any]],
        client_name: str,
        torrent: Any,
        scan_keys: set[str] | None = None,
    ) -> bool:
        if is_torrent_in_chase_scope(chase_targets, client_name, torrent):
            return True
        keys = self._explicit_scan_dir_keys() if scan_keys is None else scan_keys
        if not keys:
            return False
        sp_key = canonical_dir_key(str(getattr(torrent, "save_path", "") or ""))
        return bool(sp_key and sp_key in keys)

    def _row_to_config(self, row: dict[str, Any]) -> RenameRuleConfig:
        return RenameRuleConfig(
            id=int(row["id"]) if row.get("id") is not None else None,
            name=row.get("name", ""),
            scan_dir=row.get("scan_dir", ""),
            match_pattern=row.get("match_pattern", ""),
            mode=row.get("mode", "offset"),
            source_season=int(row.get("source_season", 1)),
            target_season=int(row.get("target_season", 1)),
            episode_offset=int(row.get("episode_offset", 0)),
            episode_pad_width=int(row.get("episode_pad_width") or 0),
            source_year=row.get("source_year") or "",
            target_year=row.get("target_year") or "",
            replace_find=row.get("replace_find") or "",
            replace_with=row.get("replace_with") or "",
            use_regex=bool(row.get("use_regex", False)),
            apply_scope=row.get("apply_scope", "both"),
            rename_folder=bool(row.get("rename_folder", True)),
            use_qb_api_first=bool(row.get("use_qb_api_first", True)),
            tmdb_id=int(row["tmdb_id"]) if row.get("tmdb_id") is not None else None,
            max_source_ep=int(row.get("max_source_ep") or 0),
        )

    def _tmdb_rename_cfg(self) -> dict[str, Any]:
        cfg = self.settings_repo.get("tmdb_rename")
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "scan_dirs": list(cfg.get("scan_dirs") or []),
            "tag_style": str(cfg.get("tag_style", "replace_group") or "replace_group"),
            "rename_folder": bool(cfg.get("rename_folder", True)),
            "rename_files": bool(cfg.get("rename_files", True)),
            "use_qb_api_first": bool(cfg.get("use_qb_api_first", True)),
            "block_unidentified_start": bool(cfg.get("block_unidentified_start", True)),
        }

    def test_tmdb_tag(self, sample_text: str, sample_folder: str = "", sample_file: str = "") -> dict[str, Any]:
        if not self.tmdb_resolver:
            raise ValueError("TMDB 识别服务未初始化")
        raw = (sample_text or "").strip()
        if not raw:
            raise ValueError("请输入片名或 RSS 标题")
        cfg = self._tmdb_rename_cfg()
        tag_style = cfg["tag_style"]
        parsed = parse_torrent_title(raw)
        res = self.tmdb_resolver.resolve_parsed(parsed, allow_api=True)
        if (
            (not res.get("confident") or not res.get("tmdb_id"))
            and parsed.media_type == "unknown"
            and parsed.season is None
            and not parsed.episodes
            and not parsed.is_complete_pack
        ):
            mv_res = self.tmdb_resolver.resolve_parsed(replace(parsed, media_type="movie"), allow_api=True)
            if mv_res.get("confident") and mv_res.get("tmdb_id"):
                res = mv_res
        if not res.get("confident") or not res.get("tmdb_id"):
            return {
                "matched": False,
                "title": parsed.title_cn or parsed.title_en or raw,
                "tmdb_id": None,
                "tmdb_name": "",
                "reason": res.get("reason") or "未能高置信识别",
                "folder_out": None,
                "file_out": None,
            }
        tid = int(res["tmdb_id"])
        folder_in = sample_folder.strip() or parsed.main_title or raw
        file_in = sample_file.strip() or (f"{parsed.main_title or raw}.mkv")
        return {
            "matched": True,
            "tmdb_id": tid,
            "tmdb_name": res.get("title") or raw,
            "tag_style": tag_style,
            "folder_in": folder_in,
            "folder_out": append_tmdb_tag_to_folder(folder_in, tid, tag_style=tag_style) or folder_in,
            "file_in": file_in,
            "file_out": (append_tmdb_tag_to_filename(file_in, tid, tag_style=tag_style) or file_in) if file_in else None,
        }

    def _file_inode_key(self, path: str) -> str:
        try:
            st = os.stat(path)
            return f"{st.st_dev}:{st.st_ino}" if getattr(st, "st_ino", 0) else ""
        except OSError:
            return ""

    def _strip_tmdb_tag(self, text: str) -> str:
        return strip_tmdb_tag(text)

    def _title_tokens(self, text: str) -> set[str]:
        clean = self._strip_tmdb_tag(text)
        if not clean:
            return set()
        parsed = parse_torrent_title(clean)
        return {
            nk
            for cand in [parsed.title_cn, parsed.title_en, parsed.main_title, *parsed.cn_aliases]
            if (nk := norm_title(cand or ""))
        }

    def _titles_consistent_with_torrent(self, torrent_names: list[str], ref_texts: list[str]) -> bool:
        t_tokens: set[str] = set()
        for nm in torrent_names:
            t_tokens.update(self._title_tokens(nm))
        r_tokens: set[str] = set()
        for ref in ref_texts:
            r_tokens.update(self._title_tokens(ref))
        return bool(t_tokens and r_tokens and (t_tokens & r_tokens))

    def _match_titles(self, a: str, b: str) -> bool:
        na, nb = norm_title(a), norm_title(b)
        return bool(na and nb and na == nb)

    @staticmethod
    def _years_compatible(a: ParsedTorrent, b: ParsedTorrent) -> bool:
        if not a.year or not b.year:
            return True
        if abs(int(a.year) - int(b.year)) <= 2:
            return True
        if a.media_type != "movie" and b.media_type != "movie":
            if int(a.season or 1) >= 2 or int(b.season or 1) >= 2:
                return True
            if max(a.episodes or [0]) >= 25 or max(b.episodes or [0]) >= 25:
                return True
        return False

    def _resolve_media_entry(
        self,
        entry_name: str,
        all_downloads: list[dict[str, Any]],
        all_rss: list[dict[str, Any]],
    ) -> tuple[int, str] | None:
        if not self.tmdb_resolver:
            return None
        parsed_entry = parse_torrent_title(entry_name)
        entry_cands = [c for c in [entry_name, parsed_entry.main_title, *parsed_entry.all_title_candidates] if c and c.strip()]

        local_res = self.tmdb_resolver.resolve_parsed(parsed_entry, allow_api=False)
        if local_res.get("confident") and local_res.get("tmdb_id"):
            return int(local_res["tmdb_id"]), str(local_res.get("title") or entry_name)

        for dl in all_downloads:
            tid = dl.get("tmdb_id")
            if not tid:
                continue
            dp = parse_torrent_title(dl.get("raw_title") or "")
            if not self._years_compatible(parsed_entry, dp):
                continue
            d_names = [dl.get("title") or "", dp.title_cn, dp.title_en, dp.main_title]
            if any(self._match_titles(ec, dn) for ec in entry_cands for dn in d_names if dn):
                return int(tid), dl.get("title") or entry_name

        for item in all_rss:
            rp = parse_torrent_title(
                item["raw_title"],
                site_name=item.get("feed_name", ""),
                rss_category=item.get("rss_category", ""),
            )
            if not self._years_compatible(parsed_entry, rp):
                continue
            r_names = [rp.main_title, *rp.all_title_candidates]
            if any(self._match_titles(ec, rn) for ec in entry_cands for rn in r_names if rn):
                if item.get("tmdb_id"):
                    return int(item["tmdb_id"]), rp.title_cn or rp.main_title
                res = self.tmdb_resolver.resolve_parsed(rp, allow_api=True)
                if res.get("confident") and res.get("tmdb_id"):
                    return int(res["tmdb_id"]), str(res.get("title") or entry_name)

        api_res = self.tmdb_resolver.resolve_parsed(parsed_entry, allow_api=True)
        if api_res.get("confident") and api_res.get("tmdb_id"):
            return int(api_res["tmdb_id"]), str(api_res.get("title") or entry_name)
        if (
            parsed_entry.media_type == "unknown"
            and parsed_entry.season is None
            and not parsed_entry.episodes
            and not parsed_entry.is_complete_pack
        ):
            mv_res = self.tmdb_resolver.resolve_parsed(replace(parsed_entry, media_type="movie"), allow_api=True)
            if mv_res.get("confident") and mv_res.get("tmdb_id"):
                return int(mv_res["tmdb_id"]), str(mv_res.get("title") or entry_name)
        return None

    def _path_matches_prefix(self, save_path: str, prefix: str) -> bool:
        norm_prefix = canonical_dir_key(prefix)
        if not norm_prefix:
            return True
        norm_save = canonical_dir_key(save_path)
        if not norm_save:
            return False
        return norm_save == norm_prefix or norm_save.startswith(norm_prefix + "/")

    def _plan_qb_torrent_ops(self, client_cfg: dict[str, Any], torrent: Any, **kwargs: Any) -> tuple[int | None, list[dict[str, Any]], list[int]]:
        return qb_pre_renamer.plan_qb_torrent_ops(self, client_cfg, torrent, **kwargs)

    def rename_torrent_pre_download(self, client_cfg: dict[str, Any], torrent: Any, **kwargs: Any) -> dict[str, Any]:
        return qb_pre_renamer.rename_torrent_pre_download(self, client_cfg, torrent, sleep_fn=time.sleep, **kwargs)

    def preview_qb_pre_download(self) -> list[dict[str, Any]]:
        return qb_pre_renamer.preview_qb_pre_download(self)

    def run_qb_pre_download(self, *, dry_run: bool) -> dict[str, Any]:
        return qb_pre_renamer.run_qb_pre_download(self, dry_run=dry_run)

    def _record_unidentified_torrent(self, client_cfg: dict[str, Any], torrent: Any) -> bool:
        return qb_pre_renamer.record_unidentified_torrent(self, client_cfg, torrent)

    def watch_new_torrents(self) -> dict[str, Any]:
        return qb_pre_renamer.watch_new_torrents(self)

    def rename_torrent_by_hash(self, torrent_hash: str) -> dict[str, Any]:
        return qb_pre_renamer.rename_torrent_by_hash(self, torrent_hash, sleep_fn=time.sleep)

    def _non_chase_guard(
        self,
        chase_targets: list[dict[str, Any]],
        scan_keys: set[str] | None = None,
    ) -> tuple[set[str], set[str], set[str], set[str], set[str]]:
        non_chase_paths: set[str] = set()
        non_chase_names: set[str] = set()
        chase_paths: set[str] = set()
        chase_names: set[str] = set()
        non_chase_dirs: set[str] = set()
        qb_owned_entries: set[str] = set()
        eff_scan_keys = self._explicit_scan_dir_keys() if scan_keys is None else scan_keys
        chase_dirs = {
            canonical_dir_key(str(ct.get("save_path") or ""))
            for ct in chase_targets
            if str(ct.get("save_path") or "").strip()
        } | eff_scan_keys
        protected_roots = {"", "/downloads", "/8t", "/8T", "/mnt", "/mnt/8t", "/media", "/media/downloads"}
        if not self.qb_repo or not self.qb_pool:
            return non_chase_paths, non_chase_names, chase_paths, non_chase_dirs, qb_owned_entries
        for cfg in self.qb_repo.list_clients(enabled_only=True):
            cname = cfg["name"]
            try:
                torrents = self.qb_pool.list_torrents(cfg)
            except Exception:
                continue
            for t in torrents:
                t_name = str(getattr(t, "name", "") or "").strip()
                sp = str(getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
                cp = str(getattr(t, "content_path", "") or "").replace("\\", "/").rstrip("/")
                full_p = f"{sp}/{t_name}" if (sp and t_name) else ""
                if self.is_torrent_in_rename_scope(chase_targets, cname, t, eff_scan_keys):
                    if full_p:
                        chase_paths.add(full_p)
                        qb_owned_entries.add(canonical_dir_key(full_p))
                    if cp:
                        chase_paths.add(cp)
                        qb_owned_entries.add(canonical_dir_key(cp))
                    if t_name:
                        chase_names.add(t_name)
                    if sp:
                        chase_dirs.add(canonical_dir_key(sp))
                else:
                    if full_p:
                        non_chase_paths.add(full_p)
                    if cp:
                        non_chase_paths.add(cp)
                    if t_name:
                        non_chase_names.add(t_name)
                    if sp and sp not in protected_roots:
                        non_chase_dirs.add(sp)
        non_chase_dirs = {d for d in non_chase_dirs if canonical_dir_key(d) not in chase_dirs}
        return non_chase_paths, non_chase_names - chase_names, chase_paths, non_chase_dirs, qb_owned_entries

    @staticmethod
    def _is_under_non_chase_dir(norm_path: str, non_chase_dirs: set[str]) -> bool:
        return any(norm_path == nd or norm_path.startswith(nd + "/") for nd in non_chase_dirs)

    def preview_tmdb_tag(
        self,
        target_dir: str | None = None,
        *,
        include_qb: bool = True,
        non_chase_guard: tuple[set[str], set[str], set[str], set[str], set[str]] | None = None,
    ) -> list[dict[str, Any]]:
        cfg = self._tmdb_rename_cfg()
        scan_dirs = [target_dir] if target_dir else list(cfg.get("scan_dirs") or [])
        rename_folder = bool(cfg.get("rename_folder", True))
        rename_files = bool(cfg.get("rename_files", True))
        tag_style = str(cfg.get("tag_style") or "replace_group")
        chase_targets = list_chase_targets(self.settings_repo) if self.settings_repo else []
        scan_keys = self._explicit_scan_dir_keys(cfg)
        non_chase_paths, non_chase_names, chase_paths, non_chase_dirs, qb_owned_entries = (
            non_chase_guard
            if non_chase_guard is not None
            else (self._non_chase_guard(chase_targets, scan_keys) if target_dir is None else (set(), set(), set(), set(), set()))
        )

        all_downloads = self.downloads_repo.list_with_tmdb() if self.downloads_repo else []
        all_rss = self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
        ops: list[dict[str, Any]] = []
        if target_dir is None and include_qb:
            ops.extend(self.preview_qb_pre_download())
        for scan_root in scan_dirs:
            if not scan_root or not os.path.isdir(scan_root):
                continue
            try:
                entries = sorted(os.listdir(scan_root))
            except OSError:
                continue
            for entry in entries:
                if entry in ("incomplete", "send", ".RecycleBin") or entry.startswith("."):
                    continue
                full = os.path.join(scan_root, entry)
                norm_full = full.replace("\\", "/").rstrip("/")
                if target_dir is None and canonical_dir_key(norm_full) in qb_owned_entries:
                    continue
                if (
                    norm_full in non_chase_paths
                    or self._is_under_non_chase_dir(norm_full, non_chase_dirs)
                    or (entry in non_chase_names and norm_full not in chase_paths)
                ):
                    continue
                is_dir = os.path.isdir(full)
                if is_dir:
                    file_paths = [os.path.join(r, fn) for r, _, fns in os.walk(full) for fn in fns]
                    if not file_paths:
                        continue
                    media_exts = VIDEO_EXTS | SUB_EXTS
                    if has_tmdb_tag(entry) and all(
                        has_tmdb_tag(os.path.basename(fp)) or Path(fp).suffix.lower() not in media_exts for fp in file_paths
                    ):
                        continue
                else:
                    if has_tmdb_tag(entry) or entry.endswith(".!qB"):
                        continue
                    file_paths = [full]

                resolved = self._resolve_media_entry(entry, all_downloads, all_rss)
                if not resolved:
                    continue
                tmdb_id, title = resolved
                for old_p, new_p, op_is_dir in plan_tmdb_tag_renames(
                    full,
                    tmdb_id,
                    file_paths,
                    is_folder=is_dir,
                    rename_files=rename_files,
                    rename_folder=rename_folder,
                    tag_style=tag_style,
                ):
                    ops.append({"title": title, "tmdb_id": tmdb_id, "old_path": old_p, "new_path": new_p, "is_dir": op_is_dir})
        return ops

    def _try_qb_rename(
        self,
        old_path: str,
        new_path: str,
        is_dir: bool,
        *,
        chase_only: bool = False,
        torrents_cache: dict[str, tuple[dict[str, Any], list[Any]]] | None = None,
    ) -> tuple[bool, bool]:
        clients = self.qb_repo.list_clients(enabled_only=True)
        chase_targets = list_chase_targets(self.settings_repo) if chase_only else []
        canon_old = canonical_dir_key(Path(old_path).as_posix())
        canon_new = canonical_dir_key(Path(new_path).as_posix())
        owned_by_qb = False
        for cfg in clients:
            cname = cfg["name"]
            if chase_only and not is_client_in_chase_scope(chase_targets, cname):
                continue
            if torrents_cache is not None and cname in torrents_cache:
                torrents = torrents_cache[cname][1]
            else:
                try:
                    torrents = self.qb_pool.list_torrents(cfg)
                except Exception:
                    torrents = []
                if torrents_cache is not None:
                    torrents_cache[cname] = (cfg, torrents)
            for t in torrents:
                if chase_only and not is_torrent_in_chase_scope(chase_targets, cname, t):
                    continue
                canon_save = canonical_dir_key((getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/"))
                if not canon_save or not canon_old.startswith(canon_save + "/"):
                    continue
                rel_old = canon_old[len(canon_save) + 1 :]
                rel_new = canon_new[len(canon_save) + 1 :]
                top_entry = rel_old.split("/", 1)[0]
                t_name = str(getattr(t, "name", "") or "").strip()
                cp_canon = canonical_dir_key(str(getattr(t, "content_path", "") or ""))
                is_owner = (t_name and top_entry == t_name) or (
                    cp_canon and (canon_old == cp_canon or canon_old.startswith(cp_canon + "/") or cp_canon.startswith(canon_old + "/"))
                )
                if is_owner:
                    owned_by_qb = True
                elif t_name or cp_canon:
                    continue
                try:
                    if is_dir:
                        self.qb_pool.rename_folder(cfg, t.hash, rel_old, rel_new)
                    else:
                        self.qb_pool.rename_file(cfg, t.hash, rel_old, rel_new)
                    return True, True
                except Exception as exc:
                    logger.debug("QB API 重命名未成功 (%s): %s", rel_old, exc)
        return False, owned_by_qb

    def _execute_ops(
        self,
        ops: list[dict[str, Any]],
        *,
        rule_id: int | None,
        rule_name: str,
        use_qb_api_first: bool,
        dry_run: bool,
    ) -> tuple[int, int, list[dict[str, Any]]]:
        executed, failed = 0, 0
        out: list[dict[str, Any]] = []
        torrents_cache: dict[str, tuple[dict[str, Any], list[Any]]] = {}
        for op in ops:
            old_path, new_path, is_dir = op["old_path"], op["new_path"], bool(op["is_dir"])
            out.append({**op, "rule": rule_name, "dry_run": dry_run})
            if dry_run:
                continue
            try:
                ok_qb, owned_by_qb = (
                    self._try_qb_rename(old_path, new_path, is_dir, chase_only=False, torrents_cache=torrents_cache)
                    if use_qb_api_first
                    else (False, False)
                )
                if not ok_qb:
                    if owned_by_qb:
                        raise RuntimeError("qBittorrent 种子重命名未完成，已跳过直接磁盘改名")
                    if os.path.exists(old_path):
                        if old_path != new_path and os.path.exists(new_path):
                            raise FileExistsError(f"目标路径已存在，拒绝覆盖: {os.path.basename(new_path)}")
                        os.rename(old_path, new_path)
                    elif os.path.exists(new_path):
                        if rule_id is not None:
                            self.renamer_repo.mark_applied(rule_id, new_path, self._file_inode_key(new_path))
                        continue
                    else:
                        raise FileNotFoundError(f"源文件不存在: {os.path.basename(old_path)}")
                self.renamer_repo.add_history(rule_id, old_path, new_path, "renamed")
                if rule_id is not None:
                    self.renamer_repo.mark_applied(rule_id, new_path, self._file_inode_key(new_path))
                executed += 1
            except Exception as exc:
                self.renamer_repo.add_history(rule_id, old_path, new_path, "failed", str(exc))
                failed += 1
        return executed, failed, out

    def preview_rule(
        self,
        rule_id: int,
        target_dir: str | None = None,
        *,
        non_chase_guard: tuple[set[str], set[str], set[str], set[str], set[str]] | None = None,
        dir_walk_cache: dict[str, tuple[list[str], list[str]]] | None = None,
    ) -> list[dict[str, Any]]:
        row = self.renamer_repo.get_rule(rule_id)
        if not row:
            raise ValueError("重命名规则不存在")
        cfg = self._row_to_config(row)
        scan_root = target_dir or cfg.scan_dir
        if not os.path.isdir(scan_root):
            return []
        if non_chase_guard is not None:
            non_chase_paths, _, _, non_chase_dirs, _ = non_chase_guard
        else:
            chase_targets = list_chase_targets(self.settings_repo) if self.settings_repo else []
            non_chase_paths, _, _, non_chase_dirs, _ = self._non_chase_guard(chase_targets)
        walk_key = Path(scan_root).as_posix().rstrip("/")
        cached_walk = dir_walk_cache.get(walk_key) if dir_walk_cache is not None else None
        if cached_walk is not None:
            files, dirs = cached_walk
        else:
            files, dirs = [], []
            for root, dirnames, filenames in os.walk(scan_root):
                norm_root = Path(root).as_posix().rstrip("/")
                if "/incomplete" in norm_root or self._is_under_non_chase_dir(norm_root, non_chase_dirs):
                    dirnames[:] = []
                    continue
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not self._is_under_non_chase_dir(f"{norm_root}/{d}".rstrip("/"), non_chase_dirs)
                    and f"{norm_root}/{d}".rstrip("/") not in non_chase_paths
                ]
                dirs.extend(os.path.join(root, d) for d in dirnames)
                files.extend(
                    os.path.join(root, fn) for fn in filenames if f"{norm_root}/{fn}".rstrip("/") not in non_chase_paths
                )
            if dir_walk_cache is not None:
                dir_walk_cache[walk_key] = (files, dirs)
        applied_paths, applied_inodes = self.renamer_repo.get_applied_markers(rule_id)
        out: list[dict[str, Any]] = []
        if cfg.tmdb_id and cfg.match_pattern:
            matched_files = [
                f for f in files if extract_tmdb_id_from_text(f) == int(cfg.tmdb_id) and matches_offset_qualifiers(cfg.match_pattern, [f])
            ]
            matched_dirs = [
                d for d in dirs if extract_tmdb_id_from_text(d) == int(cfg.tmdb_id) and matches_offset_qualifiers(cfg.match_pattern, [d])
            ]
            planned = list(plan_renames_from_paths(files, dirs, cfg))
            seen_o = {o for o, _, _ in planned}
            if matched_files or matched_dirs:
                for o, n, d in plan_renames_from_paths(matched_files, matched_dirs, replace(cfg, match_pattern="")):
                    if o not in seen_o:
                        planned.append((o, n, d))
        else:
            planned = plan_renames_from_paths(files, dirs, cfg)
        for o, n, d in planned:
            if Path(o).as_posix() in applied_paths:
                continue
            ino = self._file_inode_key(o) if not d else ""
            if ino and ino in applied_inodes:
                continue
            out.append({"old_path": o, "new_path": n, "is_dir": d})
        return out

    def test_sample(self, rule_dict: dict[str, Any], sample_file: str = "", sample_dir: str = "") -> dict[str, Any]:
        cfg = self._row_to_config(rule_dict)
        return {
            "sample_file_in": sample_file,
            "sample_file_out": compute_new_filename(sample_file, cfg) if sample_file else None,
            "sample_dir_in": sample_dir,
            "sample_dir_out": compute_new_foldername(sample_dir, cfg) if sample_dir else None,
        }

    def run_all(self, target_dir: str | None = None) -> dict[str, Any]:
        with self._run_lock:
            return self._run_all_locked(target_dir=target_dir)

    def _run_all_locked(self, target_dir: str | None = None) -> dict[str, Any]:
        dry_run = bool(self.settings_repo.get("mode").get("renamer_dry_run", True))
        rules = self.renamer_repo.list_rules(enabled_only=True)
        total_ops, executed, failed = 0, 0, 0
        previews: list[dict[str, Any]] = []

        if target_dir is None:
            pre_res = self.run_qb_pre_download(dry_run=dry_run)
            total_ops += int(pre_res["matched"])
            executed += int(pre_res["executed"])
            failed += int(pre_res["failed"])
            previews.extend(pre_res["ops"])

        cfg = self._tmdb_rename_cfg()
        tmdb_enabled = bool(cfg.get("enabled", True))
        shared_guard = (
            self._non_chase_guard(
                list_chase_targets(self.settings_repo) if self.settings_repo else [],
                self._explicit_scan_dir_keys(cfg),
            )
            if (rules or (tmdb_enabled and target_dir is None))
            else None
        )
        dir_walk_cache: dict[str, tuple[list[str], list[str]]] = {}
        for row in rules:
            ops = self.preview_rule(
                int(row["id"]), target_dir=target_dir, non_chase_guard=shared_guard, dir_walk_cache=dir_walk_cache
            )
            total_ops += len(ops)
            ex, fl, items = self._execute_ops(
                ops, rule_id=int(row["id"]), rule_name=row["name"], use_qb_api_first=bool(row.get("use_qb_api_first", True)), dry_run=dry_run
            )
            if not dry_run and ex > 0:
                dir_walk_cache.clear()
            executed += ex
            failed += fl
            previews.extend(items)

        if tmdb_enabled:
            ops = self.preview_tmdb_tag(
                target_dir=target_dir, include_qb=False, non_chase_guard=shared_guard if target_dir is None else None
            )
            total_ops += len(ops)
            ex, fl, items = self._execute_ops(
                ops, rule_id=None, rule_name="TMDB 自动编号", use_qb_api_first=bool(cfg.get("use_qb_api_first", True)), dry_run=dry_run
            )
            executed += ex
            failed += fl
            previews.extend(items)

        return {"dry_run": dry_run, "matched": total_ops, "executed": executed, "failed": failed, "ops": previews}

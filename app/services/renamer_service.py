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
from app.db.repositories import (
    DownloadsRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    TmdbMappingsRepo,
)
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
    plan_qb_torrent_renames,
    plan_renames_from_paths,
    plan_tmdb_tag_renames,
    strip_tmdb_tag,
)
from app.domain.spec import matches_offset_pattern, matches_offset_qualifiers, normalize_tmdb_season_episode
from app.domain.target_scope import is_client_in_chase_scope, is_torrent_in_chase_scope, list_chase_targets
from app.services.auto_offset import ensure_auto_single_season_offset_rule
from app.services.tmdb_resolver import TmdbResolver, is_same_show_dub_variant

logger = logging.getLogger(__name__)
_QB_SKIP_RENAME_STATES = frozenset(
    {"metaDL", "moving", "checkingDL", "checkingUP", "checkingResumeData", "allocating", "error", "missingFiles"}
)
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

        # 1. Local resolver (mappings -> catalog -> emby)
        local_res = self.tmdb_resolver.resolve_parsed(parsed_entry, allow_api=False)
        if local_res.get("confident") and local_res.get("tmdb_id"):
            return int(local_res["tmdb_id"]), str(local_res.get("title") or entry_name)

        # 2. Download records with known TMDB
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

        # 3. Cached RSS entries (carries Chinese title + year)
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

        # 4. Direct TMDB resolution from folder/file name (fallback to movie when unknown without S/E)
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

    def _plan_qb_torrent_ops(
        self,
        client_cfg: dict[str, Any],
        torrent: Any,
        *,
        known_tmdb_id: int | None = None,
        manual_override: bool = False,
        all_downloads: list[dict[str, Any]] | None = None,
        all_rss: list[dict[str, Any]] | None = None,
        persist_auto_rules: bool = True,
    ) -> tuple[int | None, list[dict[str, Any]], list[int]]:
        t_hash = str(getattr(torrent, "hash", "") or "")
        t_name = str(getattr(torrent, "name", "") or "")
        save_path = (getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")
        if not t_hash:
            return known_tmdb_id, [], []

        try:
            raw_files = self.qb_pool.list_torrent_files(client_cfg, t_hash)
        except Exception as exc:
            logger.debug("读取 QB 种子文件列表失败 (%s): %s", t_hash, exc)
            return known_tmdb_id, [], []

        rel_files = [
            str(getattr(f, "name", "") or "").replace("\\", "/").strip("/")
            for f in raw_files
            if getattr(f, "name", "")
        ]
        if not rel_files:
            return known_tmdb_id, [], []

        all_rules = [self._row_to_config(r) for r in self.renamer_repo.list_rules(enabled_only=True)]
        chase_targets = list_chase_targets(self.settings_repo)
        in_chase = bool(known_tmdb_id) or is_torrent_in_chase_scope(
            chase_targets, str(client_cfg.get("name") or ""), torrent
        )
        in_scope = in_chase or self.is_torrent_in_rename_scope(
            chase_targets, str(client_cfg.get("name") or ""), torrent
        )
        matched_rules = [
            r
            for r in all_rules
            if (r.tmdb_id is not None) or in_chase or self._path_matches_prefix(save_path, r.scan_dir)
        ]

        cfg = self._tmdb_rename_cfg()
        tmdb_enabled = bool(cfg.get("enabled", True))
        scan_dirs = list(cfg.get("scan_dirs") or [])
        tmdb_dir_ok = in_scope or (not scan_dirs) or any(self._path_matches_prefix(save_path, sd) for sd in scan_dirs)

        resolved_tid = int(known_tmdb_id) if known_tmdb_id else None
        resolved_title = t_name
        local_res: dict[str, Any] = {}
        if not manual_override and self.tmdb_resolver is not None:
            cand_texts = [t_name]
            if "/" in rel_files[0]:
                cand_texts.append(rel_files[0].split("/", 1)[0])
            video_name = ""
            for rf in rel_files:
                if Path(rf).suffix.lower() in VIDEO_EXTS:
                    video_name = Path(rf).name
                    cand_texts.append(video_name)
                    break
            probe_order = list(cand_texts)
            if video_name and not parse_torrent_title(self._strip_tmdb_tag(t_name)).episodes:
                if parse_torrent_title(self._strip_tmdb_tag(video_name)).episodes:
                    probe_order = [video_name, *[x for x in cand_texts if x != video_name]]
            for ct in probe_order:
                clean_ct = self._strip_tmdb_tag(ct)
                if not clean_ct:
                    continue
                lr = self.tmdb_resolver.resolve_parsed(parse_torrent_title(clean_ct), allow_api=False)
                if lr.get("confident") and lr.get("tmdb_id"):
                    local_res = lr
                    break
            if resolved_tid is not None and local_res.get("tmdb_id") and int(local_res["tmdb_id"]) != resolved_tid:
                known_matches_torrent = False
                cat_repo = getattr(self.tmdb_resolver, "catalog_repo", None)
                if cat_repo is not None:
                    known_refs: list[str] = []
                    known_tv_row = cat_repo.get(resolved_tid, "tv")
                    local_tv_row = cat_repo.get(int(local_res["tmdb_id"]), "tv")
                    if is_same_show_dub_variant(known_tv_row, local_tv_row):
                        known_matches_torrent = True
                    if not known_matches_torrent:
                        for tk in ("tv", "movie"):
                            krow = known_tv_row if tk == "tv" else cat_repo.get(resolved_tid, tk)
                            if krow:
                                known_refs.extend(
                                    [
                                        str(krow.get("title") or ""),
                                        str(krow.get("original_title") or ""),
                                        *(str(a or "") for a in (krow.get("aliases") or [])),
                                    ]
                                )
                        if known_refs:
                            known_matches_torrent = self._titles_consistent_with_torrent(cand_texts, known_refs)
                if not known_matches_torrent:
                    logger.warning(
                        "下载前重命名拦截 TMDB 错位 (%s): 传入 %s，片名匹配 %s，已自动纠正",
                        t_name,
                        resolved_tid,
                        local_res["tmdb_id"],
                    )
                    resolved_tid = int(local_res["tmdb_id"])
                    resolved_title = str(local_res.get("title") or t_name)

        if tmdb_enabled and tmdb_dir_ok and resolved_tid is None:
            if local_res.get("confident") and local_res.get("tmdb_id"):
                resolved_tid = int(local_res["tmdb_id"])
                resolved_title = str(local_res.get("title") or t_name)
            if resolved_tid is None:
                existing_tags = {tid for rf in rel_files if (tid := extract_tmdb_id_from_text(rf)) is not None}
                if len(existing_tags) == 1:
                    resolved_tid = next(iter(existing_tags))
            if resolved_tid is None and self.downloads_repo:
                dl_rec = self.downloads_repo.find_by_hash(t_hash)
                if dl_rec and dl_rec.get("tmdb_id"):
                    if manual_override or self._titles_consistent_with_torrent(
                        [t_name, *rel_files[:2]],
                        [str(dl_rec.get("raw_title") or ""), str(dl_rec.get("title") or "")],
                    ):
                        resolved_tid = int(dl_rec["tmdb_id"])
                        resolved_title = str(dl_rec.get("title") or t_name)
            if resolved_tid is None:
                dls = all_downloads if all_downloads is not None else (
                    self.downloads_repo.list_with_tmdb() if self.downloads_repo else []
                )
                rss = all_rss if all_rss is not None else (
                    self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
                )
                candidates = [t_name]
                if "/" in rel_files[0]:
                    candidates.append(rel_files[0].split("/", 1)[0])
                for rf in rel_files:
                    if Path(rf).suffix.lower() in VIDEO_EXTS:
                        candidates.append(Path(rf).name)
                        break
                if self.rss_rules_repo is not None and t_hash:
                    rh = self.rss_rules_repo.find_history_by_hash(t_hash)
                    if (
                        rh
                        and rh.get("raw_title")
                        and self._titles_consistent_with_torrent([t_name, *rel_files[:2]], [str(rh["raw_title"])])
                    ):
                        candidates.insert(0, str(rh["raw_title"]))
                for cand in candidates:
                    if not cand:
                        continue
                    res = self._resolve_media_entry(cand, dls, rss)
                    if res:
                        resolved_tid, resolved_title = res
                        break

        eff_rules: list[RenameRuleConfig] = []
        eligible_rule_ids: list[int] = []
        match_refs = [t_name, resolved_title or "", *(rel_files[:2])]
        if resolved_tid:
            match_refs.append(f"tmdb={resolved_tid}")
        for r in matched_rules:
            if (
                r.id is not None
                and r.source_season == r.target_season
                and self.renamer_repo.is_qb_applied(r.id, t_hash)
            ):
                continue
            tmdb_hit = bool(r.tmdb_id and resolved_tid and int(r.tmdb_id) == int(resolved_tid)) and matches_offset_qualifiers(
                r.match_pattern, match_refs
            )
            if r.tmdb_id is not None:
                if tmdb_hit:
                    eff_rules.append(replace(r, match_pattern=""))
                    if r.id is not None:
                        eligible_rule_ids.append(r.id)
                elif resolved_tid is None and r.match_pattern and any(
                    matches_offset_pattern(r.match_pattern, ref) for ref in match_refs if ref
                ):
                    eff_rules.append(replace(r, match_pattern=""))
                    if r.id is not None:
                        eligible_rule_ids.append(r.id)
            elif not r.match_pattern:
                eff_rules.append(r)
                if r.id is not None:
                    eligible_rule_ids.append(r.id)
            elif any(matches_offset_pattern(r.match_pattern, ref) for ref in match_refs if ref):
                eff_rules.append(replace(r, match_pattern=""))
                if r.id is not None:
                    eligible_rule_ids.append(r.id)
            else:
                eff_rules.append(r)

        # Guard single-season cumulative files (e.g. S02E34 on a 36-ep S01 show) against double-offset when max_source_ep=0
        if resolved_tid and self.tmdb_resolver is not None and any(
            er.mode == "offset" and er.source_season >= 2 and er.target_season == 1 and er.episode_offset > 0 and er.max_source_ep == 0
            for er in eff_rules
        ):
            guard_cat = self.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
            raw_counts = ((guard_cat or {}).get("seasons_meta") or {}).get("counts") or {}
            c1 = int(raw_counts.get("1") or 0) if isinstance(raw_counts, dict) else 0
            if c1 > 0:
                guarded_rules: list[RenameRuleConfig] = []
                for er in eff_rules:
                    if (
                        er.mode == "offset"
                        and er.source_season >= 2
                        and er.target_season == 1
                        and er.episode_offset > 0
                        and er.max_source_ep == 0
                    ):
                        safe_max = max(1, (c1 + 4) - er.episode_offset)
                        guarded_rules.append(replace(er, max_source_ep=safe_max))
                    else:
                        guarded_rules.append(er)
                eff_rules = guarded_rules

        applied_rule_ids = [
            rid
            for rid, er in zip(eligible_rule_ids, [x for x in eff_rules if x.id in set(eligible_rule_ids)], strict=False)
            if plan_qb_torrent_renames(rel_files, offset_rules=[er], tmdb_id=None)
        ]

        if resolved_tid and self.tmdb_resolver is not None:
            cat_row = None
            auto_offsets: dict[int, tuple[int, int]] = {}
            season_eps: dict[int, list[int]] = {}
            season_sample: dict[int, Any] = {}
            for rf in rel_files:
                if Path(rf).suffix.lower() not in VIDEO_EXTS:
                    continue
                rf_base = Path(rf).name
                if any(compute_new_filename(rf_base, er) is not None for er in eff_rules):
                    continue
                fp = parse_torrent_title(self._strip_tmdb_tag(rf_base))
                if not fp.episodes:
                    continue
                raw_fs = int(fp.season or 1)
                season_eps.setdefault(raw_fs, []).extend(int(e) for e in fp.episodes if int(e) > 0)
                season_sample.setdefault(raw_fs, fp)
                raw_fe = int(fp.episodes[0])
                if raw_fs >= 2 or raw_fe > 12:
                    if cat_row is None:
                        cat_row = self.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
                    if cat_row:
                        ns, ne = normalize_tmdb_season_episode(
                            raw_fs,
                            raw_fe,
                            cat_row.get("seasons_meta"),
                            show_status=str(cat_row.get("status") or ""),
                        )
                        if (ns, ne) != (raw_fs, raw_fe) and raw_fs not in auto_offsets:
                            auto_offsets[raw_fs] = (ns, ne - raw_fe)
            for s_src, (s_dst, ep_off) in auto_offsets.items():
                year_src = ""
                year_dst = ""
                for er in eff_rules:
                    if er.mode == "offset" and er.source_season == s_src and er.source_year and er.target_year:
                        year_src = er.source_year
                        year_dst = er.target_year
                        break
                eff_rules.append(
                    RenameRuleConfig(
                        id=None,
                        name=f"auto_tmdb_cumulative_S{s_src}",
                        scan_dir="",
                        match_pattern="",
                        mode="offset",
                        source_season=s_src,
                        target_season=s_dst,
                        episode_offset=ep_off,
                        episode_pad_width=2,
                        source_year=year_src,
                        target_year=year_dst,
                        apply_scope="file" if applied_rule_ids else "both",
                    )
                )
            if not applied_rule_ids:
                for raw_fs, eps_for_s in season_eps.items():
                    if raw_fs < 2 or raw_fs in auto_offsets or not eps_for_s:
                        continue
                    if cat_row is None:
                        cat_row = self.tmdb_resolver.ensure_seasons_meta(int(resolved_tid), "tv")
                    if not cat_row or int(cat_row.get("number_of_seasons") or 0) != 1:
                        continue
                    sample_fp = season_sample[raw_fs]
                    pub_date: Any = None
                    rss_pool = all_rss if all_rss is not None else (
                        self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
                    )
                    clean_t_key = norm_title(self._strip_tmdb_tag(t_name))
                    for rss_row in rss_pool or []:
                        r_raw = str(rss_row.get("raw_title") or "")
                        if not r_raw:
                            continue
                        r_tid = rss_row.get("tmdb_id")
                        if (r_tid and int(r_tid) == int(resolved_tid)) or (
                            clean_t_key and norm_title(r_raw) == clean_t_key
                        ):
                            rp = parse_torrent_title(r_raw)
                            if int(rp.season or 1) == raw_fs and (set(rp.episodes or []) & set(eps_for_s)):
                                pub_date = rss_row.get("pub_date")
                                if pub_date:
                                    break
                    if not pub_date:
                        pub_date = getattr(torrent, "added_on", None)
                    uniq_eps = sorted(set(eps_for_s))
                    rule_row, _ = ensure_auto_single_season_offset_rule(
                        renamer_repo=self.renamer_repo,
                        tmdb_resolver=self.tmdb_resolver,
                        tmdb_id=int(resolved_tid),
                        tmdb_kind="tv",
                        raw_season=raw_fs,
                        raw_episodes=uniq_eps,
                        text_candidates=match_refs,
                        title_en=sample_fp.title_en,
                        title_cn=sample_fp.title_cn,
                        main_title=sample_fp.main_title,
                        pub_date=pub_date,
                        source_year=sample_fp.year,
                        is_complete_pack=(len(uniq_eps) >= 2),
                        pack_episode_count=len(uniq_eps),
                        persist=persist_auto_rules,
                    )
                    if rule_row:
                        cfg_rule = replace(self._row_to_config(rule_row), match_pattern="")
                        eff_rules.append(cfg_rule)
                        if rule_row.get("id") is not None:
                            applied_rule_ids.append(int(rule_row["id"]))

        planned = plan_qb_torrent_renames(
            rel_files,
            offset_rules=eff_rules,
            tmdb_id=resolved_tid if (tmdb_enabled and tmdb_dir_ok) else None,
            rename_files=bool(cfg.get("rename_files", True)),
            rename_folder=bool(cfg.get("rename_folder", True)),
            tag_style=str(cfg.get("tag_style") or "replace_group"),
        )
        ops = [
            {
                "title": resolved_title or t_name,
                "tmdb_id": resolved_tid,
                "old_path": old_rel,
                "new_path": new_rel,
                "is_dir": is_dir,
            }
            for old_rel, new_rel, is_dir in planned
        ]
        return resolved_tid, ops, applied_rule_ids

    def rename_torrent_pre_download(
        self,
        client_cfg: dict[str, Any],
        torrent: Any,
        *,
        known_tmdb_id: int | None = None,
        manual_override: bool = False,
        dry_run: bool | None = None,
        all_downloads: list[dict[str, Any]] | None = None,
        all_rss: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Rename a paused torrent's files and folder via QB API before starting download."""
        with self._run_lock:
            eff_dry_run = bool(self.settings_repo.get("mode").get("renamer_dry_run", True)) if dry_run is None else bool(dry_run)
            t_hash = str(getattr(torrent, "hash", "") or "")
            save_path = (getattr(torrent, "save_path", "") or "").replace("\\", "/").rstrip("/")
            resolved_tid, ops, applied_rule_ids = self._plan_qb_torrent_ops(
                client_cfg,
                torrent,
                known_tmdb_id=known_tmdb_id,
                manual_override=manual_override,
                all_downloads=all_downloads,
                all_rss=all_rss,
                persist_auto_rules=not eff_dry_run,
            )
            executed = 0
            failed = 0
            out: list[dict[str, Any]] = []
            file_ops = [op for op in ops if not bool(op["is_dir"])]
            dir_ops = [op for op in ops if bool(op["is_dir"])]
            for op in file_ops:
                old_rel, new_rel = op["old_path"], op["new_path"]
                out.append({**op, "rule": "下载前自动重命名", "dry_run": eff_dry_run})
                if eff_dry_run:
                    continue
                try:
                    self.qb_pool.rename_file(client_cfg, t_hash, old_rel, new_rel)
                    self.renamer_repo.add_history(None, old_rel, new_rel, "renamed")
                    executed += 1
                except Exception as exc:
                    self.renamer_repo.add_history(None, old_rel, new_rel, "failed", str(exc))
                    failed += 1
            if not eff_dry_run and file_ops and dir_ops and executed > 0:
                # Let libtorrent's async disk I/O thread commit file renames before renaming parent folder
                time.sleep(0.3)
            for op in dir_ops:
                old_rel, new_rel = op["old_path"], op["new_path"]
                out.append({**op, "rule": "下载前自动重命名", "dry_run": eff_dry_run})
                if eff_dry_run:
                    continue
                try:
                    self.qb_pool.rename_folder(client_cfg, t_hash, old_rel, new_rel)
                    self.renamer_repo.add_history(None, old_rel, new_rel, "renamed")
                    executed += 1
                except Exception as exc:
                    self.renamer_repo.add_history(None, old_rel, new_rel, "failed", str(exc))
                    failed += 1
            if not eff_dry_run and executed > 0 and applied_rule_ids:
                for rid in applied_rule_ids:
                    self.renamer_repo.mark_applied(rid, f"qb:{t_hash.lower()}")
                    for op in ops:
                        if not op["is_dir"] and save_path:
                            full_new = Path(save_path, op["new_path"]).as_posix()
                            self.renamer_repo.mark_applied(rid, full_new, self._file_inode_key(full_new))
            if not eff_dry_run and failed == 0 and t_hash:
                tmdb_enabled = bool(self._tmdb_rename_cfg().get("enabled", True))
                if resolved_tid is not None or not tmdb_enabled:
                    verified_clean = True
                    if executed > 0 and file_ops:
                        try:
                            post_files = {
                                str(getattr(f, "name", "") or "").replace("\\", "/").strip("/")
                                for f in self.qb_pool.list_torrent_files(client_cfg, t_hash)
                                if getattr(f, "name", "")
                            }
                            if post_files:
                                old_basenames = {Path(op["old_path"]).name for op in file_ops}
                                cur_basenames = {Path(p).name for p in post_files}
                                if old_basenames & cur_basenames:
                                    verified_clean = False
                        except Exception:
                            verified_clean = False
                    if verified_clean:
                        self._verified_clean_hashes.add(t_hash.lower())
                        self._unidentified_retry_after.pop(t_hash.lower(), None)
            return {
                "matched": len(ops),
                "executed": executed,
                "failed": failed,
                "tmdb_id": resolved_tid,
                "ops": out,
            }

    def preview_qb_pre_download(self) -> list[dict[str, Any]]:
        """Preview pending renames across torrents in chase targets and configured TMDB scan_dirs."""
        chase_targets = list_chase_targets(self.settings_repo)
        scan_keys = self._explicit_scan_dir_keys()
        all_downloads = self.downloads_repo.list_with_tmdb() if self.downloads_repo else []
        all_rss = self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
        ops: list[dict[str, Any]] = []
        for client_cfg in self.qb_repo.list_clients(enabled_only=True):
            cname = client_cfg["name"]
            if not self.is_client_in_rename_scope(chase_targets, cname, scan_keys):
                continue
            try:
                torrents = self.qb_pool.list_torrents(client_cfg)
            except Exception:
                continue
            for t in torrents:
                in_chase = is_torrent_in_chase_scope(chase_targets, cname, t)
                if not (in_chase or self.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys)):
                    continue
                t_hash = str(getattr(t, "hash", "") or "")
                if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                    continue
                t_state = str(getattr(t, "state", "") or "")
                if t_state not in _QB_SKIP_RENAME_STATES:
                    _, t_ops, _ = self._plan_qb_torrent_ops(
                        client_cfg,
                        t,
                        all_downloads=all_downloads,
                        all_rss=all_rss,
                        persist_auto_rules=False,
                    )
                    ops.extend(t_ops)
        return ops

    def run_qb_pre_download(self, *, dry_run: bool) -> dict[str, Any]:
        """Execute or simulate renames for chase targets and configured non-chase TMDB scan_dirs."""
        chase_targets = list_chase_targets(self.settings_repo)
        scan_keys = self._explicit_scan_dir_keys()
        all_downloads: list[dict[str, Any]] | None = None
        all_rss: list[dict[str, Any]] | None = None
        tmdb_enabled = bool(self._tmdb_rename_cfg().get("enabled", True))
        now_mono = time.monotonic()
        matched = 0
        executed = 0
        failed = 0
        ops: list[dict[str, Any]] = []
        for client_cfg in self.qb_repo.list_clients(enabled_only=True):
            cname = client_cfg["name"]
            if not self.is_client_in_rename_scope(chase_targets, cname, scan_keys):
                continue
            try:
                torrents = self.qb_pool.list_torrents(client_cfg)
            except Exception:
                continue
            for t in torrents:
                in_chase = is_torrent_in_chase_scope(chase_targets, cname, t)
                if not (in_chase or self.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys)):
                    continue
                t_hash = str(getattr(t, "hash", "") or "")
                h_low = t_hash.lower()
                if not dry_run and h_low:
                    if h_low in self._verified_clean_hashes:
                        continue
                    if now_mono < self._unidentified_retry_after.get(h_low, 0.0):
                        continue
                if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                    continue
                t_state = str(getattr(t, "state", "") or "")
                if t_state not in _QB_SKIP_RENAME_STATES:
                    if all_downloads is None:
                        all_downloads = self.downloads_repo.list_with_tmdb() if self.downloads_repo else []
                    if all_rss is None:
                        all_rss = self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
                    res = self.rename_torrent_pre_download(
                        client_cfg,
                        t,
                        dry_run=dry_run,
                        all_downloads=all_downloads,
                        all_rss=all_rss,
                    )
                    matched += int(res["matched"])
                    executed += int(res["executed"])
                    failed += int(res["failed"])
                    ops.extend(res["ops"])
                    if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                        if h_low:
                            self._verified_clean_hashes.add(h_low)
                            self._unidentified_retry_after.pop(h_low, None)
                    elif not dry_run and res.get("tmdb_id") is None and tmdb_enabled:
                        if h_low:
                            self._unidentified_retry_after[h_low] = now_mono + 300.0
                        if in_chase:
                            self._record_unidentified_torrent(client_cfg, t)
        return {"matched": matched, "executed": executed, "failed": failed, "ops": ops}

    def _record_unidentified_torrent(self, client_cfg: dict[str, Any], torrent: Any) -> bool:
        """Surface unidentified in-scope torrents in pending_identifications for manual confirmation."""
        if self.pending_ident_repo is None or self.tmdb_resolver is None:
            return False
        t_hash = str(getattr(torrent, "hash", "") or "").strip()
        t_name = str(getattr(torrent, "name", "") or "").strip()
        client_name = str(client_cfg.get("name") or "")
        if not t_hash or not t_name or has_tmdb_tag(t_name):
            return False
        if self.pending_ident_repo.is_hash_held(t_hash):
            return False
        if hasattr(self.pending_ident_repo, "is_hash_dismissed") and self.pending_ident_repo.is_hash_dismissed(t_hash):
            return False
        if self.downloads_repo is not None:
            dl_rec = self.downloads_repo.find_by_hash(t_hash)
            if dl_rec and dl_rec.get("tmdb_id"):
                return False
        try:
            inner_files = self.qb_pool.list_torrent_files(client_cfg, t_hash)
            if any(has_tmdb_tag(str(getattr(f, "name", "") or "")) for f in inner_files):
                return False
        except Exception:
            pass

        parsed = parse_torrent_title(t_name)
        if parsed.media_type == "short_drama":
            return False
        if not parsed.all_title_candidates and not parsed.main_title:
            return False

        is_likely_movie = (
            parsed.media_type == "movie"
            or (
                parsed.media_type == "unknown"
                and parsed.season is None
                and not parsed.episodes
                and not parsed.is_complete_pack
            )
        )
        res = self.tmdb_resolver.resolve_parsed(
            replace(parsed, media_type="movie") if is_likely_movie else parsed,
            allow_api=True,
        )
        if res.get("confident") and res.get("tmdb_id"):
            return False

        guess = parsed.title_cn or parsed.title_en or parsed.main_title or t_name
        nk = norm_title(guess) or t_hash.lower()
        if parsed.year and nk != t_hash.lower():
            nk = f"{nk}:{parsed.year}"
        self.pending_ident_repo.upsert_pending(
            {
                "norm_key": nk,
                "torrent_hash": t_hash,
                "qb_client": client_name,
                "raw_title": t_name,
                "title_guess": guess,
                "title_en": parsed.title_en or "",
                "year": parsed.year,
                "category": "movie" if is_likely_movie else (res.get("category") or "tv"),
                "candidates": res.get("candidates") or [],
                "reason": res.get("reason") or "TMDB 未高置信匹配",
            }
        )
        return True

    def watch_new_torrents(self) -> dict[str, Any]:
        """Lightweight 3s incremental watcher to rename newly added or active in-scope torrents immediately."""
        if not self._run_lock.acquire(blocking=False):
            return {"skipped_busy": True}
        try:
            dry_run = bool(self.settings_repo.get("mode").get("renamer_dry_run", True))
            tmdb_enabled = bool(self._tmdb_rename_cfg().get("enabled", True))
            chase_targets = list_chase_targets(self.settings_repo)
            scan_keys = self._explicit_scan_dir_keys()
            now_mono = time.monotonic()
            all_downloads: list[dict[str, Any]] | None = None
            all_rss: list[dict[str, Any]] | None = None
            seen_hashes: set[str] = set()
            checked_clients: set[str] = set()
            all_clients_ok = True
            matched = 0
            executed = 0
            failed = 0

            for client_cfg in self.qb_repo.list_clients(enabled_only=True):
                cname = client_cfg["name"]
                if not self.is_client_in_rename_scope(chase_targets, cname, scan_keys):
                    continue
                try:
                    torrents = self.qb_pool.list_torrents(client_cfg)
                except Exception:
                    all_clients_ok = False
                    continue
                checked_clients.add(cname)
                for t in torrents:
                    t_hash = str(getattr(t, "hash", "") or "").strip()
                    if not t_hash:
                        continue
                    h_low = t_hash.lower()
                    seen_hashes.add(h_low)
                    if h_low in self._verified_clean_hashes:
                        continue
                    if not self.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys):
                        self._verified_clean_hashes.add(h_low)
                        continue
                    if now_mono < self._unidentified_retry_after.get(h_low, 0.0):
                        continue
                    if self.pending_ident_repo and self.pending_ident_repo.is_hash_held(t_hash):
                        # Fast local auto-heal when fixed parser or learned mapping can now identify the torrent
                        healed = False
                        if not dry_run and self.tmdb_resolver is not None:
                            t_nm = str(getattr(t, "name", "") or "").strip()
                            if t_nm:
                                lp = parse_torrent_title(self._strip_tmdb_tag(t_nm))
                                lr = self.tmdb_resolver.resolve_parsed(lp, allow_api=False)
                                if lr.get("confident") and lr.get("tmdb_id"):
                                    self.pending_ident_repo.dismiss_by_hash(t_hash)
                                    healed = True
                        if not healed:
                            continue
                    t_state = str(getattr(t, "state", "") or "")
                    if t_state in _QB_SKIP_RENAME_STATES:
                        continue
                    if all_downloads is None:
                        all_downloads = self.downloads_repo.list_with_tmdb() if self.downloads_repo else []
                    if all_rss is None:
                        all_rss = self.rss_items_repo.list(limit=800) if self.rss_items_repo else []
                    res = self.rename_torrent_pre_download(
                        client_cfg,
                        t,
                        dry_run=dry_run,
                        all_downloads=all_downloads,
                        all_rss=all_rss,
                    )
                    matched += int(res["matched"])
                    executed += int(res["executed"])
                    failed += int(res["failed"])
                    if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                        self._verified_clean_hashes.add(h_low)
                        self._unidentified_retry_after.pop(h_low, None)
                    elif res.get("tmdb_id") is None and tmdb_enabled:
                        self._unidentified_retry_after[h_low] = now_mono + 300.0
                        if not dry_run and is_torrent_in_chase_scope(chase_targets, cname, t):
                            self._record_unidentified_torrent(client_cfg, t)

            if all_clients_ok:
                self._verified_clean_hashes.intersection_update(seen_hashes)
                for stale_h in list(self._unidentified_retry_after):
                    if stale_h not in seen_hashes:
                        self._unidentified_retry_after.pop(stale_h, None)
                if not dry_run and self.pending_ident_repo is not None:
                    for prow in self.pending_ident_repo.list(status="pending"):
                        ph = str(prow.get("torrent_hash") or "").strip().lower()
                        pc = str(prow.get("qb_client") or "")
                        if ph and pc in checked_clients and ph not in seen_hashes:
                            self.pending_ident_repo.dismiss_by_hash(ph)
            return {"dry_run": dry_run, "matched": matched, "executed": executed, "failed": failed}
        finally:
            self._run_lock.release()

    def rename_torrent_by_hash(self, torrent_hash: str) -> dict[str, Any]:
        """Immediately inspect and rename a single torrent triggered by qBittorrent add hook."""
        target_h = (torrent_hash or "").strip().lower()
        if len(target_h) < 32:
            return {"matched": 0, "executed": 0, "failed": 0}
        chase_targets = list_chase_targets(self.settings_repo)
        scan_keys = self._explicit_scan_dir_keys()
        dry_run = bool(self.settings_repo.get("mode").get("renamer_dry_run", True))
        tmdb_enabled = bool(self._tmdb_rename_cfg().get("enabled", True))
        clients = [
            cfg
            for cfg in self.qb_repo.list_clients(enabled_only=True)
            if self.is_client_in_rename_scope(chase_targets, cfg["name"], scan_keys)
        ]
        if not clients:
            return {"matched": 0, "executed": 0, "failed": 0}

        for delay in (0.0, 0.3, 0.7, 1.2):
            if delay > 0:
                time.sleep(delay)
            for client_cfg in clients:
                cname = client_cfg["name"]
                try:
                    torrents = self.qb_pool.list_torrents(client_cfg)
                except Exception:
                    continue
                t = next((item for item in torrents if str(getattr(item, "hash", "") or "").lower() == target_h), None)
                if t is None:
                    continue
                if not self.is_torrent_in_rename_scope(chase_targets, cname, t, scan_keys):
                    return {"matched": 0, "executed": 0, "failed": 0, "skipped": "not_in_rename_scope"}
                t_state = str(getattr(t, "state", "") or "")
                if t_state in ("metaDL", "checkingResumeData", "allocating"):
                    break
                with self._run_lock:
                    self._verified_clean_hashes.discard(target_h)
                    self._unidentified_retry_after.pop(target_h, None)
                    res = self.rename_torrent_pre_download(client_cfg, t, dry_run=dry_run)
                    if not dry_run and int(res["failed"]) == 0 and (res.get("tmdb_id") is not None or not tmdb_enabled):
                        self._verified_clean_hashes.add(target_h)
                    elif res.get("tmdb_id") is None and tmdb_enabled:
                        self._unidentified_retry_after[target_h] = time.monotonic() + 300.0
                        if not dry_run and is_torrent_in_chase_scope(chase_targets, cname, t):
                            self._record_unidentified_torrent(client_cfg, t)
                    return res
        return {"matched": 0, "executed": 0, "failed": 0}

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
            else (
                self._non_chase_guard(chase_targets, scan_keys)
                if target_dir is None
                else (set(), set(), set(), set(), set())
            )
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
                        has_tmdb_tag(os.path.basename(fp)) or Path(fp).suffix.lower() not in media_exts
                        for fp in file_paths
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
                    ops.append(
                        {"title": title, "tmdb_id": tmdb_id, "old_path": old_p, "new_path": new_p, "is_dir": op_is_dir}
                    )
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
        old_p = Path(old_path).as_posix()
        new_p = Path(new_path).as_posix()
        canon_old = canonical_dir_key(old_p)
        canon_new = canonical_dir_key(new_p)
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
                save_path = (getattr(t, "save_path", "") or "").replace("\\", "/").rstrip("/")
                canon_save = canonical_dir_key(save_path)
                if not canon_save or not canon_old.startswith(canon_save + "/"):
                    continue
                rel_old = canon_old[len(canon_save) + 1 :]
                rel_new = canon_new[len(canon_save) + 1 :]
                top_entry = rel_old.split("/", 1)[0]
                t_name = str(getattr(t, "name", "") or "").strip()
                cp_canon = canonical_dir_key(str(getattr(t, "content_path", "") or ""))
                is_owner = (t_name and top_entry == t_name) or (
                    cp_canon
                    and (
                        canon_old == cp_canon
                        or canon_old.startswith(cp_canon + "/")
                        or cp_canon.startswith(canon_old + "/")
                    )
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
        executed = 0
        failed = 0
        out: list[dict[str, Any]] = []
        torrents_cache: dict[str, tuple[dict[str, Any], list[Any]]] = {}
        for op in ops:
            old_path, new_path, is_dir = op["old_path"], op["new_path"], bool(op["is_dir"])
            out.append({**op, "rule": rule_name, "dry_run": dry_run})
            if dry_run:
                continue
            try:
                ok_qb, owned_by_qb = (
                    self._try_qb_rename(
                        old_path,
                        new_path,
                        is_dir,
                        chase_only=False,
                        torrents_cache=torrents_cache,
                    )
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
                        if not os.path.exists(new_path):
                            raise RuntimeError("重命名后目标文件未出现")
                    elif os.path.exists(new_path):
                        out[-1]["outcome"] = "already_done"
                        if rule_id is not None:
                            self.renamer_repo.mark_applied(rule_id, new_path, self._file_inode_key(new_path))
                        continue
                    else:
                        raise FileNotFoundError(f"源文件不存在，无法重命名: {os.path.basename(old_path)}")
                self.renamer_repo.add_history(rule_id, old_path, new_path, "renamed")
                if rule_id is not None:
                    self.renamer_repo.mark_applied(rule_id, new_path, self._file_inode_key(new_path))
                out[-1]["outcome"] = "renamed"
                executed += 1
            except Exception as exc:
                self.renamer_repo.add_history(rule_id, old_path, new_path, "failed", str(exc))
                out[-1]["outcome"] = "failed"
                out[-1]["error"] = str(exc)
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
            files = []
            dirs = []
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
                    os.path.join(root, fn)
                    for fn in filenames
                    if f"{norm_root}/{fn}".rstrip("/") not in non_chase_paths
                )
            if dir_walk_cache is not None:
                dir_walk_cache[walk_key] = (files, dirs)
        applied_paths, applied_inodes = self.renamer_repo.get_applied_markers(rule_id)
        out: list[dict[str, Any]] = []
        if cfg.tmdb_id and cfg.match_pattern:
            matched_files = [
                f
                for f in files
                if extract_tmdb_id_from_text(f) == int(cfg.tmdb_id)
                and matches_offset_qualifiers(cfg.match_pattern, [f])
            ]
            matched_dirs = [
                d
                for d in dirs
                if extract_tmdb_id_from_text(d) == int(cfg.tmdb_id)
                and matches_offset_qualifiers(cfg.match_pattern, [d])
            ]
            # Standard pattern matching + extra tmdb_id-matched entries carrying English names
            seen_o: set[str] = set()
            planned = list(plan_renames_from_paths(files, dirs, cfg))
            for o, _, _ in planned:
                seen_o.add(o)
            if matched_files or matched_dirs:
                no_pat_cfg = replace(cfg, match_pattern="")
                for o, n, d in plan_renames_from_paths(matched_files, matched_dirs, no_pat_cfg):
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
        total_ops = 0
        executed = 0
        failed = 0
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
                int(row["id"]),
                target_dir=target_dir,
                non_chase_guard=shared_guard,
                dir_walk_cache=dir_walk_cache,
            )
            total_ops += len(ops)
            ex, fl, items = self._execute_ops(
                ops,
                rule_id=int(row["id"]),
                rule_name=row["name"],
                use_qb_api_first=bool(row.get("use_qb_api_first", True)),
                dry_run=dry_run,
            )
            if not dry_run and ex > 0:
                dir_walk_cache.clear()
            executed += ex
            failed += fl
            previews.extend(items)

        if tmdb_enabled:
            ops = self.preview_tmdb_tag(
                target_dir=target_dir,
                include_qb=False,
                non_chase_guard=shared_guard if target_dir is None else None,
            )
            total_ops += len(ops)
            ex, fl, items = self._execute_ops(
                ops,
                rule_id=None,
                rule_name="TMDB 自动编号",
                use_qb_api_first=bool(cfg.get("use_qb_api_first", True)),
                dry_run=dry_run,
            )
            executed += ex
            failed += fl
            previews.extend(items)

        return {"dry_run": dry_run, "matched": total_ops, "executed": executed, "failed": failed, "ops": previews}

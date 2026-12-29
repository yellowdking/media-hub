"""Filename inspection, manual TMDB resolution/rebinding, and pending hold resumption."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from app.clients.qbittorrent import QbClientPool
from app.db.repos import (
    DownloadsRepo,
    PendingIdentRepo,
    QbRepo,
    RenamerRepo,
    RssItemsRepo,
    SettingsRepo,
    SubscriptionsRepo,
    TmdbCatalogRepo,
)
from app.domain.episode_mapping import map_episode_with_offset_rules
from app.domain.models import ParsedTorrent, norm_title
from app.domain.parser import is_valid_title_alias, parse_torrent_title
from app.domain.renamer_logic import (
    SUB_EXTS,
    VIDEO_EXTS,
    append_tmdb_tag_to_filename,
    append_tmdb_tag_to_folder,
    strip_tmdb_tag,
)
from app.domain.spec import build_spec_profile
from app.services.auto_offset import ensure_auto_single_season_offset_rule
from app.services.tmdb_resolver import TmdbResolver

logger = logging.getLogger(__name__)


def _clean_manual_keys_from_parsed(parsed: ParsedTorrent) -> list[str]:
    """Extract clean title keys for permanent TMDB bindings without release specs or bare colon prefixes."""
    raw_cands: list[str] = []
    title_cn = (parsed.title_cn or "").strip()
    if title_cn:
        raw_cands.append(title_cn)
    for alias in parsed.cn_aliases:
        a = (alias or "").strip()
        if not a:
            continue
        if title_cn and (title_cn.startswith(a + ":") or title_cn.startswith(a + "：")):
            continue
        raw_cands.append(a)
    if parsed.title_en:
        raw_cands.append(parsed.title_en)

    clean_keys = [
        norm_title(c)
        for c in raw_cands
        if is_valid_title_alias(c) and norm_title(c)
    ]
    if not clean_keys and parsed.main_title and is_valid_title_alias(parsed.main_title):
        nk = norm_title(parsed.main_title)
        if nk:
            clean_keys.append(nk)
    return list(dict.fromkeys(clean_keys))


class IdentificationService:
    """Inspect torrent titles, learn manual TMDB mappings, and resume held qBittorrent tasks."""

    def __init__(
        self,
        *,
        settings_repo: SettingsRepo,
        rss_items_repo: RssItemsRepo,
        catalog_repo: TmdbCatalogRepo,
        pending_ident_repo: PendingIdentRepo,
        downloads_repo: DownloadsRepo,
        qb_repo: QbRepo,
        qb_pool: QbClientPool,
        tmdb_resolver: TmdbResolver,
        subs_repo: SubscriptionsRepo | None = None,
        renamer_repo: RenamerRepo | None = None,
    ) -> None:
        self.settings_repo = settings_repo
        self.rss_items_repo = rss_items_repo
        self.catalog_repo = catalog_repo
        self.pending_ident_repo = pending_ident_repo
        self.downloads_repo = downloads_repo
        self.qb_repo = qb_repo
        self.qb_pool = qb_pool
        self.tmdb_resolver = tmdb_resolver
        self.subs_repo = subs_repo
        self.renamer_repo = renamer_repo
        self.qb_manager_service: Any = None
        self.renamer_service: Any = None

    def inspect_filename(self, raw_text: str) -> dict[str, Any]:
        """Parse and inspect TMDB recognition result for any filename or RSS title."""
        text = (raw_text or "").strip()
        if not text:
            raise ValueError("请输入文件名或种子标题")

        clean_text = strip_tmdb_tag(text)
        parsed = parse_torrent_title(clean_text)
        resolved = self.tmdb_resolver.resolve_parsed(parsed, allow_api=True)

        base_keys = list(
            dict.fromkeys([norm_title(c) for c in [*parsed.all_title_candidates, parsed.main_title] if norm_title(c)])
        )
        year_keys = [f"{k}:{parsed.year}" for k in base_keys] if parsed.year else []
        norm_keys = [*year_keys, *base_keys]

        matched = bool(resolved.get("confident") and resolved.get("tmdb_id"))
        tid = int(resolved["tmdb_id"]) if matched else None
        tkind = str(resolved.get("tmdb_kind") or ("movie" if parsed.media_type == "movie" else "tv"))
        eff_cat = str(resolved.get("category") or (parsed.media_type if parsed.media_type != "unknown" else "tv"))
        spec = build_spec_profile(parsed, eff_cat)

        cat_row = self.catalog_repo.get(tid, tkind) if (tid and tkind) else None
        poster_path = (resolved.get("poster_path") or (cat_row or {}).get("poster_path") or "").strip()
        poster_url = f"/api/wall/poster/tmdb?path={quote(poster_path, safe='')}" if poster_path else ""

        rename_cfg = self.settings_repo.get("tmdb_rename")
        tag_style = str(rename_cfg.get("tag_style") or "replace_group")
        rename_preview = ""
        if tid:
            suffix = Path(clean_text).suffix.lower()
            if suffix in VIDEO_EXTS or suffix in SUB_EXTS:
                rename_preview = append_tmdb_tag_to_filename(clean_text, tid, tag_style=tag_style) or clean_text
            else:
                rename_preview = append_tmdb_tag_to_folder(clean_text, tid, tag_style=tag_style) or clean_text

        ep_code = ""
        if parsed.episodes:
            ep_code = f"S{int(parsed.season or 1):02d}E{int(parsed.episodes[0]):02d}"
            if len(parsed.episodes) > 1:
                ep_code += f"-E{int(parsed.episodes[-1]):02d}"

        return {
            "raw_text": text,
            "clean_text": clean_text,
            "matched": matched,
            "tmdb_id": tid,
            "tmdb_kind": tkind,
            "category": eff_cat,
            "title": str(resolved.get("title") or parsed.title_cn or parsed.title_en or parsed.main_title or clean_text),
            "original_title": str((cat_row or {}).get("original_title") or parsed.title_en or ""),
            "year": (cat_row or {}).get("year") or parsed.year,
            "poster_url": poster_url,
            "source": str(resolved.get("source") or ""),
            "reason": str(resolved.get("reason") or ""),
            "rename_preview": rename_preview,
            "norm_keys": norm_keys,
            "parsed": {
                "title_cn": parsed.title_cn,
                "title_en": parsed.title_en,
                "main_title": parsed.main_title,
                "year": parsed.year,
                "season": parsed.season,
                "episodes": parsed.episodes,
                "ep_code": ep_code,
                "media_type": parsed.media_type,
                "spec_label": spec.label,
            },
            "candidates": resolved.get("candidates") or [],
        }

    def resolve_identification(
        self,
        *,
        tmdb_id: int,
        tmdb_kind: str = "tv",
        category: str = "",
        ident_id: int | None = None,
        norm_key: str = "",
        guid_keys: list[str] | None = None,
        old_tmdb_id: int | None = None,
        old_tmdb_kind: str = "",
        raw_text: str = "",
        override_existing: bool = False,
        resume_now: bool = False,
    ) -> dict[str, Any]:
        """Bind TMDB ID permanently across pending QB holds, unrecognized RSS items, filename corrections, or rebinding."""
        norm_keys: list[str] = [norm_key] if norm_key else []
        title_cn = ""
        title_en = ""
        parsed_year: int | None = None
        offset_samples: list[tuple[ParsedTorrent, str, Any]] = []

        if raw_text.strip():
            clean_raw = strip_tmdb_tag(raw_text.strip())
            rp = parse_torrent_title(clean_raw)
            norm_keys.extend(_clean_manual_keys_from_parsed(rp))
            title_cn = title_cn or rp.title_cn
            title_en = title_en or rp.title_en
            parsed_year = rp.year
            offset_samples.append((rp, clean_raw, None))

        if ident_id is not None:
            item = self.pending_ident_repo.get(ident_id)
            if not item:
                raise ValueError("待识别记录不存在")
            parsed = parse_torrent_title(item["raw_title"])
            ident_extra = [
                norm_title(item.get("title_guess") or ""),
                norm_title(item.get("title_en") or ""),
                *_clean_manual_keys_from_parsed(parsed),
            ]
            if is_valid_title_alias(item["norm_key"]):
                norm_keys.append(item["norm_key"])
            norm_keys.extend(k for k in ident_extra if is_valid_title_alias(k))
            title_cn = item.get("title_guess") or parsed.title_cn
            title_en = item.get("title_en") or parsed.title_en
            parsed_year = parsed_year or item.get("year") or parsed.year
            norm_key = item["norm_key"]
            offset_samples.append((parsed, item["raw_title"], item.get("created_at")))

        if guid_keys:
            for gk in guid_keys[:10]:
                r = self.rss_items_repo.get(gk)
                if r:
                    p = parse_torrent_title(r["raw_title"])
                    norm_keys.extend(_clean_manual_keys_from_parsed(p))
                    if not title_cn:
                        title_cn = p.title_cn
                    if not title_en:
                        title_en = p.title_en
                    parsed_year = parsed_year or p.year
                    offset_samples.append((p, r["raw_title"], r.get("pub_date")))
            self.rss_items_repo.bind_tmdb_for_guid_keys(guid_keys, int(tmdb_id), tmdb_kind)

        is_true_rebind = (
            old_tmdb_id is not None
            and bool(old_tmdb_kind)
            and (int(old_tmdb_id) != int(tmdb_id) or old_tmdb_kind != tmdb_kind)
        )
        if is_true_rebind and old_tmdb_id is not None:
            rebind_raws = [
                *self.rss_items_repo.list_titles_for_tmdb(int(old_tmdb_id), old_tmdb_kind),
                *(r["raw_title"] for r in self.downloads_repo.list_by_tmdb(int(old_tmdb_id), old_tmdb_kind)),
            ]
            for rt in rebind_raws:
                p = parse_torrent_title(strip_tmdb_tag(rt))
                norm_keys.extend(_clean_manual_keys_from_parsed(p))
                if not title_cn and p.title_cn:
                    title_cn = p.title_cn
                if not title_en and p.title_en:
                    title_en = p.title_en
                parsed_year = parsed_year or p.year
                offset_samples.append((p, rt, None))
            override_existing = True
            self.rss_items_repo.rebind_tmdb(int(old_tmdb_id), old_tmdb_kind, int(tmdb_id), tmdb_kind)
        elif old_tmdb_id is not None and old_tmdb_kind:
            self.rss_items_repo.rebind_tmdb(int(old_tmdb_id), old_tmdb_kind, int(tmdb_id), tmdb_kind)

        raw_dedup = list(dict.fromkeys(k for k in norm_keys if k))
        clean_dedup = [k for k in raw_dedup if is_valid_title_alias(k)]
        dedup_keys = clean_dedup or raw_dedup
        learned = self.tmdb_resolver.learn_manual_mapping(
            norm_keys=dedup_keys,
            tmdb_id=int(tmdb_id),
            tmdb_kind=tmdb_kind,
            category=category,
            title_cn=title_cn,
            title_en=title_en,
            year=parsed_year,
        )

        auto_offset_rules: list[dict[str, Any]] = []
        if tmdb_kind == "tv" and self.renamer_repo is not None and offset_samples:
            by_season: dict[int, list[tuple[ParsedTorrent, str, Any]]] = {}
            for sp_p, sp_raw, sp_pub in offset_samples:
                sp_s = int(sp_p.season or 1)
                if sp_s >= 2:
                    by_season.setdefault(sp_s, []).append((sp_p, sp_raw, sp_pub))
            for sp_s, grp_samples in by_season.items():
                agg_eps = sorted({int(e) for p_i, _, _ in grp_samples for e in (p_i.episodes or []) if int(e) > 0})
                first_p, first_raw, _ = grp_samples[0]
                pub_d = next((pd for _, _, pd in grp_samples if pd), None)
                is_pack = any(p_i.is_complete_pack for p_i, _, _ in grp_samples)
                pack_cnt = max((int(p_i.pack_episode_count or 0) for p_i, _, _ in grp_samples), default=0)
                text_cands = [first_p.main_title, *(rw for _, rw, _ in grp_samples[:5])]
                rule_row, created_new = ensure_auto_single_season_offset_rule(
                    renamer_repo=self.renamer_repo,
                    tmdb_resolver=self.tmdb_resolver,
                    tmdb_id=int(tmdb_id),
                    tmdb_kind=tmdb_kind,
                    raw_season=sp_s,
                    raw_episodes=agg_eps,
                    text_candidates=text_cands,
                    title_en=first_p.title_en or title_en,
                    title_cn=first_p.title_cn or title_cn,
                    main_title=first_p.main_title,
                    pub_date=pub_d,
                    source_year=first_p.year or parsed_year,
                    is_complete_pack=is_pack,
                    pack_episode_count=pack_cnt,
                    parsed_media_type=category,
                    persist=True,
                )
                if rule_row and created_new:
                    auto_offset_rules.append(rule_row)

        if self.renamer_service is not None and hasattr(self.renamer_service, "invalidate_cache"):
            self.renamer_service.invalidate_cache()

        def _sync_download_record_offset(dl_rec: dict[str, Any] | None) -> None:
            if not dl_rec or tmdb_kind != "tv" or self.renamer_repo is None:
                return
            cur_s = int(dl_rec.get("season") or 1)
            cur_eps = [int(e) for e in (dl_rec.get("episodes") or []) if int(e) > 0]
            if cur_s < 2 or not cur_eps:
                return
            enabled_rules = self.renamer_repo.list_rules(enabled_only=True)
            if not enabled_rules:
                return
            cands = [str(dl_rec.get("raw_title") or ""), str(dl_rec.get("title") or "")]
            mapped_pairs = [
                map_episode_with_offset_rules(cands, cur_s, ep, enabled_rules, tmdb_id=int(tmdb_id))
                for ep in cur_eps
            ]
            new_s = mapped_pairs[0][0]
            new_eps = sorted({ep_i for _, ep_i in mapped_pairs})
            if new_s != cur_s or new_eps != sorted(cur_eps):
                self.downloads_repo.update(int(dl_rec["id"]), {"season": new_s, "episodes": new_eps})

        if is_true_rebind and old_tmdb_id is not None:
            if self.subs_repo is not None:
                old_sub = self.subs_repo.get(int(old_tmdb_id), old_tmdb_kind)
                if old_sub is not None:
                    if self.subs_repo.get(int(tmdb_id), tmdb_kind) is None:
                        rebound_source = (
                            "manual" if str(old_sub.get("source") or "") == "auto_emby" else (old_sub.get("source") or "manual")
                        )
                        self.subs_repo.upsert(
                            {
                                **old_sub,
                                "tmdb_id": int(tmdb_id),
                                "tmdb_kind": tmdb_kind,
                                "category": learned.get("category") or old_sub.get("category") or "tv",
                                "title": learned.get("title") or old_sub.get("title") or "",
                                "poster_path": learned.get("poster_path") or "",
                                "source": rebound_source,
                            }
                        )
                    self.subs_repo.delete(int(old_tmdb_id), old_tmdb_kind)
            rebound_hashes = self.downloads_repo.rebind_tmdb(
                int(old_tmdb_id),
                old_tmdb_kind,
                int(tmdb_id),
                tmdb_kind,
                learned.get("title") or "",
            )
            for rec_after in self.downloads_repo.list_by_tmdb(int(tmdb_id), tmdb_kind):
                _sync_download_record_offset(rec_after)
            ren_dry_run_rebind = bool(self.settings_repo.get("mode").get("renamer_dry_run", True))
            if rebound_hashes and self.renamer_service is not None and not ren_dry_run_rebind:
                rebound_set = {h.lower() for h in rebound_hashes if h}
                for cfg in self.qb_repo.list_clients(enabled_only=True):
                    try:
                        for t in self.qb_pool.list_torrents(cfg):
                            th = str(getattr(t, "hash", "") or "").lower()
                            if th in rebound_set and float(getattr(t, "progress", 0.0) or 0.0) < 1.0:
                                self.renamer_service.rename_torrent_pre_download(
                                    cfg,
                                    t,
                                    known_tmdb_id=int(tmdb_id),
                                    manual_override=True,
                                    dry_run=False,
                                )
                    except Exception as exc:
                        logger.debug("换绑后刷新 qB 预重命名失败: %s", exc)

        eff_keys = set(dedup_keys)
        if eff_keys:
            all_rss = self.rss_items_repo.list(limit=1000)
            extra_gks: list[str] = []
            for r in all_rss:
                if r.get("tmdb_id") is not None and not override_existing:
                    continue
                p = parse_torrent_title(r["raw_title"])
                cand_ks = {norm_title(c) for c in [*p.all_title_candidates, p.main_title] if norm_title(c)}
                if not (cand_ks & eff_keys):
                    continue
                if parsed_year and p.year and abs(int(p.year) - int(parsed_year)) > 1:
                    continue
                extra_gks.append(r["guid_key"])
            if extra_gks:
                self.rss_items_repo.bind_tmdb_for_guid_keys(extra_gks, int(tmdb_id), tmdb_kind)

        resolved_rows: list[dict[str, Any]] = []
        if ident_id is not None or norm_key:
            resolved_rows.extend(self.pending_ident_repo.resolve(ident_id, norm_key, int(tmdb_id)))
        for ek in dedup_keys:
            if ek and ek != norm_key:
                resolved_rows.extend(self.pending_ident_repo.resolve(None, ek, int(tmdb_id)))

        resumed = 0
        qb_dry_run = bool(self.settings_repo.get("mode").get("qb_manager_dry_run", True))
        ren_dry_run = qb_dry_run or bool(self.settings_repo.get("mode").get("renamer_dry_run", True))
        for r in resolved_rows:
            if r.get("download_id"):
                self.downloads_repo.update(int(r["download_id"]), {"tmdb_id": int(tmdb_id), "tmdb_kind": tmdb_kind})
                _sync_download_record_offset(self.downloads_repo.get(int(r["download_id"])))
            t_hash = (r.get("torrent_hash") or "").strip()
            if t_hash:
                dl_rec = self.downloads_repo.find_by_hash(t_hash)
                if dl_rec:
                    self.downloads_repo.update(int(dl_rec["id"]), {"tmdb_id": int(tmdb_id), "tmdb_kind": tmdb_kind})
                    _sync_download_record_offset(self.downloads_repo.get(int(dl_rec["id"])))
                if r.get("qb_client"):
                    cfg = self.qb_repo.get_client(r["qb_client"])
                    if cfg:
                        t_obj = None
                        if self.renamer_service is not None and not ren_dry_run:
                            try:
                                t_list = self.qb_pool.list_torrents(cfg)
                                t_obj = next((t for t in t_list if str(t.hash).lower() == t_hash.lower()), None)
                                ren_target = t_obj
                                if ren_target is None and resume_now:
                                    ren_target = SimpleNamespace(
                                        hash=t_hash,
                                        name=r.get("raw_title", ""),
                                        save_path="",
                                        state="stoppedDL",
                                        progress=0.0,
                                    )
                                if ren_target is not None:
                                    self.renamer_service.rename_torrent_pre_download(
                                        cfg,
                                        ren_target,
                                        known_tmdb_id=int(tmdb_id),
                                        manual_override=True,
                                        dry_run=ren_dry_run,
                                    )
                            except Exception as exc:
                                logger.warning("手动识别后预重命名失败 (%s): %s", t_hash, exc)
                        if resume_now and not qb_dry_run:
                            t_state = str(getattr(t_obj, "state", "") or "") if t_obj is not None else "stoppedDL"
                            if t_obj is None or t_state in ("stoppedDL", "pausedDL"):
                                try:
                                    self.qb_pool.resume_torrent(cfg, t_hash)
                                    resumed += 1
                                except Exception as exc:
                                    logger.warning("手动识别后恢复种子失败 (%s): %s", t_hash, exc)

        if self.qb_manager_service is not None:
            self.qb_manager_service.clear_checked_cache()

        return {
            "ok": True,
            **learned,
            "resolved_count": len(resolved_rows),
            "resumed": resumed,
            "dry_run": qb_dry_run,
            "auto_offset_rules": auto_offset_rules,
        }

    def clear_identification_mapping(self, *, raw_text: str = "", norm_keys: list[str] | None = None) -> dict[str, Any]:
        keys: list[str] = [k.strip() for k in (norm_keys or []) if k and k.strip()]
        if raw_text.strip():
            clean = strip_tmdb_tag(raw_text.strip())
            parsed = parse_torrent_title(clean)
            base_keys = [norm_title(c) for c in [*parsed.all_title_candidates, parsed.main_title] if norm_title(c)]
            keys.extend(base_keys)
            if parsed.year:
                keys.extend(f"{k}:{parsed.year}" for k in base_keys)
        dedup = list(dict.fromkeys(keys))
        deleted = self.tmdb_resolver.clear_manual_mappings(dedup)
        if self.qb_manager_service is not None:
            self.qb_manager_service.clear_checked_cache()
        return {"ok": True, "deleted": deleted}

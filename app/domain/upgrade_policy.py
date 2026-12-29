"""Three-source episode deduplication and wash/upgrade decision policy."""

from __future__ import annotations

import os
from typing import Any

from app.clients.emby import infer_explicit_sdr_from_path
from app.domain.spec import RES_RANK, normalize_resolution


def _infer_source_from_text(text: str) -> str:
    low = (text or "").lower()
    if "remux" in low:
        return "REMUX"
    if "bluray" in low or "blu-ray" in low:
        return "BluRay"
    return ""


def _is_meaningful_upgrade(
    *,
    cand_match_level: int,
    cand_tier: int,
    cand_score: int,
    cand_gb: float,
    cur_match_level: int,
    cur_tier: int,
    cur_score: int,
    cur_gb: float,
    allow_same_tier_wash: bool = True,
    allow_score_only_wash: bool = True,
    cand_is_hfr: bool = False,
    cur_is_hfr: bool = False,
    cand_source: str = "",
    cur_source: str = "",
) -> bool:
    if cand_match_level < cur_match_level:
        return False
    if cur_source in ("BluRay", "REMUX") and cand_source not in ("BluRay", "REMUX"):
        return False
    if cand_match_level > cur_match_level:
        return True
    if cand_match_level == 1 and cur_match_level == 1 and cur_tier >= 2 and cand_tier <= 3:
        return False
    if cand_tier > cur_tier:
        return True
    if cand_tier == cur_tier:
        if cur_is_hfr and not cand_is_hfr:
            return False
        if cand_is_hfr and not cur_is_hfr:
            return True
        if allow_same_tier_wash:
            if allow_score_only_wash and cand_score >= cur_score + 150:
                return True
            if cur_gb > 0 and (
                (cand_gb >= cur_gb * 1.25 and (cand_gb - cur_gb) >= 0.5)
                or (cand_gb - cur_gb) >= 1.5
            ):
                return True
    return False


def _allow_same_tier_wash(sub_status: str, cur_ml: int, cand_source: str) -> bool:
    return not (sub_status == "active" and cur_ml >= 2 and cand_source not in ("BluRay", "REMUX"))


def _allow_score_only_wash(sub_status: str, cur_ml: int, cand_source: str) -> bool:
    return not (sub_status in ("active", "completed") and cur_ml >= 2 and cand_source not in ("BluRay", "REMUX"))


def _check_emby_upgrade(
    *,
    emby_ep: dict[str, Any] | None,
    sub: dict[str, Any],
    cand_match_level: int,
    cand_res: str,
    cand_label: str,
    cand_is_hfr: bool,
    cand_source: str,
    cand_is_hdr: bool,
) -> tuple[bool, str]:
    emby_res = ((emby_ep or {}).get("resolution") or "").lower()
    emby_hdr = bool((emby_ep or {}).get("is_hdr"))
    emby_hfr = bool((emby_ep or {}).get("is_hfr"))
    emby_path = (emby_ep or {}).get("path") or ""
    explicit_sdr = bool((emby_ep or {}).get("explicit_sdr")) or infer_explicit_sdr_from_path(emby_path)
    targ_res = (sub.get("target_resolution") or "").lower()
    targ_dr = (sub.get("target_dr") or "").upper()
    emby_path_low = os.path.basename(emby_path).lower() or emby_path.lower()
    emby_is_disc = any(k in emby_path_low for k in ("bluray", "blu-ray", "remux"))
    emby_is_blind_strm = emby_path_low.endswith(".strm") and not emby_hdr and not explicit_sdr and not emby_hfr
    cand_rr = RES_RANK.get(normalize_resolution(cand_res), 0)
    emby_rr = RES_RANK.get(normalize_resolution(emby_res), 0)
    targ_rr = RES_RANK.get(normalize_resolution(targ_res), 4)
    eff_hdr = cand_is_hdr or ("HDR" in (cand_label or "").upper())
    disc_blocked = emby_is_disc and cand_source not in ("BluRay", "REMUX")
    if not disc_blocked and cand_rr > emby_rr and emby_rr > 0 and (cand_rr >= targ_rr or cand_match_level == 2):
        return True, f"库内 {emby_res} 升级 {cand_label}"
    if (
        not disc_blocked
        and eff_hdr
        and (targ_dr in ("HDR", "DV_HDR") or cand_match_level == 2)
        and cand_match_level >= 1
        and not emby_hdr
        and explicit_sdr
    ):
        return True, f"库内 SDR 升级 {cand_label}"
    if (
        cand_match_level == 2
        and cand_is_hfr
        and not emby_hfr
        and not emby_is_blind_strm
        and not disc_blocked
    ):
        return True, f"库内低帧率升级 {cand_label}"
    if cand_match_level == 2 and cand_source == "REMUX" and "remux" not in emby_path_low:
        return True, f"库内片源升级 REMUX ({cand_label})"
    if cand_match_level == 2 and cand_source == "BluRay" and not emby_is_disc:
        return True, f"库内片源升级 BluRay ({cand_label})"
    return False, f"Emby 已有 {emby_res or '该集'}"


def _can_upgrade_download_record(
    dl_rec: dict[str, Any],
    *,
    sub_status: str,
    cand_match_level: int,
    cand_tier: int,
    cand_score: int,
    cand_gb: float,
    cand_is_hfr: bool,
    cand_source: str,
) -> tuple[bool, str]:
    d_ml = int(dl_rec.get("match_level") or 1)
    dlabel = dl_rec.get("resolution") or "已推送"
    ok = _is_meaningful_upgrade(
        cand_match_level=cand_match_level,
        cand_tier=cand_tier,
        cand_score=cand_score,
        cand_gb=cand_gb,
        cur_match_level=d_ml,
        cur_tier=int(dl_rec.get("quality_tier") or 0),
        cur_score=int(dl_rec.get("quality_score") or 0),
        cur_gb=float(dl_rec.get("per_episode_gb") or 0.0),
        allow_same_tier_wash=_allow_same_tier_wash(sub_status, d_ml, cand_source),
        allow_score_only_wash=_allow_score_only_wash(sub_status, d_ml, cand_source),
        cand_is_hfr=cand_is_hfr,
        cur_is_hfr=bool(dl_rec.get("is_hfr")),
        cand_source=cand_source,
        cur_source=str(dl_rec.get("source") or _infer_source_from_text(str(dl_rec.get("raw_title") or ""))),
    )
    return ok, dlabel


def evaluate_episode_action(
    *,
    cand_match_level: int,
    cand_tier: int,
    cand_score: int,
    cand_gb: float,
    cand_res: str,
    cand_label: str,
    qb_entry: dict[str, Any] | None,
    in_emby: bool,
    emby_ep: dict[str, Any] | None,
    dl_rec: dict[str, Any] | None,
    sub: dict[str, Any],
    cand_is_hfr: bool = False,
    cand_source: str = "",
    cand_is_hdr: bool = False,
) -> tuple[str, str]:
    """3-source dedup across QB -> download history -> Emby -> new download / upgrade."""
    sub_status = str(sub.get("status") or "")
    emby_args = dict(
        emby_ep=emby_ep,
        sub=sub,
        cand_match_level=cand_match_level,
        cand_res=cand_res,
        cand_label=cand_label,
        cand_is_hfr=cand_is_hfr,
        cand_source=cand_source,
        cand_is_hdr=cand_is_hdr,
    )
    dl_args = dict(
        sub_status=sub_status,
        cand_match_level=cand_match_level,
        cand_tier=cand_tier,
        cand_score=cand_score,
        cand_gb=cand_gb,
        cand_is_hfr=cand_is_hfr,
        cand_source=cand_source,
    )

    if qb_entry is not None:
        q_ml = int(qb_entry.get("match_level") or 1)
        qlabel = qb_entry.get("label") or ""
        if _is_meaningful_upgrade(
            cand_match_level=cand_match_level,
            cand_tier=cand_tier,
            cand_score=cand_score,
            cand_gb=cand_gb,
            cur_match_level=q_ml,
            cur_tier=int(qb_entry.get("tier") or 0),
            cur_score=int(qb_entry.get("score") or 0),
            cur_gb=float(qb_entry.get("per_episode_gb") or 0.0),
            allow_same_tier_wash=_allow_same_tier_wash(sub_status, q_ml, cand_source),
            allow_score_only_wash=_allow_score_only_wash(sub_status, q_ml, cand_source),
            cand_is_hfr=cand_is_hfr,
            cur_is_hfr=bool(qb_entry.get("is_hfr")),
            cand_source=cand_source,
            cur_source=str(qb_entry.get("source") or _infer_source_from_text(str(qb_entry.get("name") or ""))),
        ):
            if dl_rec is not None:
                dl_upg, dlabel = _can_upgrade_download_record(dl_rec, **dl_args)
                if not dl_upg:
                    return "in_qb", f"已推送 ({dlabel})"
            if in_emby:
                emby_needs_upg, emby_msg = _check_emby_upgrade(**emby_args)
                if not emby_needs_upg:
                    return "in_emby", emby_msg
            return "upgrade", f"qBittorrent 已有 {qlabel}，升级 {cand_label}"
        prog = float(qb_entry.get("progress") or 0.0)
        client = qb_entry.get("client_name") or "qBittorrent"
        return "in_qb", f"{client} {'做种中' if prog >= 1.0 else f'下载中 {int(prog * 100)}%'}"

    if dl_rec is not None:
        dl_upg, dlabel = _can_upgrade_download_record(dl_rec, **dl_args)
        if dl_upg:
            if in_emby:
                emby_needs_upg, emby_msg = _check_emby_upgrade(**emby_args)
                if not emby_needs_upg:
                    return "in_emby", emby_msg
            return "upgrade", f"历史已有 {dlabel}，升级 {cand_label}"
        return "in_qb", f"已推送 ({dlabel})"

    if in_emby:
        emby_needs_upg, emby_msg = _check_emby_upgrade(**emby_args)
        return ("upgrade" if emby_needs_upg else "in_emby"), emby_msg

    if cand_match_level == 1:
        return "download", f"SDR 兜底 ({cand_label})"
    return "download", f"按订阅规格下载 ({cand_label})"

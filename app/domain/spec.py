"""Spec scoring, chase policy normalization, and subscription matching."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.models import ParsedTorrent

RES_ORDER = ("720p", "1080i", "1080p", "2160p", "8k")
RES_RANK = {"720p": 1, "1080i": 2, "1080p": 3, "2160p": 4, "8k": 5}
VALID_MIN_TAGS = ("SDR", "HDR", "HDR_60FPS", "DV")
DEFAULT_CHASE_POLICY: dict[str, Any] = {
    "min_resolution": "2160p",
    "min_tag": "HDR",
    "exclude_tags": ["DV"],
    "sdr_fallback": True,
    "anime_min_resolution": "1080p",
    "anime_min_tag": "SDR",
    "anime_exclude_tags": ["DV"],
    "anime_require_cr": True,
    "auto_ep1_tv_donghua": False,
    "auto_anime": True,
}


def normalize_resolution(res: str) -> str:
    val = str(res or "").strip().lower()
    if val == "4k":
        return "2160p"
    if val == "4320p":
        return "8k"
    return val if val in RES_RANK else ""


def normalize_min_tag(tag: str) -> str:
    up = str(tag or "").strip().upper().replace("-", "_").replace(" ", "_")
    if up in ("HDR_60FPS", "HDR60FPS", "60FPS", "HFR"):
        return "HDR_60FPS"
    if up in ("DV", "DOVI", "DOLBY_VISION", "DV_HDR"):
        return "DV"
    if up in ("HDR", "HDR10", "HLG"):
        return "HDR"
    if up == "SDR":
        return "SDR"
    return "HDR"


def normalize_exclude_tags(raw_tags: Any, *, allow_dv: bool | None = None) -> list[str]:
    if raw_tags is None:
        return [] if allow_dv else ["DV"]
    if isinstance(raw_tags, str):
        items = [x.strip() for x in raw_tags.split(",") if x.strip()]
    elif isinstance(raw_tags, (list, tuple, set)):
        items = [str(x).strip() for x in raw_tags if str(x).strip()]
    else:
        return [] if allow_dv else ["DV"]
    out: list[str] = []
    for item in items:
        up = item.upper().replace("-", "_").replace(" ", "_")
        if up in ("PURE_DV", "DV_ONLY", "PURE_DOVI", "仅纯DV", "仅排除纯DV"):
            norm = "PURE_DV"
        elif up in ("DOVI", "DOLBY_VISION", "杜比视界", "DV"):
            norm = "DV"
        elif up in ("HDR_60FPS", "HDR60FPS", "60FPS", "HFR"):
            norm = "HDR_60FPS"
        elif up in ("HDR", "HDR10", "HLG"):
            norm = "HDR"
        elif up == "SDR":
            norm = "SDR"
        else:
            continue
        if norm not in out:
            out.append(norm)
    if "DV" in out and "PURE_DV" in out:
        out = [x for x in out if x != "PURE_DV"]
    return out


def tag_to_sub_fields(min_tag: str, exclude_tags: list[str] | None = None) -> dict[str, Any]:
    nt = normalize_min_tag(min_tag)
    excl = normalize_exclude_tags(exclude_tags, allow_dv=False) if exclude_tags is not None else ["DV"]
    if nt == "DV":
        excl = [t for t in excl if t not in ("DV", "PURE_DV")]
    if nt == "HDR_60FPS":
        target_dr, target_hfr = "HDR", True
    elif nt == "DV":
        target_dr, target_hfr = "DV", False
    elif nt == "SDR":
        target_dr, target_hfr = "SDR", False
    else:
        target_dr, target_hfr = "HDR", False
    return {
        "target_dr": target_dr,
        "target_hfr": target_hfr,
        "exclude_tags": excl,
        "allow_dv": "DV" not in excl,
    }


def normalize_chase_policy(policy: dict[str, Any] | None) -> dict[str, Any]:
    src = policy if isinstance(policy, dict) else {}
    min_res = normalize_resolution(src.get("min_resolution") or DEFAULT_CHASE_POLICY["min_resolution"]) or "2160p"
    min_tag = normalize_min_tag(src.get("min_tag") or DEFAULT_CHASE_POLICY["min_tag"])
    excl = normalize_exclude_tags(src.get("exclude_tags"), allow_dv=(False if "exclude_tags" not in src else None))
    if min_tag == "DV":
        excl = [t for t in excl if t not in ("DV", "PURE_DV")]
    anime_res = normalize_resolution(src.get("anime_min_resolution") or DEFAULT_CHASE_POLICY["anime_min_resolution"]) or "1080p"
    anime_tag = normalize_min_tag(src.get("anime_min_tag") or DEFAULT_CHASE_POLICY["anime_min_tag"])
    anime_excl = normalize_exclude_tags(
        src.get("anime_exclude_tags"),
        allow_dv=(False if "anime_exclude_tags" not in src else None),
    )
    if anime_tag == "DV":
        anime_excl = [t for t in anime_excl if t not in ("DV", "PURE_DV")]
    return {
        "min_resolution": min_res,
        "min_tag": min_tag,
        "exclude_tags": excl,
        "sdr_fallback": bool(src.get("sdr_fallback", True)),
        "anime_min_resolution": anime_res,
        "anime_min_tag": anime_tag,
        "anime_exclude_tags": anime_excl,
        "anime_require_cr": bool(src.get("anime_require_cr", True)),
        "auto_ep1_tv_donghua": bool(src.get("auto_ep1_tv_donghua", DEFAULT_CHASE_POLICY["auto_ep1_tv_donghua"])),
        "auto_anime": bool(src.get("auto_anime", DEFAULT_CHASE_POLICY["auto_anime"])),
    }


@dataclass(frozen=True)
class SpecProfile:
    """Normalized release specification profile displayed on poster detail sheets."""

    spec_key: str
    label: str
    resolution: str
    dynamic_range: str  # DV_HDR | DV | HDR | SDR
    is_hfr: bool
    platform: str
    source: str
    is_dv: bool
    is_hdr: bool
    tier: int
    score: int


def score_spec(parsed: ParsedTorrent) -> tuple[int, int, str]:
    """Rank torrent technical specification globally across PT sites."""
    res = normalize_resolution(parsed.resolution or "") or (parsed.resolution or "").lower()
    is_high_dr = parsed.is_hdr or parsed.is_dv
    dr_tag = "HDR" if parsed.is_hdr else "DV"
    if res == "8k":
        if is_high_dr and parsed.is_hfr:
            tier, base = 8, f"8K {dr_tag} 60FPS"
        elif is_high_dr:
            tier, base = 7, f"8K {dr_tag}"
        else:
            tier, base = 6, "8K SDR"
    elif res == "2160p":
        if is_high_dr and parsed.is_hfr:
            tier, base = 5, f"2160p {dr_tag} 60FPS"
        elif is_high_dr:
            tier, base = 4, f"2160p {dr_tag}"
        elif parsed.is_hq or parsed.is_hfr:
            tier = 3
            parts = ["2160p"]
            if parsed.is_hfr:
                parts.append("60FPS")
            if parsed.is_hq:
                parts.append("HQ")
            base = " ".join(parts)
        else:
            tier, base = 2, "2160p SDR"
    elif res in ("1080p", "1080i"):
        if is_high_dr:
            tier, base = 1, f"{res} {dr_tag}"
        else:
            tier, base = 0, f"{res} SDR"
    elif res == "720p":
        tier, base = 0, f"720p {dr_tag}" if is_high_dr else "720p SDR"
    else:
        tier = 0
        base = parsed.resolution or "未知"

    score = tier * 1000
    if res == "1080p":
        score += 40
    elif res == "1080i":
        score += 20
    if parsed.is_hq:
        score += 150
    if parsed.is_hfr:
        score += 200
    if parsed.per_episode_gb > 0:
        score += min(int(parsed.per_episode_gb * 25), 400)

    if parsed.source == "REMUX":
        score += 300
    elif parsed.source == "BluRay":
        score += 200

    audio_up = (parsed.audio or "").upper()
    if "ATMOS" in audio_up or "TRUEHD" in audio_up:
        score += 30
    elif "DTS" in audio_up or "DDP" in audio_up:
        score += 20
    if parsed.video_codec in ("H265", "HEVC"):
        score += 10

    label = f"{base} {parsed.platform}".strip() if parsed.platform else base
    return tier, score, label


def build_spec_profile(parsed: ParsedTorrent, category: str) -> SpecProfile:
    """Build grouped SpecProfile for poster-wall display and spec-based subscription."""
    res = normalize_resolution(parsed.resolution or "1080p") or "1080p"
    res_lbl = "8K" if res == "8k" else res
    if parsed.is_dv and parsed.is_hdr:
        dr = "DV_HDR"
        dr_lbl = "HDR DV"
    elif parsed.is_dv:
        dr = "DV"
        dr_lbl = "DV"
    elif parsed.is_hdr:
        dr = "HDR"
        dr_lbl = "HDR"
    else:
        dr = "SDR"
        dr_lbl = "SDR"

    plat = (parsed.platform or "").strip()
    src = (parsed.source or "WEB-DL").strip()
    tier, score, _ = score_spec(parsed)

    if category == "anime":
        plat_key = plat or "其他"
        parts = [plat_key, res_lbl, dr_lbl]
        if parsed.is_hfr:
            parts.append("60FPS")
        spec_key = f"{plat_key}:{res}:{dr}" + (":60FPS" if parsed.is_hfr else "")
        label = " ".join(parts)
    elif category == "movie":
        spec_key = f"{res}:{dr}:{src}"
        label = f"{res_lbl} {dr_lbl} {src}".strip()
    else:
        spec_key = f"{res}:{dr}" + (":60FPS" if parsed.is_hfr else "")
        label = f"{res_lbl} {dr_lbl}" + (" 60FPS" if parsed.is_hfr else "")

    return SpecProfile(
        spec_key=spec_key,
        label=label,
        resolution=res,
        dynamic_range=dr,
        is_hfr=parsed.is_hfr,
        platform=plat,
        source=src,
        is_dv=parsed.is_dv,
        is_hdr=parsed.is_hdr,
        tier=tier,
        score=score,
    )


def _is_spec_excluded(spec: SpecProfile, sub: dict[str, Any]) -> bool:
    if "exclude_tags" in sub and sub["exclude_tags"] is not None:
        excl = set(normalize_exclude_tags(sub.get("exclude_tags")))
    else:
        excl = set() if bool(sub.get("allow_dv", False)) else {"DV"}
    if "DV" in excl and spec.is_dv:
        return True
    if "PURE_DV" in excl and spec.is_dv and not spec.is_hdr:
        return True
    if "HDR_60FPS" in excl and spec.is_hdr and spec.is_hfr:
        return True
    if "HDR" in excl and spec.is_hdr:
        return True
    if "SDR" in excl and spec.dynamic_range == "SDR":
        return True
    return False


def match_candidate_to_subscription(spec: SpecProfile, sub: dict[str, Any]) -> int:
    """Return 2 (target spec match), 1 (fallback), or 0 (incompatible / excluded)."""
    if _is_spec_excluded(spec, sub):
        return 0

    target_plat = (sub.get("target_platform") or "").strip()
    plat_matches = (not target_plat) or (spec.platform.lower() == target_plat.lower())
    target_res = normalize_resolution(sub.get("target_resolution") or "2160p") or "2160p"
    target_dr = (sub.get("target_dr") or "HDR").upper()
    target_hfr = bool(sub.get("target_hfr", False))
    sdr_fallback = bool(sub.get("sdr_fallback", True))

    if not plat_matches and not sdr_fallback:
        return 0

    cand_rr = RES_RANK.get(normalize_resolution(spec.resolution) or spec.resolution, 0)
    targ_rr = RES_RANK.get(target_res, 4)
    if target_dr == "DV":
        dr_ok = spec.is_dv
    elif target_dr == "DV_HDR":
        dr_ok = spec.is_dv and spec.is_hdr
    elif target_dr == "HDR":
        dr_ok = spec.is_hdr or spec.is_dv
    else:
        dr_ok = True

    if plat_matches and cand_rr >= targ_rr and dr_ok and (not target_hfr or spec.is_hfr):
        return 2

    if sdr_fallback:
        fallback_ok_res = spec.resolution in ("8k", "2160p", "1080p", "1080i") or cand_rr >= targ_rr
        if target_plat and not plat_matches and fallback_ok_res:
            return 1
        if plat_matches and fallback_ok_res and (
            not dr_ok or cand_rr < targ_rr or (target_hfr and not spec.is_hfr)
        ):
            return 1

    return 0


def _policy_to_rule_sub(category: str, policy: dict[str, Any] | None, *, sdr_fallback: bool | None = None) -> dict[str, Any]:
    pol = normalize_chase_policy(policy)
    if category == "anime":
        fields = tag_to_sub_fields(pol["anime_min_tag"], pol["anime_exclude_tags"])
        res = pol["anime_min_resolution"]
        plat = "CR" if pol["anime_require_cr"] else ""
    else:
        fields = tag_to_sub_fields(pol["min_tag"], pol["exclude_tags"])
        res = pol["min_resolution"]
        plat = ""
    return {
        "target_resolution": res,
        "target_dr": fields["target_dr"],
        "target_hfr": fields["target_hfr"],
        "target_platform": plat,
        "exclude_tags": fields["exclude_tags"],
        "allow_dv": fields["allow_dv"],
        "sdr_fallback": pol["sdr_fallback"] if sdr_fallback is None else sdr_fallback,
    }


def check_auto_subscribe_eligibility(
    category: str,
    parsed_items: list[tuple[ParsedTorrent, SpecProfile]],
    chase_policy: dict[str, Any] | None = None,
    *,
    hotlist_enabled: bool = False,
) -> dict[str, Any] | None:
    """Auto-subscribe TV/Donghua (Ep1 meeting policy when hotlist is off) and Anime (meeting anime policy)."""
    pol = normalize_chase_policy(chase_policy)
    if category in ("tv", "donghua"):
        if hotlist_enabled or not pol["auto_ep1_tv_donghua"]:
            return None
        floor = _policy_to_rule_sub(category, pol, sdr_fallback=False)
        has_ep1_match = any(
            (p.media_type != "short_drama")
            and (p.season or 1) == 1
            and ((1 in (p.episodes or [])) or p.is_complete_pack)
            and match_candidate_to_subscription(sp, floor) == 2
            for p, sp in parsed_items
        )
        if has_ep1_match:
            dr_part = "HDR:60FPS" if floor["target_hfr"] else floor["target_dr"]
            return {
                "target_spec_key": f"{floor['target_resolution']}:{dr_part}",
                "target_resolution": floor["target_resolution"],
                "target_dr": floor["target_dr"],
                "target_hfr": floor["target_hfr"],
                "target_platform": "",
                "sdr_fallback": pol["sdr_fallback"],
                "allow_dv": floor["allow_dv"],
                "exclude_tags": list(floor["exclude_tags"]),
                "source": "auto_ep1_4k_hdr",
            }
        return None

    if category == "anime":
        if not pol["auto_anime"]:
            return None
        floor = _policy_to_rule_sub("anime", pol, sdr_fallback=False)
        matched = [
            (p, sp)
            for p, sp in parsed_items
            if match_candidate_to_subscription(sp, floor) == 2
        ]
        if matched:
            best_p, best_sp = max(matched, key=lambda x: (x[1].tier, x[1].score))
            return {
                "target_spec_key": best_sp.spec_key,
                "target_resolution": floor["target_resolution"],
                "target_dr": floor["target_dr"],
                "target_hfr": floor["target_hfr"],
                "target_platform": floor["target_platform"],
                "sdr_fallback": pol["sdr_fallback"],
                "allow_dv": floor["allow_dv"],
                "exclude_tags": list(floor["exclude_tags"]),
                "source": "auto_anime_cr" if floor["target_platform"] == "CR" else "auto_anime",
            }
        return None

    return None


def build_hotlist_subscription_spec(
    category: str,
    chase_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build subscription target spec from chase_policy for shows discovered via Douban hotlists."""
    pol = normalize_chase_policy(chase_policy)
    eff_cat = "anime" if category == "anime" else "tv"
    floor = _policy_to_rule_sub(eff_cat, pol)
    plat_prefix = f"{floor['target_platform']}:" if floor["target_platform"] else ""
    dr_part = "HDR:60FPS" if floor["target_hfr"] else floor["target_dr"]
    return {
        "target_spec_key": f"{plat_prefix}{floor['target_resolution']}:{dr_part}",
        "target_resolution": floor["target_resolution"],
        "target_dr": floor["target_dr"],
        "target_hfr": floor["target_hfr"],
        "target_platform": floor["target_platform"],
        "sdr_fallback": pol["sdr_fallback"],
        "allow_dv": floor["allow_dv"],
        "exclude_tags": list(floor["exclude_tags"]),
        "source": "auto_hotlist",
    }


def build_emby_auto_subscription_spec(
    category: str,
    parsed_items: list[tuple[ParsedTorrent, SpecProfile]],
    chase_policy: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build auto-subscription target spec for non-movie shows already in Emby library."""
    if category in ("short_drama", "movie"):
        return None
    pol = normalize_chase_policy(chase_policy)
    if category in ("tv", "donghua", "anime"):
        floor = _policy_to_rule_sub(category, pol)
        plat_prefix = f"{floor['target_platform']}:" if floor["target_platform"] else ""
        dr_part = "HDR:60FPS" if floor["target_hfr"] else floor["target_dr"]
        return {
            "target_spec_key": f"{plat_prefix}{floor['target_resolution']}:{dr_part}",
            "target_resolution": floor["target_resolution"],
            "target_dr": floor["target_dr"],
            "target_hfr": floor["target_hfr"],
            "target_platform": floor["target_platform"],
            "sdr_fallback": pol["sdr_fallback"],
            "allow_dv": floor["allow_dv"],
            "exclude_tags": list(floor["exclude_tags"]),
            "source": "auto_emby",
        }

    non_excl = [(p, sp) for p, sp in parsed_items if not _is_spec_excluded(sp, {"exclude_tags": pol["exclude_tags"]})]
    if non_excl:
        _, best = max(non_excl, key=lambda x: (x[1].tier, x[1].score))
        res, dr = best.resolution, best.dynamic_range
        hfr = best.is_hfr
    else:
        res, dr, hfr = pol["min_resolution"], tag_to_sub_fields(pol["min_tag"], pol["exclude_tags"])["target_dr"], False
    return {
        "target_spec_key": f"{res}:{dr}" + (":60FPS" if hfr else ""),
        "target_resolution": res,
        "target_dr": dr,
        "target_hfr": hfr,
        "target_platform": "",
        "sdr_fallback": pol["sdr_fallback"],
        "allow_dv": "DV" not in pol["exclude_tags"],
        "exclude_tags": list(pol["exclude_tags"]),
        "source": "auto_emby",
    }


def is_item_eligible_untracked(
    category: str,
    parsed: ParsedTorrent,
    spec: SpecProfile,
    chase_policy: dict[str, Any] | None = None,
) -> bool:
    """Visibility/TMDB-lookup gate for shows not yet in Emby or subscribed."""
    if parsed.media_type == "short_drama" or category == "short_drama":
        return False
    pol = normalize_chase_policy(chase_policy)
    if category in ("tv", "donghua", "unknown"):
        floor = _policy_to_rule_sub("tv", pol, sdr_fallback=False)
        if match_candidate_to_subscription(spec, floor) == 2:
            return True
        if pol["sdr_fallback"] and not _is_spec_excluded(spec, floor):
            cand_rr = RES_RANK.get(normalize_resolution(spec.resolution) or spec.resolution, 0)
            targ_rr = RES_RANK.get(floor["target_resolution"], 4)
            if cand_rr >= targ_rr:
                return True
        return False
    if category == "anime":
        floor = _policy_to_rule_sub("anime", pol, sdr_fallback=False)
        return match_candidate_to_subscription(spec, floor) == 2
    return True

"""Pure poster-wall spec profiles, auto-subscribe eligibility, SDR fallback, and 3-source evaluation."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any

from app.clients.emby import infer_explicit_sdr_from_path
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


_OFFSET_SOURCE_QUALIFIERS = frozenset(
    {
        "linetv",
        "cr",
        "baha",
        "b-global",
        "bglobal",
        "nf",
        "netflix",
        "tx",
        "iq",
        "yk",
        "bilibili",
        "mgtv",
        "atvp",
        "pmtp",
        "amzn",
        "dsnp",
        "friday",
        "tving",
        "viu",
    }
)
_WEB_GROUP_QUAL_RE = re.compile(r"^[a-z]{2,12}web$")
_OFFSET_SPLIT_RE = re.compile(r"[\s._,|/()\[\]-]+")
_NORM_WS_SEP_RE = re.compile(r"[\s._-]+")
_NORM_CJK_GAP_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])")


@lru_cache(maxsize=4096)
def _norm_cjk_cached(val: str) -> str:
    collapsed = _NORM_WS_SEP_RE.sub(" ", val.strip().lower())
    return _NORM_CJK_GAP_RE.sub("", collapsed)


@lru_cache(maxsize=256)
def _qualifier_regex(qual: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(qual)}(?![a-z0-9])")


@lru_cache(maxsize=2048)
def _extract_offset_qualifiers_cached(pattern: str) -> tuple[str, ...]:
    low = pattern.lower()
    if not low.strip():
        return ()
    found: list[str] = []
    if "b-global" in low:
        found.append("b-global")
    for tok in _OFFSET_SPLIT_RE.split(low):
        if tok and (tok in _OFFSET_SOURCE_QUALIFIERS or _WEB_GROUP_QUAL_RE.match(tok)) and tok not in found:
            found.append(tok)
    return tuple(found)


@lru_cache(maxsize=2048)
def _parse_offset_branches(raw_pat: str) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    out: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for raw_branch in raw_pat.split("|"):
        branch = raw_branch.strip()
        if not branch:
            continue
        toks = tuple(t for t in _norm_cjk_cached(branch).split() if t)
        if not toks:
            continue
        out.append((toks, _extract_offset_qualifiers_cached(branch)))
    return tuple(out)


def extract_offset_source_qualifiers(pattern: str) -> list[str]:
    """Extract explicit platform or release-group qualifiers from an offset match pattern."""
    return list(_extract_offset_qualifiers_cached(pattern or ""))


def matches_offset_qualifiers(pattern: str, text_candidates: list[str] | str) -> bool:
    """Return True if all explicit platform/group qualifiers in pattern appear as standalone tokens in candidate texts."""
    quals = _extract_offset_qualifiers_cached(pattern or "")
    if not quals:
        return True
    if isinstance(text_candidates, str):
        joined = text_candidates.lower()
    else:
        joined = " ".join(str(t or "") for t in text_candidates).lower()
    if not joined.strip():
        return False
    return all(_qualifier_regex(q).search(joined) is not None for q in quals)


def _matches_offset_branches(
    branches: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...],
    hay: str,
    raw_low: str,
) -> bool:
    for toks, quals in branches:
        if not all(tok in hay for tok in toks):
            continue
        if quals and not all(_qualifier_regex(q).search(raw_low) is not None for q in quals):
            continue
        return True
    return False


def matches_offset_pattern(pattern: str, text: str) -> bool:
    """Match offset pattern with space-AND and '|'-OR support across separators and CJK whitespace."""
    raw_pat = (pattern or "").strip()
    if not raw_pat:
        return True
    branches = _parse_offset_branches(raw_pat)
    if not branches:
        return True
    hay = _norm_cjk_cached(text or "")
    if not hay:
        return False
    return _matches_offset_branches(branches, hay, (text or "").lower())


def map_episode_with_offset_rules(
    text_candidates: list[str],
    season: int,
    episode: int,
    rename_rules: list[dict[str, Any]],
    *,
    tmdb_id: int | None = None,
) -> tuple[int, int]:
    """Translate season/episode using enabled offset rename rules (via TMDB ID or pattern)."""
    if not rename_rules or episode <= 0:
        return season, episode
    cand_texts: list[str] | None = None
    cand_norms: list[tuple[str, str]] | None = None
    joined_low: str | None = None

    for rule in rename_rules:
        if not rule.get("enabled", True) or rule.get("mode", "offset") != "offset":
            continue
        if season != int(rule.get("source_season", 1)):
            continue
        max_ep = int(rule.get("max_source_ep") or 0)
        if max_ep > 0 and episode > max_ep:
            continue
        offset = int(rule.get("episode_offset", 0))
        if episode + offset <= 0:
            continue

        if cand_texts is None:
            cand_texts = [t for t in text_candidates if t]
            if tmdb_id:
                cand_texts.append(f"tmdb={tmdb_id}")

        r_tid = rule.get("tmdb_id")
        pat = (rule.get("match_pattern") or "").strip()

        matched = False
        if r_tid and tmdb_id and int(r_tid) == int(tmdb_id):
            quals = _extract_offset_qualifiers_cached(pat)
            if not quals:
                matched = True
            else:
                if joined_low is None:
                    joined_low = " ".join(cand_texts).lower()
                matched = bool(joined_low.strip()) and all(
                    _qualifier_regex(q).search(joined_low) is not None for q in quals
                )

        if not matched and pat:
            branches = _parse_offset_branches(pat)
            if branches:
                if cand_norms is None:
                    cand_norms = [
                        (hay, txt.lower())
                        for txt in cand_texts
                        if (hay := _norm_cjk_cached(txt))
                    ]
                matched = any(_matches_offset_branches(branches, hay, raw_low) for hay, raw_low in cand_norms)

        if matched:
            return int(rule.get("target_season", season)), episode + offset
    return season, episode


def normalize_tmdb_season_episode(
    season: int,
    episode: int,
    seasons_meta: dict[str, Any] | None,
    *,
    show_status: str = "",
) -> tuple[int, int]:
    """Normalize cumulative anime numbering (e.g. Baha S02E23 -> TMDB S02E11) using TMDB season counts."""
    if episode <= 0 or not isinstance(seasons_meta, dict):
        return season, episode
    raw_counts = seasons_meta.get("counts") or {}
    if not isinstance(raw_counts, dict):
        return season, episode
    counts = {
        int(k): int(v)
        for k, v in raw_counts.items()
        if str(k).isdigit() and int(k) >= 1 and int(v) > 0
    }
    if not counts:
        return season, episode

    def _frontier(s_num: int) -> int | None:
        vals: list[int] = []
        na = seasons_meta.get("next_aired") or {}
        la = seasons_meta.get("last_aired") or {}
        if isinstance(na, dict) and int(na.get("season") or 0) == s_num and int(na.get("episode") or 0) > 0:
            vals.append(int(na["episode"]))
        if isinstance(la, dict) and int(la.get("season") or 0) == s_num and int(la.get("episode") or 0) > 0:
            bump = 1 if show_status.strip().lower() == "returning series" else 0
            vals.append(int(la["episode"]) + bump)
        return max(vals) if vals else None

    if season >= 2 and all(k in counts for k in range(1, season)):
        prior_sum = sum(counts[k] for k in range(1, season))
        e_rel = episode - prior_sum
        if e_rel >= 1:
            c_s = counts.get(season, 0)
            f_s = _frontier(season)
            eff_total = max(c_s, f_s or 0)
            if c_s > 0 and episode > eff_total and e_rel <= max(eff_total, (f_s or 0) + 2):
                return season, e_rel
            if f_s is not None and (episode - f_s) >= 6 and abs(e_rel - f_s) <= 1:
                return season, e_rel

    if season == 1 and 1 in counts and 2 in counts and episode > counts[1]:
        today_iso = datetime.now(timezone.utc).date().isoformat()
        air_dates = seasons_meta.get("air_dates") or {}
        na_s = int((seasons_meta.get("next_aired") or {}).get("season") or 0)
        la_s = int((seasons_meta.get("last_aired") or {}).get("season") or 0)
        acc = 0
        for sk in sorted(counts):
            if sk != 1 and (sk - 1) not in counts:
                break
            c_sk = counts[sk]
            if sk >= 2:
                s_air = str(air_dates.get(str(sk)) or "")
                is_active = (na_s >= sk) or (la_s >= sk) or (bool(s_air) and s_air <= today_iso)
                if not is_active:
                    break
                f_sk = _frontier(sk)
                ceil_sk = max(c_sk, (f_sk or 0) + 1)
                if 1 <= (episode - acc) <= ceil_sk:
                    return sk, episode - acc
            acc += c_sk

    if season >= 2 and set(counts) == {1}:
        c1 = counts[1]
        f1 = _frontier(1)
        ceil1 = max(c1, (f1 or 0) + 2)
        if episode <= ceil1:
            s1_eps_raw = seasons_meta.get("s1_episodes")
            if isinstance(s1_eps_raw, list) and s1_eps_raw:
                segs = extract_s1_hiatus_segments(s1_eps_raw)
                if len(segs) >= 2:
                    first_end = int(segs[0]["end_ep"])
                    max_sub_cour = max((int(s["count"]) for s in segs[1:]), default=0)
                    if f1 is not None and episode > first_end and abs(episode - f1) <= 2:
                        return 1, episode
                    if episode > max(first_end, max_sub_cour):
                        return 1, episode
            if (
                f1 is not None
                and f1 >= 13
                and episode >= 13
                and (episode - 12 * (season - 1)) >= 1
                and abs(episode - f1) <= 2
            ):
                return 1, episode

    return season, episode


def _parse_iso_date(date_str: str) -> date | None:
    s = str(date_str or "").strip()[:10]
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _parse_pub_date(pub_date: str | float | int | None) -> date | None:
    if pub_date is None or pub_date == "":
        return None
    if isinstance(pub_date, bool):
        return None
    if isinstance(pub_date, (int, float)):
        if pub_date <= 86400:
            return None
        try:
            return datetime.fromtimestamp(float(pub_date), tz=timezone.utc).date()
        except (OSError, OverflowError, ValueError):
            return None
    s = str(pub_date).strip()
    if not s:
        return None
    try:
        if s.isdigit():
            val = float(s)
            if val > 86400:
                return datetime.fromtimestamp(val, tz=timezone.utc).date()
            return None
    except (OSError, OverflowError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except Exception:
        return None


def extract_s1_hiatus_segments(
    s1_episodes: list[dict[str, Any]],
    *,
    min_gap_days: int = 21,
) -> list[dict[str, Any]]:
    """Split TMDB season 1 episode list into broadcast segments separated by hiatus gaps."""
    items: list[tuple[int, date | None, str]] = []
    for e in s1_episodes or []:
        try:
            ep_num = int(e.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if ep_num < 1:
            continue
        raw_d = str(e.get("air_date") or "").strip()[:10]
        d_obj = _parse_iso_date(raw_d)
        items.append((ep_num, d_obj, d_obj.isoformat() if d_obj else ""))
    if not items:
        return []
    items.sort(key=lambda x: x[0])

    segments: list[dict[str, Any]] = []
    cur_start_ep = items[0][0]
    cur_end_ep = items[0][0]
    cur_start_date = items[0][2]
    cur_end_date = items[0][2]
    cur_start_year = items[0][1].year if items[0][1] else None
    cur_end_year = items[0][1].year if items[0][1] else None
    prev_dated_ep: int | None = items[0][0] if items[0][1] else None
    prev_dated_obj: date | None = items[0][1]
    prev_seg_end_ep = 0

    for ep_num, d_obj, d_iso in items[1:]:
        if d_obj is not None and prev_dated_obj is not None and prev_dated_ep is not None:
            gap = (d_obj - prev_dated_obj).days
            if gap >= min_gap_days and ep_num > prev_dated_ep:
                segments.append(
                    {
                        "offset": prev_seg_end_ep,
                        "start_ep": cur_start_ep,
                        "end_ep": cur_end_ep,
                        "count": cur_end_ep - cur_start_ep + 1,
                        "start_date": cur_start_date,
                        "end_date": cur_end_date,
                        "start_year": cur_start_year,
                        "end_year": cur_end_year,
                    }
                )
                prev_seg_end_ep = cur_end_ep
                cur_start_ep = ep_num
                cur_end_ep = ep_num
                cur_start_date = d_iso
                cur_end_date = d_iso
                cur_start_year = d_obj.year
                cur_end_year = d_obj.year
                prev_dated_ep = ep_num
                prev_dated_obj = d_obj
                continue

        cur_end_ep = ep_num
        if d_obj is not None:
            if not cur_start_date:
                cur_start_date = d_iso
                cur_start_year = d_obj.year
            cur_end_date = d_iso
            cur_end_year = d_obj.year
            prev_dated_ep = ep_num
            prev_dated_obj = d_obj

    segments.append(
        {
            "offset": prev_seg_end_ep,
            "start_ep": cur_start_ep,
            "end_ep": cur_end_ep,
            "count": cur_end_ep - cur_start_ep + 1,
            "start_date": cur_start_date,
            "end_date": cur_end_date,
            "start_year": cur_start_year,
            "end_year": cur_end_year,
        }
    )
    return segments


def infer_single_season_offset(
    *,
    raw_season: int,
    raw_episodes: list[int],
    seasons_meta: dict[str, Any] | None,
    s1_episodes: list[dict[str, Any]],
    pub_date: str | float | int | None = None,
    source_year: int | None = None,
    show_year: int | None = None,
    is_complete_pack: bool = False,
    pack_episode_count: int = 0,
    show_status: str = "",
    min_gap_days: int = 21,
    max_date_diff_days: int = 10,
) -> dict[str, Any] | None:
    """Infer reverse S02+ -> S01 offset for single-season TMDB shows via hiatus boundaries + unique anchor."""
    if int(raw_season or 1) < 2:
        return None
    meta = seasons_meta if isinstance(seasons_meta, dict) else {}
    raw_counts = meta.get("counts") or {}
    if not isinstance(raw_counts, dict):
        return None
    count_keys = {
        int(k)
        for k, v in raw_counts.items()
        if str(k).isdigit() and int(k) >= 1 and int(v) > 0
    }
    if not count_keys or any(k >= 2 for k in count_keys):
        return None

    all_segs = extract_s1_hiatus_segments(s1_episodes, min_gap_days=min_gap_days)
    cand_segs = [seg for seg in all_segs if seg["offset"] > 0]
    if not cand_segs:
        return None

    ep_air_dates: dict[int, date] = {}
    for e in s1_episodes or []:
        try:
            ep_num = int(e.get("episode_number") or 0)
        except (TypeError, ValueError):
            continue
        if ep_num >= 1:
            d_obj = _parse_iso_date(str(e.get("air_date") or ""))
            if d_obj is not None:
                ep_air_dates[ep_num] = d_obj

    frontier_eps: set[int] = set()
    for fk in ("last_aired", "next_aired"):
        info = meta.get(fk) or {}
        if isinstance(info, dict) and int(info.get("season") or 0) == 1 and int(info.get("episode") or 0) > 0:
            frontier_eps.add(int(info["episode"]))

    ref_date = _parse_pub_date(pub_date)
    clean_eps = sorted({int(e) for e in (raw_episodes or []) if int(e) > 0})

    def _year_ok(seg: dict[str, Any]) -> bool:
        if source_year is None:
            return True
        sy = int(source_year)
        if show_year is not None and sy == int(show_year):
            return True
        seg_sy = seg.get("start_year")
        seg_ey = seg.get("end_year")
        return bool(seg_sy is not None and seg_ey is not None and int(seg_sy) <= sy <= int(seg_ey))

    matched_seg: dict[str, Any] | None = None
    reason = ""

    # Tier 1: frontier match (+ air_date check when both ref_date and target air_date exist)
    # Complete packs without a matching air_date skip frontier matching to avoid mis-binding old packs.
    if clean_eps and frontier_eps and (not is_complete_pack or ref_date is not None):
        probe_ep = max(clean_eps)
        t1_matches: list[dict[str, Any]] = []
        for seg in cand_segs:
            if not _year_ok(seg):
                continue
            target_ep = int(seg["offset"]) + probe_ep
            if not (int(seg["start_ep"]) <= target_ep <= int(seg["end_ep"]) + 1):
                continue
            if not any(abs(target_ep - f_ep) <= 1 for f_ep in frontier_eps):
                continue
            if is_complete_pack and target_ep not in ep_air_dates:
                continue
            if ref_date is not None and target_ep in ep_air_dates:
                if abs((ep_air_dates[target_ep] - ref_date).days) > max_date_diff_days:
                    continue
            t1_matches.append(seg)
        if len(t1_matches) == 1:
            matched_seg = t1_matches[0]
            reason = "frontier"

    # Tier 2: unique air_date match against pub_date (±7 days)
    if matched_seg is None and clean_eps and ref_date is not None:
        probe_ep = max(clean_eps)
        t2_matches: list[dict[str, Any]] = []
        for seg in cand_segs:
            if not _year_ok(seg):
                continue
            target_ep = int(seg["offset"]) + probe_ep
            if not (int(seg["start_ep"]) <= target_ep <= int(seg["end_ep"])):
                continue
            air_d = ep_air_dates.get(target_ep)
            if air_d is None:
                continue
            if abs((air_d - ref_date).days) <= 7:
                t2_matches.append(seg)
        if len(t2_matches) == 1:
            matched_seg = t2_matches[0]
            reason = "air_date"

    # Tier 3: unique complete season pack episode count match
    if matched_seg is None and is_complete_pack:
        pack_cnt = int(pack_episode_count or 0) or (len(clean_eps) if len(clean_eps) >= 2 else 0)
        if pack_cnt > 0:
            t3_matches: list[dict[str, Any]] = []
            for seg in cand_segs:
                if not _year_ok(seg):
                    continue
                if int(seg["count"]) != pack_cnt:
                    continue
                if clean_eps and not (min(clean_eps) == 1 and max(clean_eps) == pack_cnt):
                    continue
                t3_matches.append(seg)
            if len(t3_matches) == 1:
                matched_seg = t3_matches[0]
                reason = "pack_count"

    if matched_seg is None:
        return None
    offset = int(matched_seg["offset"])
    seg_cnt = int(matched_seg["count"])
    max_s1_ep = max((int(s["end_ep"]) for s in all_segs), default=0)
    is_ended_show = str(show_status or "").strip().lower() in ("ended", "canceled")
    is_closed_seg = is_ended_show or (int(matched_seg["end_ep"]) < max_s1_ep)
    if is_closed_seg:
        max_src_ep = max(seg_cnt, max(clean_eps, default=0))
    elif offset >= max(seg_cnt + 12, 36):
        max_src_ep = offset
    else:
        max_src_ep = 0
    max_mapped = max(int(matched_seg["end_ep"]), offset + max(clean_eps or [1]))
    return {
        "source_season": int(raw_season),
        "target_season": 1,
        "episode_offset": offset,
        "episode_pad_width": 3 if max_mapped >= 100 else 2,
        "max_source_ep": max_src_ep,
        "reason": reason,
        "segment": matched_seg,
    }


def map_and_normalize_episode(
    text_candidates: list[str],
    season: int,
    episode: int,
    rename_rules: list[dict[str, Any]],
    *,
    tmdb_id: int | None = None,
    cat_row: dict[str, Any] | None = None,
) -> tuple[int, int]:
    """Apply explicit offset rules first; guard against legacy cumulative double-offset; fall back to TMDB normalization."""
    ms, me = map_episode_with_offset_rules(text_candidates, season, episode, rename_rules, tmdb_id=tmdb_id)
    if (ms, me) != (season, episode):
        if season >= 2 and ms == 1 and me > episode and cat_row:
            s_meta = cat_row.get("seasons_meta")
            if isinstance(s_meta, dict):
                ns_raw, ne_raw = normalize_tmdb_season_episode(
                    season,
                    episode,
                    s_meta,
                    show_status=str(cat_row.get("status") or ""),
                )
                raw_counts = s_meta.get("counts") or {}
                c1 = int(raw_counts.get("1") or 0) if isinstance(raw_counts, dict) else 0
                if (ns_raw, ne_raw) == (1, episode) and c1 > 0 and me > c1 + 4:
                    return 1, episode
        return ms, me
    if me <= 0 or not cat_row:
        return ms, me
    return normalize_tmdb_season_episode(
        ms,
        me,
        cat_row.get("seasons_meta"),
        show_status=str(cat_row.get("status") or ""),
    )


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

    def _allow_same_tier(cur_ml: int) -> bool:
        if sub_status == "active" and cur_ml >= 2 and cand_source not in ("BluRay", "REMUX"):
            return False
        return True

    def _allow_score_only(cur_ml: int) -> bool:
        if sub_status in ("active", "completed") and cur_ml >= 2 and cand_source not in ("BluRay", "REMUX"):
            return False
        return True

    def _check_emby_upgrade() -> tuple[bool, str]:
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

    if qb_entry is not None:
        qt = int(qb_entry.get("tier") or 0)
        qs = int(qb_entry.get("score") or 0)
        qgb = float(qb_entry.get("per_episode_gb") or 0.0)
        q_ml = int(qb_entry.get("match_level") or 1)
        qlabel = qb_entry.get("label") or ""
        if _is_meaningful_upgrade(
            cand_match_level=cand_match_level,
            cand_tier=cand_tier,
            cand_score=cand_score,
            cand_gb=cand_gb,
            cur_match_level=q_ml,
            cur_tier=qt,
            cur_score=qs,
            cur_gb=qgb,
            allow_same_tier_wash=_allow_same_tier(q_ml),
            allow_score_only_wash=_allow_score_only(q_ml),
            cand_is_hfr=cand_is_hfr,
            cur_is_hfr=bool(qb_entry.get("is_hfr")),
            cand_source=cand_source,
            cur_source=str(qb_entry.get("source") or _infer_source_from_text(str(qb_entry.get("name") or ""))),
        ):
            if dl_rec is not None:
                dt = int(dl_rec.get("quality_tier") or 0)
                ds = int(dl_rec.get("quality_score") or 0)
                dgb = float(dl_rec.get("per_episode_gb") or 0.0)
                d_ml = int(dl_rec.get("match_level") or 1)
                dlabel = dl_rec.get("resolution") or "已推送"
                if not _is_meaningful_upgrade(
                    cand_match_level=cand_match_level,
                    cand_tier=cand_tier,
                    cand_score=cand_score,
                    cand_gb=cand_gb,
                    cur_match_level=d_ml,
                    cur_tier=dt,
                    cur_score=ds,
                    cur_gb=dgb,
                    allow_same_tier_wash=_allow_same_tier(d_ml),
                    allow_score_only_wash=_allow_score_only(d_ml),
                    cand_is_hfr=cand_is_hfr,
                    cur_is_hfr=bool(dl_rec.get("is_hfr")),
                    cand_source=cand_source,
                    cur_source=str(dl_rec.get("source") or _infer_source_from_text(str(dl_rec.get("raw_title") or ""))),
                ):
                    return "in_qb", f"已推送 ({dlabel})"
            if in_emby:
                emby_needs_upg, emby_msg = _check_emby_upgrade()
                if not emby_needs_upg:
                    return "in_emby", emby_msg
            return "upgrade", f"qBittorrent 已有 {qlabel}，升级 {cand_label}"
        prog = float(qb_entry.get("progress") or 0.0)
        client = qb_entry.get("client_name") or "qBittorrent"
        return "in_qb", f"{client} {'做种中' if prog >= 1.0 else f'下载中 {int(prog * 100)}%'}"

    if dl_rec is not None:
        dt = int(dl_rec.get("quality_tier") or 0)
        ds = int(dl_rec.get("quality_score") or 0)
        dgb = float(dl_rec.get("per_episode_gb") or 0.0)
        d_ml = int(dl_rec.get("match_level") or 1)
        dlabel = dl_rec.get("resolution") or "已推送"
        if _is_meaningful_upgrade(
            cand_match_level=cand_match_level,
            cand_tier=cand_tier,
            cand_score=cand_score,
            cand_gb=cand_gb,
            cur_match_level=d_ml,
            cur_tier=dt,
            cur_score=ds,
            cur_gb=dgb,
            allow_same_tier_wash=_allow_same_tier(d_ml),
            allow_score_only_wash=_allow_score_only(d_ml),
            cand_is_hfr=cand_is_hfr,
            cur_is_hfr=bool(dl_rec.get("is_hfr")),
            cand_source=cand_source,
            cur_source=str(dl_rec.get("source") or _infer_source_from_text(str(dl_rec.get("raw_title") or ""))),
        ):
            if in_emby:
                emby_needs_upg, emby_msg = _check_emby_upgrade()
                if not emby_needs_upg:
                    return "in_emby", emby_msg
            return "upgrade", f"历史已有 {dlabel}，升级 {cand_label}"
        return "in_qb", f"已推送 ({dlabel})"

    if in_emby:
        emby_needs_upg, emby_msg = _check_emby_upgrade()
        return ("upgrade" if emby_needs_upg else "in_emby"), emby_msg

    if cand_match_level == 1:
        return "download", f"SDR 兜底 ({cand_label})"
    return "download", f"按订阅规格下载 ({cand_label})"

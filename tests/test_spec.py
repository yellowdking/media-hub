"""Poster-wall SpecProfile, auto-subscribe eligibility, SDR fallback, and episode offset mapping tests."""

from app.domain.episode_mapping import map_episode_with_offset_rules
from app.domain.parser import parse_torrent_title
from app.domain.spec import (
    build_emby_auto_subscription_spec,
    build_spec_profile,
    check_auto_subscribe_eligibility,
    is_item_eligible_untracked,
    match_candidate_to_subscription,
)
from app.domain.upgrade_policy import evaluate_episode_action


def test_auto_subscribe_tv_ep1_4k_hdr_vs_dv_and_sdr() -> None:
    ep1_hdr = parse_torrent_title("New Show S01E01 2026 2160p WEB-DL H.265 HDR-TeamWebA [新剧]")
    ep1_dv = parse_torrent_title("DV Show S01E01 2026 2160p WEB-DL H.265 DoVi-TeamWebA [视界剧]")
    ep3_hdr = parse_torrent_title("Mid Show S01E03 2026 2160p WEB-DL H.265 HDR-TeamWebA [半途剧]")

    # Default policy disables blind TV/donghua Ep1 auto-subscribe (driven by hotlist instead)
    assert check_auto_subscribe_eligibility("tv", [(ep1_hdr, build_spec_profile(ep1_hdr, "tv"))]) is None

    ep1_policy = {"auto_ep1_tv_donghua": True}
    # When hotlist is enabled, blind TV/donghua Ep1 auto-subscribe must stay blocked
    assert check_auto_subscribe_eligibility("tv", [(ep1_hdr, build_spec_profile(ep1_hdr, "tv"))], ep1_policy, hotlist_enabled=True) is None
    auto_ok = check_auto_subscribe_eligibility("tv", [(ep1_hdr, build_spec_profile(ep1_hdr, "tv"))], ep1_policy)
    assert auto_ok is not None
    assert auto_ok["target_spec_key"] == "2160p:HDR"
    assert auto_ok["sdr_fallback"] is True
    assert auto_ok["allow_dv"] is False

    # DV Ep1 must NOT auto-subscribe when DV is excluded
    assert check_auto_subscribe_eligibility("tv", [(ep1_dv, build_spec_profile(ep1_dv, "tv"))], ep1_policy) is None
    # Episode 3 without Episode 1 must NOT auto-subscribe
    assert check_auto_subscribe_eligibility("tv", [(ep3_hdr, build_spec_profile(ep3_hdr, "tv"))], ep1_policy) is None

    # Complete Season 1 2160p HDR pack & CR anime pack auto-subscribe too
    s1_pack = parse_torrent_title("[剧集]Pack Show S01 Complete 2026 2160p WEB-DL H265 HDR-TeamWebA[合集剧 全8集][28.0 GB]")
    auto_pack = check_auto_subscribe_eligibility("tv", [(s1_pack, build_spec_profile(s1_pack, "tv"))], ep1_policy)
    assert auto_pack is not None
    assert auto_pack["target_spec_key"] == "2160p:HDR"

    cr_pack = parse_torrent_title("[动漫]Anime Pack S01 Complete 2026 1080p CR WEB-DL-TeamWebC[CR全集番剧 全12集][12.0 GB]")
    auto_cr_pack = check_auto_subscribe_eligibility("anime", [(cr_pack, build_spec_profile(cr_pack, "anime"))])
    assert auto_cr_pack is not None
    assert auto_cr_pack["target_platform"] == "CR"


def test_auto_subscribe_anime_cr_and_manual_categories() -> None:
    cr_anime = parse_torrent_title("Anime One S01E05 2026 1080p CR WEB-DL-TeamWebB [番剧一]")
    baha_anime = parse_torrent_title("Anime Two S01E05 2026 1080p Baha WEB-DL-TeamWebB [番剧二]")
    doc_ep1 = parse_torrent_title("Nature S01E01 2026 2160p WEB-DL HDR [自然 纪录片]")

    auto_cr = check_auto_subscribe_eligibility("anime", [(cr_anime, build_spec_profile(cr_anime, "anime"))])
    assert auto_cr is not None
    assert auto_cr["target_platform"] == "CR"

    assert check_auto_subscribe_eligibility("anime", [(baha_anime, build_spec_profile(baha_anime, "anime"))]) is None
    assert check_auto_subscribe_eligibility("doc", [(doc_ep1, build_spec_profile(doc_ep1, "doc"))]) is None
    assert check_auto_subscribe_eligibility("variety", [(doc_ep1, build_spec_profile(doc_ep1, "variety"))]) is None
    assert check_auto_subscribe_eligibility("movie", [(doc_ep1, build_spec_profile(doc_ep1, "movie"))]) is None


def test_sdr_fallback_and_upgrade_action() -> None:
    sub = {
        "target_spec_key": "2160p:HDR",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": False,
        "target_platform": "",
        "sdr_fallback": True,
        "allow_dv": False,
    }
    p_1080_sdr = parse_torrent_title("Show S01E02 2026 1080p WEB-DL-TeamWebA")
    p_2160_sdr = parse_torrent_title("Show S01E02 2026 2160p WEB-DL-TeamWebA")
    p_2160_hdr = parse_torrent_title("Show S01E02 2026 2160p WEB-DL HDR-TeamWebA")
    p_2160_dv = parse_torrent_title("Show S01E02 2026 2160p WEB-DL DoVi-TeamWebA")

    sp_1080 = build_spec_profile(p_1080_sdr, "tv")
    sp_2160_sdr = build_spec_profile(p_2160_sdr, "tv")
    sp_2160_hdr = build_spec_profile(p_2160_hdr, "tv")
    sp_2160_dv = build_spec_profile(p_2160_dv, "tv")

    assert match_candidate_to_subscription(sp_1080, sub) == 1
    assert match_candidate_to_subscription(sp_2160_sdr, sub) == 1
    assert match_candidate_to_subscription(sp_2160_hdr, sub) == 2
    assert match_candidate_to_subscription(sp_2160_dv, sub) == 0

    # First grab 2160p SDR as fallback, then upgrade when 2160p HDR arrives
    act_fb, _ = evaluate_episode_action(
        cand_match_level=1,
        cand_tier=sp_2160_sdr.tier,
        cand_score=sp_2160_sdr.score,
        cand_gb=3.0,
        cand_res=sp_2160_sdr.resolution,
        cand_label=sp_2160_sdr.label,
        qb_entry=None,
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub,
    )
    assert act_fb == "download"

    act_upg, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_2160_hdr.tier,
        cand_score=sp_2160_hdr.score,
        cand_gb=4.5,
        cand_res=sp_2160_hdr.resolution,
        cand_label=sp_2160_hdr.label,
        qb_entry={
            "tier": sp_2160_sdr.tier,
            "score": sp_2160_sdr.score,
            "per_episode_gb": 3.0,
            "match_level": 1,
            "label": sp_2160_sdr.label,
            "progress": 1.0,
            "client_name": "QB1",
        },
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub,
    )
    assert act_upg == "upgrade"


def test_map_episode_with_offset_rules() -> None:
    rules = [
        {
            "enabled": True,
            "mode": "offset",
            "match_pattern": "Renegade Immortal",
            "source_season": 4,
            "target_season": 1,
            "episode_offset": 185,
        }
    ]
    s, e = map_episode_with_offset_rules(["Renegade Immortal S04E01 1080p"], 4, 1, rules)
    assert (s, e) == (1, 186)


def test_untracked_eligibility_and_same_spec_volume_wash() -> None:
    p_1080 = parse_torrent_title("[剧集]Gift S01E04 2026 1080p WEB-DL-TeamWebA[礼物][1.5 GB]")
    p_2160_sdr = parse_torrent_title("[剧集]Other S01E20 2026 2160p WEB-DL-TeamWebA[你却爱着一个他][2.8 GB]")
    p_2160_hdr = parse_torrent_title("[剧集]Good S01E01 2026 2160p WEB-DL HDR-TeamWebA[古乐风华录][4.2 GB]")
    p_2160_dv = parse_torrent_title("[剧集]DV S01E01 2026 2160p WEB-DL DoVi-TeamWebA[视界剧][3.8 GB]")
    p_baha = parse_torrent_title("[剧集]Magic S01E23 2026 1080p Baha WEB-DL-TeamWebB[2026年10月新番 | 魔法][450 MB]")
    p_cr = parse_torrent_title("[动漫]Frieren S02E05 2026 1080p CR WEB-DL-TeamWebA[葬送的芙莉莲][1.1 GB]")
    p_short = parse_torrent_title("[短剧]Short S01 1080p WEB-DL-TeamWebA[短剧][350 MB]")

    assert is_item_eligible_untracked("tv", p_1080, build_spec_profile(p_1080, "tv")) is False
    # 2160p SDR is eligible when sdr_fallback=True (default) so 4K SDR shows (e.g. MGTV) get TMDB-resolved and shown on wall,
    # while remaining hidden when sdr_fallback=False.
    assert is_item_eligible_untracked("tv", p_2160_sdr, build_spec_profile(p_2160_sdr, "tv")) is True
    assert is_item_eligible_untracked("tv", p_2160_sdr, build_spec_profile(p_2160_sdr, "tv"), {"sdr_fallback": False}) is False
    assert is_item_eligible_untracked("tv", p_2160_hdr, build_spec_profile(p_2160_hdr, "tv")) is True
    assert is_item_eligible_untracked("tv", p_2160_dv, build_spec_profile(p_2160_dv, "tv")) is False
    assert is_item_eligible_untracked("anime", p_baha, build_spec_profile(p_baha, "anime")) is False
    assert is_item_eligible_untracked("anime", p_cr, build_spec_profile(p_cr, "anime")) is True
    assert is_item_eligible_untracked("short_drama", p_short, build_spec_profile(p_short, "tv")) is False

    # Same-spec larger-volume wash: 3.5 GB -> 4.5 GB upgrades, 3.5 GB -> 3.7 GB skips
    sub = {
        "target_spec_key": "2160p:HDR",
        "target_resolution": "2160p",
        "target_dr": "HDR",
        "target_hfr": False,
        "target_platform": "",
        "sdr_fallback": True,
        "allow_dv": False,
    }
    sp_hdr = build_spec_profile(p_2160_hdr, "tv")
    act_big, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hdr.tier,
        cand_score=sp_hdr.score,
        cand_gb=4.5,
        cand_res=sp_hdr.resolution,
        cand_label=sp_hdr.label,
        qb_entry={
            "tier": sp_hdr.tier,
            "score": sp_hdr.score,
            "per_episode_gb": 3.5,
            "match_level": 2,
            "label": sp_hdr.label,
            "progress": 1.0,
            "client_name": "QB1",
        },
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub,
    )
    assert act_big == "upgrade"

    act_small, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_hdr.tier,
        cand_score=sp_hdr.score,
        cand_gb=3.7,
        cand_res=sp_hdr.resolution,
        cand_label=sp_hdr.label,
        qb_entry={
            "tier": sp_hdr.tier,
            "score": sp_hdr.score,
            "per_episode_gb": 3.5,
            "match_level": 2,
            "label": sp_hdr.label,
            "progress": 1.0,
            "client_name": "QB1",
        },
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=sub,
    )
    assert act_small == "in_qb"


def test_build_emby_auto_subscription_spec() -> None:
    p_tv = parse_torrent_title("[剧集]InLib S01E05 2026 1080p WEB-DL-TeamWebA[库内剧][1.5 GB]")
    tv_sub = build_emby_auto_subscription_spec("tv", [(p_tv, build_spec_profile(p_tv, "tv"))])
    assert tv_sub is not None
    assert tv_sub["target_spec_key"] == "2160p:HDR"
    assert tv_sub["sdr_fallback"] is True
    assert tv_sub["allow_dv"] is False
    assert tv_sub["source"] == "auto_emby"

    # Donghua uses clean 2160p:HDR spec without "其他" prefix
    p_dh = parse_torrent_title("[国漫]Tales S01E113 2024 2160p WEB-DL HDR-TeamWebA[牧神记][1.8 GB]")
    sp_dh = build_spec_profile(p_dh, "donghua")
    assert sp_dh.spec_key == "2160p:HDR"
    assert sp_dh.label == "2160p HDR"
    dh_sub = build_emby_auto_subscription_spec("donghua", [(p_dh, sp_dh)])
    assert dh_sub is not None
    assert dh_sub["target_spec_key"] == "2160p:HDR"
    assert dh_sub["target_platform"] == ""

    # Anime always sets CR priority + sdr_fallback=True so any platform works when CR is absent
    p_baha = parse_torrent_title("[动漫]Diamond S01E188 2026 1080p Baha WEB-DL-TeamWebB[钻石王牌][500 MB]")
    sp_baha = build_spec_profile(p_baha, "anime")
    an_sub = build_emby_auto_subscription_spec("anime", [(p_baha, sp_baha)])
    assert an_sub is not None
    assert an_sub["target_platform"] == "CR"
    assert an_sub["sdr_fallback"] is True

    p_cr = parse_torrent_title("[动漫]Frieren S02E05 2026 1080p CR WEB-DL-TeamWebA[葬送的芙莉莲][1.1 GB]")
    sp_cr = build_spec_profile(p_cr, "anime")
    assert match_candidate_to_subscription(sp_baha, an_sub) == 1  # fallback grabs Baha
    assert match_candidate_to_subscription(sp_cr, an_sub) == 2  # CR matches tier 2
    act_upg, _ = evaluate_episode_action(
        cand_match_level=2,
        cand_tier=sp_cr.tier,
        cand_score=sp_cr.score,
        cand_gb=1.1,
        cand_res=sp_cr.resolution,
        cand_label=sp_cr.label,
        qb_entry={
            "tier": sp_baha.tier,
            "score": sp_baha.score,
            "per_episode_gb": 0.5,
            "match_level": 1,
            "label": sp_baha.label,
            "progress": 1.0,
            "client_name": "QB1",
        },
        in_emby=False,
        emby_ep=None,
        dl_rec=None,
        sub=an_sub,
    )
    assert act_upg == "upgrade"

    p_var = parse_torrent_title("[综艺]Haha S01E10 2026 2160p WEB-DL-TeamWebB[哈哈哈哈哈][4.0 GB]")
    var_sub = build_emby_auto_subscription_spec("variety", [(p_var, build_spec_profile(p_var, "variety"))])
    assert var_sub is not None and var_sub["target_spec_key"] == "2160p:SDR"

    assert build_emby_auto_subscription_spec("movie", []) is None
    assert build_emby_auto_subscription_spec("short_drama", []) is None




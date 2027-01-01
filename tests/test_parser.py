"""Tests for multi-site PT RSS title and metadata parser."""

from app.domain.parser import parse_torrent_title


def test_site_a_subtitle_episode_extraction():
    raw = (
        "[电视剧]The Story Untold S01 2026 1080p NF WEB-DL H.264 AAC2.0-TeamWebA"
        "[不为人知的故事 / 那个不为人知的故事(剧版) | 第19集 | 1080p SDR | 类型: 爱情/犯罪 | 主演: 黄轩/金晨]"
        "[1.75 GB][anonymous]"
    )
    p = parse_torrent_title(raw, site_name="SiteA", enclosure_bytes=1877815674)
    assert p.media_type == "tv"
    assert p.title_en == "The Story Untold"
    assert p.title_cn == "不为人知的故事"
    assert "那个不为人知的故事" in p.cn_aliases
    assert p.season == 1
    assert p.episodes == [19]
    assert p.resolution == "1080p"
    assert p.is_hdr is False
    assert p.is_dv is False
    assert p.release_group == "TeamWebA"
    assert 1.7 <= p.per_episode_gb <= 1.8


def test_nested_brackets_and_season_digit_alias():
    raw = (
        "[电视剧(TV Series)]Good Partner 2026 S02E08 1080p friDay WEB-DL H264 AAC-TeamWebC"
        "[好搭档2 | 第08集 | 导演: 徐闵静 | 主演: 张娜拉 [韩语/简繁中字]][4.49 GB]"
    )
    p = parse_torrent_title(raw, site_name="SiteB", rss_category="电视剧(TV Series)")
    assert p.media_type == "tv"
    assert p.title_cn == "好搭档2"
    assert "好搭档" in p.cn_aliases
    assert p.season == 2
    assert p.episodes == [8]
    assert p.release_group == "TeamWebC"
    assert round(p.size_gb, 2) == 4.49


def test_hdrvi_60fps_and_dv5():
    raw_hdr = (
        "[TV Series/HD]Live in This Moment S01E20 2160p TX WEB-DL AAC2.0 HDR HFR H.265-TeamWebM"
        "[此刻的生活 | 2026 | 第1季第20集 | 2160p HDRVi 60FPS | 中国大陆][4.88 GB][N/A]"
    )
    p1 = parse_torrent_title(raw_hdr, site_name="SiteC", rss_category="TV Series/HD")
    assert p1.media_type == "tv"
    assert p1.resolution == "2160p"
    assert p1.is_hdr is True
    assert p1.is_hfr is True
    assert p1.fps == 60
    assert p1.is_dv is False
    assert p1.episodes == [20]

    raw_dv = (
        "[TV Series/HD]Still a Family S01E31 2160p TX WEB-DL AAC2.0 DV H.265-TeamWebM"
        "[多喜一家人 | 2026 | 第1季第31集 | 2160p DV5杜比视界][2.8 GB][N/A]"
    )
    p2 = parse_torrent_title(raw_dv, site_name="SiteC", rss_category="TV Series/HD")
    assert p2.is_dv is True
    assert p2.is_hdr is False


def test_dolby_audio_not_confused_with_dv_and_multi_episode():
    raw = (
        "[TV Series电视剧]CCTV-8 Live in This Moment 2026 S01E19-E20 1080i HDTV AVS+ DD5.1-TeamTV"
        "[中央电视台电视剧频道 此刻的生活 第19-20集【AVS+卫星源码｜高码率｜杜比环绕5.1】TeamTV小组录制作品]"
        "[7.62 GB][anonymous]"
    )
    p = parse_torrent_title(raw, site_name="SiteD", rss_category="TV Series电视剧")
    assert p.media_type == "tv"
    assert p.is_dv is False
    assert p.is_hq is True
    assert p.episodes == [19, 20]
    assert p.title_cn == "此刻的生活"
    assert p.title_en == "Live in This Moment"
    assert p.release_group == "TeamTV"
    assert 3.7 <= p.per_episode_gb <= 3.9


def test_hdr_vivid_with_space_and_short_drama_classification():
    raw_vivid = (
        "[TV Series电视剧]Live in This Moment 2026 S01E15-E22 2160p 60fps WEB-DL HEVC 10bit HDR Vivid-TeamTV"
        "[此刻的生活 第15-22集][35.00 GB]"
    )
    pv = parse_torrent_title(raw_vivid, site_name="SiteD")
    assert pv.is_hdr is True
    assert "HDRVivid" in pv.hdr_types
    assert pv.is_hfr is True

    raw_short = "[短剧]同心共筑新鱼塘 S01 1080p WEB-DL H.265 AAC2.0-TeamWebA[同心共筑新鱼塘 | 全123集][357.42 MB]"
    ps = parse_torrent_title(raw_short, site_name="SiteA")
    assert ps.media_type == "short_drama"

    raw_short2 = "[TV Series]Sleepless Harbor S01E01 2160p WEB-DL H265-TeamWebD[短剧: 不夜港 第01集][1.50 GB]"
    ps2 = parse_torrent_title(raw_short2, site_name="SiteE")
    assert ps2.media_type == "short_drama"


def test_subteam_at_group_thai_prefix_and_complete_pack():
    raw_subteam = (
        "[TV Series/剧集(分集）]The Empire as Betrothal S01E10 2026 2160p WEB-DL AAC H265-Pure@TeamWebD"
        "[御廷谣 / 江山为聘 第10集 | 主演: 吴谨言 陈哲远][1.55 GB][anonymous]"
    )
    p1 = parse_torrent_title(raw_subteam, site_name="SiteE")
    assert p1.media_type == "tv"
    assert p1.release_group == "Pure@TeamWebD"
    assert p1.title_cn == "御廷谣"
    assert "江山为聘" in p1.cn_aliases
    assert p1.episodes == [10]

    raw_thai = (
        "[TV Series/海外剧集(分集）]Under Her Rules S01E06 2026 2160p IQ WEB-DL DDP5.1 H265-TeamWebD"
        "[泰剧: 她的法则 / 她主规则 第06集][895.27 MB][anonymous]"
    )
    p2 = parse_torrent_title(raw_thai, site_name="SiteE")
    assert p2.title_cn == "她的法则"
    assert p2.per_episode_gb < 1.0

    raw_pack = (
        "[综艺]Hometown Food Contest S01 2026 2160p WEB-DL H265 AAC-TeamWebB"
        "[家乡美食大赛 第一季 全20期 | 真人秀][140.59 GB][anonymous]"
    )
    p3 = parse_torrent_title(raw_pack, site_name="SiteF")
    assert p3.media_type == "variety"
    assert p3.is_complete_pack is True


def test_anime_seasonal_prefix_and_platform_extraction():
    raw = (
        "[动漫(Animations)]Kashita Maryoku wa Revo Barai de Kyousei Choushuu 2026 S01E11 2160p IQ WEB-DL H265 AAC-TeamWebC"
        "[2026年10月新番 | 用【循环利息】强制收回借出的魔力/Magic Repo Man | 第11集][579.92 MB]"
    )
    p = parse_torrent_title(raw, site_name="SiteB")
    assert p.media_type == "anime"
    assert p.platform == "IQ"
    assert p.title_cn == "用【循环利息】强制收回借出的魔力"
    assert p.episodes == [11]

    raw_cr = (
        "[Animations]Frieren S02E05 2026 1080p CR WEB-DL AVC AAC-TeamWebA"
        "[葬送的芙莉莲 第二季 第05集][1.12 GB]"
    )
    p_cr = parse_torrent_title(raw_cr, site_name="SiteA")
    assert p_cr.media_type == "anime"
    assert p_cr.platform == "CR"
    assert p_cr.title_cn == "葬送的芙莉莲"

    raw_blue = (
        "[剧集]Blue Box S02E35 2026 1080p NF WEB-DL x264 DDP5.1-TeamWebB"
        "[青之箱 第二季 アオのハコ Season 2 第35集 ｜类型: 喜剧 / 爱情 / 动画 / 运动][978.99 MB]"
    )
    p_blue = parse_torrent_title(raw_blue, site_name="SiteF")
    assert p_blue.media_type == "anime"
    assert p_blue.platform == "NF"
    assert p_blue.title_cn == "青之箱"

    raw_space = (
        "[剧集]The Story Untold S01E19 2026 1080p NF WEB-DL x264 AAC-TeamWebB"
        "[不为人知的故事 那个不为人知的故事(剧版) 第19集][1.75 GB]"
    )
    p_sp = parse_torrent_title(raw_space, site_name="SiteF")
    assert "不为人知的故事" in p_sp.cn_aliases
    assert p_sp.platform == "NF"


def test_dot_separated_qb_torrent_and_video_filenames():
    folder = "火场追凶.Fire.Investigator.S01.2026.2160p.YK.HQ.WEB-DL.H265.DTS-TeamWebB"
    pf = parse_torrent_title(folder)
    assert pf.title_cn == "火场追凶"
    assert pf.title_en == "Fire Investigator"
    assert pf.season == 1
    assert pf.resolution == "2160p"
    assert pf.is_hq is True
    assert pf.platform == "YK"
    assert pf.release_group == "TeamWebB"

    mkv = "牧神记.Tales.of.Qin.Mu.S01E113.2024.2160p.Bilibili.WEB-DL.HDR.H265.AAC-TeamWebB.mkv"
    pm = parse_torrent_title(mkv)
    assert pm.title_cn == "牧神记"
    assert pm.title_en == "Tales of Qin Mu"
    assert pm.episodes == [113]
    assert pm.is_hdr is True
    assert pm.platform == "Bilibili"
    assert pm.release_group == "TeamWebB"


def test_baha_anime_under_drama_tag_and_short_drama_variants():
    baha = (
        "[剧集]Mahou no Shimai LuluttoLilly Part 2 S01E23 2026 1080p Baha WEB-DL x264 AAC-AnimeS@TeamWebB"
        "[2026年10月新番 | 魔法姊妹露露特莉莉 | 第23集][450 MB]"
    )
    p = parse_torrent_title(baha, site_name="SiteF")
    assert p.media_type == "anime"
    assert p.platform == "Baha"

    sd = "[短剧]林医生这个男人 S01 1080p WEB-DL H265-TeamWebA[林医生 | 全90集][420 MB]"
    ps = parse_torrent_title(sd, site_name="SiteA")
    assert ps.media_type == "short_drama"


def test_donghua_detection_and_season_alias_cleanup():
    x1 = (
        "[动漫]Renegade Immortal S01 2023 2160p TX WEB-DL H.265 DDP2.0-TeamWebA"
        "[仙逆 / 仙逆 第1季 | 第171集 | 4K SDR][1.16 GB]"
    )
    p1 = parse_torrent_title(x1, site_name="SiteA")
    assert p1.media_type == "donghua"
    assert p1.title_cn == "仙逆"

    x2 = (
        "[剧集]Renegade Immortal S01E171 2023 2160p WEB-DL H265 DDP2.0-TeamWebB"
        "[[国创连载] 仙逆 第171集 | 类型：剧情 动画 古装][1.11 GB]"
    )
    p2 = parse_torrent_title(x2, site_name="SiteF")
    assert p2.media_type == "donghua"
    assert p2.title_cn == "仙逆"

    m1 = (
        "[动漫]Tales of Herding Gods S01 2024 2160p WEB-DL H.265 HDR AAC-TeamWebA"
        "[牧神记 / Tales of Qin Mu | 第113集 | 4K HDR [内嵌中字]][1.89 GB]"
    )
    pm = parse_torrent_title(m1, site_name="SiteA")
    assert pm.media_type == "donghua"
    assert pm.title_cn == "牧神记"

    fr = (
        "[Animations/动漫]A Record of a Mortal's Journey to Immortality S01E202 2020 2160p WEB-DL AAC H265-Pure@TeamWebD"
        " [国漫: 凡人修仙传 / 凡人修仙传：风起天南 第202集][2.45 GB]"
    )
    pf = parse_torrent_title(fr, site_name="SiteE")
    assert pf.media_type == "donghua"
    assert pf.title_cn == "凡人修仙传"

    # Season / Part suffix strips cleanly on anime
    an = parse_torrent_title(
        "[剧集]Daiya no A act II Part 2 S04E23 2026 1080p Baha WEB-DL x264 AAC-AnimeS@TeamWebB"
        "[2026年10月新番 钻石王牌 第四季 Part 2 第23集][491 MB]"
    )
    assert an.media_type == "anime"
    assert an.title_en == "Daiya no A act II"
    assert "钻石王牌" in an.cn_aliases

    # Spinoff qualifiers / short franchise words must NOT be extracted as standalone aliases
    db_beerus = parse_torrent_title(
        "[动漫]Dragon Ball Super Beerus 2026 S01E10 1080p CR WEB-DL-TeamWebC"
        "[2026年10月新番 | 龙珠超 比鲁斯 | 第10集][1.18 GB]"
    )
    assert "龙珠超 比鲁斯" in db_beerus.cn_aliases
    assert "龙珠超" not in db_beerus.cn_aliases

    wuha_sp = parse_torrent_title(
        "[综艺]HaHaHaHaHa S07 2020 2160p TX WEB-DL-TeamWebA"
        "[哈哈哈哈哈 特别篇 第01期][2.5 GB]"
    )
    assert "哈哈哈哈哈 特别篇" in wuha_sp.cn_aliases
    assert "哈哈哈哈哈" not in wuha_sp.cn_aliases

    # Complete season pack extracts pack_episode_count and per-episode average GB
    pack = parse_torrent_title(
        "[动漫(Animations)]Tensei Kizoku Kantei Skill de Nariagaru 2026 S03 Complete 1080p CR WEB-DL H264 AAC-TeamWebC"
        "[2026年10月新番 | 转生贵族靠着鉴定技能一飞冲天 第三季 | 全12集 [日语/多语字幕]][14.29 GB]"
    )
    assert pack.is_complete_pack is True
    assert pack.season == 3
    assert pack.pack_episode_count == 12
    assert 1.18 <= pack.per_episode_gb <= 1.20


def test_part_colon_movie_title_year_season_variety_and_bilingual_latin_split():
    # Animated film with "第一部：副标题" must NOT be stripped to "三国" or given season=1
    tk = parse_torrent_title(
        "[动漫(Animations)]Three Kingdoms The Beginning 2026 2160p WEB-DL 60Fps HQ H265 10bit DTS5.1-UBWEB"
        "[三国第一部：争洛阳 | 导演: 谢君伟 | 主演: 王凯 [国语/中字] [4K60FPS HQ版]][19.24 GB]"
    )
    assert tk.title_cn == "三国第一部：争洛阳"
    assert tk.title_en == "Three Kingdoms The Beginning"
    assert tk.season is None
    assert tk.episodes == []
    assert tk.is_complete_pack is False

    # Year-based variety complete pack: S2026 + "2026年度"
    h6_pack = parse_torrent_title(
        "[综艺]H!6 S2026 2026 1080p WEB-DL H265 AAC-ADWeb"
        "[你好，星期六 2026年度 全40期 共193集 / H!6][243.14 GB][anonymous]"
    )
    assert h6_pack.media_type == "variety"
    assert h6_pack.title_cn == "你好，星期六"
    assert h6_pack.title_en == "H!6"
    assert h6_pack.season == 2026
    assert h6_pack.is_complete_pack is True
    assert h6_pack.pack_episode_count == 40

    # Year-based variety episode clip: S2027E01 Peek + "2027年度 抢先逛"
    h6_peek = parse_torrent_title(
        "[综艺]H!6 S2027E01 Peek 2027 2160p MGTV WEB-DL H264 AAC-ADWeb"
        "[你好，星期六 2027年度 抢先逛  好六街抢先逛第01期：复古开场舞][3.38 GB][anonymous]"
    )
    assert h6_peek.title_cn == "你好，星期六"
    assert h6_peek.title_en == "H!6"
    assert h6_peek.season == 2027
    assert h6_peek.episodes == [1]
    assert h6_peek.episode_part == "抢先"

    # Bilingual CN + Latin subtitle splits cleanly
    child = parse_torrent_title(
        "[电影]The Child 2026 2160p NF WEB-DL HDR H.265 DDP5.1 Atmos-ADWeb"
        "[逝去的孩子 El niño | 类型: 剧情][13.88 GB][anonymous]"
    )
    assert child.media_type == "movie"
    assert child.title_cn == "逝去的孩子"
    assert "El niño" in child.cn_aliases
    assert child.title_en == "The Child"






"""Structured parser for multi-site PT RSS torrent titles and metadata."""

import re
from dataclasses import replace
from functools import lru_cache

from app.domain.models import ParsedTorrent, norm_title

_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*(TB|TiB|GB|GiB|MB|MiB|KB|KiB)\s*$", re.IGNORECASE)
_LEADING_TAG_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$")
_CAT_TAG_KW_RE = re.compile(
    r"(?:剧|影|漫|画|综|纪|短|番|秀|新番|国创|连载|动画|音乐|体育|合集|Complete|TV|Movie|Anim|Doc|Show|Series|Variety|MV|Other|其他)",
    re.IGNORECASE,
)
_BRACKET_CN_PREFIX_RE = re.compile(r"^\[([^\]]*[\u4e00-\u9fff][^\]]*)\][\s.]*(.*)$")

_DV_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:DV\d?|DoVi|Dolby[\s._-]?Vision)(?![A-Za-z0-9])|杜比视界",
    re.IGNORECASE,
)
_HDR10_PLUS_RE = re.compile(r"HDR10\+", re.IGNORECASE)
_HDR_VIVID_RE = re.compile(r"HDR[\s._-]?Vivid|HDRVi", re.IGNORECASE)
_HDR10_RE = re.compile(r"(?<![A-Za-z0-9])HDR10(?![A-Za-z0-9])", re.IGNORECASE)
_HDR_RE = re.compile(r"(?<![A-Za-z0-9])HDR(?![A-Za-z0-9])", re.IGNORECASE)
_HLG_RE = re.compile(r"(?<![A-Za-z0-9])HLG(?![A-Za-z0-9])", re.IGNORECASE)
_HQ_RE = re.compile(r"(?<![A-Za-z0-9])(?:HQ|MAXPLUS)(?![A-Za-z0-9])|高码率|臻彩", re.IGNORECASE)
_NEGATED_TECH_RE = re.compile(
    r"(?:并非|不是|不包含|不包括|不含|未包含|未带|未含|没有|不带|无需|无|非"
    r"|(?<![A-Za-z])(?:no|not|without|non)(?![A-Za-z]))"
    r"[\s:：\-_/]*"
    r"(?:杜比视界|Dolby[\s._-]*Vision|DoVi|DV|HDR10\+|HDR10|HDR[\s._-]*Vivid|HDR|HLG|DIY)",
    re.IGNORECASE,
)
_COMBO_DV_HDR_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:DV|DoVi)[\s._/+&-]*HDR(?:10\+?)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_NARRATIVE_TAIL_RE = re.compile(
    r"(?:[|｜/]\s*|\s+)(?:剧情简介|内容简介|简介\s*[:：]|剧情\s*[:：]|备注\s*[:：]|豆瓣\s*[:：评分]|IMDb\s*[:：]|获奖情况|官组招新|官组招募|转发禁转).*$",
    re.IGNORECASE,
)

_RES_RE = re.compile(r"(?<![A-Za-z0-9])(4320p|2160p|1080p|1080i|720p|8K|4K)(?![A-Za-z0-9])", re.IGNORECASE)
_FPS_RE = re.compile(r"(?<![A-Za-z0-9])(60|120)\s*FPS(?![A-Za-z0-9])|(?<![A-Za-z0-9])HFR(?![A-Za-z0-9])", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"(?<![A-Za-z0-9])(REMUX|WEB-?DL|WEBRip|HDTV|Blu-?Ray|UHD[\s._-]?Blu-?Ray)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CODEC_RE = re.compile(r"(?<![A-Za-z0-9])(H\.?265|HEVC|H\.?264|AVC|AVS\+|AV1)(?![A-Za-z0-9])", re.IGNORECASE)
_AUDIO_RE = re.compile(
    r"(?<![A-Za-z0-9])(Atmos|TrueHD(?:\s*7\.1)?|DTS-?HD\s*MA(?:\s*5\.1)?|DTS|DDP(?:\s*5\.1|\s*2\.0)?|DD\s*5\.1|AAC(?:\s*2\.0)?|FLAC)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_GROUP_RE = re.compile(r"-([A-Za-z0-9_@.]+)\s*$")
_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")

_SE_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])S((?:19|20)\d{2}|\d{1,2})E(\d{1,4})(?:\s*[-~]\s*(?:S(?:(?:19|20)\d{2}|\d{1,2}))?E?(\d{1,4}))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SEASON_ONLY_RE = re.compile(r"(?<![A-Za-z0-9])S((?:19|20)\d{2}|\d{1,2})(?![A-Za-z0-9])", re.IGNORECASE)
_EP_ONLY_RE = re.compile(
    r"(?<![A-Za-z0-9])EP?(\d{1,4})(?:\s*[-~]\s*(?:EP?)?(\d{1,4}))?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CN_SE_RE = re.compile(r"第\s*(\d{1,2})\s*季\s*第\s*(\d{1,8})(?:\s*[-~至到]\s*第?\s*(\d{1,8}))?\s*[集期话]")
_CN_EP_RE = re.compile(r"第\s*(\d{1,8})(?:\s*[-~至到]\s*第?\s*(\d{1,8}))?\s*([集期话])")
_CN_QI_SEASON_RE = re.compile(r"第\s*(\d{1,2})\s*期")
_VAR_DATE_EP_RE = re.compile(r"(?<![A-Za-z0-9])(20\d{6})(?![A-Za-z0-9])")
_ANIME_DASH_EP_RE = re.compile(
    r"(?:^|\s)[-\u2013\u2014]\s*(\d{1,3})(?:v\d)?(?:\s*[-~]\s*(\d{1,3})(?:v\d)?)?(?=\s*(?:[\[\(【（]|4320|1080|2160|720|8K|4K|WEB|BDRip|HEVC|AVC|H\.?26[45]|x26[45]|$))",
    re.IGNORECASE,
)
_SE_PART_RE = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})E(0\d+)-([1-3])(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_EP_PART_RE = re.compile(
    r"(?:第\s*\d+\s*[集期话]|E\d{1,4})\s*[（(\[\s_-]*(上|中|下|加更版?|纯享版?|抢先(?:看|逛)|Peek)(?![A-Za-z0-9])[）)\]]?",
    re.IGNORECASE,
)
_CN_SEASON_RE = re.compile(r"第\s*(\d{1,2})\s*(?:季|部(?!\s*[:：]))")
_CN_NUM_SEASON_RE = re.compile(r"第\s*([一二三四五六七八九十]+)\s*(?:季|部(?!\s*[:：]))")
_TOTAL_EPS_RE = re.compile(r"全\s*(\d{1,3})\s*[集期话]")

_COMPLETE_RE = re.compile(
    r"全\s*\d+\s*[集期话]|全集|Season[\s._-]*Pack|(?<![A-Za-z])Complete(?![A-Za-z])|合集",
    re.IGNORECASE,
)
_SPINOFF_QUALIFIER_RE = re.compile(
    r"^(?:特别篇|先导片|剧场版|电影版|番外篇?|外传|总集篇|导播版|加更版|纯享版|展演(?:版)?|OVA|OAD|SP)\b",
    re.IGNORECASE,
)
_REGION_PREFIX_RE = re.compile(
    r"^(?:"
    r"\[\s*\]\s*"
    r"|\[(?:(?:19|20)\d{2}年\d{1,2}月新番|新番|连载|完结|国漫|日漫|国创连载|国创|国产动画|动漫|动画|番剧|短剧|韩综|日综|美综|英综|港综|台综|国综|陆综|泰综|综艺|泰剧|马剧|韩剧|日剧|美剧|英剧|港剧|台剧|陆剧|国产剧)\]\s*"
    r"|(?:(?:19|20)\d{2}年\d{1,2}月新番|新番|国漫|日漫|国创连载|国创|国产动画|动漫|动画|番剧|短剧|泰剧|马剧|韩剧|日剧|美剧|英剧|港剧|台剧|陆剧|国产剧)\s*[|｜:：]?\s*"
    r"|(?:中国|大陆|内地|香港|台湾|日本|韩国|美国|英国|法国|德国|加拿大|澳大利亚|澳洲|印度|泰国|新加坡|马来西亚|丹麦|瑞典|挪威|芬兰|冰岛|俄罗斯|西班牙|意大利|巴西|墨西哥|欧美|华语|海外|国产|动画|其他)?电影[\s|｜:：]+"
    r"|(?:连载|韩综|日综|美综|英综|港综|台综|国综|陆综|泰综|综艺|德国剧|法剧|俄剧|西剧|意剧|北欧剧|欧美剧|海外剧|纪录片)[\s|｜:：]+"
    r")+"
)
_CCTV_PREFIX_RE = re.compile(r"^中央电视台[^\s|【]+频道\s*")

_PLATFORM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("B-Global", re.compile(r"(?<![A-Za-z0-9])B-?Global(?![A-Za-z0-9])", re.IGNORECASE)),
    ("CR", re.compile(r"(?<![A-Za-z0-9])(?:CR|Crunchyroll)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Baha", re.compile(r"(?<![A-Za-z0-9])(?:Baha|Bahamut)(?![A-Za-z0-9])|巴哈", re.IGNORECASE)),
    ("Bilibili", re.compile(r"(?<![A-Za-z0-9])(?:Bilibili|Bili)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("NF", re.compile(r"(?<![A-Za-z0-9])(?:NF|Netflix)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("IQ", re.compile(r"(?<![A-Za-z0-9])(?:IQ|iQIYI)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("AMZN", re.compile(r"(?<![A-Za-z0-9])(?:AMZN|Amazon)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("DSNP", re.compile(r"(?<![A-Za-z0-9])(?:DSNP|Disney\+)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("NowPlayer", re.compile(r"(?<![A-Za-z0-9])NowPlayer(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Friday", re.compile(r"(?<![A-Za-z0-9])Friday(?![A-Za-z0-9])", re.IGNORECASE)),
    ("Viu", re.compile(r"(?<![A-Za-z0-9])Viu(?![A-Za-z0-9])", re.IGNORECASE)),
    ("TX", re.compile(r"(?<![A-Za-z0-9])(?:TX|Tencent)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("YK", re.compile(r"(?<![A-Za-z0-9])(?:YK|Youku)(?![A-Za-z0-9])", re.IGNORECASE)),
    ("MGTV", re.compile(r"(?<![A-Za-z0-9])MGTV(?![A-Za-z0-9])", re.IGNORECASE)),
    ("ABEMA", re.compile(r"(?<![A-Za-z0-9])ABEMA(?![A-Za-z0-9])", re.IGNORECASE)),
]


def _extract_balanced_tail(text: str) -> tuple[str, str] | None:
    s = text.rstrip()
    if not s.endswith("]"):
        return None
    depth = 0
    for idx in range(len(s) - 1, -1, -1):
        ch = s[idx]
        if ch == "]":
            depth += 1
        elif ch == "[":
            depth -= 1
            if depth == 0:
                return s[:idx].rstrip(), s[idx + 1 : -1].strip()
    return None


def _parse_size_to_bytes(text: str) -> int:
    m = _SIZE_RE.match(text)
    if not m:
        return 0
    num = float(m.group(1))
    unit = m.group(2).upper()
    scale = {
        "KB": 1024,
        "KIB": 1024,
        "MB": 1024**2,
        "MIB": 1024**2,
        "GB": 1024**3,
        "GIB": 1024**3,
        "TB": 1024**4,
        "TIB": 1024**4,
    }[unit]
    return int(num * scale)


def _split_pt_title(raw_title: str) -> tuple[str, str, str, int, str]:
    work = raw_title.strip()
    cat_tag = ""
    lead = _LEADING_TAG_RE.match(work)
    if lead:
        cand_tag = lead.group(1).strip()
        cand_rest = lead.group(2).strip()
        is_cn_title_prefix = (
            bool(re.search(r"[\u4e00-\u9fff]", cand_tag))
            and not _CAT_TAG_KW_RE.search(cand_tag)
            and bool(re.match(r"^[.\s]*[A-Za-z0-9]", cand_rest))
        )
        if not is_cn_title_prefix:
            cat_tag = cand_tag
            work = cand_rest

    cn_lead_m = _BRACKET_CN_PREFIX_RE.match(work)
    if cn_lead_m and not _CAT_TAG_KW_RE.search(cn_lead_m.group(1)):
        cn_prefix = cn_lead_m.group(1).strip()
        rest_after = cn_lead_m.group(2).lstrip(". ")
        if rest_after:
            work = f"{cn_prefix} {rest_after}"

    uploader = ""
    size_bytes = 0
    subtitle = ""

    for _ in range(2):
        tail = _extract_balanced_tail(work)
        if not tail:
            break
        prefix, content = tail
        parsed_size = _parse_size_to_bytes(content)
        if parsed_size > 0 and size_bytes == 0:
            size_bytes = parsed_size
            work = prefix
        elif (
            size_bytes == 0
            and not uploader
            and len(content) <= 40
            and "|" not in content
            and "/" not in content
            and " " not in content
            and "集" not in content
            and "期" not in content
            and not re.search(r"(?:原盘|双语|字幕|简体|繁体|中字|完结|全集)", content)
        ):
            uploader = content
            work = prefix
        else:
            break

    tail = _extract_balanced_tail(work)
    if tail:
        prefix, content = tail
        if prefix:
            work = prefix
            subtitle = content

    return cat_tag, work.strip(), subtitle.strip(), size_bytes, uploader


def _detect_media_type(cat_tag: str, rss_category: str, subtitle: str, main_title: str = "") -> str:
    combined = f"{cat_tag} {rss_category}".lower()
    if (
        "短剧" in combined
        or re.search(r"(?:^|[|｜\s【\[])(?:微|竖屏)?短剧(?:\s*[:：|｜】\]]|$)", subtitle)
        or "短剧" in (main_title or "")
    ):
        return "short_drama"

    # Dedicated 国漫 (donghua) detection before generic anime
    if any(k in combined for k in ("国漫", "国创", "国产动画")) or re.search(
        r"(?:^|[|｜\s【\[])(?:国漫|国创连载|国创|国产动画)(?:\s*[:：|｜】\]]|$)", subtitle
    ):
        return "donghua"

    has_anime_tag = any(k in combined for k in ("动漫", "动画", "animation", "番剧", "anime"))
    has_jp_marker = (
        any(k in subtitle for k in ("日漫", "新番", "日语", "日本"))
        or bool(
            re.search(
                r"(?<![A-Za-z0-9])(?:CR|Crunchyroll|Baha|Bahamut|ABEMA|AnimeS@|NF|Netflix)(?![A-Za-z0-9])",
                main_title or "",
                re.IGNORECASE,
            )
        )
    )
    has_cn_donghua_marker = (
        any(k in subtitle for k in ("国语", "中国大陆", "内嵌中字", "配音：", "配音:"))
        or bool(
            re.search(
                r"(?<![A-Za-z0-9])(?:TX|Tencent|Bilibili|Bili|YK|Youku|MGTV)(?![A-Za-z0-9])",
                main_title or "",
                re.IGNORECASE,
            )
        )
    )
    if has_anime_tag and has_cn_donghua_marker and not has_jp_marker:
        return "donghua"

    if has_anime_tag:
        return "anime"
    if (
        re.search(r"(?:\d{4}年\d{1,2}月)?(?:新番|日漫|番剧)", subtitle)
        or re.search(r"类型\s*[:：][^|]*动画", subtitle)
        or bool(
            re.search(
                r"(?<![A-Za-z0-9])(?:CR|Crunchyroll|Baha|Bahamut|B-Global|ABEMA|AnimeS@|ANi|LoliHouse|NC-Raws|SubsPlease|Erai-raws)(?![A-Za-z0-9])",
                main_title or "",
                re.IGNORECASE,
            )
        )
    ):
        return "anime"
    if any(k in combined for k in ("综艺", "tv shows", "variety", "真人秀")):
        return "variety"
    if any(k in combined for k in ("电影", "movie", "movies")):
        return "movie"
    if any(k in combined for k in ("纪录片", "documentary", "doc")):
        return "doc"
    if any(k in combined for k in ("电视剧", "剧集", "tv series", "剧")):
        if "真人秀" in subtitle or ("第" in subtitle and "期" in subtitle and "集" not in subtitle):
            return "variety"
        return "tv"
    return "unknown"


_CN_DIGITS = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num_to_int(text: str) -> int | None:
    s = (text or "").strip()
    if not s:
        return None
    if "十" not in s:
        return _CN_DIGITS.get(s)
    tens_part, units_part = s.split("十", 1)
    tens = 1 if not tens_part else _CN_DIGITS.get(tens_part)
    units = 0 if not units_part else _CN_DIGITS.get(units_part)
    if tens is None or units is None:
        return None
    return tens * 10 + units


def _expand_range(start: int, end: int | None) -> list[int]:
    if end is None or end < start or end - start > 100:
        return [start]
    return list(range(start, end + 1))


def _extract_season_episodes(
    main_title: str,
    subtitle: str,
    media_type: str = "unknown",
) -> tuple[int | None, list[int], str]:
    season: int | None = None
    episodes: list[int] = []
    episode_part = ""

    part_m = _EP_PART_RE.search(f"{main_title} {subtitle}")
    if part_m:
        raw_p = part_m.group(1)
        if raw_p.lower() == "peek" or raw_p.startswith("抢先"):
            episode_part = "抢先"
        else:
            episode_part = raw_p.rstrip("版") if len(raw_p) > 2 else raw_p

    se_part = _SE_PART_RE.search(main_title)
    if se_part:
        season = int(se_part.group(1))
        ep_num = int(se_part.group(2))
        part_idx = {"1": "上", "2": "下", "3": "中"}.get(se_part.group(3), f"P{se_part.group(3)}")
        return season, [ep_num], episode_part or part_idx

    m = _SE_RANGE_RE.search(main_title)
    if m:
        season = int(m.group(1))
        start = int(m.group(2))
        end = int(m.group(3)) if m.group(3) else None
        return season, _expand_range(start, end), episode_part

    sm = _SEASON_ONLY_RE.search(main_title)
    if sm:
        season = int(sm.group(1))

    ep_m = _EP_ONLY_RE.search(main_title)
    if ep_m:
        start = int(ep_m.group(1))
        end = int(ep_m.group(2)) if ep_m.group(2) else None
        return season or 1, _expand_range(start, end), episode_part

    cn_se = _CN_SE_RE.search(subtitle)
    if cn_se:
        season = int(cn_se.group(1))
        start = int(cn_se.group(2))
        end = int(cn_se.group(3)) if cn_se.group(3) else None
        return season, _expand_range(start, end), episode_part

    for cn_ep in _CN_EP_RE.finditer(subtitle):
        unit = cn_ep.group(3)
        if unit == "期" and (
            media_type in ("anime", "donghua")
            or _COMPLETE_RE.search(main_title)
            or re.search(r"全\s*\d+\s*集", subtitle)
        ):
            continue
        start = int(cn_ep.group(1))
        end = int(cn_ep.group(2)) if cn_ep.group(2) else None
        if season is None:
            cn_s = _CN_SEASON_RE.search(subtitle)
            if cn_s:
                season = int(cn_s.group(1))
            else:
                cn_ns = _CN_NUM_SEASON_RE.search(subtitle)
                if cn_ns:
                    season = _cn_num_to_int(cn_ns.group(1)) or 1
                elif media_type in ("anime", "donghua"):
                    cn_qi = _CN_QI_SEASON_RE.search(subtitle)
                    season = int(cn_qi.group(1)) if cn_qi else 1
                else:
                    season = 1
        return season, _expand_range(start, end), episode_part

    if media_type == "variety" or "期" in subtitle:
        dm = _VAR_DATE_EP_RE.search(main_title) or _VAR_DATE_EP_RE.search(subtitle)
        if dm:
            return season or 1, [int(dm.group(1))], episode_part

    if media_type != "movie":
        dash_m = _ANIME_DASH_EP_RE.search(main_title)
        if dash_m:
            start = int(dash_m.group(1))
            end = int(dash_m.group(2)) if dash_m.group(2) else None
            return season or 1, _expand_range(start, end), episode_part

    if season is None:
        cn_s = _CN_SEASON_RE.search(subtitle)
        if cn_s:
            season = int(cn_s.group(1))
        else:
            cn_ns = _CN_NUM_SEASON_RE.search(subtitle)
            if cn_ns:
                season = _cn_num_to_int(cn_ns.group(1))
            elif media_type in ("anime", "donghua"):
                cn_qi = _CN_QI_SEASON_RE.search(subtitle)
                if cn_qi:
                    season = int(cn_qi.group(1))

    return season, episodes, episode_part


_CN_SUBTITLE_SPEC_TAIL_RE = re.compile(
    r"(?:"
    r"(?:\s+|(?<=[\u4e00-\u9fff]))(?:[美台港日韩英法德欧国澳加中]版\s*)?(?:4K\s*)?(?:UHD\s*)?(?:2160p\s*|1080[pi]\s*)?(?:蓝光\s*)?原盘.*$"
    r"|(?:\s+|(?<=[\u4e00-\u9fff]))(?:CC标准收藏版|标准收藏版).*$"
    r"|\s+(?:4K|8K|2160p|1080[pi]|720p|UHD|REMUX|Blu-?Ray|WEB-?DL|WEBRip|HDTV|DoVi|DV|HDR10\+?|HDR|SDR|HEVC|AVC|H\.?26[45]|x26[45])(?![A-Za-z0-9]).*$"
    r"|\s+(?:DIY|官方|内封|内嵌|外挂|自带|特效|双语|简繁|简体|繁体|简英|繁英|中英|国粤|国英|粤语|国语|多语|双音轨|多音轨)(?:[\s/+&-]|字幕|中字|配音|音轨|$).*$"
    r"|\s+(?:中字|中文字幕|双语字幕|简繁字幕|特效字幕|内封中字|内嵌中字|外挂中字|简繁中字|官方中字|自带中字|双语配音).*$"
    r")",
    re.IGNORECASE,
)

_ALIAS_STOPWORD_KEYS = frozenset(
    {
        "简体",
        "繁体",
        "简繁",
        "简英",
        "繁英",
        "中英",
        "中字",
        "双语",
        "多语",
        "国语",
        "粤语",
        "国粤",
        "国英",
        "日语",
        "英语",
        "韩语",
        "法语",
        "德语",
        "内封",
        "内嵌",
        "外挂",
        "自带",
        "官方",
        "字幕",
        "中文字幕",
        "双语字幕",
        "简繁字幕",
        "特效字幕",
        "简英双语",
        "繁英双语",
        "简繁双语",
        "国粤双语",
        "国英双语",
        "简繁内封",
        "内封中字",
        "内嵌中字",
        "外挂中字",
        "自带中字",
        "官方中字",
        "蓝光",
        "原盘",
        "蓝光原盘",
        "uhd原盘",
        "remux",
        "bluray",
        "uhd",
        "webdl",
        "webrip",
        "hdtv",
        "hdr",
        "hdr10",
        "hdr10+",
        "sdr",
        "dovi",
        "dolbyvision",
        "dv",
        "dvhdr",
        "hevc",
        "avc",
        "x265",
        "x264",
        "h265",
        "h264",
        "diy",
        "完结",
        "全集",
        "合集",
        "未删减",
        "未分级",
        "加长版",
        "导演剪辑版",
        "收藏版",
        "标准收藏版",
        "cc标准收藏版",
    }
)

_ALIAS_POLLUTION_SUBSTRINGS = (
    "蓝光原盘",
    "uhd原盘",
    "remux",
    "简英双语",
    "繁英双语",
    "双语字幕",
    "特效字幕",
    "简繁双语",
    "内封中字",
    "内嵌中字",
    "简繁内封",
)

_VIDEO_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:4320p|2160p|1080[pi]|720p|480p|4K|8K|UHD|Blu-?Ray|REMUX|WEB-?DL|WEBRip|HDTV|BDRip|DVDRip"
    r"|H\.?26[45]|x26[45]|HEVC|AVC|AV1|VP9|DoVi|Dolby[\s._-]*Vision|HDR10\+?|HDR|BDMV|VIDEO_TS)(?![A-Za-z0-9])"
    r"|\.(?:mkv|mp4|ts|avi|mov|m2ts|iso)\b"
    r"|(?<![A-Za-z0-9])S\d{1,2}E\d{1,4}(?![A-Za-z0-9])"
    r"|第\s*\d+\s*[集期话話]"
    r"|(?:剧集|电视剧|电影|番剧|国漫|动画|动漫|综艺|纪录片|Movies?|TV[\s_-]*Series|Animations?)",
    re.IGNORECASE,
)

_NON_VIDEO_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:OST|Original[\s._-]+Soundtrack|Soundtrack|FLAC[\s._+&-]*CUE|APE[\s._+&-]*CUE"
    r"|WAV[\s._+&-]*CUE|LOG[\s._+&-]*CUE|DSD\d*|SACD|320\s*Kbps|MP3|EPUB|MOBI|AZW3|PDF)(?![A-Za-z0-9])"
    r"|(?:原声大碟|原声带|音乐合集|无损音乐|单曲|专辑|有声书|电子书|漫画合集|PC游戏|Switch游戏|破解版软件)",
    re.IGNORECASE,
)

_NON_VIDEO_CAT_RE = re.compile(
    r"(?:音乐|Music|Audio|HQ\s*Audio|电子书|E-?Book|Book|游戏|Games?|软件|Software|App)",
    re.IGNORECASE,
)


_RELEASE_FILENAME_NOISE_RE = re.compile(
    r"(?:4320p|2160p|1080[pi]|720p|web-?dl|webrip|blu-?ray|bdrip|dvdrip|h\.?26[45]|x26[45]|hevc|s\d{1,2}e\d{1,4})",
    re.IGNORECASE,
)

_GENERIC_MEDIA_ALIAS_RE = re.compile(
    r"^(?:"
    r"(?:中国|大陆|内地|香港|台湾|日本|韩国|美国|英国|法国|德国|加拿大|澳大利亚|澳洲|印度|泰国|新加坡|马来西亚|丹麦|瑞典|挪威|芬兰|冰岛|俄罗斯|西班牙|意大利|巴西|墨西哥|欧美|华语|海外|国产|动画|其他)?"
    r"(?:电影|剧集|电视剧|网络剧|纪录片|短片|剧场版)"
    r"|(?:韩|日|美|英|港|台|陆|泰|马|德|法|俄|印|欧美|海外|国产|大陆|华语|其他)剧"
    r")$"
)


def is_valid_title_alias(text: str) -> bool:
    """Return True if text is a meaningful show/movie alias rather than subtitle/disc/spec noise."""
    raw = text or ""
    nk = norm_title(raw)
    if not nk or nk.isdigit() or len(nk) < 2:
        return False
    if nk in _ALIAS_STOPWORD_KEYS:
        return False
    if _GENERIC_MEDIA_ALIAS_RE.match(nk):
        return False
    if any(sub in nk for sub in _ALIAS_POLLUTION_SUBSTRINGS):
        return False
    if _RELEASE_FILENAME_NOISE_RE.search(raw) or _RELEASE_FILENAME_NOISE_RE.search(nk):
        return False
    return True


def is_non_video_title(raw_title: str, rss_category: str = "") -> bool:
    """Return True for pure audio/music/book/software items that carry no video signals."""
    combined = f"{raw_title or ''} {rss_category or ''}".strip()
    if not combined:
        return False
    if _VIDEO_MARKER_RE.search(combined):
        return False
    return bool(_NON_VIDEO_MARKER_RE.search(raw_title or "") or _NON_VIDEO_CAT_RE.search(rss_category or ""))


def _extract_cn_aliases(subtitle: str, *, is_movie: bool = False) -> list[str]:
    if not subtitle:
        return []
    work = _REGION_PREFIX_RE.sub("", subtitle.strip())
    work = _CCTV_PREFIX_RE.sub("", work)
    head = re.split(r"[|｜]", work, maxsplit=1)[0].strip()
    head = re.split(r"【(?:杜比|4K|配音|导演|主演|类型|内封|去头|高码|HDR|60帧)", head, maxsplit=1)[0].strip()
    head = re.split(
        r"(?:\s+|^)(?:第\s*\d+(?:\s*[-~至到]\s*第?\s*\d+)?\s*[集期季话]|全\s*\d*\s*[集期话])",
        head,
        maxsplit=1,
    )[0].strip()
    aliases: list[str] = []
    for part in head.split("/"):
        raw_part = _CN_SUBTITLE_SPEC_TAIL_RE.sub("", part.strip()).strip()
        raw_part = re.sub(r"[（(](?:剧版|电影版|动漫版|国漫|(?:19|20)\d{2})[）)]", "", raw_part).strip()
        cleaned = re.sub(r"\s*第[一二三四五六七八九十百\d]+(?:[季期]|部(?!\s*[:：])).*$", "", raw_part).strip()
        cleaned = re.sub(r"\s*(?:19|20)\d{2}\s*年度.*$", "", cleaned).strip()
        cleaned = re.sub(r"\s*年番\d*$", "", cleaned).strip()
        cleaned = re.sub(r"\s+Season\s*\d+.*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\s+(?:Part\s*(?:\d+|[IVX]+)|Cour\s*\d+|\d+(?:st|nd|rd|th)\s+Season)\b.*$", "", cleaned, flags=re.IGNORECASE).strip()
        cleaned = re.sub(r"\s+(?:19|20)\d{2}\s*$", "", cleaned).strip()
        cleaned = _CN_SUBTITLE_SPEC_TAIL_RE.sub("", cleaned).strip(" .-_")
        if not is_valid_title_alias(cleaned):
            continue
        bilingual_m = re.match(
            r"^([\u4e00-\u9fff0-9·：:、，！？—…（）《》“”]{2,})\s+(.+)$",
            cleaned,
        )
        if bilingual_m:
            cn_head = bilingual_m.group(1).strip(" .-_")
            foreign_tail = bilingual_m.group(2).strip(" .-_")
            is_jk_tail = bool(re.search(r"[\uac00-\ud7af\u3040-\u30ff]", foreign_tail))
            is_latin_tail = (
                bool(re.search(r"[A-Za-z\u00C0-\u024F]", foreign_tail))
                and not re.search(r"[\u4e00-\u9fff]", foreign_tail)
                and not _SPINOFF_QUALIFIER_RE.search(foreign_tail)
                and not re.fullmatch(r"(?:[IVX]+|S\d{1,4}(?:E\d{1,4})?)", foreign_tail, re.IGNORECASE)
            )
            if re.search(r"[\u4e00-\u9fff]", cn_head) and (is_jk_tail or is_latin_tail):
                if is_valid_title_alias(cn_head) and cn_head not in aliases:
                    aliases.append(cn_head)
                if is_valid_title_alias(foreign_tail) and foreign_tail not in aliases:
                    aliases.append(foreign_tail)
        if cleaned not in aliases:
            aliases.append(cleaned)
        if raw_part and raw_part != cleaned and is_valid_title_alias(raw_part) and raw_part not in aliases:
            aliases.append(raw_part)
        if ":" in cleaned or "：" in cleaned:
            colon_head, colon_tail = re.split(r"[:：]", cleaned, maxsplit=1)
            colon_head = colon_head.strip()
            colon_tail = colon_tail.strip()
            is_season_colon_tail = (
                not colon_tail
                or bool(
                    re.match(
                        r"^(?:第[一二三四五六七八九十百\d]+[季部期篇话]|年番|全\s*\d*\s*[集期话]|完结|最终|重制|Season\b|Part\b|Cour\b|S\d)",
                        colon_tail,
                        flags=re.IGNORECASE,
                    )
                )
            )
            if (
                is_season_colon_tail
                and len(colon_head) >= 2
                and not _SPINOFF_QUALIFIER_RE.search(colon_head)
                and is_valid_title_alias(colon_head)
                and colon_head not in aliases
            ):
                aliases.append(colon_head)
        if re.search(r"[\u4e00-\u9fff]\s+[\u4e00-\u9fff]", cleaned):
            first_chunk, rest_chunk = re.split(r"\s+", cleaned, maxsplit=1)
            first_chunk = first_chunk.strip()
            rest_first = re.split(r"\s+", rest_chunk.strip(), maxsplit=1)[0].strip()
            if (
                len(first_chunk) >= 2
                and not _SPINOFF_QUALIFIER_RE.search(rest_first)
                and is_valid_title_alias(first_chunk)
                and (
                    (len(first_chunk) >= 4 and len(rest_first) >= 4)
                    or len(set(first_chunk) & set(rest_first)) >= 2
                )
                and first_chunk not in aliases
            ):
                aliases.append(first_chunk)
        if not is_movie:
            no_num = re.sub(r"(?<=\D)([2-9]|1\d)$", "", cleaned).strip()
            if no_num and no_num != cleaned and is_valid_title_alias(no_num) and no_num not in aliases:
                aliases.append(no_num)
    return aliases


_LEADING_CN_MULTI_RE = re.compile(
    r"^((?:[\u4e00-\u9fff0-9·：:、，！？—…（）《》“”]*[\u4e00-\u9fff][\u4e00-\u9fff0-9·：:、，！？—…（）《》“”]*)"
    r"(?:[\s.]+[\u4e00-\u9fff0-9·：:、，！？—…（）《》“”]*[\u4e00-\u9fff][\u4e00-\u9fff0-9·：:、，！？—…（）《》“”]*)*)"
    r"(?:[\s.]+(?=[A-Za-z0-9])|$)"
)


def _extract_en_title(main_title: str) -> str:
    work = re.sub(r"[-.\s]*(?:\[tmdb=\d+\]|\{tmdb-\d+\}|\[tmdbid=\d+\])", "", main_title.strip(), flags=re.IGNORECASE)
    work = re.sub(r"\.(?:mkv|mp4|ts|avi|mov|m2ts|webm)$", "", work, flags=re.IGNORECASE)
    work = re.sub(r"^CCTV-\d+\s+", "", work, flags=re.IGNORECASE)
    lead_m = _LEADING_CN_MULTI_RE.match(work)
    if lead_m and lead_m.end() < len(work):
        work = work[lead_m.end() :]
    cut = re.search(
        r"(?:[\s.]+(?:Part[\s.]*(?:\d+|[IVX]+)|Season[\s.]*\d+|\d+(?:st|nd|rd|th)[\s.]+Season|S(?:(?:19|20)\d{2}|\d{1,2})(?:E\d{1,4})?|(?:19|20)\d{2}|4320p|2160p|1080[pi]|720p|8K|4K)(?![A-Za-z0-9]))",
        work,
        flags=re.IGNORECASE,
    )
    if cut and cut.start() > 0:
        work = work[: cut.start()]
    return work.replace(".", " ").strip(" .-_")


def _extract_leading_cn(main_title: str) -> str:
    clean = re.sub(r"\.(?:mkv|mp4|ts|avi|mov|m2ts|webm)$", "", main_title.strip(), flags=re.IGNORECASE)
    clean = _REGION_PREFIX_RE.sub("", clean).strip()
    m = _LEADING_CN_MULTI_RE.match(clean)
    if not m:
        return ""
    raw_cn = m.group(1).strip(" .，。！？、：:")
    if len(raw_cn) > 48:
        return ""
    stripped = re.sub(r"[\s.]+第\s*[一二三四五六七八九十百\d]+\s*(?:[季期]|部(?!\s*[:：])).*$", "", raw_cn).strip(" .，。！？、：:")
    stripped = re.sub(r"[\s.]*(?:19|20)\d{2}\s*年度.*$", "", stripped).strip(" .，。！？、：:")
    stripped = re.sub(r"[\s.]*年番\d*$", "", stripped).strip(" .，。！？、：:")
    return stripped or raw_cn


def _extract_platform(main_title: str, subtitle: str) -> str:
    clean_main = re.sub(r"\.(?:mkv|mp4|ts|avi|mov|m2ts|webm)$", "", main_title or "", flags=re.IGNORECASE)
    stem = _GROUP_RE.sub("", clean_main).strip()
    for name, pat in _PLATFORM_PATTERNS:
        if pat.search(stem):
            return name
    if "巴哈" in (subtitle or ""):
        return "Baha"
    return ""


def parse_torrent_title(
    raw_title: str,
    *,
    site_name: str = "",
    rss_category: str = "",
    enclosure_bytes: int = 0,
) -> ParsedTorrent:
    """Parse raw PT RSS title and metadata into structured fields (memoized)."""
    p = _cached_parse_torrent(raw_title or "", site_name or "", rss_category or "", int(enclosure_bytes or 0))
    return replace(
        p,
        cn_aliases=list(p.cn_aliases),
        episodes=list(p.episodes),
        hdr_types=list(p.hdr_types),
    )


@lru_cache(maxsize=8192)
def _cached_parse_torrent(
    raw_title: str,
    site_name: str,
    rss_category: str,
    enclosure_bytes: int,
) -> ParsedTorrent:
    cat_tag, main_title, subtitle, title_size_bytes, uploader = _split_pt_title(raw_title)
    size_bytes = enclosure_bytes if enclosure_bytes > 0 else title_size_bytes
    subtitle_clean = _NARRATIVE_TAIL_RE.sub("", subtitle).strip()
    media_type = _detect_media_type(cat_tag, rss_category, subtitle_clean, main_title)
    season, episodes, episode_part = _extract_season_episodes(main_title, subtitle_clean, media_type)

    combined_tech = f"{main_title} {subtitle}"
    tech_text = _NEGATED_TECH_RE.sub(" ", combined_tech)
    res_m = _RES_RE.search(tech_text)
    resolution = res_m.group(1).lower() if res_m else ""
    if resolution == "4k":
        resolution = "2160p"
    elif resolution == "4320p":
        resolution = "8k"

    has_combo_dv_hdr = bool(_COMBO_DV_HDR_RE.search(tech_text))
    is_dv = has_combo_dv_hdr or bool(_DV_RE.search(tech_text))
    hdr_types: list[str] = []
    if _HDR10_PLUS_RE.search(tech_text):
        hdr_types.append("HDR10+")
    if _HDR_VIVID_RE.search(tech_text):
        hdr_types.append("HDRVivid")
    if (has_combo_dv_hdr or _HDR10_RE.search(tech_text)) and "HDR10+" not in hdr_types:
        hdr_types.append("HDR10" if _HDR10_RE.search(tech_text) else "HDR")
    if _HLG_RE.search(tech_text):
        hdr_types.append("HLG")
    if (has_combo_dv_hdr or _HDR_RE.search(tech_text)) and not hdr_types:
        hdr_types.append("HDR")
    is_hdr = len(hdr_types) > 0
    is_hq = bool(_HQ_RE.search(tech_text))

    fps: int | None = None
    is_hfr = False
    fps_m = _FPS_RE.search(tech_text)
    if fps_m:
        is_hfr = True
        fps = int(fps_m.group(1)) if fps_m.group(1) else 60

    codec_m = _CODEC_RE.search(main_title)
    video_codec = codec_m.group(1).upper().replace(".", "") if codec_m else ""

    src_m = _SOURCE_RE.search(combined_tech)
    source = ""
    if src_m:
        raw_src = src_m.group(1).upper()
        if "REMUX" in raw_src:
            source = "REMUX"
        elif "BLURAY" in raw_src.replace("-", "").replace(" ", ""):
            source = "BluRay"
        elif "WEBRIP" in raw_src:
            source = "WEBRip"
        elif "WEB" in raw_src:
            source = "WEB-DL"
        elif "HDTV" in raw_src:
            source = "HDTV"

    audio_m = _AUDIO_RE.search(main_title)
    audio = audio_m.group(1) if audio_m else ""

    platform = _extract_platform(main_title, subtitle)

    clean_main_no_ext = re.sub(r"\.(?:mkv|mp4|ts|avi|mov|m2ts|webm)$", "", main_title, flags=re.IGNORECASE)
    group_m = _GROUP_RE.search(clean_main_no_ext)
    release_group = group_m.group(1) if group_m else ""

    main_years = _YEAR_RE.findall(main_title)
    if len(main_years) >= 2:
        year = int(main_years[-1])
    else:
        year_m = None
        if len(main_title) > 4:
            year_m = _YEAR_RE.search(main_title, 4)
        if year_m is None:
            year_m = _YEAR_RE.search(main_title) or _YEAR_RE.search(subtitle)
        year = int(year_m.group(1)) if year_m else None

    combined_title = f"{main_title} {subtitle_clean}".strip()
    is_complete_pack = bool(_COMPLETE_RE.search(combined_title)) and len(episodes) != 1
    pack_episode_count = 0
    if is_complete_pack:
        if len(episodes) >= 2:
            pack_episode_count = len(episodes)
        else:
            m_tot = _TOTAL_EPS_RE.search(combined_title)
            if m_tot:
                tot_n = int(m_tot.group(1))
                if tot_n == 1:
                    is_complete_pack = False
                    episodes = [1]
                elif 2 <= tot_n <= 200:
                    pack_episode_count = tot_n

    cn_aliases = _extract_cn_aliases(subtitle_clean, is_movie=(media_type == "movie"))
    if not cn_aliases:
        lead_cn = _extract_leading_cn(main_title)
        if lead_cn and is_valid_title_alias(lead_cn):
            cn_aliases = [lead_cn]
    title_cn = cn_aliases[0] if cn_aliases else ""
    title_en = _extract_en_title(main_title)

    size_gb = round(size_bytes / (1024**3), 3) if size_bytes > 0 else 0.0
    if episodes:
        ep_count = len(episodes)
    elif pack_episode_count > 0:
        ep_count = pack_episode_count
    elif is_complete_pack:
        ep_count = 10
    else:
        ep_count = 1
    per_episode_gb = round(size_gb / max(ep_count, 1), 3) if size_gb > 0 else 0.0

    return ParsedTorrent(
        raw_title=raw_title,
        site_name=site_name,
        rss_category=rss_category,
        category_tag=cat_tag,
        media_type=media_type,
        main_title=main_title,
        subtitle=subtitle,
        title_cn=title_cn,
        cn_aliases=cn_aliases,
        title_en=title_en,
        year=year,
        season=season,
        episodes=episodes,
        episode_part=episode_part,
        is_complete_pack=is_complete_pack,
        pack_episode_count=pack_episode_count,
        resolution=resolution,
        hdr_types=hdr_types,
        is_dv=is_dv,
        is_hdr=is_hdr,
        is_hq=is_hq,
        fps=fps,
        is_hfr=is_hfr,
        source=source,
        platform=platform,
        video_codec=video_codec,
        audio=audio,
        release_group=release_group,
        size_bytes=size_bytes,
        size_gb=size_gb,
        per_episode_gb=per_episode_gb,
        uploader=uploader,
    )

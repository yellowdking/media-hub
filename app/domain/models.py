"""Pure domain data models and title normalization helpers (no I/O)."""

import re
import unicodedata
from dataclasses import dataclass, field


def _fold_latin_diacritics(text: str) -> str:
    """Strip combining accent marks on Latin letters only (preserving CJK, Kana dakuten, Hangul)."""
    if text.isascii():
        return text
    out: list[str] = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
        elif "LATIN" in unicodedata.name(ch, ""):
            decomposed = unicodedata.normalize("NFD", ch)
            out.append("".join(c for c in decomposed if unicodedata.category(c) != "Mn"))
        else:
            out.append(ch)
    return "".join(out)


def norm_title(text: str) -> str:
    """Normalize show/movie title for reliable cross-site, Emby, and TMDB matching."""
    folded = _fold_latin_diacritics((text or "").strip().lower())
    return re.sub(r"[\s\-_:：·.。,，!！?？'\"()（）【】\[\]『』《》~～]+", "", folded)


@dataclass
class ParsedTorrent:
    """Structured metadata parsed from a PT RSS item or torrent filename."""

    raw_title: str
    site_name: str = ""
    rss_category: str = ""
    category_tag: str = ""
    media_type: str = "unknown"  # tv | anime | variety | movie | doc | short_drama | unknown
    main_title: str = ""
    subtitle: str = ""
    title_cn: str = ""
    cn_aliases: list[str] = field(default_factory=list)
    title_en: str = ""
    year: int | None = None
    season: int | None = None
    episodes: list[int] = field(default_factory=list)
    episode_part: str = ""
    is_complete_pack: bool = False
    pack_episode_count: int = 0
    resolution: str = ""
    hdr_types: list[str] = field(default_factory=list)
    is_dv: bool = False
    is_hdr: bool = False
    is_hq: bool = False
    fps: int | None = None
    is_hfr: bool = False
    source: str = ""  # WEB-DL | HDTV | BluRay | REMUX | WEBRip | ""
    platform: str = ""  # CR | Baha | B-Global | NF | Bilibili | IQ | TX | YK | MGTV | ...
    video_codec: str = ""
    audio: str = ""
    release_group: str = ""
    size_bytes: int = 0
    size_gb: float = 0.0
    per_episode_gb: float = 0.0
    uploader: str = ""

    @property
    def all_title_candidates(self) -> list[str]:
        items: list[str] = []
        for x in [*self.cn_aliases, self.title_cn, self.title_en]:
            val = (x or "").strip()
            if val and val not in items:
                items.append(val)
        return items


@dataclass
class RenameRuleConfig:
    """Season/episode offset or pattern replacement rename rule parameters."""

    id: int | None
    name: str
    scan_dir: str
    match_pattern: str
    mode: str = "offset"  # offset | replace
    source_season: int = 1
    target_season: int = 1
    episode_offset: int = 0
    episode_pad_width: int = 0
    source_year: str = ""
    target_year: str = ""
    replace_find: str = ""
    replace_with: str = ""
    use_regex: bool = False
    apply_scope: str = "both"  # file | dir | both
    rename_folder: bool = True
    use_qb_api_first: bool = True
    tmdb_id: int | None = None
    max_source_ep: int = 0

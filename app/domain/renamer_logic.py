"""Pure season/episode offset, replacement, and -[tmdb=ID] auto-tagging logic."""

import posixpath
import re
from pathlib import Path

from app.domain.episode_mapping import matches_offset_pattern
from app.domain.models import RenameRuleConfig

_SE_CODE_RE = re.compile(r"^\s*S(\d{1,2})E(\d{1,4})\s*$", re.IGNORECASE)

VIDEO_EXTS = {".mkv", ".mp4", ".ts", ".avi", ".mov", ".m2ts", ".webm", ".iso"}
SUB_EXTS = {".ass", ".ssa", ".srt", ".sup", ".vtt"}
_TMDB_TAG_RE = re.compile(r"\[tmdb=(\d+)\]|\{tmdb-(\d+)\}|\[tmdbid=(\d+)\]", re.IGNORECASE)
_DISC_MARKER_DIRS = frozenset({"BDMV", "CERTIFICATE", "VIDEO_TS", "AUDIO_TS"})


def _is_inside_disc_structure(path_str: str) -> bool:
    parts = [p for p in (path_str or "").replace("\\", "/").split("/") if p]
    return any(seg.upper() in _DISC_MARKER_DIRS for seg in parts[:-1])


def _is_disc_internal_dir(dir_str: str) -> bool:
    parts = [p for p in (dir_str or "").replace("\\", "/").split("/") if p]
    return any(seg.upper() in _DISC_MARKER_DIRS for seg in parts)


def extract_tmdb_id_from_text(text: str) -> int | None:
    """Extract numeric TMDB ID from a path, folder name, or filename if tagged."""
    m = _TMDB_TAG_RE.search(text or "")
    if not m:
        return None
    for grp in m.groups():
        if grp and grp.isdigit():
            return int(grp)
    return None


def strip_tmdb_tag(text: str) -> str:
    """Remove trailing or inline -[tmdb=ID] / {tmdb-ID} / [tmdbid=ID] markers."""
    return re.sub(r"[-.\s]*(?:\[tmdb=\d+\]|\{tmdb-\d+\}|\[tmdbid=\d+\])", "", text or "", flags=re.IGNORECASE).strip()
_SUB_LANG_RE = re.compile(
    r"(\.(?:chs|cht|sc|tc|zh|zh-cn|zh-tw|zh-hans|zh-hant|cn|tw|en|eng|jp|jpn|ja)(?:[&_+](?:chs|cht|jp|jpn|en|eng))?)(\.[^.]+)$",
    re.IGNORECASE,
)
_GROUP_SUFFIX_RE = re.compile(
    r"(?<!\s)-(?:(?P<subteam>[^.\s-]+)@)?(?P<grp>[A-Za-z][A-Za-z0-9]{1,19}(?:-(?:Studio|Raws|Sub|Subs|WEB))?)$"
)
_MEDIA_CONTEXT_RE = re.compile(
    r"(?:S\d{1,2}(?:E\d{1,4})?|E\d{1,4}|2160p|1080[pi]|720p|4k|8k|WEB-DL|WEBRip|BluRay|Blu-?Ray|Remux|HDTV|H\.?26[45]|HEVC|AVC|x26[45]|HDR|DoVi|DV)",
    re.IGNORECASE,
)
_NON_GROUP_HYPHEN_TAILS = frozenset(
    {
        "DL",
        "RIP",
        "RAY",
        "HD",
        "HDMA",
        "ES",
        "X",
        "GLOBAL",
        "AUDIO",
        "SDR",
        "HDR",
        "HDR10",
        "DV",
        "DOVI",
        "HLG",
        "H264",
        "H265",
        "X264",
        "X265",
        "HEVC",
        "AVC",
        "AV1",
        "AAC",
        "FLAC",
        "AC3",
        "EAC3",
        "DDP",
        "DTS",
        "TRUEHD",
        "ATMOS",
        "REMUX",
        "BLURAY",
        "WEBRIP",
        "WEBDL",
        "HDTV",
        "UHD",
        "HQ",
        "HFR",
        "PROPER",
        "REPACK",
        "COMPLETE",
        "EXTENDED",
        "UNRATED",
        "IMAX",
        "PART1",
        "PART2",
        "CD1",
        "CD2",
        "DISC1",
        "DISC2",
    }
)
_EP_TOKEN_TAIL_RE = re.compile(r"^(?:S\d{1,2}(?:E\d{1,4})?|E\d{1,4}|EP\d{1,4})$", re.IGNORECASE)


def _strip_trailing_group_suffix(stem: str) -> str | None:
    """Strip structural release-group suffix (e.g. -Group or -Sub@Group) when media markers exist."""
    m = _GROUP_SUFFIX_RE.search(stem)
    if not m:
        return None
    prefix = stem[: m.start()]
    if not (_MEDIA_CONTEXT_RE.search(prefix) or re.search(r"(?:^|[.\s_])(?:19|20)\d{2}$", prefix)):
        return None
    grp = m.group("grp")
    if not m.group("subteam"):
        up = grp.upper()
        if up in _NON_GROUP_HYPHEN_TAILS or _EP_TOKEN_TAIL_RE.match(grp):
            return None
    return prefix


def parse_season_episode_code(code: str) -> tuple[int, int, int]:
    """Parse 'S04E01' -> (season=4, episode=1, pad_width=2)."""
    m = _SE_CODE_RE.match(code or "")
    if not m:
        raise ValueError(f"季集格式应为 S04E01，当前为: {code}")
    return int(m.group(1)), int(m.group(2)), max(2, len(m.group(2)))


def compute_offset_from_codes(source_code: str, target_code: str) -> dict[str, int]:
    """Compute season mapping, episode offset, and pad width from two SxxExx codes."""
    s1, e1, _ = parse_season_episode_code(source_code)
    s2, e2, pad2 = parse_season_episode_code(target_code)
    return {
        "source_season": s1,
        "target_season": s2,
        "episode_offset": e2 - e1,
        "episode_pad_width": pad2,
    }


def _apply_replace(name: str, rule: RenameRuleConfig) -> str | None:
    if not rule.replace_find:
        return None
    if rule.use_regex:
        new_name = re.sub(rule.replace_find, rule.replace_with, name)
    else:
        new_name = name.replace(rule.replace_find, rule.replace_with)
    return new_name if new_name != name else None


def compute_new_filename(filename: str, rule: RenameRuleConfig) -> str | None:
    """Compute target filename if filename matches rule, otherwise return None."""
    if rule.apply_scope == "dir":
        return None
    if rule.match_pattern and not matches_offset_pattern(rule.match_pattern, filename):
        return None
    if filename.endswith(".!qB"):
        return None

    if rule.mode == "replace":
        return _apply_replace(filename, rule)

    season_tag = f"S{rule.source_season:02d}E"
    m = re.search(rf"{re.escape(season_tag)}(\d+)", filename, flags=re.IGNORECASE)
    if not m:
        return None

    ep_num = int(m.group(1))
    if int(getattr(rule, "max_source_ep", 0) or 0) > 0 and ep_num > int(rule.max_source_ep):
        return None
    new_ep_num = ep_num + rule.episode_offset
    if new_ep_num <= 0:
        return None

    pad = rule.episode_pad_width if rule.episode_pad_width > 0 else max(2, len(m.group(1)))
    new_tag = f"S{rule.target_season:02d}E{new_ep_num:0{pad}d}"
    new_name = filename[: m.start()] + new_tag + filename[m.end() :]

    if rule.source_year and rule.target_year:
        new_name = new_name.replace(f".{rule.source_year}.", f".{rule.target_year}.")
        new_name = new_name.replace(f" {rule.source_year} ", f" {rule.target_year} ")

    return new_name if new_name != filename else None


def compute_new_foldername(foldername: str, rule: RenameRuleConfig) -> str | None:
    """Compute target folder name if folder matches rule, otherwise return None."""
    if not rule.rename_folder or rule.apply_scope == "file":
        return None
    if rule.match_pattern and not matches_offset_pattern(rule.match_pattern, foldername):
        return None

    if rule.mode == "replace":
        return _apply_replace(foldername, rule)

    se_m = re.search(rf"(?<![A-Za-z0-9])S{rule.source_season:02d}E(\d+)(?![A-Za-z0-9])", foldername, flags=re.IGNORECASE)
    if se_m:
        ep_num = int(se_m.group(1))
        if int(getattr(rule, "max_source_ep", 0) or 0) > 0 and ep_num > int(rule.max_source_ep):
            return None
        new_ep_num = ep_num + rule.episode_offset
        if new_ep_num <= 0:
            return None
        pad = rule.episode_pad_width if rule.episode_pad_width > 0 else max(2, len(se_m.group(1)))
        new_name = foldername[: se_m.start()] + f"S{rule.target_season:02d}E{new_ep_num:0{pad}d}" + foldername[se_m.end() :]
    else:
        m = re.search(rf"(?<![A-Za-z0-9])S{rule.source_season:02d}(?![A-Za-z0-9])", foldername, flags=re.IGNORECASE)
        if not m:
            return None
        new_name = foldername[: m.start()] + f"S{rule.target_season:02d}" + foldername[m.end() :]

    if rule.source_year and rule.target_year:
        new_name = new_name.replace(f".{rule.source_year}.", f".{rule.target_year}.")
        new_name = new_name.replace(f" {rule.source_year} ", f" {rule.target_year} ")

    return new_name if new_name != foldername else None


def plan_renames_from_paths(
    file_paths: list[str],
    dir_paths: list[str],
    rule: RenameRuleConfig,
) -> list[tuple[str, str, bool]]:
    """Return ordered list of (old_path, new_path, is_dir) operations, files before folders."""
    ops: list[tuple[str, str, bool]] = []
    for fp in sorted(file_paths):
        p = Path(fp)
        if "/incomplete" in p.as_posix() or "\\incomplete" in str(p):
            continue
        new_base = compute_new_filename(p.name, rule)
        if new_base:
            ops.append((str(p), str(p.with_name(new_base)), False))

    for dp in sorted(dir_paths, key=lambda x: len(x), reverse=True):
        p = Path(dp)
        if "/incomplete" in p.as_posix() or "\\incomplete" in str(p):
            continue
        new_base = compute_new_foldername(p.name, rule)
        if new_base:
            ops.append((str(p), str(p.with_name(new_base)), True))

    return ops


def has_tmdb_tag(name: str) -> bool:
    """Return True if folder or filename already contains a TMDB ID tag."""
    return bool(_TMDB_TAG_RE.search(name or ""))


def _format_stem_with_tmdb(stem: str, tmdb_id: int, tag_style: str = "replace_group") -> str:
    tag = f"[tmdb={tmdb_id}]"
    if tag_style == "replace_group":
        stripped = _strip_trailing_group_suffix(stem)
        if stripped is not None:
            return f"{stripped}-{tag}" if not stripped.endswith("-") else f"{stripped}{tag}"
    if stem.endswith("-"):
        return f"{stem}{tag}"
    return f"{stem}-{tag}"


def append_tmdb_tag_to_folder(folder_name: str, tmdb_id: int, *, tag_style: str = "replace_group") -> str | None:
    """Format folder name with -[tmdb=ID] unless already tagged."""
    clean = (folder_name or "").strip()
    if not clean or has_tmdb_tag(clean):
        return None
    return _format_stem_with_tmdb(clean, tmdb_id, tag_style)


def append_tmdb_tag_to_filename(filename: str, tmdb_id: int, *, tag_style: str = "replace_group") -> str | None:
    """Format video/subtitle filename with -[tmdb=ID] unless already tagged."""
    clean = (filename or "").strip()
    if not clean or clean.endswith(".!qB") or has_tmdb_tag(clean):
        return None
    p = Path(clean)
    ext = p.suffix.lower()
    if ext not in VIDEO_EXTS and ext not in SUB_EXTS:
        return None
    if ext in SUB_EXTS:
        m = _SUB_LANG_RE.search(clean)
        if m:
            stem = clean[: m.start()]
            return _format_stem_with_tmdb(stem, tmdb_id, tag_style) + m.group(1) + m.group(2)
    return _format_stem_with_tmdb(p.stem, tmdb_id, tag_style) + p.suffix


def plan_tmdb_tag_renames(
    root_path: str,
    tmdb_id: int,
    file_paths: list[str],
    *,
    is_folder: bool = True,
    rename_files: bool = True,
    rename_folder: bool = True,
    tag_style: str = "replace_group",
) -> list[tuple[str, str, bool]]:
    """Plan TMDB -[tmdb=ID] tagging ops (files first, root folder second)."""
    ops: list[tuple[str, str, bool]] = []
    if rename_files:
        norm_root = Path(root_path).as_posix().rstrip("/")
        for fp in sorted(file_paths):
            p = Path(fp)
            norm_fp = p.as_posix()
            if "/incomplete" in norm_fp or "\\incomplete" in str(p):
                continue
            rel_fp = norm_fp[len(norm_root) :].lstrip("/") if is_folder and norm_root and norm_fp.startswith(norm_root + "/") else p.name
            if _is_inside_disc_structure(rel_fp):
                continue
            new_base = append_tmdb_tag_to_filename(p.name, tmdb_id, tag_style=tag_style)
            if new_base:
                ops.append((str(p), str(p.with_name(new_base)), False))

    if is_folder and rename_folder:
        root = Path(root_path)
        if root.name.upper() not in _DISC_MARKER_DIRS:
            new_dir = append_tmdb_tag_to_folder(root.name, tmdb_id, tag_style=tag_style)
            if new_dir:
                ops.append((str(root), str(root.with_name(new_dir)), True))

    return ops


def plan_qb_torrent_renames(
    rel_file_paths: list[str],
    *,
    offset_rules: list[RenameRuleConfig] | None = None,
    tmdb_id: int | None = None,
    rename_files: bool = True,
    rename_folder: bool = True,
    tag_style: str = "replace_group",
) -> list[tuple[str, str, bool]]:
    """Plan relative (old_rel, new_rel, is_dir) QB API renames (files first, folders deepest-first)."""
    norm_files = sorted(
        {str(p).replace("\\", "/").strip("/") for p in rel_file_paths if str(p).strip()}
    )
    if not norm_files:
        return []

    rules = offset_rules or []
    ops: list[tuple[str, str, bool]] = []

    for old_rel in norm_files:
        if old_rel.endswith(".!qB") or _is_inside_disc_structure(old_rel):
            continue
        parent, base = posixpath.split(old_rel)
        new_base = base
        for rule in rules:
            upd = compute_new_filename(new_base, rule)
            if upd:
                new_base = upd
        if tmdb_id and rename_files:
            tagged = append_tmdb_tag_to_filename(new_base, int(tmdb_id), tag_style=tag_style)
            if tagged:
                new_base = tagged
        if new_base != base:
            new_rel = f"{parent}/{new_base}" if parent else new_base
            ops.append((old_rel, new_rel, False))

    all_dirs: set[str] = set()
    for fp in norm_files:
        parts = fp.split("/")[:-1]
        for idx in range(1, len(parts) + 1):
            all_dirs.add("/".join(parts[:idx]))

    root_top = ""
    if all("/" in fp for fp in norm_files):
        tops = {fp.split("/", 1)[0] for fp in norm_files}
        if len(tops) == 1:
            root_top = next(iter(tops))

    for old_dir in sorted(all_dirs, key=lambda d: (d.count("/"), len(d)), reverse=True):
        if _is_disc_internal_dir(old_dir):
            continue
        d_parent, d_base = posixpath.split(old_dir)
        new_d_base = d_base
        for rule in rules:
            upd = compute_new_foldername(new_d_base, rule)
            if upd:
                new_d_base = upd
        if tmdb_id and rename_folder and old_dir == root_top:
            tagged_d = append_tmdb_tag_to_folder(new_d_base, int(tmdb_id), tag_style=tag_style)
            if tagged_d:
                new_d_base = tagged_d
        if new_d_base != d_base:
            new_dir = f"{d_parent}/{new_d_base}" if d_parent else new_d_base
            ops.append((old_dir, new_dir, True))

    return ops

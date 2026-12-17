"""Pure Vertex-style torrent delete-rule validator, condition evaluator, and sorter."""

from __future__ import annotations

import re
from typing import Any

NUMERIC_FIELDS = frozenset(
    {
        "progress",
        "added_hours",
        "active_hours",
        "completed_hours",
        "dlspeed_kb",
        "upspeed_kb",
        "size_gb",
        "ratio",
        "free_space_gb",
    }
)
NUMERIC_OPS = frozenset({">", ">=", "<", "<=", "==", "!="})
STATE_VALUES = frozenset(
    {"incomplete", "downloading", "stalled_dl", "paused_dl", "seeding", "paused_up"}
)
SORT_KEYS = frozenset(
    {"added_asc", "added_desc", "dlspeed_asc", "upspeed_asc", "size_desc", "progress_asc"}
)
TRANSIENT_SKIP_STATES = frozenset({"moving", "checkingUP", "checkingDL", "allocating"})


def parse_rule_categories(raw: str | list[str] | None) -> list[str]:
    """Parse comma/Chinese-comma separated categories while preserving trimmed order."""
    if isinstance(raw, list):
        tokens = [str(x or "").strip() for x in raw]
    else:
        tokens = [x.strip() for x in re.split(r"[,，\s]+", str(raw or ""))]
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if not tok:
            continue
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            out.append(tok)
    return out


def validate_delete_rule_payload(data: dict[str, Any], *, require_name: bool = True) -> dict[str, Any]:
    """Validate and normalize a torrent delete rule payload."""
    name = str(data.get("name") or "").strip()
    if not name:
        if require_name:
            raise ValueError("请输入规则名称")
        name = "预览规则"

    cats = parse_rule_categories(data.get("categories"))
    if not cats:
        raise ValueError("请指定至少一个作用分类（避免误删保种任务）")

    duration_sec = int(data.get("duration_seconds") or 0)
    if duration_sec < 0:
        raise ValueError("持续时间不能为负数")

    max_cnt = int(data.get("max_delete_count") or 0)
    if max_cnt < 0:
        raise ValueError("单次上限不能为负数")

    sort_by = str(data.get("sort_by") or "added_asc").strip()
    if sort_by not in SORT_KEYS:
        raise ValueError("无效的删除顺序")

    raw_conds = data.get("conditions") or []
    if not isinstance(raw_conds, list) or not raw_conds:
        raise ValueError("请至少配置一条触发条件")

    norm_conds: list[dict[str, Any]] = []
    for cond in raw_conds:
        if not isinstance(cond, dict):
            raise ValueError("条件格式无效")
        field = str(cond.get("field") or "").strip()
        op = str(cond.get("op") or "").strip()
        val = cond.get("value")
        if field in NUMERIC_FIELDS:
            if op not in NUMERIC_OPS:
                raise ValueError(f"字段 {field} 不支持运算符 {op}")
            try:
                num = float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"条件数值无效: {val}") from exc
            norm_conds.append({"field": field, "op": op, "value": num})
        elif field == "state":
            if op not in ("==", "!="):
                raise ValueError("状态条件仅支持 == 或 !=")
            s_val = str(val or "").strip()
            if s_val not in STATE_VALUES:
                raise ValueError(f"不支持的状态值: {s_val}")
            norm_conds.append({"field": field, "op": op, "value": s_val})
        elif field == "name_contains":
            if op not in ("contains", "not_contains"):
                raise ValueError("名称条件仅支持包含/不包含")
            kw = str(val or "").strip()
            if not kw:
                raise ValueError("名称关键字不能为空")
            norm_conds.append({"field": field, "op": op, "value": kw})
        else:
            raise ValueError(f"不支持的条件字段: {field}")

    return {
        "name": name,
        "client_name": str(data.get("client_name") or "").strip(),
        "categories": ",".join(cats),
        "duration_seconds": duration_sec,
        "delete_files": bool(data.get("delete_files", True)),
        "max_delete_count": max_cnt,
        "sort_by": sort_by,
        "conditions": norm_conds,
        "enabled": bool(data.get("enabled", True)),
    }


def _cmp_numeric(actual: float, op: str, target: float) -> bool:
    if op == ">":
        return actual > target
    if op == ">=":
        return actual >= target
    if op == "<":
        return actual < target
    if op == "<=":
        return actual <= target
    if op == "==":
        return abs(actual - target) < 1e-6
    if op == "!=":
        return abs(actual - target) >= 1e-6
    return False


def _matches_state(state: str, progress: float, target: str) -> bool:
    if target == "incomplete":
        return progress < 1.0
    if target == "downloading":
        return progress < 1.0 and state not in ("pausedDL", "stoppedDL", "error", "missingFiles")
    if target == "stalled_dl":
        return state in ("stalledDL", "metaDL")
    if target == "paused_dl":
        return state in ("pausedDL", "stoppedDL")
    if target == "seeding":
        return progress >= 1.0 and state in ("uploading", "stalledUP", "queuedUP", "forcedUP", "checkingUP")
    if target == "paused_up":
        return progress >= 1.0 and state in ("pausedUP", "stoppedUP")
    return False


def evaluate_delete_rule_on_torrent(
    torrent: Any,
    rule: dict[str, Any],
    *,
    now_ts: float,
    free_space_gb: float | None = None,
    category_delay_hours: float = 0.0,
) -> tuple[bool, dict[str, Any]]:
    """Evaluate a delete rule against one qBittorrent torrent object."""
    t_state = str(getattr(torrent, "state", "") or "")
    if t_state in TRANSIENT_SKIP_STATES:
        return False, {}

    t_cat = str(getattr(torrent, "category", "") or "").strip().lower()
    target_cats = {c.lower() for c in parse_rule_categories(rule.get("categories"))}
    if not target_cats or t_cat not in target_cats:
        return False, {}

    conds = rule.get("conditions") or []
    if not conds:
        return False, {}

    progress = float(getattr(torrent, "progress", 0.0) or 0.0)
    progress_pct = round(progress * 100.0, 2)
    added_on = int(getattr(torrent, "added_on", 0) or 0)
    raw_added_hours = round(max(0.0, (now_ts - added_on) / 3600.0), 2) if added_on > 0 else 0.0
    delay_h = max(0.0, float(category_delay_hours or 0.0))
    if progress < 1.0 and delay_h > 0:
        if t_state in ("pausedDL", "stoppedDL") and progress <= 0.001 and raw_added_hours < delay_h:
            return False, {}
        added_hours = round(max(0.0, raw_added_hours - delay_h), 2)
    else:
        added_hours = raw_added_hours
    time_active = int(getattr(torrent, "time_active", 0) or 0)
    active_hours = round(max(0.0, time_active / 3600.0), 2)
    comp_on = int(getattr(torrent, "completion_on", 0) or 0)
    completed_hours = (
        round(max(0.0, (now_ts - comp_on) / 3600.0), 2) if (progress >= 1.0 and comp_on > 0) else 0.0
    )
    dlspeed_kb = round(float(getattr(torrent, "dlspeed", 0) or 0) / 1024.0, 1)
    upspeed_kb = round(float(getattr(torrent, "upspeed", 0) or 0) / 1024.0, 1)
    size_bytes = int(getattr(torrent, "total_size", 0) or getattr(torrent, "size", 0) or 0)
    size_gb = round(size_bytes / (1024**3), 2)
    ratio = round(float(getattr(torrent, "ratio", 0.0) or 0.0), 3)
    t_name = str(getattr(torrent, "name", "") or "")
    name_low = t_name.lower()

    metrics_map = {
        "progress": progress_pct,
        "added_hours": added_hours,
        "active_hours": active_hours,
        "completed_hours": completed_hours,
        "dlspeed_kb": dlspeed_kb,
        "upspeed_kb": upspeed_kb,
        "size_gb": size_gb,
        "ratio": ratio,
    }

    for cond in conds:
        field = str(cond.get("field") or "")
        op = str(cond.get("op") or "")
        val = cond.get("value")
        if field == "free_space_gb":
            if free_space_gb is None:
                return False, {}
            if not _cmp_numeric(float(free_space_gb), op, float(val)):
                return False, {}
        elif field in metrics_map:
            if field == "added_hours" and added_on <= 0:
                return False, {}
            if field == "completed_hours" and (progress < 1.0 or comp_on <= 0):
                return False, {}
            if not _cmp_numeric(float(metrics_map[field]), op, float(val)):
                return False, {}
        elif field == "state":
            hit = _matches_state(t_state, progress, str(val or ""))
            if op == "==" and not hit:
                return False, {}
            if op == "!=" and hit:
                return False, {}
        elif field == "name_contains":
            kws = [k.strip().lower() for k in str(val or "").split("|") if k.strip()]
            hit = any(k in name_low for k in kws)
            if op == "contains" and not hit:
                return False, {}
            if op == "not_contains" and hit:
                return False, {}
        else:
            return False, {}

    summary = f"进度 {progress_pct:.1f}% · 添加 {added_hours:.1f}h · 下速 {dlspeed_kb:.1f} KB/s"
    return True, {
        **metrics_map,
        "added_on": added_on,
        "size_bytes": size_bytes,
        "state": t_state,
        "summary": summary,
    }


def sort_matched_torrents(
    items: list[tuple[Any, dict[str, Any]]],
    sort_by: str,
) -> list[tuple[Any, dict[str, Any]]]:
    """Order matched torrents according to rule deletion priority."""
    sb = str(sort_by or "added_asc")
    if sb == "added_desc":
        return sorted(items, key=lambda x: int(x[1].get("added_on") or 0), reverse=True)
    if sb == "dlspeed_asc":
        return sorted(items, key=lambda x: (float(x[1].get("dlspeed_kb") or 0.0), int(x[1].get("added_on") or 0)))
    if sb == "upspeed_asc":
        return sorted(items, key=lambda x: (float(x[1].get("upspeed_kb") or 0.0), int(x[1].get("added_on") or 0)))
    if sb == "size_desc":
        return sorted(items, key=lambda x: int(x[1].get("size_bytes") or 0), reverse=True)
    if sb == "progress_asc":
        return sorted(items, key=lambda x: (float(x[1].get("progress") or 0.0), int(x[1].get("added_on") or 0)))
    return sorted(items, key=lambda x: int(x[1].get("added_on") or 0))

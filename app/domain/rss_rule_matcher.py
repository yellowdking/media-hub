"""qBittorrent-compatible RSS auto-download rule matching engine."""

from __future__ import annotations

import re
from typing import Any

MAX_RSS_REGEX_LEN = 512
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)\s*(?:[+*]|\{\d*,\d*\})"
)


def validate_rss_rule_patterns(must_contain: str, must_not_contain: str, *, use_regex: bool) -> None:
    """Validate regex syntax, length, and ReDoS nested quantifiers when use_regex is enabled."""
    if not use_regex:
        return
    for label, expr in (("包含词", must_contain), ("排除词", must_not_contain)):
        txt = (expr or "").strip()
        if not txt:
            continue
        if len(txt) > MAX_RSS_REGEX_LEN:
            raise ValueError(f"{label}正则长度不能超过 {MAX_RSS_REGEX_LEN} 字符")
        if _NESTED_QUANTIFIER_RE.search(txt):
            raise ValueError(f"{label}存在嵌套量词回溯风险")
        try:
            re.compile(txt, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"{label}正则表达式无效: {exc}") from exc


def _wildcard_expr_matches(title: str, expr: str) -> bool:
    clauses = [c.strip() for c in (expr or "").split("|") if c.strip()]
    if not clauses:
        return False
    for clause in clauses:
        tokens = clause.split()
        if tokens and all(
            re.search(
                re.escape(tok).replace(r"\*", ".*").replace(r"\?", "."),
                title,
                re.IGNORECASE | re.DOTALL,
            )
            is not None
            for tok in tokens
        ):
            return True
    return False


def _expr_matches(title: str, expr: str, *, use_regex: bool) -> bool:
    txt = (expr or "").strip()
    if not txt:
        return False
    if use_regex:
        return re.search(txt, title, re.IGNORECASE) is not None
    return _wildcard_expr_matches(title, txt)


def matches_rss_rule(raw_title: str, enclosure_bytes: int, rule: dict[str, Any]) -> bool:
    """Return True if raw_title and enclosure_bytes satisfy an RSS download rule."""
    title = (raw_title or "").strip()
    if not title:
        return False

    min_gb = float(rule.get("min_size_gb") or 0.0)
    max_gb = float(rule.get("max_size_gb") or 0.0)
    if int(enclosure_bytes or 0) > 0:
        size_gb = int(enclosure_bytes) / (1024**3)
        if min_gb > 0 and size_gb < min_gb:
            return False
        if max_gb > 0 and size_gb > max_gb:
            return False

    use_regex = bool(rule.get("use_regex", False))
    must_contain = str(rule.get("must_contain") or "").strip()
    must_not_contain = str(rule.get("must_not_contain") or "").strip()

    if must_contain and not _expr_matches(title, must_contain, use_regex=use_regex):
        return False
    if must_not_contain and _expr_matches(title, must_not_contain, use_regex=use_regex):
        return False
    return True

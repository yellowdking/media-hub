"""Tests for v1.19.2 bilingual CJK+Hangul/Kana alias splitting and httpx log silencing."""

from __future__ import annotations

import logging
from pathlib import Path

from app.domain.parser import parse_torrent_title
from app.main import create_app


def test_bilingual_chinese_hangul_and_kana_titles_split_cleanly() -> None:
    kr = parse_torrent_title(
        "[剧集]Gift S01E06 2026 1080p NF WEB-DL x264 AAC-ADWeb[天赋 기프트 第06集 | 类型: 奇幻 / 运动]"
    )
    assert kr.title_cn == "天赋"
    assert "기프트" in kr.all_title_candidates

    jp = parse_torrent_title(
        "The Ramparts of Ice S01 2026 1080p NF WEB-DL x264 AAC-ADWeb[冰之城墙 氷の城壁 全14集]"
    )
    assert jp.title_cn == "冰之城墙"
    assert "氷の城壁" in jp.all_title_candidates


def test_pure_chinese_spaced_title_is_not_falsely_split() -> None:
    conan = parse_torrent_title("[电影]Detective Conan 2019 1080p[名侦探柯南 绀青之拳]")
    assert conan.title_cn == "名侦探柯南 绀青之拳"


def test_create_app_silences_httpx_and_httpcore_info_logs(tmp_path: Path) -> None:
    create_app(db_path=tmp_path / "app.db", start_scheduler=False)
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

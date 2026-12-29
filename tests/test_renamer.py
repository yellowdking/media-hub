"""Episode offset auto-calc and global -[tmdb=ID] tag renamer tests."""

from pathlib import Path

from app.domain.models import RenameRuleConfig
from app.domain.renamer_logic import (
    append_tmdb_tag_to_filename,
    append_tmdb_tag_to_folder,
    compute_new_filename,
    compute_new_foldername,
    compute_offset_from_codes,
    plan_qb_torrent_renames,
    plan_tmdb_tag_renames,
)


def test_compute_offset_from_codes_s04e01_to_s01e186() -> None:
    res = compute_offset_from_codes("S04E01", "S01E186")
    assert res["source_season"] == 4
    assert res["target_season"] == 1
    assert res["episode_offset"] == 185


def test_offset_rename_preserves_subtitles_and_folders() -> None:
    rule = RenameRuleConfig(
        id=None,
        name="Demo Show",
        scan_dir="/downloads/tv",
        match_pattern="Renegade.Immortal",
        mode="offset",
        source_season=4,
        target_season=1,
        episode_offset=185,
        episode_pad_width=3,
    )
    assert (
        compute_new_filename("Renegade.Immortal.S04E01.2026.2160p.WEB-DL.mkv", rule)
        == "Renegade.Immortal.S01E186.2026.2160p.WEB-DL.mkv"
    )
    assert (
        compute_new_foldername("Renegade.Immortal.S04.2026.2160p", rule)
        == "Renegade.Immortal.S01.2026.2160p"
    )


def test_tmdb_tag_replace_group_and_hyphen_append_no_space() -> None:
    name = "Yozakura.san.Chi.no.Daisakusen.S02E22.2026.1080p.Baha.WEB-DL.x264.AAC-TeamWebB.mkv"
    replaced = append_tmdb_tag_to_filename(name, 216467, tag_style="replace_group")
    assert replaced == "Yozakura.san.Chi.no.Daisakusen.S02E22.2026.1080p.Baha.WEB-DL.x264.AAC-[tmdb=216467].mkv"
    # Ensure no space before -[tmdb=...]
    assert " [tmdb=" not in replaced

    appended = append_tmdb_tag_to_filename(name, 216467, tag_style="hyphen_append")
    assert appended == "Yozakura.san.Chi.no.Daisakusen.S02E22.2026.1080p.Baha.WEB-DL.x264.AAC-TeamWebB-[tmdb=216467].mkv"

    sub_renamed = append_tmdb_tag_to_filename(
        "Yozakura.san.Chi.no.Daisakusen.S02E22.2026.1080p.Baha.WEB-DL.x264.AAC-TeamWebB.chs.srt",
        216467,
        tag_style="replace_group",
    )
    assert sub_renamed == "Yozakura.san.Chi.no.Daisakusen.S02E22.2026.1080p.Baha.WEB-DL.x264.AAC-[tmdb=216467].chs.srt"

    folder_renamed = append_tmdb_tag_to_folder("Some.Show.S01.2026.2160p-TeamWebA", 12345, tag_style="replace_group")
    assert folder_renamed == "Some.Show.S01.2026.2160p-[tmdb=12345]"

    ops = plan_tmdb_tag_renames(
        "/downloads/tv/Show.S01-TeamWebA",
        12345,
        ["/downloads/tv/Show.S01-TeamWebA/Show.S01E01-TeamWebA.mkv"],
    )
    assert len(ops) == 2
    assert ops[0][2] is False  # file renamed first
    assert ops[1][2] is True  # folder renamed second


def test_plan_qb_torrent_renames_combined_and_idempotent() -> None:
    rule = RenameRuleConfig(
        id=1,
        name="Demo Offset",
        scan_dir="/downloads/tv",
        match_pattern="Demo.Immortal",
        mode="offset",
        source_season=4,
        target_season=1,
        episode_offset=185,
        episode_pad_width=3,
    )
    rel_files = [
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S04E01.2026.2160p.WEB-DL-TeamWebA.mkv",
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S04E01.2026.2160p.WEB-DL-TeamWebA.chs.srt",
    ]
    ops = plan_qb_torrent_renames(rel_files, offset_rules=[rule], tmdb_id=99901, tag_style="replace_group")
    assert len(ops) == 3
    # Files first, then root folder
    assert ops[0] == (
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S04E01.2026.2160p.WEB-DL-TeamWebA.chs.srt",
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S01E186.2026.2160p.WEB-DL-[tmdb=99901].chs.srt",
        False,
    )
    assert ops[1] == (
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S04E01.2026.2160p.WEB-DL-TeamWebA.mkv",
        "Demo.Immortal.S04.2026.2160p-TeamWebA/Demo.Immortal.S01E186.2026.2160p.WEB-DL-[tmdb=99901].mkv",
        False,
    )
    assert ops[2] == (
        "Demo.Immortal.S04.2026.2160p-TeamWebA",
        "Demo.Immortal.S01.2026.2160p-[tmdb=99901]",
        True,
    )

    # Idempotent when applied again to renamed relative paths
    renamed_files = [
        "Demo.Immortal.S01.2026.2160p-[tmdb=99901]/Demo.Immortal.S01E186.2026.2160p.WEB-DL-[tmdb=99901].chs.srt",
        "Demo.Immortal.S01.2026.2160p-[tmdb=99901]/Demo.Immortal.S01E186.2026.2160p.WEB-DL-[tmdb=99901].mkv",
    ]
    assert plan_qb_torrent_renames(renamed_files, offset_rules=[rule], tmdb_id=99901, tag_style="replace_group") == []

    # Single-file torrent without enclosing folder
    single_ops = plan_qb_torrent_renames(["Solo.Show.S01E01-TeamWebA.mkv"], tmdb_id=12345)
    assert single_ops == [("Solo.Show.S01E01-TeamWebA.mkv", "Solo.Show.S01E01-[tmdb=12345].mkv", False)]

    # Structural group stripping preserves technical/title hyphens while stripping group/subteam suffixes
    assert (
        append_tmdb_tag_to_filename("Show.S01E01.2026.2160p.WEB-DL.mkv", 12345, tag_style="replace_group")
        == "Show.S01E01.2026.2160p.WEB-DL-[tmdb=12345].mkv"
    )
    assert (
        append_tmdb_tag_to_filename("Show.S01E01.2026.2160p.DTS-HD.mkv", 12345, tag_style="replace_group")
        == "Show.S01E01.2026.2160p.DTS-HD-[tmdb=12345].mkv"
    )
    assert (
        append_tmdb_tag_to_filename("Anime.S01E01.2026.1080p.B-Global.mkv", 12345, tag_style="replace_group")
        == "Anime.S01E01.2026.1080p.B-Global-[tmdb=12345].mkv"
    )
    assert (
        append_tmdb_tag_to_filename("Show.S01E01-E02.mkv", 12345, tag_style="replace_group")
        == "Show.S01E01-E02-[tmdb=12345].mkv"
    )
    assert append_tmdb_tag_to_filename("Spider-Man.mkv", 12345, tag_style="replace_group") == "Spider-Man-[tmdb=12345].mkv"
    assert (
        append_tmdb_tag_to_filename("Show.S01E01.2026.2160p-Pure@TeamWebD.mkv", 12345, tag_style="replace_group")
        == "Show.S01E01.2026.2160p-[tmdb=12345].mkv"
    )
    assert (
        append_tmdb_tag_to_filename("Anime.S01E01.2026.1080p-Demo-Studio.mkv", 12345, tag_style="replace_group")
        == "Anime.S01E01.2026.1080p-[tmdb=12345].mkv"
    )



def test_execute_ops_missing_source_and_target_conflict(tmp_path: Path) -> None:
    from app.container import build_container
    from app.db.connection import Database

    db = Database(tmp_path / "renamer_ops.db")
    svc = build_container(db, data_dir=tmp_path).renamer_service

    # 1. Source missing and target absent -> failed=1, executed=0
    src_miss = tmp_path / "missing.mkv"
    dst_miss = tmp_path / "missing-[tmdb=1].mkv"
    ex1, fl1, ops1 = svc._execute_ops(
        [{"old_path": str(src_miss), "new_path": str(dst_miss), "is_dir": False}],
        rule_id=None,
        rule_name="test",
        use_qb_api_first=False,
        dry_run=False,
    )
    assert ex1 == 0 and fl1 == 1 and ops1[0]["outcome"] == "failed"

    # 2. Source missing but target already exists -> already_done, executed=0, failed=0
    dst_done = tmp_path / "already-[tmdb=2].mkv"
    dst_done.write_bytes(b"ok")
    ex2, fl2, ops2 = svc._execute_ops(
        [{"old_path": str(tmp_path / "already.mkv"), "new_path": str(dst_done), "is_dir": False}],
        rule_id=None,
        rule_name="test",
        use_qb_api_first=False,
        dry_run=False,
    )
    assert ex2 == 0 and fl2 == 0 and ops2[0]["outcome"] == "already_done"

    # 3. Source and target both exist -> target conflict failed=1 without overwriting target
    src_cf = tmp_path / "cf.mkv"
    dst_cf = tmp_path / "cf-[tmdb=3].mkv"
    src_cf.write_bytes(b"src")
    dst_cf.write_bytes(b"dst")
    ex3, fl3, ops3 = svc._execute_ops(
        [{"old_path": str(src_cf), "new_path": str(dst_cf), "is_dir": False}],
        rule_id=None,
        rule_name="test",
        use_qb_api_first=False,
        dry_run=False,
    )
    assert ex3 == 0 and fl3 == 1 and dst_cf.read_bytes() == b"dst"

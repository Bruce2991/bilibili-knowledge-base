"""目录整理脚本测试（清理只做一次，所以边界要钉死）。

真正怕的三件事：
1. 把**库还在用的文件**当成垃圾搬走 —— 之后探测判缺失、整批重下；
2. 重复组里留错那一份 —— 为了一个好看的名称，把文件留在 `未分类/` 兜底目录；
3. 改了文件不改库 —— 从此磁盘和库各说各话，且没人会发现。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import cleanup_library as cl  # noqa: E402

BVID = "BV1xx411c7mD"
BVID2 = "BV1yy411c7mE"


def make_env(tmp_path: Path, rows: list[dict] | None = None) -> tuple[dict, sqlite3.Connection]:
    for sub in ("transcripts", "summaries", "downloads", "audio"):
        os.makedirs(tmp_path / sub, exist_ok=True)
    db = str(tmp_path / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (
            bvid TEXT PRIMARY KEY, title TEXT,
            download_path TEXT, audio_path TEXT, transcript_path TEXT, summary_path TEXT,
            updated_at TEXT
        );
        """
    )
    for r in rows or []:
        conn.execute(
            "INSERT INTO videos (bvid,title,download_path,audio_path,transcript_path,summary_path)"
            " VALUES (?,?,?,?,?,?)",
            (r["bvid"], r.get("title"), r.get("download_path"), r.get("audio_path"),
             r.get("transcript_path"), r.get("summary_path")),
        )
    conn.commit()
    conn.row_factory = sqlite3.Row
    return {"data_root": str(tmp_path), "database_path": db}, conn


def _touch(path: Path, text: str = "同样内容") -> str:
    os.makedirs(path.parent, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


# ---------------- 打分：谁该留下 ----------------

def test_score_prefers_title_carrying_over_bare_bv(tmp_path):
    refs: set[str] = set()
    bare = str(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    named = str(tmp_path / "transcripts" / "甲" / f"标题_{BVID}_raw.md")
    assert cl._score(named, BVID, refs, str(tmp_path)) > cl._score(bare, BVID, refs, str(tmp_path))


def test_score_punishes_fallback_dir_harder_than_it_rewards_title(tmp_path):
    """`未分类/` 里名字再好听，也不如博主目录里那个只有 BV 的——位置优先。"""
    refs: set[str] = set()
    fallback = str(tmp_path / "transcripts" / "未分类" / f"漂亮标题_{BVID}_raw.md")
    creator = str(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    assert cl._score(creator, BVID, refs, str(tmp_path)) > cl._score(fallback, BVID, refs, str(tmp_path))


def test_score_rewards_db_referenced(tmp_path):
    a = str(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    b = str(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    assert cl._score(a, BVID, {cl._norm(a)}, str(tmp_path)) > cl._score(a, BVID, set(), str(tmp_path))
    assert a == b  # 同一路径，只是为了说明 refs 是唯一变量


# ---------------- a 档 ----------------

def test_step_a_archives_unreferenced_dir(tmp_path):
    cfg, conn = make_env(tmp_path)
    _touch(tmp_path / "subtitles" / "x" / "P01_开头.md")
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_a(cfg, conn, arc)

    assert not (tmp_path / "subtitles").exists()
    assert (tmp_path / ".kb-archive" / arc.stamp / "root-junk" / "subtitles" / "x" / "P01_开头.md").is_file()


def test_step_a_skips_dir_still_referenced(tmp_path):
    sub = tmp_path / "subtitles" / "x"
    p = _touch(sub / "P01_开头.md")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "标题", "transcript_path": p}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_a(cfg, conn, arc)

    assert (sub / "P01_开头.md").is_file(), "库还指着它，绝不能搬"


def test_step_a_archives_backup_dirs_and_debug_scripts(tmp_path):
    cfg, conn = make_env(tmp_path)
    _touch(tmp_path / "_merge_backup_20260101-000000" / "A_bilibili_kb.db")
    _touch(tmp_path / "check_creator.py")
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_a(cfg, conn, arc)

    assert not (tmp_path / "_merge_backup_20260101-000000").exists()
    assert not (tmp_path / "check_creator.py").exists()


def test_step_a_dry_run_changes_nothing(tmp_path):
    cfg, conn = make_env(tmp_path)
    _touch(tmp_path / "subtitles" / "x" / "a.md")
    arc = cl.Archiver(cfg["data_root"], dry_run=True)

    cl.step_a(cfg, conn, arc)

    assert (tmp_path / "subtitles" / "x" / "a.md").is_file()
    assert not (tmp_path / ".kb-archive").exists()


# ---------------- b 档 ----------------

def test_step_b_keeps_referenced_and_archives_duplicate(tmp_path):
    keep = _touch(tmp_path / "transcripts" / "甲" / f"标题_{BVID}_raw.md", "同样的正文")
    dup = _touch(tmp_path / "transcripts" / "甲" / f"另一个名字_{BVID}_raw.md", "同样的正文")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "标题", "transcript_path": keep}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_b(cfg, conn, arc)

    assert os.path.isfile(keep)
    assert not os.path.exists(dup)


def test_step_b_prefers_creator_dir_over_fallback_dir(tmp_path):
    creator = _touch(tmp_path / "transcripts" / "甲" / f"金融新闻_{BVID}_raw.md", "正文")
    fallback = _touch(tmp_path / "transcripts" / "未分类" / f"金融新闻：带标点_{BVID}_raw.md", "正文")
    cfg, conn = make_env(tmp_path)
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_b(cfg, conn, arc)

    assert os.path.isfile(creator)
    assert not os.path.exists(fallback)


def test_step_b_repoints_db_when_better_named_file_wins(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md", "正文")
    named = _touch(tmp_path / "transcripts" / "甲" / f"真标题_{BVID}_raw.md", "正文")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "真标题", "transcript_path": legacy}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_b(cfg, conn, arc)

    assert os.path.isfile(named)
    assert not os.path.exists(legacy)
    got = conn.execute("SELECT transcript_path FROM videos WHERE bvid = ?", (BVID,)).fetchone()[0]
    assert cl._norm(got) == cl._norm(named), "文件搬了，库必须跟着改"


def test_step_b_leaves_different_content_alone(tmp_path):
    a = _touch(tmp_path / "transcripts" / "甲" / f"标题A_{BVID}_raw.md", "内容一")
    b = _touch(tmp_path / "transcripts" / "甲" / f"标题B_{BVID}_raw.md", "内容二")
    cfg, conn = make_env(tmp_path)
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_b(cfg, conn, arc)

    assert os.path.isfile(a) and os.path.isfile(b)


def test_step_b_manifest_records_every_move(tmp_path):
    _touch(tmp_path / "transcripts" / "甲" / f"标题_{BVID}_raw.md", "正文")
    _touch(tmp_path / "transcripts" / "甲" / f"别名_{BVID}_raw.md", "正文")
    cfg, conn = make_env(tmp_path)
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_b(cfg, conn, arc)
    arc.flush()

    data = json.loads((Path(cfg["data_root"]) / ".kb-archive" / arc.stamp / "manifest.json")
                      .read_text(encoding="utf-8"))
    assert len(data) == 1
    assert os.path.isfile(data[0]["dst"])


# ---------------- c 档 ----------------

def test_step_c_renames_and_updates_db(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "一个很长的视频标题超过了二十个字符限制", "transcript_path": legacy}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_c(cfg, conn, arc)

    got = conn.execute("SELECT transcript_path FROM videos WHERE bvid = ?", (BVID,)).fetchone()[0]
    assert os.path.isfile(got)
    assert os.path.basename(got).startswith("一个很长的视频标题超过了二十个字符")
    assert os.path.basename(got).endswith(f"_{BVID}_raw.md")
    assert not os.path.exists(legacy)


def test_step_c_skips_when_target_exists(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md", "旧")
    _touch(tmp_path / "transcripts" / "甲" / f"标题_{BVID}_raw.md", "新")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "标题", "transcript_path": legacy}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_c(cfg, conn, arc)

    assert os.path.isfile(legacy), "目标已存在时不许覆盖"
    got = conn.execute("SELECT transcript_path FROM videos WHERE bvid = ?", (BVID,)).fetchone()[0]
    assert got == legacy


def test_step_c_ignores_files_without_title(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": None, "transcript_path": legacy}])
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_c(cfg, conn, arc)

    assert os.path.isfile(legacy)


def test_step_c_keeps_part_suffix(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"标题_{BVID}_P2_raw.md")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "标题", "transcript_path": legacy}])
    conn.executescript("CREATE TABLE video_parts (bvid TEXT, page INTEGER, transcript_path TEXT,"
                       " summary_path TEXT, updated_at TEXT);")
    arc = cl.Archiver(cfg["data_root"], dry_run=False)

    cl.step_c(cfg, conn, arc)

    # 单 P 表里那行是 `{标题}_{BV}_P2_raw.md`，本来就不以 BV 开头，不该被动
    assert os.path.isfile(legacy)


def test_step_c_dry_run_changes_nothing(tmp_path):
    legacy = _touch(tmp_path / "transcripts" / "甲" / f"{BVID}_raw.md")
    cfg, conn = make_env(tmp_path, [{"bvid": BVID, "title": "标题", "transcript_path": legacy}])
    arc = cl.Archiver(cfg["data_root"], dry_run=True)

    cl.step_c(cfg, conn, arc)

    assert os.path.isfile(legacy)
    got = conn.execute("SELECT transcript_path FROM videos WHERE bvid = ?", (BVID,)).fetchone()[0]
    assert got == legacy

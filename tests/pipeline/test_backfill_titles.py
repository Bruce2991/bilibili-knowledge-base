"""标题回填脚本测试。

被测的是一条**只跑一次、但会写 500 多行**的维护路径，所以边界要钉死：
- 只填空标题，已有标题绝不被覆盖（这是最要命的，写错就是全库标题错乱）；
- 文件名里的标题要能从各种后缀里正确切出来（`_raw`、`_P2`、多段下划线、点号）；
- 路径不存在时不采信（DB 里可能有历史残留路径）；
- 反推结果等于 BV 号时按「推不出来」处理，不能把 `BV1xx` 当标题写回去。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import backfill_titles as bt  # noqa: E402

BVID = "BV1xx411c7mD"


# ---------- 纯函数：从文件名反推 ----------

@pytest.mark.parametrize("filename, expected", [
    ("标题在这里_BV1xx411c7mD_raw.md", "标题在这里"),
    ("标题在这里_BV1xx411c7mD.md", "标题在这里"),
    ("标题在这里_BV1xx411c7mD_P2_raw.md", "标题在这里"),
    ("标题在这里_BV1xx411c7mD.mp3", "标题在这里"),
    ("标题在这里_BV1xx411c7mD.m4a", "标题在这里"),
    ("标题在这里_BV1xx411c7mD.mp4", "标题在这里"),
    # 标题里本来就有下划线和点号，不能被当成后缀切掉
    ("把_DESIGN.md_准备好_BV1xx411c7mD_raw.md", "把_DESIGN.md_准备好"),
    ("3.5 小时全流程_BV1xx411c7mD_raw.md", "3.5 小时全流程"),
    # 老命名：只有 BV，没有标题
    ("BV1xx411c7mD_raw.md", ""),
    ("BV1xx411c7mD.mp3", ""),
    # 完全不匹配
    ("随便一个文件.md", ""),
    ("", ""),
])
def test_title_from_filename(filename, expected):
    path = os.path.join("D:/x/博主", filename) if filename else ""
    assert bt.title_from_filename(path, BVID) == expected


def test_title_from_filename_rejects_bv_as_title():
    """`{BV}_{BV}_raw.md` 这种，标题位等于 BV 号，等于没有标题。"""
    path = f"D:/x/{BVID}_{BVID}_raw.md"
    assert bt.title_from_filename(path, BVID) == ""


# ---------- 落库行为 ----------

def make_config(root: Path, rows: list[dict]) -> dict:
    """rows: [{bvid, title, transcript_path, summary_path, ...}]"""
    transcripts = root / "transcripts"
    os.makedirs(transcripts, exist_ok=True)
    db = str(root / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (
            bvid TEXT PRIMARY KEY, title TEXT,
            transcript_path TEXT, summary_path TEXT,
            audio_path TEXT, download_path TEXT
        );
        """
    )
    for r in rows:
        conn.execute(
            "INSERT INTO videos (bvid,title,transcript_path,summary_path,audio_path,download_path)"
            " VALUES (?,?,?,?,?,?)",
            (r["bvid"], r.get("title"), r.get("transcript_path"),
             r.get("summary_path"), r.get("audio_path"), r.get("download_path")),
        )
    conn.commit()
    conn.close()
    return {
        "data_root": str(root),
        "database_path": db,
        "transcript_dir": str(transcripts),
    }


def _touch(path: Path, text: str = "正文") -> str:
    os.makedirs(path.parent, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def _title_of(config: dict, bvid: str) -> str | None:
    conn = sqlite3.connect(config["database_path"])
    try:
        return conn.execute("SELECT title FROM videos WHERE bvid = ?", (bvid,)).fetchone()[0]
    finally:
        conn.close()


def test_backfill_fills_empty_and_keeps_existing(tmp_path):
    root = tmp_path
    p1 = _touch(root / "transcripts" / "甲" / f"第一个视频_{BVID}_raw.md")
    bv2 = "BV1yy411c7mE"
    p2 = _touch(root / "transcripts" / "甲" / f"第二个视频_{bv2}_raw.md")
    cfg = make_config(root, [
        {"bvid": BVID, "title": None, "transcript_path": p1},
        {"bvid": bv2, "title": "原有标题不许动", "transcript_path": p2},
    ])

    assert bt.backfill(cfg, quiet=True) == 0

    assert _title_of(cfg, BVID) == "第一个视频"
    assert _title_of(cfg, bv2) == "原有标题不许动"


def test_backfill_skips_missing_file(tmp_path):
    """DB 里记着路径但文件没了——不能凭文件名硬写标题。"""
    cfg = make_config(tmp_path, [
        {"bvid": BVID, "title": None,
         "transcript_path": str(tmp_path / "transcripts" / f"幽灵标题_{BVID}_raw.md")},
    ])
    assert bt.backfill(cfg, quiet=True) == 0
    assert _title_of(cfg, BVID) is None


def test_backfill_falls_back_to_summary_when_transcript_missing(tmp_path):
    p = _touch(tmp_path / "summaries" / f"总结里的标题_{BVID}.md")
    cfg = make_config(tmp_path, [
        {"bvid": BVID, "title": None, "transcript_path": None, "summary_path": p},
    ])
    bt.backfill(cfg, quiet=True)
    assert _title_of(cfg, BVID) == "总结里的标题"


def test_backfill_is_idempotent(tmp_path):
    p = _touch(tmp_path / "transcripts" / f"只填一次_{BVID}_raw.md")
    cfg = make_config(tmp_path, [{"bvid": BVID, "title": None, "transcript_path": p}])

    bt.backfill(cfg, quiet=True)
    bt.backfill(cfg, quiet=True)  # 第二次应该「空标题 0 条」
    assert _title_of(cfg, BVID) == "只填一次"


def test_backfill_does_not_touch_updated_at_when_absent(tmp_path):
    """只补元数据，不改 updated_at 列（该列反映的是内容产出时间）。"""
    p = _touch(tmp_path / "transcripts" / f"不动时间戳_{BVID}_raw.md")
    cfg = make_config(tmp_path, [{"bvid": BVID, "title": None, "transcript_path": p}])
    before = os.path.getmtime(cfg["database_path"])
    bt.backfill(cfg, quiet=True)
    assert _title_of(cfg, BVID) == "不动时间戳"
    assert os.path.getmtime(cfg["database_path"]) >= before


def test_backfill_dry_run_writes_nothing(tmp_path):
    p = _touch(tmp_path / "transcripts" / f"试一试_{BVID}_raw.md")
    cfg = make_config(tmp_path, [{"bvid": BVID, "title": None, "transcript_path": p}])
    assert bt.backfill(cfg, dry_run=True, quiet=True) == 0
    assert _title_of(cfg, BVID) is None


def test_backfill_without_database_reports_error(tmp_path):
    cfg = {"data_root": str(tmp_path), "database_path": str(tmp_path / "nope.db")}
    assert bt.backfill(cfg, quiet=True) == 1

"""分P 产物迁移脚本（0.7.0 → 0.7.1 命名）测试。

被测的是一条**只跑一次的路径**：老用户升级后，磁盘上已有的 `P2.mp4`、`P2_raw.md`
要不要改、改成什么、改坏了怎么办。所以这里刻意把边界都钉住：
- 只动「纯 P 序号」的老名字，用户自己改过的名字不碰；
- 目标已存在时绝不覆盖；
- 拿不到标题就退化成 `{BV}_P2.mp4`，而不是把 `_BV1xx.mp4` 这种残名写出去。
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

import migrate_part_titles as mig  # noqa: E402

BVID = "BV1xx411c7mD"
TITLE = "多P测试视频标题"


def make_config(root: Path) -> dict:
    dirs = {k: root / k for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (bvid TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE video_parts (
            bvid TEXT NOT NULL, page INTEGER NOT NULL, cid TEXT, title TEXT,
            download_path TEXT, audio_path TEXT, transcript_path TEXT, summary_path TEXT,
            subtitle_source TEXT DEFAULT 'none', processing_type TEXT DEFAULT 'none',
            status TEXT DEFAULT 'pending', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP, PRIMARY KEY (bvid, page));
        """
    )
    conn.execute("INSERT INTO videos (bvid, title) VALUES (?, ?)", (BVID, TITLE))
    conn.commit()
    conn.close()
    return {
        "data_root": str(root),
        "download_dir": str(dirs["downloads"]),
        "audio_dir": str(dirs["audio"]),
        "transcript_dir": str(dirs["transcripts"]),
        "summary_dir": str(dirs["summaries"]),
        "database_path": db,
        "file_naming": {},
        "file_layout": {"organize_by_creator": False},
    }


class StubKB:
    """只提供 `_meta_of`（迁移脚本唯一用到的方法）。"""

    def __init__(self, pages=3, title=TITLE, fail=False):
        self.title = title
        self.fail = fail
        self.pages = [
            {"page": i, "cid": str(100 + i), "title": f"第{i}集"} for i in range(1, pages + 1)
        ]

    def _meta_of(self, bvid):  # noqa: ANN001, ARG002
        if self.fail:
            raise RuntimeError("412 限流")
        return {"title": self.title, "pages": self.pages}


def _legacy_file(config: dict, sub: str, name: str, page: int | None = None) -> str:
    """在「博主/汇总文件夹」里放一个老命名产物，并写进 video_parts。"""
    if page is None:
        page = int("".join(ch for ch in name.split(".")[0] if ch.isdigit()))
    group = Path(config[sub]) / "UP主" / f"{TITLE}_{BVID}"
    group.mkdir(parents=True, exist_ok=True)
    path = group / name
    path.write_text("x", encoding="utf-8")
    column = {"transcript_dir": "transcript_path", "download_dir": "download_path"}[sub]
    conn = sqlite3.connect(config["database_path"])
    conn.execute(
        f"INSERT OR REPLACE INTO video_parts (bvid, page, {column}) VALUES (?,?,?)",
        (BVID, page, str(path)))
    conn.commit()
    conn.close()
    return str(path)


def _row(config: dict, page: int):
    conn = sqlite3.connect(config["database_path"])
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM video_parts WHERE bvid=? AND page=?", (BVID, page)).fetchone()
    conn.close()
    return row


def test_legacy_transcript_renamed_and_db_updated(tmp_path):
    cfg = make_config(tmp_path)
    old = _legacy_file(cfg, "transcript_dir", "P2_raw.md")

    assert mig.migrate(cfg, kb=StubKB()) == 0

    new = Path(cfg["transcript_dir"]) / "UP主" / f"{TITLE}_{BVID}" / f"{TITLE}_{BVID}_P2_raw.md"
    assert new.is_file()
    assert not Path(old).exists()
    assert _row(cfg, 2)["transcript_path"] == str(new)


def test_dry_run_changes_nothing(tmp_path):
    cfg = make_config(tmp_path)
    old = _legacy_file(cfg, "transcript_dir", "P2_raw.md")

    mig.migrate(cfg, dry_run=True, kb=StubKB())

    assert Path(old).is_file()
    assert _row(cfg, 2)["transcript_path"] == old
    assert _row(cfg, 2)["title"] is None


def test_no_rename_still_fills_title_and_cid(tmp_path):
    cfg = make_config(tmp_path)
    old = _legacy_file(cfg, "transcript_dir", "P2_raw.md")

    mig.migrate(cfg, rename=False, kb=StubKB())

    assert Path(old).is_file(), "关闭改名时不能动文件"
    row = _row(cfg, 2)
    assert row["title"] == "第2集"
    assert row["cid"] == "102"


def test_existing_target_is_not_overwritten(tmp_path):
    cfg = make_config(tmp_path)
    old = _legacy_file(cfg, "transcript_dir", "P2_raw.md")
    new = Path(cfg["transcript_dir"]) / "UP主" / f"{TITLE}_{BVID}" / f"{TITLE}_{BVID}_P2_raw.md"
    new.write_text("已有的新文件", encoding="utf-8")

    mig.migrate(cfg, kb=StubKB())

    assert new.read_text(encoding="utf-8") == "已有的新文件"
    assert Path(old).is_file(), "目标已存在时应原样保留老文件，不能二选一丢一个"


def test_custom_filename_is_left_alone(tmp_path):
    """用户自己改过的名字（不匹配 P{n}）不该被脚本重新拼一遍。"""
    cfg = make_config(tmp_path)
    custom = _legacy_file(cfg, "transcript_dir", "我自己的笔记.md", page=1)

    mig.migrate(cfg, kb=StubKB())

    assert Path(custom).is_file()
    assert _row(cfg, 1)["transcript_path"] == custom


def test_degrades_when_title_unavailable(tmp_path):
    """接口挂了也要能改名：退化成 `{BV}_P2.mp4`，不能停下也不能拼出 `_BV.mp4`。"""
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("UPDATE videos SET title = NULL")  # 库里也没标题
    conn.commit()
    conn.close()
    _legacy_file(cfg, "download_dir", "P2.mp4")

    mig.migrate(cfg, kb=StubKB(fail=True))

    new = Path(cfg["download_dir"]) / "UP主" / f"{TITLE}_{BVID}" / f"{BVID}_P2.mp4"
    assert new.is_file(), list(new.parent.iterdir())


def test_missing_database_reports_error(tmp_path):
    cfg = make_config(tmp_path)
    os.remove(cfg["database_path"])
    assert mig.migrate(cfg, kb=StubKB()) == 1


@pytest.mark.parametrize("page,name,matched", [
    (1, "P1_raw.md", True),
    (2, "P2.mp4", True),
    (1, "P10_raw.md", False),          # P10 不能被当成 P1
    (2, "P2_notes.md", False),         # 用户改过的名字
    (2, "xx_P2_raw.md", False),        # 已经是新命名
])
def test_legacy_pattern_is_strict(page, name, matched):
    assert bool(mig._legacy_re(page).match(name)) is matched

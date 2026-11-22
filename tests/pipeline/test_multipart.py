"""多 P（分P）支持测试：路径、探测、逐P流水线、--pages 解析。

设计要点（与需求确认一致）：
- 多 P 默认全下；
- 每 P 独立：各自一份文字稿 / 总结 / 入库条目；
- 一个多 P 视频的所有 P 收进同一个汇总文件夹，在博主目录下也一样。
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from core.paths import part_group, part_path
from core.pipeline import Pipeline, TaskSpec
from core.store import ArtifactProbe

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402

BVID = "BV1xx411c7mD"
TITLE = "多P测试视频标题"


def make_config(root: Path, *, creator_layer: bool = True) -> dict:
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (
            bvid TEXT PRIMARY KEY, title TEXT, download_path TEXT, audio_path TEXT,
            transcript_path TEXT, summary_path TEXT, status TEXT DEFAULT 'pending',
            processing_type TEXT DEFAULT 'none', subtitle_source TEXT DEFAULT 'none',
            uid TEXT, publish_time TEXT, updated_at TIMESTAMP);
        CREATE TABLE video_parts (
            bvid TEXT NOT NULL, page INTEGER NOT NULL, cid TEXT, title TEXT,
            download_path TEXT, audio_path TEXT, transcript_path TEXT, summary_path TEXT,
            subtitle_source TEXT DEFAULT 'none', processing_type TEXT DEFAULT 'none',
            status TEXT DEFAULT 'pending', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP, PRIMARY KEY (bvid, page));
        CREATE TABLE knowledge_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT, content_type TEXT,
            content TEXT, embedding BLOB, page INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
        """
    )
    conn.execute("INSERT OR IGNORE INTO videos (bvid, title) VALUES (?, ?)", (BVID, TITLE))
    conn.commit()
    conn.close()
    return {
        "data_root": str(root),
        "download_dir": dirs["downloads"],
        "audio_dir": dirs["audio"],
        "transcript_dir": dirs["transcripts"],
        "summary_dir": dirs["summaries"],
        "database_path": db,
        "keep_video": True,
        "file_naming": {
            "video": "{safe_title}_{bvid}.mp4",
            "audio_extracted": "{safe_title}_{bvid}.mp3",
            "audio_stream": "{safe_title}_{bvid}.{ext}",
            "transcript_raw": "{safe_title}_{bvid}_raw.md",
            "summary": "{safe_title}_{bvid}.md",
        },
        "file_layout": {"organize_by_creator": creator_layer},
    }


class PartKB:
    """能按 P 产出产物的替身。"""

    def __init__(self, config, pages=3):
        self.config = config
        self.calls: list[str] = []
        self.last_llm_error = ""
        self._pages = pages

    # -- 元数据 --
    def get_video_info(self, bvid):  # noqa: ANN001
        return {
            "bvid": bvid, "title": TITLE, "uid": "1", "creator_name": "UP主",
            "cid": "111", "pages": [
                {"page": i, "cid": str(100 + i), "title": f"第{i}集", "duration": 60}
                for i in range(1, self._pages + 1)
            ],
        }

    def _mk(self, path: str) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text("x", encoding="utf-8")
        return path

    # -- 各步骤（均接受 page） --
    def download_video(self, bvid, page=None):  # noqa: ANN001
        self.calls.append(f"video:{page}")
        return self._mk(part_path(self.config, "video", bvid, TITLE, page,
                                  ext="mp4", creator_name="UP主"))

    def extract_audio(self, video_path, bvid, page=None):  # noqa: ANN001
        self.calls.append(f"extract:{page}")
        return self._mk(part_path(self.config, "audio", bvid, TITLE, page,
                                  ext="mp3", creator_name="UP主"))

    def transcribe_audio(self, audio_path, bvid, page=None):  # noqa: ANN001
        self.calls.append(f"whisper:{page}")
        return self._mk(part_path(self.config, "transcript", bvid, TITLE, page,
                                  creator_name="UP主"))

    def optimize_transcript_and_summarize(self, transcript, bvid, info, page=None):  # noqa: ANN001
        self.calls.append(f"llm:{page}")
        path = self._mk(part_path(self.config, "summary", bvid, TITLE, page,
                                  creator_name="UP主"))
        return transcript, path

    def save_to_knowledge_base(self, bvid, info, transcript, summary, page=1):  # noqa: ANN001
        self.calls.append(f"index:{page}")
        conn = sqlite3.connect(self.config["database_path"])
        conn.execute(
            "DELETE FROM knowledge_entries WHERE bvid=? AND content_type='summary'"
            " AND COALESCE(page,1)=?", (bvid, page))
        conn.execute(
            "INSERT INTO knowledge_entries (bvid, content_type, content, page)"
            " VALUES (?,?,?,?)", (bvid, "summary", "{}", page))
        conn.commit()
        conn.close()
        return True


def ok_fetch(bvid, cfg, save_dir, page=1):  # noqa: ANN001
    os.makedirs(save_dir, exist_ok=True)
    path = os.path.join(save_dir, f"P{page}.md")
    Path(path).write_text(f"# P{page}\n内容", encoding="utf-8")
    return __import__("core.engine_bridge", fromlist=["SubtitleOutcome"]).SubtitleOutcome(
        success=True, files={"markdown": path}, subtitle_count=10 + page, title=TITLE)


# ==================== 路径 ====================


def test_part_group_name(tmp_path):
    assert part_group(TITLE, BVID) == f"{TITLE}_{BVID}"
    assert part_group("", BVID) == BVID


def test_part_path_layout(tmp_path):
    cfg = make_config(tmp_path)
    path = part_path(cfg, "video", BVID, TITLE, 2, ext="mp4", creator_name="UP主")
    # 文件夹归拢 + 文件名自带标题与 P 序号（两者都要，缺一个都会认不出）
    assert Path(path).parts[-3:] == ("UP主", f"{TITLE}_{BVID}", f"{TITLE}_{BVID}_P2.mp4"), path


def test_part_path_without_creator_layer(tmp_path):
    cfg = make_config(tmp_path, creator_layer=False)
    path = part_path(cfg, "summary", BVID, TITLE, 3)
    assert Path(path).parts[-2:] == (f"{TITLE}_{BVID}", f"{TITLE}_{BVID}_P3.md"), path


def test_part_filename_carries_title_and_bvid(tmp_path):
    """需求：分P 产物也要能一眼认出是哪个视频（不能只有 P2.mp4）。"""
    cfg = make_config(tmp_path)
    for kind, ext, tail in (("video", "mp4", ".mp4"), ("audio", "m4a", ".m4a"),
                            ("transcript", "", "_raw.md"), ("summary", "", ".md")):
        name = Path(part_path(cfg, kind, BVID, TITLE, 2, ext=ext)).name
        assert name == f"{TITLE}_{BVID}_P2{tail}", (kind, name)


def test_part_filename_degrades_when_title_missing(tmp_path):
    cfg = make_config(tmp_path)
    name = Path(part_path(cfg, "video", BVID, "", 2, ext="mp4")).name
    assert name == f"{BVID}_P2.mp4", name


def test_part_patterns_are_specific_to_page(tmp_path):
    """P1 的模式不能匹配到 P10 —— 否则探测会把 P10 当成 P1 已有。"""
    import fnmatch

    from core.paths import part_patterns

    patterns = part_patterns("transcript", 1, BVID)
    assert any(fnmatch.fnmatch(f"{TITLE}_{BVID}_P1_raw.md", p) for p in patterns)
    assert any(fnmatch.fnmatch("P1_raw.md", p) for p in patterns)   # 0.7.0 老命名
    assert not any(fnmatch.fnmatch(f"{TITLE}_{BVID}_P10_raw.md", p) for p in patterns)
    assert not any(fnmatch.fnmatch("P10_raw.md", p) for p in patterns)


# ==================== 探测 ====================


def test_probe_finds_specific_page(tmp_path):
    cfg = make_config(tmp_path)
    p2 = part_path(cfg, "transcript", BVID, TITLE, 2, creator_name="UP主")
    Path(p2).parent.mkdir(parents=True, exist_ok=True)
    Path(p2).write_text("x", encoding="utf-8")

    probe = ArtifactProbe(cfg)
    assert probe.probe("transcript", BVID, 2) == p2
    assert probe.probe("transcript", BVID, 1) is None
    # 不指定 page 时走单P逻辑，不应把分P产物当成"已有文字稿"
    assert probe.probe("transcript", BVID) is None


def test_probe_prefers_db_path_for_page(tmp_path):
    cfg = make_config(tmp_path)
    recorded = str(Path(cfg["transcript_dir"]) / "任意名字.md")
    Path(recorded).write_text("x", encoding="utf-8")
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO video_parts (bvid, page, transcript_path) VALUES (?,?,?)",
                 (BVID, 2, recorded))
    conn.commit()
    conn.close()
    assert ArtifactProbe(cfg).probe("transcript", BVID, 2) == recorded


# ==================== 逐 P 流水线 ====================


def test_pipeline_runs_each_page_independently(tmp_path):
    cfg = make_config(tmp_path)
    kb = PartKB(cfg, pages=3)
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))

    results = [pipe.run(TaskSpec(bvid=BVID, mode="full", page=n)) for n in (1, 2, 3)]

    assert [r.page for r in results] == [1, 2, 3]
    assert all(r.ok for r in results), [r.summary_line() for r in results]
    # 每 P 都走完了全部五步
    for n in (1, 2, 3):
        assert f"llm:{n}" in kb.calls
        assert f"index:{n}" in kb.calls
    # 产物落在同一个汇总文件夹里
    group = Path(cfg["summary_dir"]) / "UP主" / f"{TITLE}_{BVID}"
    assert sorted(p.name for p in group.iterdir()) == [
        f"{TITLE}_{BVID}_P1.md", f"{TITLE}_{BVID}_P2.md", f"{TITLE}_{BVID}_P3.md"]


def test_pipeline_writes_one_db_row_per_page(tmp_path):
    cfg = make_config(tmp_path)
    kb = PartKB(cfg, pages=2)
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    for n in (1, 2):
        pipe.run(TaskSpec(bvid=BVID, mode="full", page=n))

    conn = sqlite3.connect(cfg["database_path"])
    rows = conn.execute(
        "SELECT page, download_path, transcript_path, summary_path, processing_type"
        " FROM video_parts WHERE bvid=? ORDER BY page", (BVID,)).fetchall()
    entries = conn.execute(
        "SELECT page FROM knowledge_entries WHERE bvid=? ORDER BY page", (BVID,)).fetchall()
    conn.close()

    assert len(rows) == 2
    assert [r[0] for r in rows] == [1, 2]
    assert all(r[1] and r[2] and r[3] for r in rows), rows
    assert all(r[4] == "full" for r in rows)
    assert [e[0] for e in entries] == [1, 2], "每 P 应有独立的知识库条目"


def test_second_run_of_a_page_is_idempotent(tmp_path):
    cfg = make_config(tmp_path)
    kb = PartKB(cfg, pages=2)
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    pipe.run(TaskSpec(bvid=BVID, mode="full", page=1))
    kb.calls.clear()
    again = pipe.run(TaskSpec(bvid=BVID, mode="full", page=1))
    assert again.ok
    assert kb.calls == [], f"重复处理同一 P 不应有任何动作，实际: {kb.calls}"


def test_part_row_records_part_title_and_cid(tmp_path):
    """分P 行里要留下「这一 P 讲什么」，否则事后只能看到一排 P1..P18。"""
    cfg = make_config(tmp_path)
    pipe = Pipeline(PartKB(cfg, pages=3), fetch=ok_fetch, probe=ArtifactProbe(cfg))
    pipe.run(TaskSpec(bvid=BVID, mode="subtitle", page=2))

    conn = sqlite3.connect(cfg["database_path"])
    row = conn.execute(
        "SELECT title, cid FROM video_parts WHERE bvid=? AND page=2", (BVID,)).fetchone()
    conn.close()
    assert row == ("第2集", "102"), row


def test_part_row_title_backfills_existing_empty_row(tmp_path):
    """老库里 title 为空的行走一遍就会补上，不必手工改数据库。"""
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO video_parts (bvid, page, title) VALUES (?,?,?)", (BVID, 3, None))
    conn.commit()
    conn.close()

    pipe = Pipeline(PartKB(cfg, pages=3), fetch=ok_fetch, probe=ArtifactProbe(cfg))
    pipe.run(TaskSpec(bvid=BVID, mode="subtitle", page=3))

    conn = sqlite3.connect(cfg["database_path"])
    title = conn.execute(
        "SELECT title FROM video_parts WHERE bvid=? AND page=3", (BVID,)).fetchone()[0]
    conn.close()
    assert title == "第3集"


def test_summary_line_shows_part_title(tmp_path):
    cfg = make_config(tmp_path)
    pipe = Pipeline(PartKB(cfg, pages=2), fetch=ok_fetch, probe=ArtifactProbe(cfg))
    line = pipe.run(TaskSpec(bvid=BVID, mode="subtitle", page=2)).summary_line()
    assert "P2" in line and "第2集" in line, line


def _video_status(config):
    conn = sqlite3.connect(config["database_path"])
    row = conn.execute("SELECT status FROM videos WHERE bvid=?", (BVID,)).fetchone()
    conn.close()
    return row[0]


def test_video_status_converges_after_all_pages(tmp_path):
    """分P 只写 video_parts 的话，videos.status 会永远停在 pending。"""
    cfg = make_config(tmp_path)
    pipe = Pipeline(PartKB(cfg, pages=3), fetch=ok_fetch, probe=ArtifactProbe(cfg))

    pipe.run(TaskSpec(bvid=BVID, mode="subtitle", page=1))
    assert _video_status(cfg) == "processing", "还有 P 没做完时不能算完成"

    for n in (2, 3):
        pipe.run(TaskSpec(bvid=BVID, mode="subtitle", page=n))
    assert _video_status(cfg) == "completed"


# ==================== 该处理哪些 P ====================


def _kb_for_pages(tmp_path, pages):
    cfg = make_config(tmp_path)
    kb = PartKB(cfg, pages=pages)
    # 借用真实实现里的 page 解析逻辑
    kb._meta_of = lambda bvid: kb.get_video_info(bvid)  # noqa: ARG005
    kb._pages_to_process = bkb.BilibiliKnowledgeBase._pages_to_process.__get__(kb)
    return kb


def test_single_part_video_uses_legacy_flat_mode(tmp_path):
    kb = _kb_for_pages(tmp_path, pages=1)
    assert kb._pages_to_process(BVID) == [None], "单P视频必须走老的平铺逻辑"


def test_multi_part_defaults_to_all_pages(tmp_path):
    kb = _kb_for_pages(tmp_path, pages=4)
    assert kb._pages_to_process(BVID) == [1, 2, 3, 4]


def test_pages_filter_is_respected(tmp_path):
    kb = _kb_for_pages(tmp_path, pages=4)
    assert kb._pages_to_process(BVID, [3, 1]) == [3, 1]


def test_pages_out_of_range_raises(tmp_path):
    kb = _kb_for_pages(tmp_path, pages=2)
    with pytest.raises(ValueError, match="越界"):
        kb._pages_to_process(BVID, [5])


def test_pages_on_single_part_video_raises(tmp_path):
    kb = _kb_for_pages(tmp_path, pages=1)
    with pytest.raises(ValueError, match="没有分P"):
        kb._pages_to_process(BVID, [2])


# ==================== --pages 解析 ====================


@pytest.mark.parametrize("text,expected", [
    ("1", [1]),
    ("1,3", [1, 3]),
    ("2-4", [2, 3, 4]),
    ("1,3-5", [1, 3, 4, 5]),
    ("3,3,2", [2, 3]),
    ("", None),
    (None, None),
])
def test_parse_pages(text, expected):
    assert bkb._parse_pages(text) == expected


@pytest.mark.parametrize("text", ["abc", "0", "3-1", "1,,x"])
def test_parse_pages_rejects_garbage(text):
    with pytest.raises(ValueError):
        bkb._parse_pages(text)

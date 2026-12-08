"""可靠性回归测试：任务认领原子性 / 路径超长 / 子进程输出解码（不联网）。

背景
----
三个此前未被覆盖的可靠性缺陷：

1. **任务认领非原子**：`get_next_job` 用一条连接 `SELECT` pending 任务，
   `process_queue` 再用另一条连接 `UPDATE` 成 running —— 两个 worker 并发时会
   抢到同一条任务，视频被下载/转写/调 LLM 两遍。

2. **博主名不截断 + 建目录失败静默**：`safe_dirname` 不截断，超长博主名与
   深目录叠加会顶破 Windows 260 字符路径上限；`os.makedirs` 失败又静默返回
   空串，排查无从下手。

3. **子进程输出按 UTF-8 强解**：Windows 中文环境下 ffmpeg/yt-dlp 输出 GBK
   字节，被 `encoding='utf-8', errors='replace'` 解码后中文全成乱码，诊断日志
   形同虚设。

运行：
    python -m pytest tests/pipeline -q
"""

from __future__ import annotations

import locale
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402
from core.paths import artifact_path, safe_dirname  # noqa: E402

BVID = "BV1xx411c7mD"


# ==================== 夹具 ====================


def _config(root: Path) -> dict:
    """在指定目录里造一套隔离 config（与 test_queue_retry.py 同款）。"""
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "kb.db")
    return {
        "data_root": str(root),
        "download_dir": dirs["downloads"],
        "audio_dir": dirs["audio"],
        "transcript_dir": dirs["transcripts"],
        "summary_dir": dirs["summaries"],
        "database_path": db,
        "keep_video": True,
        "download_delay": 0,
        "file_naming": {
            "video": "{safe_title}_{bvid}.mp4",
            "audio_extracted": "{bvid}.mp3",
            "audio_stream": "{safe_title}_{bvid}.{ext}",
            "transcript_raw": "{bvid}_raw.md",
            "summary": "{safe_title}_{bvid}.md",
        },
    }


def _make_kb(root: Path):
    """实例化真实 BilibiliKnowledgeBase（顺带建全 processing_jobs 等表）。"""
    cfg = _config(root)
    kb = bkb.BilibiliKnowledgeBase(config=cfg)
    return kb, cfg


def _enqueue_pending(kb, bvid: str) -> None:
    """往 processing_jobs 里塞一个 pending 任务。"""
    conn = sqlite3.connect(kb.config["database_path"])
    conn.execute(
        "INSERT INTO processing_jobs (bvid, status, priority, retry_count, mode) "
        "VALUES (?, 'pending', 0, 0, 'full')",
        (bvid,),
    )
    conn.commit()
    conn.close()


# ==================== T-1 任务认领原子 ====================


def test_get_next_job_claims_only_once(tmp_path):
    """两个 worker 先后认领同一队列，只有第一个能拿到任务。

    缺陷：get_next_job 只 SELECT 不改状态，第二次调用仍会返回同一条任务，
    导致同一视频被处理两遍。正确行为：第一次返回任务且库内状态已变为
    running，第二次返回 None。
    """
    kb, _ = _make_kb(tmp_path)
    _enqueue_pending(kb, BVID)

    first = kb.get_next_job()
    assert first is not None, "队列里有任务时必须认领到"
    assert first["bvid"] == BVID

    conn = sqlite3.connect(kb.config["database_path"])
    status = conn.execute(
        "SELECT status FROM processing_jobs WHERE bvid=?", (BVID,)
    ).fetchone()[0]
    conn.close()
    assert status == "running", f"认领后状态应为 running，实际 {status!r}"

    second = kb.get_next_job()
    assert second is None, "第二个 worker 不应再拿到同一条任务"


def test_get_next_job_empty_queue_returns_none(tmp_path):
    """空队列返回 None（契约，不抛异常）。"""
    kb, _ = _make_kb(tmp_path)
    assert kb.get_next_job() is None


# ==================== T-2 博主名截断 / 建目录不静默 ====================


def test_long_creator_name_is_truncated():
    """60 字博主名，safe_dirname 结果长度 ≤ 40（与合集名上限一致）。

    缺陷：safe_dirname 不截断，超长博主名会与深目录叠加顶破 Windows 260 上限。
    """
    name = "超长博主名" * 12  # 60 字
    result = safe_dirname(name)
    assert len(result) <= 40, f"博主名应截断到 ≤40，实际长度 {len(result)}"


def test_artifact_path_survives_long_creator_name(tmp_path):
    """长博主名 + 多级目录：artifact_path 返回非空且完整路径 < 260。

    本环境的 pytest tmp_path 本身已接近 130 字符，若不缩短根目录，即便
    截断了博主名也仍会顶破 260，无法区分「截断生效」与「没截断」。所以这里
    用一个较短的根目录模拟真实 data_root（如 D:\\bilibili）。
    """
    base = tempfile.mkdtemp(prefix="bkb")
    try:
        cfg = _config(Path(base))
        creator = "超长博主名" * 12  # 60 字
        season = "超长合集名" * 12   # 60 字
        group = f"{'多P标题' * 4}_{BVID}"[:40]

        path = artifact_path(cfg, "summary", BVID, "标题",
                             creator_name=creator, season=season, group=group)
        assert path, "长博主名不应导致 artifact_path 返回空串"
        assert len(path) < 260, f"完整路径应 < 260，实际 {len(path)}: {path}"
        # 截断确实作用在博主名这一层上
        parts = Path(path).parts
        creator_part = next((p for p in parts if "超长博主名" in p), "")
        assert len(creator_part) <= 40, f"博主名目录层应截断 ≤40，实际 {len(creator_part)}"
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ==================== T-3 子进程输出解码 ====================


def test_subprocess_output_decoded_without_mojibake(monkeypatch):
    """GBK 字节不再被按 UTF-8 强解成乱码。

    强制 locale 为 utf-8（模拟非 GBK 系统），让 GBK 字节只能靠 gbk 兜底解码，
    从而确定性地验证「不再按 UTF-8 强解导致乱码」这一缺陷已修复。
    """
    monkeypatch.setattr(locale, "getpreferredencoding", lambda *a, **k: "utf-8")

    raw = "视频下载失败：编码格式不正确，请检查网络".encode("gbk")
    text = bkb._decode_subprocess_output(raw)

    assert "视频下载失败" in text, f"GBK 字节应解码为可读中文，实际 {text!r}"
    assert "\ufffd" not in text, f"不应出现替换字符（乱码），实际 {text!r}"

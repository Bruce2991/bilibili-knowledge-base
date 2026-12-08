"""队列重试逻辑回归测试（不联网、不启动子进程、不真的 sleep）。

背景
----
`process_queue` 目前对任何失败都无条件重试 3 次（sleep 30/60/300），丢掉了
`process_single_video` 内部通过 `_last_pipeline_result` 暴露的 `error_code` /
`needs_user` 分流：Cookie 失效、视频不存在这类「不该重试」的失败，也会被当成
瞬时错误反复重试、白白 sleep，最终才进 permanent_failed。

本文件用 3 个用例固定住这条缺陷：
1. needs_user（cookie_expired）→ 应标记 needs_user、不重试；
2. 致命错误（video_not_found）→ 应标记 permanent_failed、不重试；
3. 瞬时错误（network_timeout）→ 应 retry_count 自增、回到 pending。

运行：
    cd bilibili-knowledge-base
    PYTHONPATH=. python -m pytest tests/pipeline -q
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402
from core.pipeline import TaskResult  # noqa: E402

BVID = "BV1xx411c7mD"


# ==================== 夹具 ====================


def _config(root: Path) -> dict:
    """在临时目录里造一套隔离 config（复用 test_cli.py 的做法）。"""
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
    """往 processing_jobs 里塞一个 pending 任务（retry_count 从 0 起）。"""
    conn = sqlite3.connect(kb.config["database_path"])
    conn.execute(
        "INSERT INTO processing_jobs (bvid, status, priority, retry_count, mode) "
        "VALUES (?, 'pending', 0, 0, 'full')",
        (bvid,),
    )
    conn.commit()
    conn.close()


def _job_state(kb, bvid: str) -> dict:
    conn = sqlite3.connect(kb.config["database_path"])
    row = conn.execute(
        "SELECT status, retry_count, error_message FROM processing_jobs WHERE bvid=?",
        (bvid,),
    ).fetchone()
    conn.close()
    return {"status": row[0], "retry_count": row[1], "error_message": row[2]}


def _stub(error_code: str, needs_user: bool = False, message: str = ""):
    """构造 process_single_video 的替身。

    真实 process_single_video 会：
      - 把结果写进 self._last_pipeline_result（携带 error_code / needs_user）
      - 返回 bool（needs_user / 失败 => False）
    替身只复刻这两个可观察行为，其余（下载/转写/联网）一概不碰。
    """
    calls: list[str] = []

    def fake(self, bvid, stream_type=None, process_mode=None, **kwargs):  # noqa: ANN001, ANN003
        calls.append(bvid)
        self._last_pipeline_result = TaskResult(
            bvid=bvid,
            mode=process_mode or "full",
            ok=False,
            needs_user=needs_user,
            error_code=error_code,
            message=message,
        )
        return False

    return fake, calls


# ==================== 用例 ====================


def test_needs_user_error_marks_needs_user_without_retry(tmp_path, monkeypatch):
    """Cookie 失效等 needs_user 结果不应被当成瞬时失败重试。

    当前实现只看 process_single_video 的布尔返回值，丢掉 _last_pipeline_result
    里的 needs_user / error_code，于是把它当成普通失败 +1 重试并踢回 pending。
    正确行为应是：不重试、状态落到 needs_user。
    """
    kb, _ = _make_kb(tmp_path)
    _enqueue_pending(kb, BVID)

    fake, calls = _stub("cookie_expired", needs_user=True, message="Cookie 已失效")
    monkeypatch.setattr(bkb.BilibiliKnowledgeBase, "process_single_video", fake)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

    kb.process_queue(mode="one-shot")

    state = _job_state(kb, BVID)
    assert calls == [BVID], "桩应当被队列入口调用"
    assert state["status"] == "needs_user", (
        f"needs_user 失败不应被重试回 pending，实际 status={state['status']!r}"
    )
    assert state["retry_count"] == 0, (
        f"needs_user 失败不应增加重试次数，实际 retry_count={state['retry_count']}"
    )


def test_fatal_error_marks_permanent_failed_without_retry(tmp_path, monkeypatch):
    """视频不存在等致命错误应立即 permanent_failed，不重试。

    当前实现会先重试 3 次（每次 sleep 30/60/300）才进 permanent_failed，
    期间 retry_count 一路涨到 1（本用例里只跑 one-shot，故停在 1）。
    正确行为应是：致命错误直接 permanent_failed、retry_count 不变。
    """
    kb, _ = _make_kb(tmp_path)
    _enqueue_pending(kb, BVID)

    fake, calls = _stub("video_not_found", message="视频不存在或已删除")
    monkeypatch.setattr(bkb.BilibiliKnowledgeBase, "process_single_video", fake)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

    kb.process_queue(mode="one-shot")

    state = _job_state(kb, BVID)
    assert calls == [BVID], "桩应当被队列入口调用"
    assert state["status"] == "permanent_failed", (
        f"致命错误应直接 permanent_failed，实际 status={state['status']!r}"
    )
    assert state["retry_count"] == 0, (
        f"致命错误不应发生重试，实际 retry_count={state['retry_count']}"
    )


def test_transient_error_increments_retry_count(tmp_path, monkeypatch):
    """瞬时错误（如网络超时）应 retry_count 自增并回到 pending。"""
    kb, _ = _make_kb(tmp_path)
    _enqueue_pending(kb, BVID)

    fake, calls = _stub("network_timeout", message="网络超时")
    monkeypatch.setattr(bkb.BilibiliKnowledgeBase, "process_single_video", fake)
    monkeypatch.setattr(time, "sleep", lambda *a, **k: None)

    kb.process_queue(mode="one-shot")

    state = _job_state(kb, BVID)
    assert calls == [BVID], "桩应当被队列入口调用"
    assert state["retry_count"] == 1, (
        f"瞬时错误应触发一次重试，实际 retry_count={state['retry_count']}"
    )
    assert state["status"] == "pending", (
        f"瞬时错误重试后应回到 pending，实际 status={state['status']!r}"
    )

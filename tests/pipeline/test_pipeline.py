"""五步流水线单元测试（不联网、不依赖真实数据）。

运行：
    cd bilibili-knowledge-base
    PYTHONPATH=. python -m pytest tests/pipeline -q

覆盖（对应验收清单 03 的 L1/L3）：
- 方式 → 步骤选择（video 不碰字幕引擎；subtitle 不总结）
- 产物存在即跳过（幂等）
- 无字幕 → 降级 Whisper
- Cookie 过期 / 限流 → 停下等用户，**不转 Whisper**
- 需人工确认 → 采用 + 标记
- 视频不存在 → 直接失败
- 产物探测：DB 无记录时按命名规则兜底
- 处理类型由产物反推（不受旧 full 标签影响）
- 入库去重
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from core.engine_bridge import SubtitleOutcome
from core.pipeline import NeedsUserDecision, Pipeline, TaskSpec
from core.store import ArtifactProbe, infer_processing_type, render_filename

BVID = "BV1xx411c7mD"


# ==================== 夹具 ====================


class FakeKB:
    """最小能力替身：只记录调用，不真的下载/转写。"""

    def __init__(self, config, *, fail: set[str] | None = None):
        self.config = config
        self.calls: list[str] = []
        self._fail = fail or set()
        self.last_llm_error = ""

    def _mk(self, directory: str, name: str) -> str:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        Path(path).write_text("x", encoding="utf-8")
        return path

    def download_video(self, bvid):  # noqa: ANN001
        self.calls.append("download_video")
        if "download_video" in self._fail:
            return None
        return self._mk(self.config["download_dir"], f"标题_{bvid}.mp4")

    def download_audio_stream(self, bvid):  # noqa: ANN001
        self.calls.append("download_audio_stream")
        return self._mk(self.config["audio_dir"], f"标题_{bvid}.m4a")

    def extract_audio(self, video_path, bvid):  # noqa: ANN001
        self.calls.append("extract_audio")
        return self._mk(self.config["audio_dir"], f"{bvid}.mp3")

    def transcribe_audio(self, audio_path, bvid):  # noqa: ANN001
        self.calls.append("transcribe_audio")
        if "transcribe_audio" in self._fail:
            return None
        return self._mk(self.config["transcript_dir"], f"{bvid}_raw.md")

    def optimize_transcript_and_summarize(self, transcript, bvid, info):  # noqa: ANN001
        self.calls.append("summarize")
        if "summarize" in self._fail:
            return None
        path = self._mk(self.config["summary_dir"], f"标题_{bvid}.md")
        return transcript, path

    def save_to_knowledge_base(self, bvid, info, transcript, summary):  # noqa: ANN001
        self.calls.append("index")
        conn = sqlite3.connect(self.config["database_path"])
        conn.execute(
            "INSERT INTO knowledge_entries (bvid, content_type, content) VALUES (?,?,?)",
            (bvid, "summary", "{}"),
        )
        conn.commit()
        conn.close()

    def get_video_info(self, bvid):  # noqa: ANN001
        return {"bvid": bvid, "title": "标题", "uid": "1", "creator_name": "UP"}


def make_config(root: Path) -> dict:
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "test.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS videos (
            bvid TEXT PRIMARY KEY, title TEXT, download_path TEXT, audio_path TEXT,
            transcript_path TEXT, summary_path TEXT, status TEXT DEFAULT 'pending',
            processing_type TEXT DEFAULT 'none', subtitle_source TEXT DEFAULT 'none',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS knowledge_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT,
            content_type TEXT, content TEXT, embedding BLOB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    conn.execute("INSERT OR IGNORE INTO videos (bvid, title) VALUES (?, ?)", (BVID, "标题"))
    conn.commit()
    conn.close()
    return {
        "data_root": str(root),
        "download_dir": dirs["downloads"],
        "audio_dir": dirs["audio"],
        "transcript_dir": dirs["transcripts"],
        "summary_dir": dirs["summaries"],
        "database_path": db,
        "cookies_file": "",
        "keep_video": True,
        "file_naming": {
            "video": "{safe_title}_{bvid}.mp4",
            "audio_extracted": "{bvid}.mp3",
            "audio_stream": "{safe_title}_{bvid}.{ext}",
            "transcript_raw": "{bvid}_raw.md",
            "summary": "{safe_title}_{bvid}.md",
        },
        "subtitle": {"formats": ["markdown"], "organize_by_uploader": False},
    }


def ok_fetch(_bvid, _cfg, save_dir):
    os.makedirs(save_dir, exist_ok=True)
    path = os.path.join(save_dir, "标题.md")
    Path(path).write_text("# 字幕\n内容", encoding="utf-8")
    return SubtitleOutcome(success=True, files={"markdown": path}, subtitle_count=120, title="标题")


def outcome(code: str, **kwargs):
    return SubtitleOutcome(success=False, error_code=code, **kwargs)


def run_pipeline(tmp_path, mode, *, fetch=None, kb=None, spec_kwargs=None):
    cfg = make_config(tmp_path)
    kb = kb or FakeKB(cfg)
    pipe = Pipeline(kb, fetch=fetch or ok_fetch, probe=ArtifactProbe(cfg))
    spec = TaskSpec(bvid=BVID, mode=mode, **(spec_kwargs or {}))
    return pipe.run(spec), kb, cfg


# ==================== 步骤选择 ====================


def test_video_mode_never_touches_engine(tmp_path):
    called = []

    def fetch(bvid, cfg, save_dir):  # noqa: ANN001
        called.append(bvid)
        return ok_fetch(bvid, cfg, save_dir)

    result, kb, _ = run_pipeline(tmp_path, "video", fetch=fetch)
    assert result.ok is True
    assert called == [], "只下视频不应调用字幕引擎"
    assert "download_video" in kb.calls
    assert result.processing_type == "download_only"


def test_subtitle_mode_does_not_summarize(tmp_path):
    result, kb, cfg = run_pipeline(tmp_path, "subtitle")
    assert result.ok is True
    assert "summarize" not in kb.calls, "只取字幕不应生成总结"
    assert "index" not in kb.calls
    # 文字稿落在「博主名」这一层里（FakeKB 的 creator_name 是 "UP"），
    # 所以不能再按 transcript_dir 下的平铺路径找文件，要按探测结果找。
    found = ArtifactProbe(cfg).probe("transcript", BVID)
    assert found and os.path.isfile(found)
    assert "UP" in Path(found).parts, found
    assert result.subtitle_source == "cp"


def test_full_mode_runs_all_steps(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "full")
    assert result.ok is True
    # full 模式无条件下载一份视频（keep_video=true 时保留，方便回看/二次处理），
    # 所以即便已有字幕，媒体步骤也要走一遍
    assert kb.calls == ["download_video", "summarize", "index"], kb.calls
    assert result.processing_type == "full"
    assert 2 in [s.step for s in result.steps], "full 模式必须包含媒体步骤"


# ==================== 方式名归一 ====================


def test_normalize_mode_accepts_new_and_legacy_names():
    """新方式名必须原样保留：把 subtitle 误判成 full 会导致多下视频、多调 LLM。"""
    from core.pipeline import normalize_mode

    assert normalize_mode("subtitle") == "subtitle"
    assert normalize_mode("video") == "video"
    assert normalize_mode("full") == "full"
    # 旧库历史值
    assert normalize_mode("subtitle_only") == "subtitle"
    assert normalize_mode("download_only") == "video"
    assert normalize_mode(None) == "full"
    assert normalize_mode("") == "full"
    # 大小写/空白容错
    assert normalize_mode("  SUBTITLE ") == "subtitle"
    # strict 模式对未知值报错而不是静默降级
    with pytest.raises(ValueError):
        normalize_mode("bogus", strict=True)


def test_spec_from_legacy_keeps_subtitle_mode(tmp_path):
    """回归：曾经 from_legacy("subtitle") 会退化成 full。"""
    spec = TaskSpec.from_legacy(BVID, "subtitle")
    assert spec.mode == "subtitle"


# ==================== 幂等 ====================


def test_existing_transcript_skips_engine(tmp_path):
    cfg = make_config(tmp_path)
    Path(os.path.join(cfg["transcript_dir"], f"{BVID}_raw.md")).write_text("已有", encoding="utf-8")
    fetched = []

    def fetch(*args):  # noqa: ANN002
        fetched.append(1)
        return outcome("no_subtitle")

    result, kb, _ = run_pipeline(tmp_path, "full", fetch=fetch, kb=FakeKB(cfg))
    assert fetched == [], "已有文字稿时不应再取字幕"
    assert result.step(1).status == "skipped"
    assert "transcribe_audio" not in kb.calls


def test_second_run_all_skipped(tmp_path):
    cfg = make_config(tmp_path)
    kb = FakeKB(cfg)
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    first = pipe.run(TaskSpec(bvid=BVID, mode="full"))
    assert first.ok is True
    kb.calls.clear()
    second = pipe.run(TaskSpec(bvid=BVID, mode="full"))
    assert second.ok is True
    assert kb.calls == [], f"第二次不应有任何动作，实际: {kb.calls}"
    assert all(s.status == "skipped" for s in second.steps)


# ==================== 失败分流 ====================


def test_no_subtitle_falls_back_to_whisper(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "full", fetch=lambda *a: outcome("no_subtitle"))
    assert result.ok is True
    assert result.step(1).status == "fallback"
    assert "transcribe_audio" in kb.calls
    assert result.subtitle_source == "whisper"


def test_cookie_expired_stops_without_whisper(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "full", fetch=lambda *a: outcome("cookie_expired", message="need login"))
    assert result.ok is False
    assert result.needs_user is True
    assert result.error_code == "cookie_expired"
    assert "transcribe_audio" not in kb.calls, "Cookie 过期不应偷偷转写"
    assert "download_video" not in kb.calls


def test_rate_limited_stops_without_whisper(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "subtitle", fetch=lambda *a: outcome("rate_limited"))
    assert result.needs_user is True
    assert result.error_code == "rate_limited"
    assert "transcribe_audio" not in kb.calls


def test_video_not_found_fails_fast(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "full", fetch=lambda *a: outcome("video_not_found"))
    assert result.ok is False
    assert result.step(1).status == "failed"
    assert "transcribe_audio" not in kb.calls


def test_engine_missing_does_not_fall_back_to_whisper(tmp_path):
    """回归：引擎装不上曾被当成"没字幕"降级，等于静默改用 Whisper 硬跑一遍。"""
    result, kb, _ = run_pipeline(
        tmp_path, "full",
        fetch=lambda *a: outcome("engine_missing", message="No module named 'httpx'"),
    )
    assert result.ok is False
    assert result.error_code == "engine_missing", "别把'装不上'报成'字幕有问题'"
    assert result.step(1).status == "failed"
    assert "engine_missing" in result.step(1).detail
    assert "httpx" in result.step(1).detail, "失败详情要能指向真正的缺件"
    assert "transcribe_audio" not in kb.calls, "引擎缺失不应降级转写"
    assert "download_video" not in kb.calls


def test_engine_config_error_does_not_fall_back(tmp_path):
    result, kb, _ = run_pipeline(
        tmp_path, "full",
        fetch=lambda *a: outcome("engine_config_error", message="cookies_file 格式不对"),
    )
    assert result.ok is False
    assert result.error_code == "engine_config_error"
    assert result.step(1).status == "failed"
    assert "transcribe_audio" not in kb.calls


def test_media_failure_reports_error_code(tmp_path):
    """回归：媒体步骤失败曾只写中文 detail，error_code 为空导致调用方无法判定原因。"""
    cfg = make_config(tmp_path)
    kb = FakeKB(cfg, fail={"download_video"})
    result = Pipeline(kb).run(TaskSpec.from_legacy(BVID, "video"))
    assert result.ok is False
    assert result.error_code == "media_error"
    assert result.message, "失败必须带可读原因"
    assert result.step(2).status == "failed"


def test_summary_failure_reports_error_code(tmp_path):
    cfg = make_config(tmp_path)
    kb = FakeKB(cfg, fail={"summarize"})
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    result = pipe.run(TaskSpec(bvid=BVID, mode="full"))
    assert result.ok is False
    assert result.error_code == "summary_error"
    assert result.step(4).status == "failed"


def test_requires_review_is_adopted(tmp_path):
    def fetch(_b, _c, save_dir):
        os.makedirs(save_dir, exist_ok=True)
        path = os.path.join(save_dir, "标题.md")
        Path(path).write_text("# 字幕\n内容", encoding="utf-8")
        return SubtitleOutcome(
            success=True, files={"markdown": path}, subtitle_count=80,
            requires_review=True, review_reasons=["关键词命中率低"],
        )

    result, kb, _ = run_pipeline(tmp_path, "full", fetch=fetch)
    assert result.ok is True
    assert result.requires_review is True
    assert result.subtitle_source == "cp"
    assert "transcribe_audio" not in kb.calls, "需人工确认的字幕应被采用，而不是转写"


# ==================== 产物探测与类型反推 ====================


def test_render_filename_matches_legacy_behaviour():
    assert render_filename("{bvid}_raw.md", bvid=BVID) == f"{BVID}_raw.md"
    assert render_filename("{safe_title}_{bvid}.md", bvid=BVID, safe_title="标题") == f"标题_{BVID}.md"
    assert render_filename("{unknown}_{bvid}.md", bvid=BVID, safe_title="标题") == f"标题_{BVID}.md"


def test_result_carries_title_for_logs_and_payload(tmp_path):
    """只看日志/JSON 也要能认出是哪个视频，不能是一串 BV 号。"""
    result, _kb, _cfg = run_pipeline(tmp_path, "subtitle")
    assert result.title == "标题"
    assert result.summary_line().startswith("标题 " + BVID)


def test_summary_line_omits_placeholder_title(tmp_path):
    """拿不到真标题时不打印重复的 BV 号当前缀。"""
    from core.pipeline import TaskResult

    result = TaskResult(bvid=BVID, mode="full", ok=True)
    assert result.summary_line().startswith(BVID + " mode=")


def test_probe_scans_by_naming_when_db_empty(tmp_path):
    cfg = make_config(tmp_path)
    path = Path(cfg["download_dir"]) / f"某标题_{BVID}.mp4"
    path.write_text("x", encoding="utf-8")
    probe = ArtifactProbe(cfg)
    # DB 里 download_path 为空，但文件按命名规则存在 → 应被探测到
    assert probe.probe("video", BVID) == str(path)


def test_full_label_does_not_block_reprocessing(tmp_path):
    cfg = make_config(tmp_path)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("UPDATE videos SET processing_type='full' WHERE bvid=?", (BVID,))
    conn.commit()
    conn.close()
    # 没有任何产物文件
    probe = ArtifactProbe(cfg)
    assert probe.exists("transcript", BVID) is False
    assert infer_processing_type(probe, BVID) == "none"

    fetched = []

    def counting_fetch(bvid, cfg2, save_dir):  # noqa: ANN001
        fetched.append(bvid)
        return ok_fetch(bvid, cfg2, save_dir)

    result, _kb, _ = run_pipeline(tmp_path, "subtitle", fetch=counting_fetch, kb=FakeKB(cfg))
    assert fetched == [BVID], "标签为 full 但无产物文件时，应重新取字幕"
    assert result.ok is True


def test_infer_processing_type_progression(tmp_path):
    cfg = make_config(tmp_path)
    probe = ArtifactProbe(cfg)
    assert infer_processing_type(probe, BVID) == "none"
    Path(os.path.join(cfg["download_dir"], f"标题_{BVID}.mp4")).write_text("x", encoding="utf-8")
    assert infer_processing_type(probe, BVID) == "download_only"
    Path(os.path.join(cfg["transcript_dir"], f"{BVID}_raw.md")).write_text("x", encoding="utf-8")
    assert infer_processing_type(probe, BVID) == "subtitle_only"
    Path(os.path.join(cfg["summary_dir"], f"标题_{BVID}.md")).write_text("x", encoding="utf-8")
    assert infer_processing_type(probe, BVID) == "full"


# ==================== 入库去重 ====================


def test_index_dedupes_knowledge_entry(tmp_path):
    result, kb, _ = run_pipeline(tmp_path, "full")
    assert result.ok is True
    assert kb.calls.count("index") == 1

    kb.calls.clear()
    result2, _, _ = run_pipeline(tmp_path, "full", kb=kb)
    assert result2.step(5).status == "skipped"
    assert "index" not in kb.calls


# ==================== 保留/删除视频 ====================


def test_keep_video_default_true(tmp_path):
    cfg = make_config(tmp_path)
    video = Path(os.path.join(cfg["download_dir"], f"标题_{BVID}.mp4"))
    video.write_text("x", encoding="utf-8")
    kb = FakeKB(cfg)
    pipe = Pipeline(kb, fetch=lambda *a: outcome("no_subtitle"), probe=ArtifactProbe(cfg))
    result = pipe.run(TaskSpec(bvid=BVID, mode="full"))       # keep_video 未指定 → 用配置默认 True
    assert result.ok is True
    assert video.exists(), "默认应保留视频"


def test_delete_when_keep_video_false(tmp_path):
    cfg = make_config(tmp_path)
    video = Path(os.path.join(cfg["download_dir"], f"标题_{BVID}.mp4"))
    video.write_text("x", encoding="utf-8")
    kb = FakeKB(cfg)
    pipe = Pipeline(kb, fetch=lambda *a: outcome("no_subtitle"), probe=ArtifactProbe(cfg))
    result = pipe.run(TaskSpec(bvid=BVID, mode="full", keep_video=False))
    assert result.ok is True
    assert not video.exists(), "keep_video=False 时应删除视频"


def test_summary_failure_surfaces_llm_reason(tmp_path):
    """回归：总结失败曾只说"LLM 总结失败"，把额度用尽/鉴权失败这类关键原因吞掉。"""
    cfg = make_config(tmp_path)
    kb = FakeKB(cfg, fail={"summarize"})
    kb.last_llm_error = "额度用尽(429)：套餐/积分已用完，需充值或换 key"
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    result = pipe.run(TaskSpec(bvid=BVID, mode="full"))

    assert result.step(4).status == "failed"
    assert "额度用尽" in result.step(4).detail
    assert "额度用尽" in result.message


def test_summary_failure_without_llm_key_says_so(tmp_path):
    cfg = make_config(tmp_path)
    cfg["llm_api_key"] = ""
    kb = FakeKB(cfg, fail={"summarize"})
    pipe = Pipeline(kb, fetch=ok_fetch, probe=ArtifactProbe(cfg))
    result = pipe.run(TaskSpec(bvid=BVID, mode="full"))

    assert "llm_api_key" in result.step(4).detail

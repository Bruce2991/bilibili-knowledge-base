"""CLI 层单元测试（不联网、不启动子进程）。

覆盖阶段 3 的三条门禁：
- 参数别名等价：`--mode subtitle` / `--subtitle` / `--subtitle-only` 必须指向同一件事
- JSON 契约稳定：单视频处理的返回字段不因方式不同而缺项
- 配置单一真源：示例配置里的 subtitle / pipeline 段能被正确读出

运行：
    cd bilibili-knowledge-base
    PYTHONPATH=. python -m pytest tests/pipeline -q
"""

from __future__ import annotations

import argparse
import io
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402

BVID = "BV1xx411c7mD"


# ==================== 参数别名 ====================


def parse(argv):
    return bkb.build_parser().parse_args(argv)


@pytest.mark.parametrize("flag", ["--subtitle", "--subtitle-only"])
def test_subtitle_aliases(flag):
    assert bkb.resolve_mode(parse([BVID, flag])) == "subtitle"


@pytest.mark.parametrize("flag", ["--video", "--download-only"])
def test_video_aliases(flag):
    assert bkb.resolve_mode(parse([BVID, flag])) == "video"


def test_explicit_mode_wins_for_all_values():
    for value in ("subtitle", "video", "full"):
        assert bkb.resolve_mode(parse([BVID, "--mode", value])) == value


def test_no_mode_means_inherit():
    """不给 --mode 时返回 None，表示「沿用」（订阅用博主值，处理用默认 full）。"""
    assert bkb.resolve_mode(parse([BVID])) is None


def test_aliases_share_one_dest():
    """所有方式开关必须落到同一个 dest，否则又会出现两套判定。"""
    args = parse([BVID, "--download-only"])
    assert args.mode == "video"
    assert not hasattr(args, "download_only")


def test_help_is_grouped():
    text = bkb.build_parser().format_help()
    for group in ("处理方式", "订阅", "队列", "运维"):
        assert group in text


# ==================== 订阅下界参数 ====================


def test_since_and_after_bvid_parse():
    args = parse(["--check-updates", "--since", "2026-11-01", "--after-bvid", BVID])
    assert args.since == "2026-11-01"
    assert args.after_bvid == BVID


def test_lower_bound_defaults_to_none():
    args = parse(["--check-updates"])
    assert args.since is None
    assert args.after_bvid is None


def test_check_updates_reports_bad_lower_bound_as_error(tmp_path, capsys):
    """下界参数写错必须当成错误返回，不能变成「没有发现新视频」。"""
    cfg = _config(tmp_path)

    class BadKB:
        def __init__(self, config):
            self.config = config

        def check_creator_updates(self, **kwargs):  # noqa: ANN003
            raise ValueError("--since 格式不对: 2026/11/01；应形如 2026-11-01")

    args = argparse.Namespace(uid=[], check_mode="recent", check_limit=0,
                              check_hours=24, since="2026/11/01", after_bvid=None,
                              as_json=True)
    out = bkb._Output(args, sys.stdout, io.StringIO())
    code = bkb.cmd_check_updates(cfg, BadKB(cfg), args, out)
    captured = capsys.readouterr().out

    assert code == 1
    assert '"status": "error"' in captured
    assert "--since" in captured


# ==================== 保留视频判定 ====================


def _keep_args(keep=None, no_keep=None):
    return argparse.Namespace(keep_video=keep, no_keep_video=no_keep)


def test_keep_video_follows_config_by_default():
    assert bkb._resolve_keep_video({"keep_video": True}, _keep_args()) is True
    assert bkb._resolve_keep_video({"keep_video": False}, _keep_args()) is False


def test_keep_video_flags_override_config():
    assert bkb._resolve_keep_video({"keep_video": False}, _keep_args(keep=True)) is True
    assert bkb._resolve_keep_video({"keep_video": True}, _keep_args(no_keep=True)) is False


def test_keep_video_default_is_true_when_unset():
    """用户已确认：全流程默认保留视频。"""
    assert bkb._resolve_keep_video({}, _keep_args()) is True


def test_bvid_extraction():
    assert bkb._bvid_of("BV1fsbH6iEyq") == "BV1fsbH6iEyq"
    assert bkb._bvid_of("https://www.bilibili.com/video/BV1fsbH6iEyq?p=1") == "BV1fsbH6iEyq"
    assert bkb._bvid_of("没有号") == ""


# ==================== JSON 契约 ====================


class StubKB:
    """只提供 cmd_process 真正用到的那几个能力。"""

    def __init__(self, config):
        self.config = config
        self._last_pipeline_result = None
        self._last_pipeline_results = []
        self.seen_mode = None
        self.seen_pages = "unset"

    def parse_bilibili_url(self, url):  # noqa: ANN001
        return "video", BVID

    def process_single_video(self, bvid, keep_video=None, stream_type="video",
                             process_mode=None, pages=None):
        self.seen_mode = process_mode
        self.seen_pages = pages
        return True


def _config(root: Path) -> dict:
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "kb.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE videos (bvid TEXT PRIMARY KEY, title TEXT, download_path TEXT,
          audio_path TEXT, transcript_path TEXT, summary_path TEXT,
          status TEXT DEFAULT 'pending', processing_type TEXT DEFAULT 'none',
          subtitle_source TEXT DEFAULT 'none', updated_at TIMESTAMP);
        """
    )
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
        "download_delay": 0,
        "file_naming": {
            "video": "{safe_title}_{bvid}.mp4",
            "audio_extracted": "{bvid}.mp3",
            "audio_stream": "{safe_title}_{bvid}.{ext}",
            "transcript_raw": "{bvid}_raw.md",
            "summary": "{safe_title}_{bvid}.md",
        },
    }


def _process_args(mode=None, **extra):
    base = dict(
        input=[BVID], mode=mode, stream_type="video", keep_video=None, no_keep_video=None,
        output_summary=False, limit=20, as_json=False,
    )
    base.update(extra)
    return argparse.Namespace(**base)


@pytest.mark.parametrize("mode", ["subtitle", "video", "full"])
def test_process_json_contract_has_stable_keys(tmp_path, capsys, mode):
    """三种方式都必须有 status / mode / artifacts / message，不能因方式不同缺项。"""
    cfg = _config(tmp_path)
    kb = StubKB(cfg)
    args = _process_args(mode=mode, as_json=True)
    out = bkb._Output(args, sys.stdout, io.StringIO())

    code = bkb.cmd_process(cfg, kb, args, out)
    captured = capsys.readouterr().out

    payload = _extract_envelope(captured)
    result = payload["results"][0]
    assert {"status", "mode", "artifacts", "message"} <= set(result)
    assert result["mode"] == mode
    assert kb.seen_mode == mode
    assert code == 0 and payload["status"] == "success"


def test_process_contract_carries_title(tmp_path, capsys):
    """契约里必须有标题：只有 BV 号时 agent 拿到结果也不知道处理的是哪个视频。"""
    cfg = _config(tmp_path)
    kb = StubKB(cfg)
    kb._last_pipeline_result = _result_with_title("很短的标题")
    args = _process_args(mode="full", as_json=True)
    out = bkb._Output(args, sys.stdout, io.StringIO())

    bkb.cmd_process(cfg, kb, args, out)
    result = _extract_envelope(capsys.readouterr().out)["results"][0]
    assert result["title"] == "很短的标题"


def _result_with_title(title):
    from core.pipeline import TaskResult

    return TaskResult(bvid=BVID, mode="full", ok=True, title=title)


def _extract_envelope(text: str):
    """从输出里取出 --json 那份结果信封（最后一段 command=process 的 JSON）。"""
    import json

    idx = text.rindex('"command": "process"')
    start = text.rindex("{", 0, idx)
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


# ==================== 配置单一真源 ====================


def test_example_config_matches_runtime_schema():
    """示例配置（--init-config 的来源）必须包含合并后的关键段落。"""
    example = SKILL_ROOT / "config.example.yaml"
    data = bkb.load_config_file(str(example))
    assert data["keep_video"] is True
    sub = data.get("subtitle") or {}
    assert sub.get("organize_by_uploader") is False, "必须关掉按UP主分目录，否则产物探测不到"
    assert sub.get("formats") == ["markdown"]
    assert sub.get("allow_guest") is False, "Cookie 失效默认停下来问用户"
    assert (sub.get("validation") or {}).get("duration_enabled") is True
    assert data["download"]["max_concurrent"] == 1, "当前统一串行"
    # 合并已收尾：旧的 CP 逃生门与 legacy 回退开关都不该再出现在示例配置里
    assert "pipeline" not in data, "legacy 逃生门已删除，示例配置不应再有 pipeline 段"
    assert "content_processor_dir" not in data, "CP 已整包并入 engine/，示例配置不应再提该键"


def test_engine_config_reads_only_kb_config():
    """桥接层只认 KB 配置里的 subtitle 段；引擎自带 config.yaml 不参与运行。"""
    from core.engine_bridge import build_engine_config

    cfg = {"subtitle": {"formats": ["markdown"], "organize_by_uploader": False,
                        "log_level": "info"}}
    engine_cfg = build_engine_config(cfg, str(SKILL_ROOT / "tmp_engine_probe"))
    assert list(engine_cfg.output.formats) == ["markdown"]
    assert str(engine_cfg.logging.level).upper() == "INFO"

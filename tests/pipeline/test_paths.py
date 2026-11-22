"""0.7.0 命名规则与订阅下界的单元测试（不联网）。

覆盖：
- 标题清洗与 20 字截断（文件名可读性的核心）
- 四类产物的路径规则一致：全都带标题
- 老命名（升级前的文件）仍被认作「已存在」，不会被重下一遍
- 产物落在子目录（博主层 / 多P汇总层）时也能被探测到
- `--since` 含当天、`--after-bvid` 不含自己、两者并存取更严格的那个
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from core.paths import artifact_path, pattern_candidates, safe_title
from core.store import ArtifactProbe

BVID = "BV1xx411c7mD"
LONG_TITLE = "【硬核科普】为什么中国要搞自己的空间站？背后原因其实很简单"

NAMING = {
    "video": "{safe_title}_{bvid}.mp4",
    "audio_extracted": "{safe_title}_{bvid}.mp3",
    "audio_stream": "{safe_title}_{bvid}.{ext}",
    "transcript_raw": "{safe_title}_{bvid}_raw.md",
    "summary": "{safe_title}_{bvid}.md",
}


def make_config(root: Path) -> dict:
    dirs = {k: str(root / k) for k in ("downloads", "audio", "transcripts", "summaries")}
    for path in dirs.values():
        os.makedirs(path, exist_ok=True)
    db = str(root / "t.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS videos (
            bvid TEXT PRIMARY KEY, title TEXT, download_path TEXT, audio_path TEXT,
            transcript_path TEXT, summary_path TEXT, status TEXT DEFAULT 'pending',
            processing_type TEXT DEFAULT 'none', subtitle_source TEXT DEFAULT 'none',
            publish_time TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS processing_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, bvid TEXT
        );
        CREATE TABLE IF NOT EXISTS creators (
            uid TEXT PRIMARY KEY, name TEXT, last_crawled_at TEXT,
            update_frequency INTEGER, latest_publish_time TEXT, mode TEXT
        );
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
        "file_naming": dict(NAMING),
        "keep_video": True,
    }


# ==================== 标题清洗 ====================


def test_safe_title_truncates_to_20_chars():
    got = safe_title(LONG_TITLE)
    assert len(got) == 20, got
    assert got == LONG_TITLE[:20]


def test_safe_title_strips_illegal_filename_chars():
    assert safe_title('a/b\\c:d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_safe_title_handles_blank_and_whitespace():
    assert safe_title("") == ""
    assert safe_title(None) == ""
    assert safe_title("  多余   空格  ") == "多余 空格"


def test_safe_title_keeps_short_title_intact():
    assert safe_title("很短的标题") == "很短的标题"


# ==================== 四类产物路径 ====================


def test_all_artifacts_carry_truncated_title(tmp_path):
    """核心需求：任何产物的文件名都必须是「标题20字 + BV」，不能只有 BV 号。"""
    cfg = make_config(tmp_path)
    short = LONG_TITLE[:20]

    video = artifact_path(cfg, "video", BVID, LONG_TITLE, ext="mp4")
    audio = artifact_path(cfg, "audio", BVID, LONG_TITLE, ext="mp3")
    stream = artifact_path(cfg, "audio", BVID, LONG_TITLE, ext="m4a", template_key="audio_stream")
    transcript = artifact_path(cfg, "transcript", BVID, LONG_TITLE)
    summary = artifact_path(cfg, "summary", BVID, LONG_TITLE)

    for path, suffix in (
        (video, f"{short}_{BVID}.mp4"),
        (audio, f"{short}_{BVID}.mp3"),
        (stream, f"{short}_{BVID}.m4a"),
        (transcript, f"{short}_{BVID}_raw.md"),
        (summary, f"{short}_{BVID}.md"),
    ):
        assert os.path.basename(path) == suffix, path
        assert BVID in os.path.basename(path)


def test_artifact_path_degrades_to_bvid_when_title_missing(tmp_path):
    """拿不到标题时不能生成 `_BV1xx.mp4` 这种认不出来的残名。"""
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "video", BVID, "", ext="mp4")
    assert os.path.basename(path) == f"{BVID}.mp4"


def test_artifact_path_returns_empty_without_dir(tmp_path):
    cfg = make_config(tmp_path)
    cfg["summary_dir"] = ""
    assert artifact_path(cfg, "summary", BVID, "标题") == ""


def test_artifact_path_supports_creator_and_group_layers(tmp_path):
    """订阅产物分层：<根>/博主/多P汇总/文件；层次顺序固定，不能颠倒。"""
    cfg = make_config(tmp_path)
    group = f"{LONG_TITLE[:20]}_{BVID}"
    path = artifact_path(cfg, "video", BVID, LONG_TITLE, ext="mp4",
                         creator_name="某UP主", group=group)
    parts = Path(path).parts
    assert parts[-3:] == ("某UP主", group, f"{LONG_TITLE[:20]}_{BVID}.mp4"), parts


def test_creator_layer_is_on_by_default(tmp_path):
    """没写 file_layout 的旧配置也要分层：默认值与 DEFAULT_CONFIG 保持一致。"""
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "summary", BVID, "标题", creator_name="某UP主")
    assert "某UP主" in Path(path).parts


def test_creator_layer_can_be_turned_off(tmp_path):
    cfg = make_config(tmp_path)
    cfg["file_layout"] = {"organize_by_creator": False}
    path = artifact_path(cfg, "summary", BVID, "标题", creator_name="某UP主")
    assert "某UP主" not in Path(path).parts


def test_creator_name_is_sanitised_as_dirname(tmp_path):
    """博主名里的非法字符不能变成路径分隔符，否则产物会跑到意料之外的目录。"""
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "summary", BVID, "标题", creator_name="A/B:C")
    assert "A_B_C" in Path(path).parts


def test_artifact_path_creates_parent_directory(tmp_path):
    """产物要落到还不存在的「博主」层级里：不建目录，ffmpeg / open 会静默失败。"""
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "video", BVID, "标题", ext="mp4", creator_name="新UP主")
    assert path
    assert os.path.isdir(os.path.dirname(path)), "父目录必须已经建好"


def test_probe_finds_artifacts_in_creator_dirs(tmp_path):
    """分层后探测必须能找到，否则每次都会认为产物缺失、从头重跑。"""
    cfg = make_config(tmp_path)
    path = artifact_path(cfg, "summary", BVID, "标题", creator_name="某UP主")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text("x", encoding="utf-8")
    assert ArtifactProbe(cfg).probe("summary", BVID) == path


# ==================== 探测：兼容老命名 ====================


def test_probe_recognises_legacy_filenames(tmp_path):
    """升级前留下的 `BV_xxx_raw.md` / `BV_xxx.mp3` 必须仍被认作已存在。"""
    cfg = make_config(tmp_path)
    legacy_tx = Path(cfg["transcript_dir"]) / f"{BVID}_raw.md"
    legacy_audio = Path(cfg["audio_dir"]) / f"{BVID}.mp3"
    legacy_tx.write_text("old", encoding="utf-8")
    legacy_audio.write_text("old", encoding="utf-8")

    probe = ArtifactProbe(cfg)
    assert probe.probe("transcript", BVID) == str(legacy_tx)
    assert probe.probe("audio", BVID) == str(legacy_audio)


def test_probe_finds_new_names(tmp_path):
    cfg = make_config(tmp_path)
    name = f"{LONG_TITLE[:20]}_{BVID}_raw.md"
    target = Path(cfg["transcript_dir"]) / name
    target.write_text("new", encoding="utf-8")
    assert ArtifactProbe(cfg).probe("transcript", BVID) == str(target)


def test_probe_scans_subdirectories(tmp_path):
    """产物落在博主子目录 / 多P汇总文件夹里，探测必须能下钻找到。"""
    cfg = make_config(tmp_path)
    sub = Path(cfg["transcript_dir"]) / "某UP主" / f"某视频_{BVID}"
    sub.mkdir(parents=True)
    target = sub / f"{LONG_TITLE[:20]}_{BVID}_raw.md"
    target.write_text("x", encoding="utf-8")
    assert ArtifactProbe(cfg).probe("transcript", BVID) == str(target)


def test_probe_ignores_hidden_temp_dirs(tmp_path):
    """引擎临时目录里的同名副本不能被当成已归档产物，否则会跳过真正要做的转写。"""
    cfg = make_config(tmp_path)
    hidden = Path(cfg["transcript_dir"]) / f".engine_{BVID}_abc"
    hidden.mkdir()
    (hidden / f"{BVID}_raw.md").write_text("tmp", encoding="utf-8")
    assert ArtifactProbe(cfg).probe("transcript", BVID) is None


def test_pattern_candidates_include_legacy(tmp_path):
    cfg = make_config(tmp_path)
    patterns = pattern_candidates(cfg, "transcript", BVID)
    assert f"*_{BVID}_raw.md" in patterns
    assert f"{BVID}_raw.md" in patterns


# ==================== 订阅下界 ====================


def _kb(tmp_path):
    """只为了用 _resolve_lower_bound / _publish_time_of 的最小实例。"""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import bilibili_knowledge_base as mod

    cfg = make_config(tmp_path)
    cfg.update({"llm_api_key": "", "use_external_llm": False, "data_root": str(tmp_path)})
    return mod.BilibiliKnowledgeBase.__new__(mod.BilibiliKnowledgeBase), cfg, mod


def _bind(kb, cfg):
    kb.config = cfg
    kb._title_cache = {}
    return kb


def test_lower_bound_none_by_default(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    assert kb._resolve_lower_bound() == (None, True)


def test_since_is_inclusive_of_whole_day(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    bound, inclusive = kb._resolve_lower_bound(since="2026-11-01")
    assert bound == datetime(2026, 11, 1, 0, 0)
    assert inclusive is True


def test_since_accepts_iso_datetime(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    bound, inclusive = kb._resolve_lower_bound(since="2026-11-01T08:30")
    assert bound == datetime(2026, 11, 1, 8, 30)
    assert inclusive is True


def test_bad_since_raises_instead_of_silently_ignoring(tmp_path):
    """静默忽略会让「没发现新视频」变成一次假的成功。"""
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    with pytest.raises(ValueError, match="--since"):
        kb._resolve_lower_bound(since="2026/11/01")


def test_after_bvid_is_exclusive_and_reads_db(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid, title, publish_time) VALUES (?,?,?)",
                 (BVID, "锚点", "2026-11-05T10:00:00"))
    conn.commit()
    conn.close()

    bound, inclusive = kb._resolve_lower_bound(after_bvid=BVID)
    assert bound == datetime(2026, 11, 5, 10, 0)
    assert inclusive is False


def test_after_bvid_unknown_raises(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    kb.get_video_info = lambda _b: None
    with pytest.raises(ValueError, match="--after-bvid"):
        kb._resolve_lower_bound(after_bvid="BV1nope000000")


def test_both_bounds_take_the_stricter_one(tmp_path):
    kb, cfg, _ = _kb(tmp_path)
    _bind(kb, cfg)
    conn = sqlite3.connect(cfg["database_path"])
    conn.execute("INSERT INTO videos (bvid, title, publish_time) VALUES (?,?,?)",
                 (BVID, "锚点", "2026-11-05T10:00:00"))
    conn.commit()
    conn.close()

    # since 更晚 → 用 since
    bound, inclusive = kb._resolve_lower_bound(since="2026-11-08", after_bvid=BVID)
    assert (bound, inclusive) == (datetime(2026, 11, 8, 0, 0), True)

    # after_bvid 更晚 → 用 after_bvid（且仍然不含自己）
    bound, inclusive = kb._resolve_lower_bound(since="2026-11-01", after_bvid=BVID)
    assert (bound, inclusive) == (datetime(2026, 11, 5, 10, 0), False)

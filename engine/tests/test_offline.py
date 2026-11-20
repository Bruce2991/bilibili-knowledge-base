"""离线单元测试（不联网、不需要 Cookie）。

覆盖：
  - Cookie 三种格式解析 + 文件变更后缓存失效
  - 字幕格式化（SRT / Markdown / TXT）+ 文件名清理
  - 三层校验（异常 / 时长 / 关键词）
  - 临时目录 -> 最终目录原子保存 + 【needs_review 标记真正落盘】
  - 配置加载：相对路径按配置文件目录解析 / 环境变量覆盖 / 非法配置报错
  - SQLite 处理记录（增删查改统计）
  - 批量：入参去重 / 跳过已成功 / force 重跑

运行方式：
    pytest tests/ -v
    python tests/test_offline.py        # 无 pytest 时也可直接跑
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

# 未 pip install 时也能跑
SKILL_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = SKILL_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from bilibili_processor import (
    BatchProcessor,
    ProcessedStore,
    load_config,
)
from bilibili_processor.batch import run_batch_sync
from bilibili_processor.cookie import clear_cookie_cache, load_cookie
from bilibili_processor.exceptions import ConfigError, CookieError
from bilibili_processor.formatters import (
    safe_filename,
    to_markdown,
    to_plain_text,
    to_srt,
)
from bilibili_processor.models import (
    SubtitleItem,
    SubtitleTrack,
    VideoInfo,
)
from bilibili_processor.subtitle import (
    _parse_bvid,
    check_duration,
    check_keywords,
    detect_anomalies,
    promote_temp_to_final,
    save_subtitle_to_temp,
    validate_subtitle,
)

# ============ 测试夹具 ============


def make_items(n: int = 30, *, content: str = "这是第{i}条测试字幕内容") -> list[SubtitleItem]:
    return [SubtitleItem(from_=i, to=i + 1, content=content.format(i=i)) for i in range(n)]


def make_video(duration: int = 30, *, title: str = "测试视频标题", desc: str = "") -> VideoInfo:
    return VideoInfo(
        bvid="BV1xx411c7mD",
        title=title,
        author="测试UP主",
        mid=12345,
        duration=duration,
        pubdate=1735689600,
        cid=999,
        desc=desc,
        tag="测试,字幕",
        tname="知识",
    )


MINIMAL_CFG = """
cookie_file: null
output:
  save_dir: ./subs
  formats: [srt, markdown, txt]
storage:
  processed_db: ./data/processed.db
"""


def write_config(dir_path: Path, text: str = MINIMAL_CFG, name: str = "config.yaml") -> Path:
    dir_path.mkdir(parents=True, exist_ok=True)
    cfg = dir_path / name
    cfg.write_text(text, encoding="utf-8")
    return cfg


# ============ Cookie ============


def test_cookie_plain_text(tmp_path: Path) -> None:
    f = tmp_path / "c.txt"
    f.write_text("SESSDATA=abc123; bili_jct=xyz", encoding="utf-8")
    assert load_cookie(str(f)) == "SESSDATA=abc123; bili_jct=xyz"


def test_cookie_json_array(tmp_path: Path) -> None:
    f = tmp_path / "c.json"
    f.write_text(
        json.dumps([{"name": "SESSDATA", "value": "v1"}, {"name": "bili_jct", "value": "v2"}]),
        encoding="utf-8",
    )
    out = load_cookie(str(f))
    assert "SESSDATA=v1" in out and "bili_jct=v2" in out


def test_cookie_netscape(tmp_path: Path) -> None:
    f = tmp_path / "cookies.txt"
    f.write_text(
        "# Netscape HTTP Cookie File\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1900000000\tSESSDATA\tsess_v\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1900000000\tbili_jct\tjct_v\n",
        encoding="utf-8",
    )
    out = load_cookie(str(f))
    assert out == "SESSDATA=sess_v; bili_jct=jct_v"


def test_cookie_empty_raises(tmp_path: Path) -> None:
    f = tmp_path / "empty.txt"
    f.write_text("   \n", encoding="utf-8")
    with pytest.raises(CookieError):
        load_cookie(str(f))


def test_cookie_none_returns_empty() -> None:
    assert load_cookie(None) == ""


def test_cookie_cache_invalidated_on_change(tmp_path: Path) -> None:
    """回归：长驻进程内重新导出 Cookie 后必须读到新值（旧版 lru_cache 会读旧值）。"""
    f = tmp_path / "c.txt"
    f.write_text("SESSDATA=old; x=1", encoding="utf-8")
    assert "old" in load_cookie(str(f))

    f.write_text("SESSDATA=new_and_longer; x=1", encoding="utf-8")
    assert "new_and_longer" in load_cookie(str(f))

    clear_cookie_cache()


# ============ 格式化 ============


def test_to_srt_format() -> None:
    items = make_items(2)
    srt = to_srt(items)
    assert srt.startswith("1\n00:00:00,000 --> 00:00:01,000\n")
    assert "\n\n2\n" in srt


def test_to_markdown_needs_review_marker() -> None:
    """回归：needs_review=True 时必须出现「需要人工确认」标记。"""
    v = make_video()
    assert "需要人工确认" not in to_markdown(make_items(3), v, "AI")
    assert "需要人工确认" in to_markdown(make_items(3), v, "AI", needs_review=True)


def test_to_plain_text_one_line_per_item() -> None:
    assert len(to_plain_text(make_items(5)).splitlines()) == 5


def test_safe_filename() -> None:
    assert safe_filename('a/b:c*d?e"f<g>h|i') == "a_b_c_d_e_f_g_h_i"
    assert safe_filename("///") == "untitled"
    assert safe_filename("x" * 100, max_len=20).endswith("...")
    assert safe_filename("中文标题 带空格") == "中文标题 带空格"


# ============ 三层校验 ============


def test_detect_anomalies_ok(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    assert detect_anomalies(make_items(30), cfg).ok


def test_detect_anomalies_too_few(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    r = detect_anomalies(make_items(3), cfg)
    assert not r.ok and "条数过少" in r.summary


def test_detect_anomalies_repeat_and_empty(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    assert not detect_anomalies([], cfg).ok
    same = [SubtitleItem(from_=i, to=i + 1, content="重复") for i in range(30)]
    assert "重复内容过多" in detect_anomalies(same, cfg).summary


def test_check_duration(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    items = make_items(30)  # 结束于 30s
    assert check_duration(items, 30, cfg).ok
    assert check_duration(items, 300, cfg).ok is False
    assert check_duration(items, 3, cfg).ok  # 视频过短，跳过
    short_video = make_video(duration=1000)
    assert check_duration([], short_video.duration, cfg).ok is False


def test_check_keywords_low_match_warns(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    v = make_video(title="量子计算与密码学")
    items = [SubtitleItem(from_=i, to=i + 1, content="完全无关的英文内容 abcdef") for i in range(30)]
    r = check_keywords(items, v, cfg)
    assert r.score is not None and r.score < cfg.validation.keyword_threshold
    assert r.warning


def test_validate_subtitle_requires_review(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    v = make_video(title="量子计算与密码学", duration=30)
    items = [SubtitleItem(from_=i, to=i + 1, content=f"完全无关内容 xyz {i}") for i in range(30)]
    res = validate_subtitle(items, v, cfg)
    assert res.passed is True           # 异常检测通过 -> 保存
    assert res.requires_review is True  # 但关键词低 -> 需人工确认


def test_validate_subtitle_blocks_on_anomaly(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    res = validate_subtitle(make_items(2), make_video(duration=30), cfg)
    assert res.passed is False


# ============ 原子保存 ============


def test_temp_to_final_atomic_and_review_marker(tmp_path: Path) -> None:
    """回归：needs_review 必须真正写进 Markdown 文件，且临时目录被清理。"""
    cfg = load_config(str(write_config(tmp_path)))
    cfg.output.save_dir = str(tmp_path / "subs")
    v = make_video()

    temp_files = save_subtitle_to_temp(make_items(30), v, "AI", cfg, attempt=1, needs_review=True)
    assert set(temp_files.keys()) == {"srt", "markdown", "txt"}
    for p in temp_files.values():
        assert Path(p).exists()
        assert ".tmp" in p

    md_text = Path(temp_files["markdown"]).read_text(encoding="utf-8-sig")
    assert "需要人工确认" in md_text

    final = promote_temp_to_final(temp_files, v, cfg)
    assert set(final.keys()) == {"srt", "markdown", "txt"}
    expected_dir = Path(cfg.output.save_dir).resolve() / safe_filename(v.author)
    for p in final.values():
        assert Path(p).exists()
        assert expected_dir == Path(p).parent
    assert not (Path(cfg.output.save_dir) / ".tmp").exists()  # 空临时目录已清理


def test_save_without_review_has_no_marker(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    cfg.output.save_dir = str(tmp_path / "subs")
    files = save_subtitle_to_temp(make_items(30), make_video(), "AI", cfg, attempt=1, needs_review=False)
    assert "需要人工确认" not in Path(files["markdown"]).read_text(encoding="utf-8-sig")


# ============ 配置加载 ============


def test_config_relative_paths_resolve_against_config_dir(tmp_path: Path, monkeypatch) -> None:
    """回归：无论从哪个 cwd 调用，相对路径都相对配置文件目录解析。"""
    cfg_dir = tmp_path / "skill"
    cfg_file = write_config(cfg_dir)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    cfg = load_config(str(cfg_file))
    assert Path(cfg.output.save_dir) == (cfg_dir / "subs").resolve()
    assert Path(cfg.storage.processed_db) == (cfg_dir / "data" / "processed.db").resolve()


def test_config_env_override(tmp_path: Path, monkeypatch) -> None:
    cfg_file = write_config(tmp_path)
    monkeypatch.setenv("BILIBILI_PROCESSOR_OUTPUT_DIR", str(tmp_path / "env_out"))
    monkeypatch.setenv("BILIBILI_PROCESSOR_DB_PATH", str(tmp_path / "env_db.db"))
    monkeypatch.setenv("BILIBILI_PROCESSOR_COOKIE_FILE", str(tmp_path / "cook.txt"))

    cfg = load_config(str(cfg_file))
    assert Path(cfg.output.save_dir) == (tmp_path / "env_out").resolve()
    assert Path(cfg.storage.processed_db) == (tmp_path / "env_db.db").resolve()
    assert Path(cfg.cookie_file) == (tmp_path / "cook.txt").resolve()


def test_config_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(str(tmp_path / "nope.yaml"))


def test_config_rejects_too_many_formats(tmp_path: Path) -> None:
    cfg_file = write_config(
        tmp_path,
        "output:\n  save_dir: ./o\n  formats: [srt, markdown, txt, json]\n",
    )
    with pytest.raises(ConfigError):
        load_config(str(cfg_file))


def test_config_dir_recorded(tmp_path: Path) -> None:
    cfg = load_config(str(write_config(tmp_path)))
    assert Path(cfg.config_dir) == tmp_path.resolve()


# ============ 存储 ============


def test_processed_store_crud(tmp_path: Path) -> None:
    store = ProcessedStore(tmp_path / "p.db")
    assert store.get("BV1") is None

    store.upsert(bvid="BV1", status="success", title="t1", mid=1, retry_count=2)
    assert store.get("BV1")["status"] == "success"
    assert store.get("BV1")["retry_count"] == 2

    store.upsert(bvid="BV1", status="needs_review", title="t1b", mid=1)
    assert store.get("BV1")["status"] == "needs_review"

    store.upsert(bvid="BV2", status="failed", title="t2", error="boom")
    assert store.stats() == {"needs_review": 1, "failed": 1}
    assert len(store.list_records(status="failed")) == 1
    assert len(store.list_records(limit=1)) == 1
    assert store.reset("BV2") is True
    assert store.reset("BV2") is False


# ============ 批量 ============


def test_parse_bvid() -> None:
    assert _parse_bvid("BV1xx411c7mD") == "BV1xx411c7mD"
    assert _parse_bvid("https://www.bilibili.com/video/BV1xx411c7mD?p=1") == "BV1xx411c7mD"
    # 回归：大小写敏感，不能把 `bvid=` / `no-bvid-here` 里的片段当 BV 号
    assert _parse_bvid("no-bvid-here") is None
    assert _parse_bvid("https://www.bilibili.com/video/av123?bvid=BV1xx411c7mD") == "BV1xx411c7mD"
    assert _parse_bvid("BV123") is None
    assert BatchProcessor._parse_bvid("BV1xx411c7mD") == "BV1xx411c7mD"
    assert BatchProcessor._parse_bvid("bvid") is None


def _fake_process_video_factory(calls: list[str]):
    async def _fake(bvid_or_url, config, *, on_progress=None, processed_store=None):
        calls.append(bvid_or_url)
        if processed_store:
            processed_store.upsert(bvid=bvid_or_url, status="success", title=f"T-{bvid_or_url}")
        from bilibili_processor.models import ProcessResult

        return ProcessResult(success=True, bvid=bvid_or_url, title=f"T-{bvid_or_url}", attempts=1,
                             files={"srt": "x.srt"}, requires_review=False)

    return _fake


def test_batch_dedupe_and_skip(tmp_path: Path, monkeypatch) -> None:
    import bilibili_processor.batch as batch_mod

    calls: list[str] = []
    monkeypatch.setattr(batch_mod, "process_video", _fake_process_video_factory(calls))

    cfg_file = write_config(tmp_path)
    cfg = load_config(str(cfg_file))
    cfg.batch.process_interval_sec = 0

    # 先手动标记 BV2 已成功 -> 应被跳过
    store = ProcessedStore(cfg.storage.processed_db)
    store.upsert(bvid="BV0000000002", status="success", title="done")

    summary = run_batch_sync(["BV0000000001", "BV0000000001", "BV0000000002"], cfg)
    assert summary.total == 1          # 去重后 2 个，再跳过 1 个已成功
    assert summary.success == 1
    assert summary.skipped == 1
    assert calls == ["BV0000000001"]

    # force=True 时已成功的也重跑
    calls.clear()
    summary2 = run_batch_sync(["BV0000000002"], cfg, force=True)
    assert summary2.total == 1 and summary2.skipped == 0
    assert calls == ["BV0000000002"]


def test_batch_needs_review_stats(tmp_path: Path, monkeypatch) -> None:
    import bilibili_processor.batch as batch_mod
    from bilibili_processor.models import ProcessResult

    async def fake(bvid_or_url, config, *, on_progress=None, processed_store=None):
        return ProcessResult(success=True, bvid=bvid_or_url, title="t", attempts=2, requires_review=True)

    monkeypatch.setattr(batch_mod, "process_video", fake)
    cfg = load_config(str(write_config(tmp_path)))
    cfg.batch.process_interval_sec = 0

    summary = run_batch_sync(["BV0000000009"], cfg)
    assert summary.needs_review == 1   # 回归：旧版恒为 0
    assert summary.retried == 1        # 回归：旧版恒为 0


def test_batch_progress_completed_increments(tmp_path: Path, monkeypatch) -> None:
    """回归：worker_start 的 completed 不再恒为 0。"""
    import bilibili_processor.batch as batch_mod

    monkeypatch.setattr(batch_mod, "process_video", _fake_process_video_factory([]))
    cfg = load_config(str(write_config(tmp_path)))
    cfg.batch.process_interval_sec = 0
    cfg.batch.max_concurrent = 1

    seen: list[int] = []

    async def run() -> None:
        store = ProcessedStore(cfg.storage.processed_db)
        async with BatchProcessor(cfg, store, on_progress=lambda e: seen.append(e["completed"])
                                  if e.get("event") == "worker_start" else None) as b:
            b.enqueue_many(["BV0000000011", "BV0000000012"])
            await b.run()

    asyncio.run(run())
    assert seen == [0, 1]


def test_truncated_retry_track_subtitle_type() -> None:
    assert SubtitleTrack(lan="ai-zh", url="u").is_ai
    assert SubtitleTrack(lan="zh-Hans", url="u").is_native


# ============ 端到端（模拟 B 站 API，不联网）============


class _FakeAPI:
    """模拟 BilibiliAPI：按调用次数依次返回不同字幕（用于验证重试与落库）。

    两种返回模式：
      - responses：单轨道按下载调用次数依次返回（验证整体重试）
      - track_payloads：{url: payload} 按轨道 URL 返回（验证轮内轨道轮换）
    可用 tracks 自定义轨道列表、video_duration / video_title 自定义视频信息。
    """

    def __init__(self, _http, _cookie="", *, responses=None, tracks=None,
                 track_payloads=None, video_duration: int = 30,
                 video_title: str = "量子计算入门"):
        self._responses = list(responses or [])
        self._track_payloads = dict(track_payloads or {})
        self._tracks = tracks
        self._video_duration = video_duration
        self._video_title = video_title
        self.calls = 0
        self.track_list_calls = 0
        _FakeAPI.last = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def validate_cookie(self):
        from bilibili_processor.models import CookieInfo

        return CookieInfo(valid=True, uname="tester", uid=1)

    async def get_video_info(self, bvid: str) -> VideoInfo:
        return make_video(duration=self._video_duration, title=self._video_title)

    async def get_subtitle_tracks(self, bvid: str, cid: int, aid: int = 0):
        self.track_list_calls += 1
        if self._tracks is not None:
            return self._tracks
        return [SubtitleTrack(id="1", lan="zh-Hans", lan_doc="中文（简体）",
                              url="https://example.invalid/sub.json")]

    async def download_subtitle(self, url: str):
        self.calls += 1
        if url in self._track_payloads:
            payload = self._track_payloads[url]
        elif self._responses:
            payload = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        else:
            from bilibili_processor.exceptions import APIError

            raise APIError(f"fake api: unexpected url {url}")
        return [{"from": i.from_, "to": i.to, "content": i.content} for i in payload]


def test_process_video_end_to_end_mocked(tmp_path: Path, monkeypatch) -> None:
    import bilibili_processor.subtitle as sub

    good = [SubtitleItem(from_=i, to=i + 1, content=f"量子计算第{i}段内容") for i in range(30)]
    monkeypatch.setattr(sub, "BilibiliAPI", lambda *a, **k: _FakeAPI(*a, **k, responses=[good]))

    cfg = load_config(str(write_config(tmp_path)))
    cfg.retry.base_delay_sec = 0.01
    cfg.retry.max_delay_sec = 0.01
    store = ProcessedStore(cfg.storage.processed_db)

    result = sub.process_video_sync("https://www.bilibili.com/video/BV1xx411c7mD", cfg, processed_store=store)

    assert result.success is True
    assert result.attempts == 1                      # 回归：旧版恒为 max_attempts
    assert result.requires_review is False
    assert set(result.files) == {"srt", "markdown", "txt"}
    assert all(Path(p).exists() for p in result.files.values())
    assert store.get("BV1xx411c7mD")["status"] == "success"
    assert store.get("BV1xx411c7mD")["retry_count"] == 0


def test_process_video_retries_then_succeeds(tmp_path: Path, monkeypatch) -> None:
    """首次异常（字幕条数过少）-> 重试 -> 第二次成功；验证 attempts/retry_count。"""
    import bilibili_processor.subtitle as sub

    bad = [SubtitleItem(from_=0, to=1, content="只有一条")]
    good = [SubtitleItem(from_=i, to=i + 1, content=f"量子计算第{i}段内容") for i in range(30)]
    monkeypatch.setattr(sub, "BilibiliAPI", lambda *a, **k: _FakeAPI(*a, **k, responses=[bad, good]))

    cfg = load_config(str(write_config(tmp_path)))
    cfg.retry.base_delay_sec = 0.01
    cfg.retry.max_delay_sec = 0.01
    store = ProcessedStore(cfg.storage.processed_db)

    result = sub.process_video_sync("BV1xx411c7mD", cfg, processed_store=store)

    assert result.success is True
    assert result.attempts == 2                      # 回归：旧版恒为 max_attempts(5)
    assert store.get("BV1xx411c7mD")["retry_count"] == 1  # 回归：旧版恒为 0
    assert not (Path(cfg.output.save_dir) / ".tmp").exists()  # 临时目录已清理


def test_track_rotation_picks_good_track_in_one_round(tmp_path: Path, monkeypatch) -> None:
    """首选 AI 中文串轨（覆盖率不足）→ 同一轮内换到 AI 英文正常轨道，不整体重试。"""
    import bilibili_processor.subtitle as sub

    zh_url = "https://example.invalid/ai-zh.json"
    en_url = "https://example.invalid/ai-en.json"
    # 串轨字幕：只覆盖到 30s
    bad = [SubtitleItem(from_=i, to=i + 1, content=f"其他视频字幕内容{i}") for i in range(30)]
    # 正常英文字幕：覆盖到 598s
    good = [
        SubtitleItem(from_=i * 20, to=i * 20 + 18, content=f"quantum computing part {i}")
        for i in range(30)
    ]
    tracks = [
        SubtitleTrack(id="1", lan="ai-zh", lan_doc="AI 中字", url=zh_url),
        SubtitleTrack(id="2", lan="ai-en", lan_doc="AI 英字", url=en_url),
    ]
    monkeypatch.setattr(
        sub, "BilibiliAPI",
        lambda *a, **k: _FakeAPI(
            *a, **k, tracks=tracks,
            track_payloads={zh_url: bad, en_url: good},
            video_duration=600,
        ),
    )

    cfg = load_config(str(write_config(tmp_path)))
    result = sub.process_video_sync("BV1xx411c7mD", cfg)

    assert result.success is True
    assert result.attempts == 1                      # 轮内换轨道，未触发整体重试
    assert result.subtitle_type == "AI"
    assert _FakeAPI.last.track_list_calls == 1
    assert _FakeAPI.last.calls == 2                  # 依次下载了两个轨道


def test_duration_gate_blocks_when_missing_duration(tmp_path: Path, monkeypatch) -> None:
    """视频时长为 0 → 前置闸门直接终止，不下载任何字幕。"""
    import bilibili_processor.subtitle as sub

    monkeypatch.setattr(
        sub, "BilibiliAPI",
        lambda *a, **k: _FakeAPI(*a, **k, video_duration=0),
    )
    cfg = load_config(str(write_config(tmp_path)))
    result = sub.process_video_sync("BV1xx411c7mD", cfg)

    assert result.success is False
    assert result.attempts == 0
    assert "时长" in result.error
    assert _FakeAPI.last.calls == 0


def test_ratio_duration_checks_upper_and_coverage(tmp_path: Path) -> None:
    """回归：比例上界抓「短视频串长字幕」，覆盖率下界抓「字幕只覆盖一截」。"""
    cfg = load_config(str(write_config(tmp_path)))

    # 字幕走到 100s、视频只有 60s：上界 = max(12, 60*15%=9) = 12，100 > 72 → too_long
    overflow = [SubtitleItem(from_=i, to=i + 1, content=f"串轨字幕内容{i}") for i in range(100)]
    r1 = check_duration(overflow, 60, cfg)
    assert r1.ok is False and r1.reason == "too_long"

    # 300s 视频字幕只到 60s（覆盖 20% < 22%）→ too_short
    half = [SubtitleItem(from_=i, to=i + 1, content=f"字幕内容{i}") for i in range(60)]
    r2 = check_duration(half, 300, cfg)
    assert r2.ok is False and r2.reason == "too_short"


def test_api_no_cache_headers_and_track_id() -> None:
    """请求须显式禁缓存；SubtitleTrack 支持轨道 id。"""
    from bilibili_processor.api import DEFAULT_HEADERS

    assert DEFAULT_HEADERS["Cache-Control"] == "no-cache"
    assert DEFAULT_HEADERS["Pragma"] == "no-cache"

    t = SubtitleTrack(id="99", lan="ai-zh", lan_doc="AI 中字", url="u")
    assert t.id == "99"


# ============ 依赖自举（bootstrap）============


def load_bootstrap():
    """按路径加载 scripts/bootstrap.py（它不在包里，不能直接 import）。"""
    import importlib.util

    path = SKILL_DIR / "scripts" / "bootstrap.py"
    spec = importlib.util.spec_from_file_location("bcp_bootstrap", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bootstrap_module_probe_ok() -> None:
    """当前环境应能通过自举探测（不联网）。"""
    bs = load_bootstrap()
    diag = bs.self_diagnose(bs.REQ_FILE)
    assert diag["status"] == "ready", diag
    assert diag["missing"] == [] and diag["conflicts"] == []


def test_bootstrap_req_file_ascii_only() -> None:
    """回归：requirements.txt 必须为 ASCII（否则 pip 在 GBK 环境下会 UnicodeDecodeError）。"""
    data = (SKILL_DIR / "requirements.txt").read_bytes()
    try:
        data.decode("ascii")
    except UnicodeDecodeError as e:  # pragma: no cover
        raise AssertionError(f"requirements.txt 含非 ASCII 字符: {e}") from e
    assert b"httpx" in data and b"pydantic" in data


def test_bootstrap_ps1_files_have_bom() -> None:
    """回归：PowerShell 5.1 按 ANSI 读脚本，含中文的 .ps1 必须带 UTF-8 BOM。"""
    for name in ("run.ps1", "setup.ps1"):
        p = SKILL_DIR / "scripts" / name
        raw = p.read_bytes()
        assert raw[:3] == b"\xef\xbb\xbf", f"{name} 缺少 UTF-8 BOM"


def test_bootstrap_cmd_is_crlf_and_ascii() -> None:
    """.cmd 必须 CRLF 且纯 ASCII（cmd.exe 按 OEM 代码页读取）。"""
    raw = (SKILL_DIR / "scripts" / "run.cmd").read_bytes()
    assert b"\r\n" in raw
    raw.decode("ascii")  # 不为 ASCII 会抛异常


def test_bootstrap_sh_has_no_bom() -> None:
    """.sh 不能带 BOM（bash 会把 BOM 当成命令）。"""
    for name in ("run.sh", "setup.sh"):
        raw = (SKILL_DIR / "scripts" / name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} 不应带 BOM"


def test_envcheck_venv_path_inside_skill_and_excluded() -> None:
    """venv 路径位于 skill 内；但系统候选列表必须排除它（新策略：直接用系统 Python）。"""
    from bilibili_processor import _envcheck as ec

    vpy = ec.venv_python()
    assert ec.skill_dir() in vpy.parents
    assert ec.system_candidates(), "系统候选解释器列表不应为空"
    venv_key = os.path.normcase(os.path.abspath(str(vpy)))
    for c in ec.system_candidates():
        assert os.path.normcase(os.path.abspath(c)) != venv_key, "候选中不应包含 skill venv"


# ---------- _envcheck：requirements 解析 / 版本比较 / 诊断 ----------


def test_envcheck_parse_requirements() -> None:
    """解析 requirements.txt：7 个运行依赖；pyyaml 的 import 名为 yaml。"""
    from bilibili_processor import _envcheck as ec

    reqs = ec.parse_requirements(SKILL_DIR / "requirements.txt")
    dists = {r["dist"].lower() for r in reqs}
    assert {"httpx", "pydantic", "tenacity", "loguru", "pyyaml", "rich", "click"} <= dists
    pyyaml = next(r for r in reqs if r["dist"].lower() == "pyyaml")
    assert pyyaml["imp"] == "yaml"
    assert pyyaml["op"] == ">=" and pyyaml["spec"] == "6.0"


def test_envcheck_satisfies_version_rules() -> None:
    """版本比较覆盖 >= / == / ~= / 预发布排序。"""
    from bilibili_processor import _envcheck as ec

    assert ec.satisfies("0.27.2", ">=", "0.27")
    assert not ec.satisfies("0.26", ">=", "0.27")
    assert ec.satisfies("2.0.1", "==", "2.0.1")
    assert not ec.satisfies("2.0.2", "==", "2.0.1")
    # ~=2.1 => >=2.1,<3
    assert ec.satisfies("2.9", "~=", "2.1")
    assert not ec.satisfies("3.0", "~=", "2.1")
    # 预发布（a/rc）排在正式版之前
    assert not ec.satisfies("2.0a1", ">=", "2.0")
    assert ec.satisfies("2.0", ">=", "2.0a1")


def test_envcheck_self_diagnose_ready() -> None:
    """当前（已装齐依赖的）解释器应诊断为 ready。"""
    from bilibili_processor import _envcheck as ec

    diag = ec.self_diagnose(SKILL_DIR / "requirements.txt")
    assert diag["status"] == "ready", diag
    assert diag["python"]["ok"]


def test_envcheck_diagnose_missing_and_conflict(tmp_path) -> None:
    """构造临时 requirements：假包 -> missing；超高版本要求 -> conflict。"""
    from bilibili_processor import _envcheck as ec

    missing_req = tmp_path / "req_missing.txt"
    missing_req.write_text("some_definitely_missing_pkg_xyz>=1.0\n", encoding="utf-8")
    d_missing = ec.self_diagnose(missing_req)
    assert d_missing["status"] == "missing_deps"
    assert "some_definitely_missing_pkg_xyz" in d_missing["missing"]

    conflict_req = tmp_path / "req_conflict.txt"
    conflict_req.write_text("pydantic>=999.0\n", encoding="utf-8")
    d_conflict = ec.self_diagnose(conflict_req)
    assert d_conflict["status"] == "dependency_conflict"
    c = d_conflict["conflicts"][0]
    assert c["package"] == "pydantic" and c["required"] == ">=999.0"


def test_bootstrap_default_detect_only_needs_user(monkeypatch) -> None:
    """新策略核心：无 ready 解释器时默认只诊断、不安装，退出码 10 且给出 options。"""
    bs = load_bootstrap()
    fake_diag = {
        "status": "missing_deps",
        "python": {"version": "3.14.7", "ok": True},
        "missing": ["httpx"],
        "conflicts": [],
    }
    monkeypatch.setattr(bs, "find_ready_interpreter", lambda _req: None)
    monkeypatch.setattr(bs, "best_effort_diagnosis", lambda _req: dict(fake_diag))

    import io
    import contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = bs.resolve(
            print_python=True,
            as_json=True,
            install_system=False,
            install_venv=False,
            quiet=True,
            force=False,
        )
    assert rc == bs.EXIT_NEED_USER == 10
    out = json.loads(buf.getvalue())
    assert out["status"] == "missing_deps"
    opt_ids = {o["id"] for o in out["options"]}
    assert {"install_system", "install_venv", "install_python"} <= opt_ids


def test_bootstrap_ready_json_contract(monkeypatch) -> None:
    """ready 时 --json 输出 status=ready + interpreter，退出码 0。"""
    bs = load_bootstrap()
    monkeypatch.setattr(bs, "find_ready_interpreter", lambda _req: r"C:\Python314\python.exe")

    import io
    import contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = bs.resolve(
            print_python=True,
            as_json=True,
            install_system=False,
            install_venv=False,
            quiet=True,
            force=False,
        )
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out["status"] == "ready" and out["interpreter"] == r"C:\Python314\python.exe"


# ============ 无 pytest 时的简易运行器 ============


def _run_standalone() -> int:
    import inspect
    import traceback

    tests = [
        (name, fn) for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    passed, failed = 0, 0
    for name, fn in tests:
        needs_tmp = "tmp_path" in inspect.signature(fn).parameters
        needs_monkey = "monkeypatch" in inspect.signature(fn).parameters
        try:
            if needs_tmp and needs_monkey:
                from _pytest.monkeypatch import MonkeyPatch

                mp = MonkeyPatch()
                try:
                    fn(Path(tempfile.mkdtemp()), mp)
                finally:
                    mp.undo()
            elif needs_tmp:
                fn(Path(tempfile.mkdtemp()))
            elif needs_monkey:
                from _pytest.monkeypatch import MonkeyPatch

                mp = MonkeyPatch()
                try:
                    fn(mp)
                finally:
                    mp.undo()
            else:
                fn()
            print(f"PASS  {name}")
            passed += 1
        except Exception:
            print(f"FAIL  {name}")
            traceback.print_exc()
            failed += 1
    print(f"\n== {passed} passed, {failed} failed, {passed + failed} total ==")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())

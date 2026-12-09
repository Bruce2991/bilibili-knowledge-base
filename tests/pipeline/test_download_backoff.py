"""下载退避策略的离线回归测试（不联网）。

背景：2026-12-09 真实验收跑出 `M3 只下视频` / `F1 全流程` 失败，日志是视频流 HTTP 403。
定位结果是 B 站瞬时限流，而不是代码 bug——但暴露了真问题：限流时的退避只有 2s/4s/6s，
三次重试全撞在同一个限流窗口内，而 B 站限流通常要 30 秒以上才恢复。

这里用桩响应把「限流走长退避、非限流走短退避」钉死，避免以后被改回去。
"""

from __future__ import annotations

import sys
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))
sys.path.insert(0, str(SKILL_ROOT))

import bilibili_knowledge_base as bkb  # noqa: E402


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"payload"):
        self.status_code = status
        self.headers = {"content-length": str(len(body))}
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size: int = 8192):
        yield self._body

    def close(self):
        self.closed = True


def make_kb():
    """不建库、不读配置：`_download_file` 只用到实例方法，不碰 self.config。"""
    return bkb.BilibiliKnowledgeBase.__new__(bkb.BilibiliKnowledgeBase)


def test_rate_limit_uses_long_backoff_then_succeeds(tmp_path, monkeypatch):
    """两次 403 后成功：退避必须是 15s/45s，不是 2s/4s。"""
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        return FakeResponse(403) if calls["n"] <= 2 else FakeResponse(206)

    sleeps = []
    monkeypatch.setattr(bkb, "_http_get", fake_get)
    monkeypatch.setattr(bkb.time, "sleep", lambda s: sleeps.append(s))

    kb = make_kb()
    ok = kb._download_file("http://example.invalid/v", str(tmp_path / "f.bin"))

    assert ok is True
    assert calls["n"] == 3
    assert sleeps == [15, 45], f"限流退避应为 15/45 秒，实际 {sleeps}"


def test_rate_limit_exhausted_falls_back_to_ytdlp(tmp_path, monkeypatch):
    """三次都被限流：退避走到 90s，然后交给 yt-dlp fallback。"""

    def fake_get(url, **kwargs):
        return FakeResponse(412)

    sleeps = []
    monkeypatch.setattr(bkb, "_http_get", fake_get)
    monkeypatch.setattr(bkb.time, "sleep", lambda s: sleeps.append(s))

    fallback_calls = []

    def fake_ytdlp(url, output_path, mode="auto"):
        fallback_calls.append((url, output_path, mode))
        return True

    kb = make_kb()
    kb._download_with_ytdlp = fake_ytdlp

    ok = kb._download_file(
        "http://example.invalid/v",
        str(tmp_path / "f.bin"),
        fallback_url="https://www.bilibili.com/video/BV1xx411c7mD",
        fallback_mode="video",
    )

    assert ok is True
    assert sleeps == [15, 45, 90], f"三次限流应分别等 15/45/90 秒，实际 {sleeps}"
    assert len(fallback_calls) == 1, "退避耗尽后应转 yt-dlp fallback"
    assert fallback_calls[0][2] == "video"


def test_non_rate_limit_status_keeps_short_backoff(tmp_path, monkeypatch):
    """非限流状态码（如 500）仍走短退避，不要误用长等待。"""
    calls = {"n": 0}

    def fake_get(url, **kwargs):
        calls["n"] += 1
        return FakeResponse(500) if calls["n"] == 1 else FakeResponse(200)

    sleeps = []
    monkeypatch.setattr(bkb, "_http_get", fake_get)
    monkeypatch.setattr(bkb.time, "sleep", lambda s: sleeps.append(s))

    kb = make_kb()
    ok = kb._download_file("http://example.invalid/v", str(tmp_path / "f.bin"))

    assert ok is True
    assert sleeps == [2], f"非限流应走 2 秒短退避，实际 {sleeps}"

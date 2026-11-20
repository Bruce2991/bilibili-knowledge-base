"""引擎桥接层单元测试（不联网）。

只验证「KB 配置 → 引擎配置」的翻译契约，不真正调用 B 站。
运行：
    cd bilibili-knowledge-base
    PYTHONPATH=. python -m pytest tests/pipeline -q
"""

from __future__ import annotations

import pytest

from core.engine_bridge import build_engine_config


def make_cfg(**subtitle) -> dict:
    base = {"cookies_file": "", "subtitle": {"formats": ["markdown"]}}
    base["subtitle"].update(subtitle)
    return base


def test_organize_by_uploader_must_be_off(tmp_path):
    """引擎默认按 UP 主建子目录，KB 的产物探测认不出来，必须关掉。"""
    cfg = build_engine_config(make_cfg(), str(tmp_path))
    assert cfg.output.organize_by_uploader is False


def test_only_markdown_format(tmp_path):
    cfg = build_engine_config(make_cfg(), str(tmp_path))
    assert list(cfg.output.formats) == ["markdown"]


def test_log_level_propagates_to_engine(tmp_path):
    """日志级别与 subtitle.log_level 同源，否则引擎每次调用会改回默认值。"""
    cfg = build_engine_config(make_cfg(log_level="info"), str(tmp_path))
    assert str(cfg.logging.level).upper() == "INFO"


def test_force_guest_drops_cookie(tmp_path):
    """用户确认后可无 Cookie 处理：force_guest 应丢弃 cookies_file。"""
    cookie = tmp_path / "cookies.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    normal = build_engine_config({"cookies_file": str(cookie), "subtitle": {}}, str(tmp_path))
    assert normal.cookie_file, "正常情况应带上 Cookie 文件"

    guest = build_engine_config(
        {"cookies_file": str(cookie), "subtitle": {}}, str(tmp_path), force_guest=True
    )
    assert not guest.cookie_file, "force_guest 必须丢弃 Cookie"


def test_validation_thresholds_from_kb_config(tmp_path):
    cfg = build_engine_config(
        make_cfg(validation={"min_subtitle_count": 5, "keyword_threshold": 0.2}), str(tmp_path)
    )
    assert cfg.validation.min_subtitle_count == 5
    assert cfg.validation.keyword_threshold == pytest.approx(0.2)


# ==================== Cookie 登录态预检 ====================
# 这几条不起网络：check_login / _invoke 都被替换。
# 它们守住的是最容易出事的业务约定：Cookie 失效时不能偷偷转写。


def _netscape(path, sessdata="valid"):
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        f".bilibili.com\tTRUE\t/\tFALSE\t9999999999\tSESSDATA\t{sessdata}\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t9999999999\tbili_jct\tjct\n",
        encoding="utf-8",
    )
    return path


def test_cookie_header_parsing(tmp_path):
    import core.engine_bridge as eb

    cookie = _netscape(tmp_path / "c.txt", "abc123")
    header = eb._cookie_header(str(cookie))
    assert "SESSDATA=abc123" in header and "bili_jct=jct" in header


def test_expired_cookie_stops_before_engine(monkeypatch, tmp_path):
    """Cookie 失效 → 直接 cookie_expired，且绝不能碰引擎（也就不会转写）。"""
    import core.engine_bridge as eb

    cookie = _netscape(tmp_path / "c.txt")
    called = []
    monkeypatch.setattr(eb, "check_login", lambda *a, **k: False)
    monkeypatch.setattr(eb, "_invoke", lambda *a, **k: called.append(1))

    out = eb.fetch_subtitle("BV1xx", {"cookies_file": str(cookie), "subtitle": {}}, str(tmp_path))
    assert out.error_code == "cookie_expired"
    assert out.needs_user is True
    assert called == [], "登录态失效时不应调用引擎"


def test_allow_guest_retries_without_cookie(monkeypatch, tmp_path):
    """用户确认后允许游客跑：不再报 cookie_expired，并如实标注。"""
    import core.engine_bridge as eb

    cookie = _netscape(tmp_path / "c.txt")
    monkeypatch.setattr(eb, "check_login", lambda *a, **k: False)
    monkeypatch.setattr(
        eb, "_invoke",
        lambda *a, **k: eb.SubtitleOutcome(success=False, error_code="no_subtitle", message="视频无字幕"),
    )

    cfg = {"cookies_file": str(cookie), "subtitle": {"allow_guest": True}}
    out = eb.fetch_subtitle("BV1xx", cfg, str(tmp_path))
    assert out.error_code == "no_subtitle"
    assert out.needs_user is False
    assert "游客" in out.message


def test_no_cookie_skips_preflight(monkeypatch, tmp_path):
    """没配 Cookie 就是本来就打算游客访问，不该被预检拦下。"""
    import core.engine_bridge as eb

    def boom(*a, **k):
        raise AssertionError("没配 Cookie 时不应调用登录态检查")

    monkeypatch.setattr(eb, "check_login", boom)
    monkeypatch.setattr(
        eb, "_invoke",
        lambda *a, **k: eb.SubtitleOutcome(success=True, files={}, subtitle_count=5),
    )
    out = eb.fetch_subtitle("BV1xx", {"cookies_file": "", "subtitle": {}}, str(tmp_path))
    assert out.success is True


def test_missing_dependency_explains_how_to_fix(monkeypatch, tmp_path):
    """回归：缺 httpx 时只报 engine_missing，用户不知道该装什么、该用哪个解释器。"""
    import core.engine_bridge as eb

    def boom():
        raise ModuleNotFoundError("No module named 'httpx'", name="httpx")

    monkeypatch.setattr(eb, "load_engine", boom)
    out = eb.fetch_subtitle("BV1xx", {"cookies_file": "", "subtitle": {}}, str(tmp_path))

    assert out.error_code == "engine_missing"
    assert out.deployment_broken is True
    assert out.can_fallback is False, "部署问题不能被当成可降级"
    assert "httpx" in out.message
    assert "venv" in out.message.lower(), "提示里要给出可照着做的解释器"


def test_engine_config_error_is_deployment_not_fallback(monkeypatch, tmp_path):
    import core.engine_bridge as eb

    monkeypatch.setattr(eb, "load_engine", lambda: object())
    monkeypatch.setattr(eb, "_assert_no_running_loop", lambda: None)
    monkeypatch.setattr(eb, "_ensure_logger", lambda *a, **k: None)

    def bad_config(*a, **k):
        raise ValueError("cookies_file 格式不对")

    monkeypatch.setattr(eb, "build_engine_config", bad_config)
    out = eb.fetch_subtitle("BV1xx", {"subtitle": {}}, str(tmp_path))

    assert out.error_code == "engine_config_error"
    assert out.deployment_broken is True
    assert "cookies_file" in out.message


def test_missing_dependency_explains_how_to_fix(monkeypatch, tmp_path):
    """回归：缺 httpx 时只报 engine_missing，用户不知道该装什么、该用哪个解释器。"""
    import core.engine_bridge as eb

    def boom():
        raise ModuleNotFoundError("No module named 'httpx'", name="httpx")

    monkeypatch.setattr(eb, "load_engine", boom)
    out = eb.fetch_subtitle("BV1xx", {"cookies_file": "", "subtitle": {}}, str(tmp_path))

    assert out.error_code == "engine_missing"
    assert out.deployment_broken is True
    assert out.can_fallback is False, "部署问题不能被当成可降级"
    assert "httpx" in out.message
    assert "venv" in out.message.lower(), "提示里要给出可照着做的解释器"


def test_engine_config_error_is_deployment_not_fallback(monkeypatch, tmp_path):
    import core.engine_bridge as eb

    monkeypatch.setattr(eb, "load_engine", lambda: object())
    monkeypatch.setattr(eb, "_assert_no_running_loop", lambda: None)
    monkeypatch.setattr(eb, "_ensure_logger", lambda *a, **k: None)

    def bad_config(*a, **k):
        raise ValueError("cookies_file 格式不对")

    monkeypatch.setattr(eb, "build_engine_config", bad_config)
    out = eb.fetch_subtitle("BV1xx", {"subtitle": {}}, str(tmp_path))

    assert out.error_code == "engine_config_error"
    assert out.deployment_broken is True
    assert "cookies_file" in out.message

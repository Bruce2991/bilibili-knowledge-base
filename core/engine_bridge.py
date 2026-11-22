"""与内嵌字幕引擎（engine/）的唯一边界。

职责：
1. 把 KB 的配置翻译成引擎的 pydantic 配置（单一配置源在 KB 一侧）
2. 调用引擎并**不抛异常**，统一映射为 `SubtitleOutcome`
3. 提供一个明确的错误码分类，供流水线做失败分流

约定（沿用引擎 v1.4.1 契约）：
- 成功：`success=True`，`files` 为 {"markdown": path}
- 失败：`success=False`，`error_code` 取值见引擎 `_error_code()`
"""

from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

KB_ROOT = Path(__file__).resolve().parent.parent
ENGINE_ROOT = KB_ROOT / "engine"
ENGINE_SRC = ENGINE_ROOT / "src"

# 需要用户决策的错误：停下，等待用户指示（换 Cookie / 延后），**不转 Whisper**
NEEDS_USER_CODES = frozenset({"cookie_expired", "rate_limited"})

# 可安全降级到 Whisper 的错误：官方字幕这条路走不通，但视频本身没问题
FALLBACK_CODES = frozenset({
    "no_subtitle",
    "subtitle_empty",
    "subtitle_anomaly",
    "subtitle_duration_mismatch",
    "api_error",
    "subtitle_error",
    "unknown",
})

# 无可挽回的错误：视频不存在/已删，转写也没有意义
FATAL_CODES = frozenset({"video_not_found"})

# 部署问题：引擎装不上/配置翻译不了。**不能降级转写**，否则会静默改用 Whisper 硬跑一遍
DEPLOYMENT_CODES = frozenset({"engine_missing", "engine_config_error"})

_engine_module: Any = None
_logger_ready = False


# ==================== 引擎加载 ====================


def ensure_path() -> str:
    """把引擎源码目录加入 sys.path（幂等），返回该路径字符串。"""
    src = str(ENGINE_SRC)
    if src not in sys.path:
        sys.path.insert(0, src)
    return src


def load_engine() -> Any:
    """导入并返回引擎模块（带缓存）；目录缺失时给出明确错误。"""
    global _engine_module
    if _engine_module is not None:
        return _engine_module
    if not (ENGINE_SRC / "bilibili_processor" / "__init__.py").is_file():
        raise RuntimeError(
            f"字幕引擎缺失: {ENGINE_SRC / 'bilibili_processor'} 不存在。"
            "请从备份恢复 engine/ 目录。"
        )
    ensure_path()
    import bilibili_processor  # noqa: PLC0415 —— 延迟导入，避免影响 KB 启动耗时

    _engine_module = bilibili_processor
    return _engine_module


def engine_version() -> str:
    """引擎版本号；不可用时返回空串（供 --doctor 展示）。"""
    try:
        return str(getattr(load_engine(), "__version__", "") or "")
    except Exception:
        return ""


# 引擎运行所需的三方包（缺了就只能报错，不能假装"没字幕"）
_ENGINE_DEPS = ("httpx", "pydantic", "loguru", "curl_cffi", "bs4")


def _venv_python() -> str:
    """技能自带解释器的相对路径（存在才返回）。"""
    for rel in (os.path.join("venv", "Scripts", "python.exe"),
                os.path.join("venv", "bin", "python")):
        p = KB_ROOT / rel
        if p.is_file():
            return str(p)
    return ""


def _explain_engine_failure(exc: Exception) -> str:
    """把引擎导入/配置失败翻成能照着做的提示。"""
    if isinstance(exc, ModuleNotFoundError):
        missing = getattr(exc, "name", "") or str(exc)
        hint = f"当前解释器的 {missing} 装不上，请用技能自带解释器运行"
        py = _venv_python()
        if py:
            hint += f"：{py}"
        else:
            hint += "（先执行 setup.ps1 / setup.sh 建 venv）"
        return f"字幕引擎依赖缺失: No module named '{missing}'。{hint}，或 pip install -r requirements-core.txt"
    return str(exc)


# ==================== 结果契约 ====================


@dataclass
class SubtitleOutcome:
    """字幕获取结果的统一表示（跨引擎边界唯一的数据形状）。"""

    success: bool
    error_code: str = ""
    files: dict[str, str] = field(default_factory=dict)
    subtitle_count: int = 0
    attempts: int = 0
    requires_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    title: str = ""
    message: str = ""

    @property
    def needs_user(self) -> bool:
        return (not self.success) and self.error_code in NEEDS_USER_CODES

    @property
    def can_fallback(self) -> bool:
        return (not self.success) and self.error_code in FALLBACK_CODES

    @property
    def fatal(self) -> bool:
        return (not self.success) and self.error_code in FATAL_CODES

    @property
    def deployment_broken(self) -> bool:
        """引擎本身不可用（缺依赖/目录缺失/配置翻译失败）。"""
        return (not self.success) and self.error_code in DEPLOYMENT_CODES


# ==================== 配置翻译 ====================


def _subtitle_cfg(kb_cfg: dict) -> dict:
    """从 KB 配置里取出 subtitle 段（缺省时返回空 dict）。"""
    section = kb_cfg.get("subtitle")
    return section if isinstance(section, dict) else {}


def build_engine_config(kb_cfg: dict, save_dir: str, *, force_guest: bool = False) -> Any:
    """把 KB 配置翻译成引擎配置对象。

    单一配置源原则：Cookie、输出目录、校验阈值、重试次数都从 KB 配置读，
    引擎自己那份 config.yaml 不再参与运行。

    force_guest: 显式以游客身份访问（丢弃 cookies_file），用于用户确认后
                 「没有 Cookie 也先跑一遍」的场景。
    """
    bp = load_engine()
    sub = _subtitle_cfg(kb_cfg)
    validation = sub.get("validation") or {}
    retry = sub.get("retry") or {}

    cookie = None if force_guest else (kb_cfg.get("cookies_file") or None)
    if cookie:
        cookie = os.path.abspath(os.path.expanduser(str(cookie)))

    data: dict[str, Any] = {
        "cookie_file": cookie,
        "output": {
            "save_dir": os.path.abspath(save_dir),
            # 只要 markdown：KB 的文字稿统一是 md，避免 srt/txt 散落
            "formats": list(sub.get("formats") or ["markdown"]),
            "encoding": "utf-8",
            # 关键：引擎默认会按 UP 主建子目录，KB 的产物探测认不出来，必须关掉
            "organize_by_uploader": bool(sub.get("organize_by_uploader", False)),
            "max_title_length": int(sub.get("max_title_length", 80)),
        },
        "validation": {
            "enabled": bool(validation.get("enabled", True)),
            "min_subtitle_count": int(validation.get("min_subtitle_count", 20)),
            "max_repeat_ratio": float(validation.get("max_repeat_ratio", 0.5)),
            "max_garbled_ratio": float(validation.get("max_garbled_ratio", 0.3)),
            "max_line_length": int(validation.get("max_line_length", 100)),
            "duration_enabled": bool(validation.get("duration_enabled", True)),
            "duration_upper_ratio": float(validation.get("duration_upper_ratio", 0.15)),
            "duration_upper_min_sec": int(validation.get("duration_upper_min_sec", 12)),
            "coverage_thresholds": dict(
                validation.get("coverage_thresholds")
                or {600: 0.18, 300: 0.22, 180: 0.25}
            ),
            "min_duration_sec": int(validation.get("min_duration_sec", 5)),
            "keyword_threshold": float(validation.get("keyword_threshold", 0.1)),
            "keyword_source": str(validation.get("keyword_source", "title")),
        },
        "retry": {
            "enabled": bool(retry.get("enabled", True)),
            "max_attempts": int(retry.get("max_attempts", 3)),
            "base_delay_sec": float(retry.get("base_delay_sec", 10.0)),
            "exponential": bool(retry.get("exponential", True)),
            "max_delay_sec": float(retry.get("max_delay_sec", 120.0)),
        },
        "logging": {
            # 日志交给 KB，引擎不要再开 sink，否则输出会双写。
            # level 与 subtitle.log_level 同源，否则引擎每次调用都会把级别改回默认值。
            "level": str(sub.get("log_level") or "ERROR").upper(),
            "format": "console",
            "file": None,
        },
        "storage": {
            # 引擎的处理记录表不使用（processed_store=None），这里给个合法路径即可
            "processed_db": os.path.join(os.path.abspath(save_dir), ".engine_processed.db"),
        },
    }
    return bp.BilibiliProcessorConfig.model_validate(data)


# ==================== Cookie 健康检查 ====================

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
_login_cache: dict[str, tuple[float, Optional[bool]]] = {}


def _cookie_header(path: str) -> str:
    """把 Netscape 格式 cookies 文件转成请求头里的 Cookie 串。"""
    pairs = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    pairs.append(f"{parts[5]}={parts[6]}")
    except OSError:
        return ""
    return "; ".join(pairs)


def check_login(cookie_path: str, *, timeout: float = 8.0, use_cache: bool = True) -> Optional[bool]:
    """Cookie 的登录态：True=有效，False=失效，None=无法判断（网络问题）。

    为什么必须在这里查：引擎拿不到字幕时只会返回 no_subtitle —— 它无法区分
    「这个视频真没字幕」和「你的登录态已经掉了」。若照单全收，流水线会静默
    降级成「下载视频 + Whisper 转写」，既违背"Cookie 失效先问用户"的约定，
    又白烧几分钟算力。所以调用引擎前先问一句 nav 接口。
    """
    if not cookie_path or not os.path.isfile(cookie_path):
        return None
    try:
        stamp = os.path.getmtime(cookie_path)
    except OSError:
        stamp = 0.0
    cache_key = os.path.abspath(cookie_path)
    if use_cache and cache_key in _login_cache:
        cached_stamp, cached_value = _login_cache[cache_key]
        if cached_stamp == stamp:
            return cached_value

    header = _cookie_header(cookie_path)
    if not header:
        return None

    value: Optional[bool] = None
    try:
        import json as _json
        import urllib.request

        req = urllib.request.Request(NAV_URL, headers={
            "Cookie": header, "User-Agent": _UA,
            "Referer": "https://www.bilibili.com/",
        })
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = _json.loads(resp.read().decode("utf-8", errors="replace"))
        data = payload.get("data") or {}
        value = bool(data.get("isLogin"))
    except Exception:
        value = None  # 网络/接口异常：不阻塞流程，交给引擎自己判断

    if value is not None:
        _login_cache[cache_key] = (stamp, value)
    return value


# ==================== 调用 ====================


def _assert_no_running_loop() -> None:
    """引擎内部用 asyncio.run()，已有事件循环时调用会炸，提前给出清晰错误。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError(
        "字幕引擎是同步接口（内部 asyncio.run），不能在已运行的事件循环中调用。"
        "请在同步上下文中调用，或用 asyncio.to_thread 包一层。"
    )


def fetch_subtitle(bvid: str, kb_cfg: dict, save_dir: str, page: int = 1) -> SubtitleOutcome:
    """调用引擎取字幕。永不抛异常，失败信息全部走 `error_code`。

    `page`（0.7.0）：多 P 视频取第几 P。字幕是按 cid 取的，B 站详情接口顶层
    cid 永远是 P1，所以不分 P 就永远只能拿到第 1 P 的字幕。
    """
    try:
        bp = load_engine()
    except Exception as exc:  # 引擎缺失属部署问题，仍以结果形式返回
        return SubtitleOutcome(
            success=False, error_code="engine_missing", message=_explain_engine_failure(exc)
        )

    try:
        _assert_no_running_loop()
        _ensure_logger(bp, kb_cfg)
        cfg = build_engine_config(kb_cfg, save_dir)
    except Exception as exc:
        return SubtitleOutcome(
            success=False, error_code="engine_config_error", message=_explain_engine_failure(exc)
        )

    # 配置了 Cookie 就一定先验一次登录态：
    # 失效时引擎只会说"没字幕"，不说"你没登录"，照单全收就会偷偷转写。
    allow_guest = bool(_subtitle_cfg(kb_cfg).get("allow_guest"))
    cookie_path = kb_cfg.get("cookies_file")
    if cookie_path and os.path.isfile(str(cookie_path)):
        state = check_login(str(cookie_path))
        if state is False:
            if not allow_guest:
                return SubtitleOutcome(
                    success=False,
                    error_code="cookie_expired",
                    message="Cookie 登录态已失效（B 站 nav 接口返回未登录），请更新 cookies_file",
                )
            # 用户已明确允许：丢掉 Cookie 用游客身份继续，并如实标注
            cfg = build_engine_config(kb_cfg, save_dir, force_guest=True)
            outcome = _invoke(bp, bvid, cfg, kb_cfg, page)
            outcome.message = (outcome.message + "（已按你的确认改用游客身份）").strip()
            return outcome

    outcome = _invoke(bp, bvid, cfg, kb_cfg, page)

    # Cookie 失效时**不偷偷降级**：默认直接交给流水线停下问用户。
    # 只有在用户明确允许（--allow-guest / subtitle.allow_guest=true）时，
    # 才用游客身份重试一次——游客通常拿不到 AI 字幕，结果如实回报。
    if outcome.needs_user and _subtitle_cfg(kb_cfg).get("allow_guest"):
        guest_cfg = build_engine_config(kb_cfg, save_dir, force_guest=True)
        retry = _invoke(bp, bvid, guest_cfg, kb_cfg, page)
        if retry.success or not retry.needs_user:
            retry.message = (retry.message + "（已按你的确认改用游客身份重试）").strip()
            return retry
        return outcome
    return outcome


def _invoke(bp: Any, bvid: str, cfg: Any, kb_cfg: dict, page: int = 1) -> SubtitleOutcome:
    """执行一次引擎调用并把结果映射为 SubtitleOutcome（不抛异常）。"""
    try:
        res = bp.process_video_sync(bvid, cfg, page=page, processed_store=None)
    except Exception as exc:
        return SubtitleOutcome(
            success=False,
            error_code=_code_from_exception(exc),
            message=f"{type(exc).__name__}: {exc}",
        )

    if res is None:
        return SubtitleOutcome(success=False, error_code="unknown", message="引擎返回空结果")

    success = bool(getattr(res, "success", False))
    return SubtitleOutcome(
        success=success,
        error_code="" if success else (getattr(res, "error_code", "") or "unknown"),
        files=dict(getattr(res, "files", None) or {}),
        subtitle_count=int(getattr(res, "subtitle_count", 0) or 0),
        attempts=int(getattr(res, "attempts", 0) or 0),
        requires_review=bool(getattr(res, "requires_review", False)),
        review_reasons=list(getattr(res, "review_reasons", None) or []),
        title=str(getattr(res, "title", "") or ""),
        message=str(getattr(res, "error", "") or ""),
    )


def _ensure_logger(bp: Any, kb_cfg: dict) -> None:
    """把引擎日志级别收敛到 KB 配置（默认 WARNING），避免与 KB 输出抢屏。

    只初始化一次：反复 remove()/add() sink 会让 loguru 输出错乱。
    """
    global _logger_ready
    if _logger_ready:
        return
    level = str(_subtitle_cfg(kb_cfg).get("log_level") or "ERROR").upper()
    try:
        bp.configure_logger(level=level, format="console", file=None)
    except Exception:
        pass
    _logger_ready = True


def _code_from_exception(exc: BaseException) -> str:
    """把引擎抛出的异常映射成与引擎一致的 error_code 词表。"""
    name = type(exc).__name__
    mapping = {
        "NoSubtitleError": "no_subtitle",
        "EmptySubtitleError": "subtitle_empty",
        "NeedLoginError": "cookie_expired",
        "CookieExpiredError": "cookie_expired",
        "CookieError": "cookie_expired",
        "RateLimitError": "rate_limited",
        "VideoNotFoundError": "video_not_found",
        "SubtitleAnomalyError": "subtitle_anomaly",
        "SubtitleDurationMismatchError": "subtitle_duration_mismatch",
        "APIError": "api_error",
        "ConfigError": "engine_config_error",
    }
    return mapping.get(name, "unknown")

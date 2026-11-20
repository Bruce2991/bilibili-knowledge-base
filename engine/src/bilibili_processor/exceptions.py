"""异常体系 - 分层异常，便于上层精细化处理。"""

from __future__ import annotations


class BilibiliProcessorError(Exception):
    """所有异常的基类。"""

    def __init__(self, message: str, *, cause: Exception | None = None):
        super().__init__(message)
        self.message = message
        self.cause = cause

    def __str__(self) -> str:
        if self.cause:
            return f"{self.message} (caused by {type(self.cause).__name__}: {self.cause})"
        return self.message


# ============ 配置层 ============


class ConfigError(BilibiliProcessorError):
    """配置文件错误（不存在、解析失败、schema 校验失败等）。"""


# ============ Cookie 层 ============


class CookieError(BilibiliProcessorError):
    """Cookie 相关错误。"""


class CookieExpiredError(CookieError):
    """Cookie 已过期。"""


# ============ API 层 ============


class APIError(BilibiliProcessorError):
    """B 站 API 调用错误。"""

    def __init__(self, message: str, *, status_code: int | None = None, response_body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body


class RateLimitError(APIError):
    """B 站限流（412 / 429）。"""


class NeedLoginError(APIError):
    """需要登录（Cookie 缺失或过期导致）。"""


class VideoNotFoundError(APIError):
    """视频不存在（BV 号错误、已删除等）。"""


# ============ 字幕层 ============


class SubtitleError(BilibiliProcessorError):
    """字幕处理错误。"""


class NoSubtitleError(SubtitleError):
    """视频无字幕。"""


class SubtitleAnomalyError(SubtitleError):
    """字幕内容异常（异常检测未通过）。

    属性:
        issues: 异常原因列表
    """

    def __init__(self, message: str, issues: list[str]):
        super().__init__(message)
        self.issues = issues


class SubtitleDurationMismatchError(SubtitleError):
    """字幕时长与视频时长严重不匹配。

    属性:
        subtitle_end: 字幕最后一条结束时间（秒）
        video_duration: 视频时长（秒）
        diff: 差值（秒）
    """

    def __init__(self, subtitle_end: float, video_duration: float):
        diff = abs(subtitle_end - video_duration)
        super().__init__(
            f"字幕时长不匹配：字幕结束于 {subtitle_end:.1f}s，视频时长 {video_duration:.1f}s，差异 {diff:.1f}s"
        )
        self.subtitle_end = subtitle_end
        self.video_duration = video_duration
        self.diff = diff


class EmptySubtitleError(SubtitleError):
    """字幕内容为空。"""


# ============ 重试控制 ============


class RetryExhaustedError(BilibiliProcessorError):
    """所有重试均失败。"""

    def __init__(self, message: str, *, last_error: Exception | None = None, attempts: int = 0):
        super().__init__(message, cause=last_error)
        self.last_error = last_error
        self.attempts = attempts

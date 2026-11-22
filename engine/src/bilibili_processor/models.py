"""数据模型 - 视频信息、字幕条目、处理结果等。

使用 pydantic v2 + dataclass 混合：
- pydantic 用于需要校验和序列化的（VideoInfo, Result）
- dataclass 用于纯内部数据结构（SubtitleItem）
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# ============ 内部数据结构 ============


class SubtitleItem(BaseModel):
    """单条字幕。

    B 站原生字幕 JSON 结构：{"from": 0.0, "to": 3.0, "content": "..."}
    使用 alias 让 `from` 字段同时支持 `from` 和 `from_` 两种命名访问。
    """

    model_config = ConfigDict(populate_by_name=True)

    from_: float = Field(alias="from")
    to: float
    content: str

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> SubtitleItem:
        """从 B 站 API 返回的字典构造。"""
        return cls.model_validate(raw)

    @property
    def duration(self) -> float:
        return self.to - self.from_


# ============ API 响应模型 ============


class VideoInfo(BaseModel):
    """视频元信息。"""

    bvid: str
    aid: int = 0  # 稿件 av 号（wbi 字幕接口优先使用 aid+cid）
    title: str
    author: str
    mid: int
    duration: int  # 秒
    pubdate: int  # Unix timestamp
    cid: int
    desc: str = ""
    tag: str = ""
    tname: str = ""  # 分区名（如 "知识"）
    cover: str = ""
    # KB 合并版新增：请求的是第几 P（1 表示不分 P 或第 1 P）。
    # cid/duration 已经按 page 取好，这里只用于回显与落库。
    page: int = 1
    part_title: str = ""  # 该 P 的分集标题（单 P 视频为空）

    @property
    def pubdate_str(self) -> str:
        return datetime.fromtimestamp(self.pubdate).strftime("%Y-%m-%d")

    @property
    def duration_str(self) -> str:
        m, s = divmod(self.duration, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h}h{m}m{s}s"
        return f"{m}m{s}s"


class SubtitleTrack(BaseModel):
    """一条字幕轨道（语言 + URL）。

    B 站接口：api.bilibili.com/x/player/wbi/v2 或 /x/player/v2
    → data.subtitle.subtitles
    """

    id: str = ""  # 轨道 id（服务端唯一标识；签名 URL 会过期，轮换/缓存以 id 为准）
    lan: str  # 语言代码，如 "zh-Hans" / "ai-zh" / "en"
    lan_doc: str = ""  # 显示名，如 "中文（简体）" / "AI 中字"
    url: str

    @property
    def is_ai(self) -> bool:
        """是否为 AI 字幕。"""
        return self.lan.startswith("ai-")

    @property
    def is_native(self) -> bool:
        return not self.is_ai


class CookieInfo(BaseModel):
    """Cookie 校验结果。"""

    valid: bool
    uname: str = ""
    uid: int = 0
    reason: str = ""  # 当 valid=False 时的原因


# ============ 校验结果模型 ============


class AnomalyCheckResult(BaseModel):
    """字幕异常检测结果。"""

    ok: bool
    issues: list[str] = Field(default_factory=list)

    @property
    def summary(self) -> str:
        if self.ok:
            return "ok"
        return "; ".join(self.issues)


class DurationCheckResult(BaseModel):
    """时长校验结果。"""

    ok: bool
    subtitle_end: float = 0.0  # 字幕全局最大时间（max of all from/to）
    video_duration: float = 0.0
    diff: float = 0.0  # subtitle_end - video_duration（可负）
    coverage: float = 0.0  # 覆盖率 = subtitle_end / video_duration
    reason: str = ""  # 失败原因 / skipped / ok


class KeywordCheckResult(BaseModel):
    """关键词匹配结果。"""

    score: float  # 0~1，-1 表示未执行
    keywords: list[str]
    matched: list[str]
    warning: str | None = None


class ValidationResult(BaseModel):
    """三层校验综合结果。"""

    passed: bool  # 是否通过（异常检测失败 = False）
    score: float  # 综合分（0~1）
    reason: str
    anomaly: AnomalyCheckResult
    duration: DurationCheckResult
    keyword: KeywordCheckResult | None = None
    warnings: list[str] = Field(default_factory=list)
    requires_review: bool = False  # 是否需要人工 review（仅警告类问题，不阻断保存）


# ============ 处理结果模型 ============


class ProcessResult(BaseModel):
    """单视频处理结果（SDK 主返回类型）。"""

    success: bool
    bvid: str
    title: str = ""
    author: str = ""
    duration: int = 0

    # 成功时填充
    subtitle_count: int = 0
    subtitle_type: Literal["原生", "AI", "未知"] = "未知"
    validation: ValidationResult | None = None
    files: dict[str, str] = Field(default_factory=dict)  # format -> path
    preview_lines: list[str] = Field(default_factory=list)

    # 需要人工 review（success=True 但 requires_review=True 表示内容可能有疑问）
    requires_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)

    # 失败时填充
    error: str = ""
    error_code: str = ""  # 机器可读错误码，供上游直接分支（不必猜日志关键字）
    attempts: int = 0
    retry_files: list[dict[str, str]] = Field(default_factory=list)


class BatchSummary(BaseModel):
    """批量处理汇总。"""

    total: int
    success: int
    failed: int
    skipped: int
    retried: int
    needs_review: int = 0  # 保存成功但需人工确认的数量
    duration_sec: float = 0.0
    results: list[ProcessResult] = Field(default_factory=list)

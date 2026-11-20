"""Bilibili Content Processor - B 站视频字幕处理工具。

SDK 公共 API：
- load_config / generate_default_config: 配置管理
- process_video / process_video_sync: 单视频处理
- BatchProcessor / run_batch_sync: 批量处理
- ProcessedStore: 处理记录存储
- BilibiliAPI: 底层 API 客户端（高级用户）
"""

from .api import BilibiliAPI
from .batch import BatchProcessor, run_batch_sync
from .config import (
    BatchConfig,
    BilibiliProcessorConfig,
    HTTPConfig,
    LoggingConfig,
    OutputConfig,
    RetryConfig,
    StorageConfig,
    ValidationConfig,
    generate_default_config,
    load_config,
)
from .cookie import clear_cookie_cache, load_cookie
from .exceptions import (
    APIError,
    BilibiliProcessorError,
    ConfigError,
    CookieError,
    CookieExpiredError,
    EmptySubtitleError,
    NeedLoginError,
    NoSubtitleError,
    RateLimitError,
    RetryExhaustedError,
    SubtitleAnomalyError,
    SubtitleDurationMismatchError,
    VideoNotFoundError,
)
from .logger import configure_logger
from .models import (
    AnomalyCheckResult,
    BatchSummary,
    CookieInfo,
    DurationCheckResult,
    KeywordCheckResult,
    ProcessResult,
    SubtitleItem,
    SubtitleTrack,
    ValidationResult,
    VideoInfo,
)
from .storage import ProcessedStore
from .subtitle import (
    detect_anomalies,
    process_video,
    process_video_sync,
    promote_temp_to_final,
    save_subtitle_files,
    save_subtitle_to_temp,
    validate_subtitle,
)
from .validate import (
    REQUIRED_PACKAGES,
    EnvironmentReport,
    ValidationIssue,
    check_python_deps,
    print_report,
    validate_environment,
)

__version__ = "1.4.1"

__all__ = [
    # 配置
    "load_config",
    "generate_default_config",
    "BilibiliProcessorConfig",
    "OutputConfig",
    "ValidationConfig",
    "RetryConfig",
    "BatchConfig",
    "HTTPConfig",
    "LoggingConfig",
    "StorageConfig",
    # 核心 API
    "process_video",
    "process_video_sync",
    "BatchProcessor",
    "run_batch_sync",
    # 底层（高级用户）
    "BilibiliAPI",
    "load_cookie",
    "clear_cookie_cache",
    "ProcessedStore",
    "validate_environment",
    "check_python_deps",
    "REQUIRED_PACKAGES",
    # 校验工具（高级用户/测试）
    "detect_anomalies",
    "validate_subtitle",
    "configure_logger",
    "save_subtitle_files",
    "save_subtitle_to_temp",
    "promote_temp_to_final",
    "EnvironmentReport",
    "ValidationIssue",
    "print_report",
    # 模型
    "VideoInfo",
    "SubtitleTrack",
    "SubtitleItem",
    "ProcessResult",
    "BatchSummary",
    "ValidationResult",
    "AnomalyCheckResult",
    "DurationCheckResult",
    "KeywordCheckResult",
    "CookieInfo",
    # 异常
    "BilibiliProcessorError",
    "ConfigError",
    "CookieError",
    "CookieExpiredError",
    "APIError",
    "RateLimitError",
    "NeedLoginError",
    "VideoNotFoundError",
    "NoSubtitleError",
    "SubtitleAnomalyError",
    "SubtitleDurationMismatchError",
    "EmptySubtitleError",
    "RetryExhaustedError",
]

"""日志模块 - 基于 loguru 的结构化日志。

设计要点：
- 支持 console（彩色）和 json（结构化）两种格式
- 支持文件输出（按日期滚动）
- 单例 logger，避免重复初始化
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

from loguru import logger as _loguru_logger


def configure_logger(
    *,
    level: str = "INFO",
    format: Literal["console", "json"] = "console",
    file: str | None = None,
) -> None:
    """配置全局 logger。

    Args:
        level: 日志级别（DEBUG/INFO/WARNING/ERROR）
        format: 输出格式，console（带颜色，适合终端）或 json（结构化，适合其他工具 parse）
        file: 日志文件路径（可选）。None 表示不写文件。
    """
    _loguru_logger.remove()  # 清除默认 sink

    if format == "json":
        fmt = (
            "{{\"timestamp\":\"{time:YYYY-MM-DDTHH:mm:ss.SSSZ}\","
            "\"level\":\"{level}\",\"message\":\"{message}\","
            "\"module\":\"{name}:{function}:{line}\"}}"
        )
    else:
        fmt = (
            "<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
        )

    _loguru_logger.add(
        sys.stderr,
        level=level,
        format=fmt,
        colorize=(format == "console"),
    )

    if file:
        log_path = Path(file).expanduser().resolve()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        _loguru_logger.add(
            str(log_path),
            level=level,
            format=fmt,
            rotation="10 MB",
            retention="7 days",
            encoding="utf-8",
        )


# 默认 logger 实例，外部统一从这里导入
logger = _loguru_logger

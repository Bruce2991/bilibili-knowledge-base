"""配置模块 - YAML/JSON 加载 + pydantic schema 校验。

设计要点：
- 启动时全量校验，给出友好错误信息（指出具体字段）
- 支持 YAML（推荐，易读）和 JSON（兼容）
- 默认值合理，无需配置即可跑通（除 cookie_file）
- 配置查找顺序：显式传入 > 环境变量 > cwd > skill 根目录

路径解析规则（可移植性关键）：
- 相对路径一律相对**配置文件所在目录**解析，不相对当前工作目录（cwd）。
  这样无论从哪个目录调用（agent / 其他 skill / cron），数据库与输出目录都落在同一处。
- `~` 会展开为用户主目录。
- 支持环境变量覆盖（便于容器/多实例部署）：
    BILIBILI_PROCESSOR_CONFIG      配置文件路径
    BILIBILI_PROCESSOR_COOKIE_FILE Cookie 文件路径
    BILIBILI_PROCESSOR_OUTPUT_DIR  字幕输出根目录
    BILIBILI_PROCESSOR_DB_PATH     处理记录 SQLite 路径
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from .exceptions import ConfigError

# ============ 子配置 ============


def _expand_only(v: str) -> str:
    """只展开 `~`，保留相对路径的相对性（解析基准由 load_config 统一决定）。"""
    return str(Path(v).expanduser()) if v.startswith("~") else v


class OutputConfig(BaseModel):
    """输出配置。

    控制字幕文件的保存位置、格式、编码、目录结构等。
    """

    save_dir: str = Field(
        default="./output",
        description="字幕文件的保存根目录。相对路径相对配置文件所在目录解析；支持绝对路径或 ~ 开头。",
    )
    # 三种字幕格式复选（1-3 个）：srt / markdown / txt
    formats: list[Literal["srt", "markdown", "txt"]] = Field(
        default_factory=lambda: ["srt", "markdown"],
        min_length=1,
        max_length=3,
        description="输出格式列表（复选 1-3 个）。srt=标准字幕/Markdown=含元信息的文档/TXT=纯文本。",
    )
    encoding: Literal["utf-8", "utf-8-bom"] = Field(
        default="utf-8-bom",
        description="文件编码。utf-8-bom 适合 Windows+Excel 打开，utf-8 更通用。",
    )
    organize_by_uploader: bool = Field(
        default=True,
        description="是否按 UP 主名称创建子目录分类存储。true=save_dir/UP主名/标题.srt，false=save_dir/标题.srt。",
    )
    max_title_length: int = Field(
        default=80,
        ge=10,
        le=255,
        description="文件名中标题的最大字符数。超长会截断加 '...'。范围 10-255。",
    )

    @field_validator("save_dir")
    @classmethod
    def _expand_save_dir(cls, v: str) -> str:
        return _expand_only(v)

    @field_validator("formats")
    @classmethod
    def _validate_formats(cls, v: list[str]) -> list[str]:
        """校验格式列表：至少 1 个，最多 3 个，去重。"""
        if len(v) < 1:
            raise ValueError("字幕格式至少需要选择 1 种")
        if len(v) > 3:
            raise ValueError(f"字幕格式最多选择 3 种，当前选择了 {len(v)} 种：{v}")
        return list(dict.fromkeys(v))  # 去重保持顺序


class ValidationConfig(BaseModel):
    """字幕三层校验配置。

    第一层「异常检测」：触发后阻断保存并重试
    第二层「时长验证」：字幕最后一条结束时间 vs 视频时长
    第三层「关键词匹配」：仅警告不阻断（ASR 误差容忍）
    """

    enabled: bool = Field(default=True, description="是否启用字幕校验。false=跳过所有校验层（不推荐）。")

    # 第一层：异常检测
    min_subtitle_count: int = Field(
        default=20, ge=1,
        description="【第一层】字幕条数低于此值视为异常。低于这个值说明字幕可能没生成完。",
    )
    max_repeat_ratio: float = Field(
        default=0.5, ge=0.0, le=1.0,
        description="【第一层】重复内容占比超过此值视为异常。例如 0.5 = 50% 以上都是重复内容。",
    )
    max_garbled_ratio: float = Field(
        default=0.3, ge=0.0, le=1.0,
        description="【第一层】无效字符（乱码）占比超过此值视为乱码。例如 0.3 = 30% 以上是乱码。",
    )
    max_line_length: int = Field(
        default=100, ge=20,
        description="【第一层】单条字幕超过此字符数视为异常（可能识别错误）。仅当超过 30% 的字幕都过长时触发。",
    )

    # 第二层：时长验证
    duration_enabled: bool = Field(
        default=True,
        description="【第二层】是否启用时长验证。true=检查字幕时间跨度与视频时长是否匹配。",
    )
    duration_upper_ratio: float = Field(
        default=0.15, ge=0.0, le=1.0,
        description="【第二层】上界容差比例：字幕最大时间超过 视频时长×此比例 视为串轨。0.15=15%。",
    )
    duration_upper_min_sec: float = Field(
        default=12.0, ge=0.0,
        description="【第二层】上界最小绝对容差（秒）。实际上界 = max(此值, 视频时长×upper_ratio)。",
    )
    coverage_thresholds: dict[int, float] = Field(
        default_factory=lambda: {600: 0.18, 300: 0.22, 180: 0.25},
        description="【第二层】覆盖率下界分级：key=视频时长阈值(秒)，value=字幕须达到的最小覆盖率。"
                    "如 {600:0.18} 表示 ≥600s 的视频字幕至少覆盖 18%，否则视为串轨。",
    )
    duration_tolerance_sec: int = Field(
        default=120, ge=0,
        description="【第二层·已废弃】旧版固定容差，仅为兼容旧配置保留，新逻辑使用 "
                    "duration_upper_ratio / duration_upper_min_sec。",
    )
    min_duration_sec: int = Field(
        default=5, ge=0,
        description="【第二层】视频短于此时长时跳过时长验证（避免误判预告片/分P）。",
    )

    # 第三层：关键词匹配
    keyword_threshold: float = Field(
        default=0.1, ge=0.0, le=1.0,
        description="【第三层】关键词命中率低于此值仅警告（不阻断）。ASR 误差可能导致命中率低。",
    )
    keyword_source: Literal["title", "desc", "both", "all"] = Field(
        default="title",
        description="【第三层】关键词来源。title=仅标题/desc=仅简介/both=标题+简介/all=全部含标签分区。",
    )

    @field_validator("min_subtitle_count")
    @classmethod
    def _min_count_positive(cls, v: int) -> int:
        if v < 1:
            raise ValueError("min_subtitle_count 必须 >= 1")
        return v


class RetryConfig(BaseModel):
    """重试机制配置。

    默认参数适用于「允许 5 次重试 + 总等待时间 ~3.75 分钟」的平衡点：
      - base_delay_sec=15s，指数退避 15s → 30s → 60s → 60s → 60s
      - 5 次重试总等待：15 + 30 + 60 + 60 + 60 = 225s ≈ 3.75 分钟
      - 考虑到 B 站 AI 字幕「串轨」问题常见但通常 2-3 次后能拿到正确内容，
        5 次是「足够冗余但不至于用户等待过久」的折中。
    """

    enabled: bool = Field(default=True, description="校验失败时是否自动重试。false=失败后不重试。")
    max_attempts: int = Field(
        default=5, ge=1, le=5,
        description="最大尝试次数（含首次）。例如 5=最多尝试 5 次。上限 5。",
    )
    base_delay_sec: float = Field(
        default=15.0, gt=0,
        description="重试基础延迟（秒）。指数退避：15s → 30s → 60s → 60s → 60s（受 max_delay_sec 限制）。",
    )
    exponential: bool = Field(
        default=True,
        description="是否使用指数退避。true=2^n 倍递增，false=线性递增。",
    )
    max_delay_sec: float = Field(
        default=60.0, gt=0,
        description="单次重试延迟上限（秒）。避免最后几次等太久。",
    )


class BatchConfig(BaseModel):
    """批量处理配置。"""

    max_concurrent: int = Field(
        default=2, ge=1, le=20,
        description="最大并发数。推荐 ≤3，竞高会触发 B 站限流（412）。",
    )
    process_interval_sec: float = Field(
        default=3.0, ge=0,
        description="两个视频之间的处理间隔（秒，反爬）。",
    )
    api_interval_sec: float = Field(
        default=1.0, ge=0,
        description="两个 API 请求之间的间隔（秒，反爬）。",
    )
    rate_limit_base_delay_sec: float = Field(
        default=15.0, gt=0,
        description="触发 412 限流后的基础退避延迟（秒）。",
    )
    rate_limit_max_retries: int = Field(
        default=3, ge=0, le=10,
        description="412 限流重试上限。",
    )


class HTTPConfig(BaseModel):
    """HTTP 客户端配置。"""

    timeout_sec: float = Field(
        default=15.0, gt=0,
        description="单次 HTTP 请求超时（秒）。",
    )
    user_agent: str = Field(
        default="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        description="HTTP User-Agent 字符串。避免默认值被 B 站拒绝。",
    )
    retry_status_codes: list[int] = Field(
        default_factory=lambda: [412, 429, 500, 502, 503, 504],
        description="需要自动重试的 HTTP 状态码列表。412=限流/429=频繁/5xx=服务异常。",
    )
    retry_max_attempts: int = Field(
        default=0, ge=0, le=20,
        description="HTTP 层重试次数上限（含首次）。0=自动（可重试状态码数 + 1）。",
    )
    retry_base_delay_sec: float = Field(
        default=1.0, gt=0,
        description="HTTP 层指数退避基础延迟（秒）。1.0 → 1s/2s/4s...（受 retry_max_delay_sec 封顶）。",
    )
    retry_max_delay_sec: float = Field(
        default=30.0, gt=0,
        description="HTTP 层单次重试等待上限（秒）。",
    )


class LoggingConfig(BaseModel):
    """日志配置。"""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO",
        description="日志级别。DEBUG=最详细/INFO=默认/WARNING=仅警告/ERROR=仅错误。",
    )
    format: Literal["console", "json"] = Field(
        default="console",
        description="输出格式。console=带颜色的可读文本/json=结构化（供其他工具 parse）。",
    )
    file: str | None = Field(
        default=None,
        description="日志输出文件路径。null=不输出到文件。示例：./logs/processor.log。"
                    "相对路径相对配置文件所在目录解析。",
    )

    @field_validator("file")
    @classmethod
    def _expand_log_file(cls, v: str | None) -> str | None:
        return _expand_only(v) if v else v


class StorageConfig(BaseModel):
    """存储配置。"""

    processed_db: str = Field(
        default="./data/processed.db",
        description="处理记录 SQLite 数据库路径。用于去重 + 状态跟踪 + 失败重试。"
                    "相对路径相对配置文件所在目录解析。",
    )

    @field_validator("processed_db")
    @classmethod
    def _expand_db_path(cls, v: str) -> str:
        return _expand_only(v)


# ============ 主配置 ============


class BilibiliProcessorConfig(BaseModel):
    """主配置类 - 所有子配置聚合。

    通过环境变量 BILIBILI_PROCESSOR_CONFIG 或显式参数指定配置文件路径。
    """

    # 必需
    cookie_file: str | None = Field(
        default=None,
        description="B 站 Cookie 文件路径（必需）。支持 Netscape/JSON/纯文本三种格式。"
                    "可使用浏览器插件（如「Get cookies.txt LOCALLY」）导出。"
                    "相对路径相对配置文件所在目录解析。",
    )

    # 运行时元信息（由 load_config 填充）：配置文件所在目录，作为相对路径解析基准
    config_dir: str = Field(default="", exclude=True, description="配置文件所在目录（相对路径解析基准）。")

    # 可选
    output: OutputConfig = Field(default_factory=OutputConfig, description="输出配置")
    validation: ValidationConfig = Field(default_factory=ValidationConfig, description="字幕校验配置")
    retry: RetryConfig = Field(default_factory=RetryConfig, description="重试配置")
    batch: BatchConfig = Field(default_factory=BatchConfig, description="批量处理配置")
    http: HTTPConfig = Field(default_factory=HTTPConfig, description="HTTP 客户端配置")
    logging: LoggingConfig = Field(default_factory=LoggingConfig, description="日志配置")
    storage: StorageConfig = Field(default_factory=StorageConfig, description="存储配置")

    @field_validator("cookie_file")
    @classmethod
    def _validate_cookie_file(cls, v: str | None) -> str | None:
        if v is None:
            return v
        # 仅展开 ~ 开头的路径，保留其他形式的原始值（避免 Windows 把 /tmp 转换为 \tmp）
        if v.startswith("~"):
            return str(Path(v).expanduser())
        return v


# ============ 加载函数 ============


def _find_config_file(explicit_path: str | Path | None = None) -> Path:
    """查找配置文件路径。

    顺序：
    1. 显式传入的路径
    2. 环境变量 BILIBILI_PROCESSOR_CONFIG
    3. 当前目录 ./config.yaml
    4. 当前目录 ./config.yml
    5. 当前目录 ./config.json
    6. skill 根目录 config.yaml
    """
    if explicit_path:
        path = Path(explicit_path).expanduser().resolve()
        if not path.exists():
            raise ConfigError(f"未找到指定的配置文件: {path}")
        return path

    env_path = os.environ.get("BILIBILI_PROCESSOR_CONFIG")
    if env_path:
        path = Path(env_path).expanduser().resolve()
        if not path.exists():
            raise ConfigError(f"未找到环境变量 BILIBILI_PROCESSOR_CONFIG 指向的文件: {path}")
        return path

    cwd_candidates = [Path.cwd() / "config.yaml", Path.cwd() / "config.yml", Path.cwd() / "config.json"]

    skill_dir = Path(__file__).resolve().parent.parent.parent
    skill_candidates = [skill_dir / "config.yaml", skill_dir / "config.yml", skill_dir / "config.json"]

    for candidate in cwd_candidates + skill_candidates:
        if candidate.exists():
            return candidate

    raise ConfigError(
        "未找到配置文件。请通过以下方式之一提供：\n"
        "  1. 显式传入 config_path 参数\n"
        "  2. 设置环境变量 BILIBILI_PROCESSOR_CONFIG\n"
        "  3. 在当前目录放置 config.yaml / config.yml / config.json\n"
        "  4. 在 skill 根目录放置 config.yaml"
    )


def _resolve_relative(value: str, base_dir: Path) -> str:
    """把相对路径按 base_dir 解析为绝对路径；绝对路径原样返回。"""
    p = Path(value).expanduser()
    if p.is_absolute():
        return str(p)
    return str((base_dir / p).resolve())


def _apply_env_overrides(data: dict) -> dict:
    """应用环境变量覆盖（不改动原 dict）。

    便于容器 / 多实例 / 其他 agent 在不改配置文件的前提下覆盖关键路径。
    """
    data = dict(data)

    env_cookie = os.environ.get("BILIBILI_PROCESSOR_COOKIE_FILE")
    if env_cookie:
        data["cookie_file"] = env_cookie

    env_output = os.environ.get("BILIBILI_PROCESSOR_OUTPUT_DIR")
    if env_output:
        output = dict(data.get("output") or {})
        output["save_dir"] = env_output
        data["output"] = output

    env_db = os.environ.get("BILIBILI_PROCESSOR_DB_PATH")
    if env_db:
        storage = dict(data.get("storage") or {})
        storage["processed_db"] = env_db
        data["storage"] = storage

    return data


def load_config(config_path: str | Path | None = None) -> BilibiliProcessorConfig:
    """加载并校验配置。

    Args:
        config_path: 配置文件路径（YAML 或 JSON），None 则自动查找。

    Returns:
        校验后的配置对象。其中 save_dir / processed_db / logging.file 一定是绝对路径：
        相对路径以**配置文件所在目录**为基准解析（不是 cwd），保证换目录调用时行为一致。

    Raises:
        ConfigError: 文件不存在、解析失败、schema 校验失败。
    """
    path = _find_config_file(config_path)

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"无法读取配置文件 {path}: {e}") from e

    try:
        if path.suffix.lower() in (".yaml", ".yml"):
            data = yaml.safe_load(raw_text)
        elif path.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            # 尝试 YAML（更宽松）
            data = yaml.safe_load(raw_text)

        if not isinstance(data, dict):
            raise ConfigError(f"配置文件根节点必须是对象，实际为 {type(data).__name__}")
    except (yaml.YAMLError, json.JSONDecodeError) as e:
        raise ConfigError(f"配置文件解析失败 {path}: {e}") from e

    # 相对路径解析基准 = 配置文件所在目录
    base_dir = path.parent
    data = _apply_env_overrides(data)

    try:
        config = BilibiliProcessorConfig.model_validate(data)
    except Exception as e:
        # pydantic 的 ValidationError 包含字段定位，友好展示
        raise ConfigError(f"配置校验失败:\n{e}") from e

    # 统一按 base_dir 解析相对路径（绝对路径不受影响）
    config.config_dir = str(base_dir)
    config.output.save_dir = _resolve_relative(config.output.save_dir, base_dir)
    config.storage.processed_db = _resolve_relative(config.storage.processed_db, base_dir)
    if config.cookie_file:
        config.cookie_file = _resolve_relative(config.cookie_file, base_dir)
    if config.logging.file:
        config.logging.file = _resolve_relative(config.logging.file, base_dir)

    return config


def generate_default_config(target_path: str | Path) -> None:
    """生成默认配置文件（YAML 格式）。"""
    target = Path(target_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    default = BilibiliProcessorConfig()
    yaml_content = yaml.dump(
        default.model_dump(mode="json", exclude_none=True),
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )

    header = """# Bilibili Content Processor - 配置文件
# 自动生成，可按需修改
# 详细字段说明参考 SKILL.md 或 config.example.yaml

"""

    target.write_text(header + yaml_content, encoding="utf-8")

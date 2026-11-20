"""环境依赖检测 - 启动时检查 Python 依赖 / 必需路径/权限，给出友好提示。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from .config import BilibiliProcessorConfig
from .logger import logger

# 运行时必需的第三方包（名称 -> 用途）
REQUIRED_PACKAGES: dict[str, str] = {
    "httpx": "HTTP 客户端",
    "pydantic": "配置 schema 校验",
    "tenacity": "重试装饰器",
    "loguru": "结构化日志",
    "yaml": "YAML 配置解析（pyyaml）",
    "click": "CLI 入口",
    "rich": "终端美化（click 依赖）",
}


@dataclass
class ValidationIssue:
    """单个检测问题。"""

    level: str  # "error" | "warning" | "info"
    code: str  # 错误码，例如 "COOKIE_NOT_SET"
    message: str  # 给用户看的友好提示
    fix: str = ""  # 修复建议


@dataclass
class EnvironmentReport:
    """环境检测报告。"""

    issues: list[ValidationIssue] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(i.level == "error" for i in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(i.level == "warning" for i in self.issues)

    def format(self) -> str:
        """格式化为可打印的报告。"""
        if not self.issues:
            return "✅ 环境检查通过"

        lines: list[str] = ["🔍 环境检测报告：", ""]
        for issue in self.issues:
            icon = {"error": "❌", "warning": "⚠️ ", "info": "ℹ️ "}.get(issue.level, "•")
            lines.append(f"{icon} [{issue.code}] {issue.message}")
            if issue.fix:
                lines.append(f"   💡 修复建议：{issue.fix}")
        return "\n".join(lines)


def check_python_deps() -> list[ValidationIssue]:
    """检测 Python 版本与运行依赖（缺失 / 版本冲突）。

    复用纯标准库诊断模块 ``_envcheck``，与 scripts/bootstrap.py 保持同一口径。
    正常经 run 脚本启动时，缺依赖会在 bootstrap 阶段（退出码 10）被拦下；
    本检测作为绕过 bootstrap 直接调用时的纵深防御。
    """
    from ._envcheck import self_diagnose, skill_dir

    issues: list[ValidationIssue] = []
    req_file = skill_dir() / "requirements.txt"
    diag = self_diagnose(req_file)
    status = diag.get("status")

    if status == "python_too_old":
        py = diag["python"]
        issues.append(
            ValidationIssue(
                level="error",
                code="PY_VERSION_TOO_OLD",
                message=f"Python 版本过低：当前 {py['version']}，需要 {py['min_required']}+",
                fix="安装/升级 Python 到 3.10+：https://www.python.org/downloads/（请在对话中确认处理方案）。",
            )
        )
        return issues

    if status == "missing_deps":
        issues.append(
            ValidationIssue(
                level="error",
                code="PY_DEPS_MISSING",
                message="缺少 Python 依赖: " + ", ".join(diag.get("missing", [])),
                fix="在对话中确认后执行 `pip install -r requirements.txt`（装到系统 Python）；"
                    "需要隔离可创建独立 venv。不会自动安装。",
            )
        )

    if status == "dependency_conflict":
        for c in diag.get("conflicts", []):
            issues.append(
                ValidationIssue(
                    level="error",
                    code="PY_DEP_VERSION_CONFLICT",
                    message=f"依赖版本冲突: {c['package']} 需要 {c['required']}，已装 {c['found']}",
                    fix="在对话中确认后升级 `pip install -r requirements.txt`；"
                        "或创建独立 venv 避免影响系统环境。",
                )
            )

    return issues


def check_cookie(config: BilibiliProcessorConfig) -> list[ValidationIssue]:
    """检测 Cookie 配置。"""
    issues: list[ValidationIssue] = []

    if not config.cookie_file:
        issues.append(
            ValidationIssue(
                level="error",
                code="COOKIE_NOT_SET",
                message="未配置 cookie_file",
                fix="在 config.yaml 中添加 cookie_file 字段指向你的 B 站 Cookie 文件。"
                    "可使用浏览器插件（如「Get cookies.txt LOCALLY」）从 www.bilibili.com 导出。",
            )
        )
        return issues

    path = Path(config.cookie_file)
    if not path.exists():
        issues.append(
            ValidationIssue(
                level="error",
                code="COOKIE_FILE_NOT_FOUND",
                message=f"Cookie 文件不存在: {path}",
                fix="确认路径是否正确，或重新导出 Cookie 文件。",
            )
        )
    elif not path.is_file():
        issues.append(
            ValidationIssue(
                level="error",
                code="COOKIE_PATH_NOT_FILE",
                message=f"Cookie 路径不是文件: {path}",
                fix="cookie_file 必须指向一个文件，而不是目录。",
            )
        )
    elif path.stat().st_size == 0:
        issues.append(
            ValidationIssue(
                level="error",
                code="COOKIE_FILE_EMPTY",
                message=f"Cookie 文件为空: {path}",
                fix="重新导出 Cookie 文件，确保包含 SESSDATA 字段。",
            )
        )
    else:
        # 检查文件内容是否包含 SESSDATA（弱校验，避免读入大文件）
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            if "SESSDATA" not in content:
                issues.append(
                    ValidationIssue(
                        level="warning",
                        code="COOKIE_MISSING_SESSDATA",
                        message=f"Cookie 文件中未找到 SESSDATA 字段: {path.name}",
                        fix="无法获取 AI 字幕（需要登录态）。请重新导出完整 Cookie。",
                    )
                )
            else:
                # 检查是否过期（简单启发：包含 sign 字段或常见过期标记）
                if "expired" in content.lower():
                    issues.append(
                        ValidationIssue(
                            level="warning",
                            code="COOKIE_MAYBE_EXPIRED",
                            message=f"Cookie 文件可能已过期: {path.name}",
                            fix="尝试重新登录 B 站并导出新 Cookie。",
                        )
                    )
        except OSError as e:
            issues.append(
                ValidationIssue(
                    level="error",
                    code="COOKIE_FILE_READ_ERROR",
                    message=f"无法读取 Cookie 文件: {e}",
                    fix="检查文件权限或重新导出。",
                )
            )

    return issues


def check_save_dir(config: BilibiliProcessorConfig) -> list[ValidationIssue]:
    """检测输出目录。"""
    issues: list[ValidationIssue] = []
    save_dir = Path(config.output.save_dir)

    try:
        save_dir.mkdir(parents=True, exist_ok=True)
        # 测试可写
        test_file = save_dir / ".write_test"
        try:
            test_file.write_text("test", encoding="utf-8")
            test_file.unlink()
        except OSError as e:
            issues.append(
                ValidationIssue(
                    level="error",
                    code="SAVE_DIR_NOT_WRITABLE",
                    message=f"输出目录不可写: {save_dir} ({e})",
                    fix="检查目录权限，或修改 output.save_dir 指向其他位置。",
                )
            )
    except OSError as e:
        issues.append(
            ValidationIssue(
                level="error",
                code="SAVE_DIR_CREATE_FAILED",
                message=f"无法创建输出目录: {save_dir} ({e})",
                fix="检查路径是否合法、是否有父目录的写入权限。",
            )
        )

    return issues


def check_storage(config: BilibiliProcessorConfig) -> list[ValidationIssue]:
    """检测 SQLite 存储路径。"""
    issues: list[ValidationIssue] = []
    db_path = Path(config.storage.processed_db)

    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # 测试可写
        conn = sqlite3.connect(str(db_path), timeout=10)
        conn.execute("CREATE TABLE IF NOT EXISTS _health_check (id INTEGER)")
        conn.execute("DROP TABLE _health_check")
        conn.close()
    except (sqlite3.Error, OSError) as e:
        issues.append(
            ValidationIssue(
                level="error",
                code="STORAGE_DB_ERROR",
                message=f"无法访问处理记录数据库: {db_path} ({e})",
                fix="检查 storage.processed_db 路径是否合法，目录是否有写入权限。",
            )
        )

    return issues


def check_formats(config: BilibiliProcessorConfig) -> list[ValidationIssue]:
    """检测输出格式配置。"""
    issues: list[ValidationIssue] = []
    formats = config.output.formats

    if not formats:
        issues.append(
            ValidationIssue(
                level="error",
                code="FORMATS_EMPTY",
                message="未配置任何字幕格式",
                fix="在 output.formats 中至少选择 1 种格式：srt / markdown / txt。",
            )
        )
    elif len(formats) > 3:
        issues.append(
            ValidationIssue(
                level="error",
                code="FORMATS_TOO_MANY",
                message=f"字幕格式最多选择 3 种，当前选择了 {len(formats)} 种: {formats}",
                fix="output.formats 最多 3 个元素。",
            )
        )
    else:
        valid = {"srt", "markdown", "txt"}
        invalid = [f for f in formats if f not in valid]
        if invalid:
            issues.append(
                ValidationIssue(
                    level="error",
                    code="FORMATS_INVALID",
                    message=f"包含不支持的字幕格式: {invalid}",
                    fix=f"output.formats 仅支持: {sorted(valid)}。",
                )
            )

    return issues


def validate_environment(
    config: BilibiliProcessorConfig,
    *,
    skip_cookie: bool = False,
    skip_storage: bool = False,
) -> EnvironmentReport:
    """检测运行环境。

    Args:
        config: 已加载的配置
        skip_cookie: 跳过 Cookie 检测（用于 cookie 校验本身）
        skip_storage: 跳过存储检测（用于 processed 子命令，可能 db 不存在也 OK）

    Returns:
        EnvironmentReport 对象，包含所有检测问题
    """
    report = EnvironmentReport()

    # 0. Python 依赖（最先查，缺依赖时后面都会连锁报错）
    report.issues.extend(check_python_deps())

    # 1. Cookie（最关键）
    if not skip_cookie:
        report.issues.extend(check_cookie(config))

    # 2. 输出格式（schema 已校验，这里做更友好提示）
    report.issues.extend(check_formats(config))

    # 3. 输出目录
    report.issues.extend(check_save_dir(config))

    # 4. 存储
    if not skip_storage:
        report.issues.extend(check_storage(config))

    return report


def print_report(report: EnvironmentReport) -> None:
    """打印环境检测报告。"""
    if not report.issues:
        logger.info("✅ 环境检查通过")
        return

    for issue in report.issues:
        if issue.level == "error":
            logger.error(f"[{issue.code}] {issue.message}")
        elif issue.level == "warning":
            logger.warning(f"[{issue.code}] {issue.message}")
        else:
            logger.info(f"[{issue.code}] {issue.message}")
        if issue.fix:
            logger.info(f"   💡 修复建议：{issue.fix}")

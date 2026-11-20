"""CLI 入口 - 基于 click。

命令：
  process  - 单视频字幕下载
  batch    - 批量字幕下载
  cookie   - Cookie 校验
  config   - 配置管理（init/show/validate）
  processed- 处理记录查询（list/reset/stats）
  doctor   - 环境自检（依赖 / Cookie / 目录 / 数据库 / 解析后的路径）

机器可读输出（供 agent / 其他 skill 集成）：
  所有子命令支持 `--json`，stdout 只输出一个 JSON 对象，日志走 stderr。
  约定：`{"ok": <bool>, ...}`，失败时 `error` 字段给出原因。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Windows GBK 终端兼容性：强制 UTF-8 输出
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import click

from . import __version__
from .batch import run_batch_sync
from .config import generate_default_config, load_config
from .cookie import load_cookie
from .exceptions import BilibiliProcessorError
from .logger import configure_logger
from .models import ProcessResult
from .storage import ProcessedStore
from .subtitle import process_video_sync
from .validate import print_report, validate_environment


def _emit_json(payload: dict[str, Any]) -> None:
    """把机器可读结果写到 stdout（唯一输出，便于下游 json.loads）。"""
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _fail(message: str, *, as_json: bool, code: int = 1, error_type: str = "error") -> None:
    if as_json:
        _emit_json({"ok": False, "error_type": error_type, "error": message})
    else:
        click.echo(click.style(f"❌ {message}", fg="red"))
    sys.exit(code)


def _setup_logging(config) -> None:
    configure_logger(
        level=config.logging.level,
        format=config.logging.format,
        file=config.logging.file,
    )


def _check_environment(
    config,
    *,
    skip_cookie: bool = False,
    skip_storage: bool = False,
    as_json: bool = False,
) -> None:
    """检测环境依赖。有错误时打印报告并退出（--json 模式下输出结构化 JSON）。

    Args:
        config: 已加载的配置
        skip_cookie: 跳过 Cookie 检测（用于 cookie 子命令）
        skip_storage: 跳过存储检测（用于 processed 子命令）
        as_json: 以机器可读 JSON 报错（供 agent / 下游 skill 解析）
    """
    report = validate_environment(config, skip_cookie=skip_cookie, skip_storage=skip_storage)
    if report.has_errors:
        if as_json:
            _emit_json({
                "ok": False,
                "error_type": "environment",
                "error": "环境检测未通过",
                "issues": [
                    {"level": i.level, "code": i.code, "message": i.message, "fix": i.fix}
                    for i in report.issues
                ],
            })
            sys.exit(1)
        print_report(report)
        click.echo()
        click.echo(click.style("❌ 环境检测发现问题，请按上方提示修复后重试", fg="red", bold=True))
        sys.exit(1)
    elif report.has_warnings:
        print_report(report)
    # 无问题时静默通过


def _print_result(result: ProcessResult) -> None:
    """美化打印单视频处理结果。"""
    click.echo()
    click.echo("=" * 60)
    if result.success:
        if result.requires_review:
            # 保存成功但需人工 review
            click.echo(click.style(f"⚠️ {result.title}（需人工确认）", fg="yellow", bold=True))
        else:
            click.echo(click.style(f"✅ {result.title}", fg="green", bold=True))
        click.echo(
            f"BV号: {result.bvid} | UP主: {result.author} | "
            f"字幕: {result.subtitle_count}条 ({result.subtitle_type})"
        )
        click.echo(f"尝试次数: {result.attempts}")
        if result.validation:
            v = result.validation
            color = "yellow" if v.warnings else "green"
            click.echo(click.style(f"字幕校验: {v.score * 100:.0f}% - {v.reason}", fg=color))
            for w in v.warnings:
                click.echo(click.style(f"   ⚠️  {w}", fg="yellow"))
        if result.requires_review:
            click.echo()
            click.echo(click.style("🟡 保存成功但需要人工确认：", fg="yellow", bold=True))
            click.echo(click.style("   字幕文件已保存到最终目录，但关键词匹配度较低，", fg="yellow"))
            click.echo(click.style("   请手动打开文件确认内容是否正确（可能是 AI 识别错误）。", fg="yellow"))
        if result.preview_lines:
            click.echo("\n📝 字幕预览:")
            for line in result.preview_lines:
                click.echo(f"   {line}")
        click.echo("\n📁 输出文件:")
        for fmt, path in result.files.items():
            click.echo(f"   📄 {Path(path).name}  ({fmt})")
    else:
        click.echo(click.style(f"❌ {result.title or result.bvid}", fg="red", bold=True))
        click.echo(f"错误: {result.error}")
        click.echo(f"尝试次数: {result.attempts}")
        if result.retry_files:
            click.echo("\n⚠️ 中间产物已保留在临时目录（未写入最终目录，请手动检查）:")
            for files in result.retry_files:
                for path_str in files.values():
                    click.echo(f"   📄 {path_str}")
    click.echo("=" * 60)


@click.group()
@click.version_option(version=__version__, prog_name="bilibili-processor")
def cli() -> None:
    """Bilibili Content Processor - B 站视频字幕处理工具。"""


# ============ process ============


@cli.command()
@click.argument("bvid")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--no-confirm", is_flag=True, help="跳过确认")
@click.option("--output", "-o", type=click.Path(), help="覆盖配置中的输出目录")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON（供 agent / 其他 skill 调用）")
def process(bvid: str, config_path: str | None, no_confirm: bool, output: str | None, as_json: bool) -> None:
    """处理单个视频。"""
    try:
        config = load_config(config_path)
        if output:
            config.output.save_dir = str(Path(output).expanduser().resolve())
        _setup_logging(config)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    # 环境检测（Cookie + 目录 + 存储）
    _check_environment(config, as_json=as_json)

    if not no_confirm and not as_json:
        click.echo(f"\n📋 即将处理视频: {bvid}")
        if not click.confirm("是否继续？", default=True):
            click.echo("已取消")
            return

    # 默认创建 processed_store，写入 SQLite
    store = ProcessedStore(config.storage.processed_db)
    result = process_video_sync(bvid, config, processed_store=store)

    if as_json:
        _emit_json({"ok": result.success, "command": "process", "result": result.model_dump(mode="json")})
    else:
        _print_result(result)
    sys.exit(0 if result.success else 1)


# ============ batch ============


@cli.command()
@click.argument("bvids", nargs=-1)
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--file", "file_path", type=click.Path(exists=True), help="从文件读取 BV 号列表")
@click.option("--concurrent", type=int, help="覆盖配置中的并发数")
@click.option("--force", is_flag=True, help="强制重新处理（包括已成功的）")
@click.option("--quiet", is_flag=True, help="静默模式（不打印每个视频的进度）")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON（供 agent / 其他 skill 调用）")
def batch(
    bvids: tuple[str, ...],
    config_path: str | None,
    file_path: str | None,
    concurrent: int | None,
    force: bool,
    quiet: bool,
    as_json: bool,
) -> None:
    """批量处理多个视频。"""
    try:
        config = load_config(config_path)
        if concurrent:
            config.batch.max_concurrent = concurrent
        _setup_logging(config)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    # 环境检测（Cookie + 目录 + 存储）
    _check_environment(config, as_json=as_json)

    if not bvids and not file_path:
        _fail("请提供 BV 号或 --file 参数", as_json=as_json, error_type="bad_args")

    def on_progress(event: dict) -> None:
        if quiet or as_json:
            return
        event_name = event.get("event", "")
        if event_name == "worker_start":
            click.echo(
                f"[{event.get('completed', 0) + 1}/{event.get('total', 0)}] "
                f"▶️  {event.get('title', '')} ({event.get('bvid', '')})"
            )
        elif event_name == "attempt_start":
            click.echo(f"   🔄 尝试 {event.get('attempt')}/{event.get('max_attempts')}")

    summary = run_batch_sync(
        list(bvids),
        config,
        file_path=file_path,
        on_progress=on_progress if not (quiet or as_json) else None,
        force=force,
    )

    if as_json:
        _emit_json({"ok": summary.failed == 0, "command": "batch", "summary": summary.model_dump(mode="json")})
    else:
        click.echo()
        click.echo(click.style(
            f"📊 批量完成: 总 {summary.total} | 成功 {summary.success} | "
            f"需人工确认 {summary.needs_review} | 失败 {summary.failed} | "
            f"跳过 {summary.skipped} | 重试过 {summary.retried} | 耗时 {summary.duration_sec:.1f}s",
            bold=True,
        ))
    sys.exit(0 if summary.failed == 0 else 2)


# ============ cookie ============


@cli.command()
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def cookie(config_path: str | None, as_json: bool) -> None:
    """校验 Cookie 有效性。"""
    try:
        config = load_config(config_path)
        _setup_logging(config)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    if not config.cookie_file:
        _fail("未配置 cookie_file", as_json=as_json, error_type="cookie_not_set")

    payload: dict[str, Any] = {"ok": False, "command": "cookie", "cookie_file": config.cookie_file}

    try:
        cookie_str = load_cookie(config.cookie_file)
        payload["parsed_length"] = len(cookie_str)
        payload["has_sessdata"] = "SESSDATA" in cookie_str
        if not as_json:
            click.echo(click.style(f"✅ Cookie 解析成功（长度 {len(cookie_str)}）", fg="green"))
            if "SESSDATA" in cookie_str:
                click.echo("✅ 包含 SESSDATA 字段")
            else:
                click.echo(click.style("⚠️ 未找到 SESSDATA 字段", fg="yellow"))
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="cookie_parse_error")

    # API 校验（如果能联网）
    from .api import BilibiliAPI, run_sync

    async def check() -> None:
        async with BilibiliAPI(config.http, load_cookie(config.cookie_file)) as api:
            info = await api.validate_cookie()
            payload["valid"] = info.valid
            payload["uname"] = info.uname
            payload["uid"] = info.uid
            payload["reason"] = info.reason
            payload["ok"] = info.valid
            if as_json:
                return
            if info.valid:
                click.echo(click.style(f"✅ Cookie 有效：{info.uname} (UID: {info.uid})", fg="green"))
            else:
                click.echo(click.style(f"❌ Cookie 无效：{info.reason}", fg="red"))

    try:
        run_sync(check())
    except Exception as e:  # 网络不可用时不阻断（本地解析已通过）
        detail = str(e) or repr(e)
        payload["api_check"] = f"failed: {detail}"
        payload["valid"] = None
        payload["reason"] = f"api_unreachable: {detail}"
        if not as_json:
            click.echo(click.style(f"⚠️ API 校验失败（网络不通，未能确认登录态）：{detail}", fg="yellow"))

    if as_json:
        _emit_json(payload)
    sys.exit(0 if payload.get("ok") else 1)


# ============ config ============


@cli.group()
def config() -> None:
    """配置管理。"""


@config.command("init")
@click.argument("target_path", type=click.Path())
def config_init(target_path: str) -> None:
    """生成默认配置文件。"""
    try:
        generate_default_config(target_path)
        click.echo(click.style(f"✅ 配置文件已生成: {target_path}", fg="green"))
    except Exception as e:
        click.echo(click.style(f"❌ 生成失败: {e}", fg="red"))
        sys.exit(1)


@config.command("show")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
def config_show(config_path: str | None) -> None:
    """显示当前配置（解析后，含路径解析结果）。"""
    try:
        config = load_config(config_path)
        data = config.model_dump(mode="json")
        data["config_dir"] = config.config_dir
        click.echo(json.dumps(data, indent=2, ensure_ascii=False))
    except BilibiliProcessorError as e:
        click.echo(click.style(f"❌ {e.message}", fg="red"))
        sys.exit(1)


@config.command("validate")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def config_validate(config_path: str | None, as_json: bool) -> None:
    """校验配置文件合法性。"""
    try:
        config = load_config(config_path)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    if as_json:
        _emit_json({
            "ok": True,
            "command": "config.validate",
            "config_dir": config.config_dir,
            "cookie_file": config.cookie_file,
            "save_dir": config.output.save_dir,
            "formats": config.output.formats,
            "processed_db": config.storage.processed_db,
        })
        return

    click.echo(click.style("✅ 配置校验通过", fg="green"))
    click.echo(f"   配置目录(相对路径基准): {config.config_dir}")
    click.echo(f"   cookie_file: {config.cookie_file or '(未设置)'}")
    click.echo(f"   save_dir: {config.output.save_dir}")
    click.echo(f"   formats: {', '.join(config.output.formats)}")
    click.echo(f"   processed_db: {config.storage.processed_db}")


# ============ processed ============


@cli.group()
def processed() -> None:
    """处理记录管理。"""


@processed.command("list")
@click.option(
    "--status",
    type=click.Choice(["success", "failed", "exhausted", "skipped", "needs_review"]),
    help="按状态过滤",
)
@click.option("--limit", default=20, help="最多显示数量")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def processed_list(status: str | None, limit: int, config_path: str | None, as_json: bool) -> None:
    """列出处理记录。"""
    try:
        config = load_config(config_path)
        store = ProcessedStore(config.storage.processed_db)
        records = store.list_records(status=status, limit=limit)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    if as_json:
        _emit_json({"ok": True, "command": "processed.list", "count": len(records), "records": records})
        return

    if not records:
        click.echo("📭 暂无处理记录")
        return
    click.echo(f"\n📋 处理记录 (共 {len(records)} 条):\n")
    for r in records:
        icon = {
            "success": "✅",
            "needs_review": "⚠️ ",
            "failed": "🔁",
            "exhausted": "❌",
            "skipped": "⏭️",
        }.get(r["status"], "•")
        click.echo(f"  {icon} {r.get('title') or r['bvid']} ({r['bvid']})")
        click.echo(f"     {r['processed_at']} | status={r['status']} | retry={r['retry_count']}")
        if r.get("error"):
            click.echo(f"     error: {r['error'][:80]}")
        click.echo()


@processed.command("stats")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def processed_stats(config_path: str | None, as_json: bool) -> None:
    """统计各状态数量。"""
    try:
        config = load_config(config_path)
        store = ProcessedStore(config.storage.processed_db)
        stats = store.stats()
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    if as_json:
        _emit_json({"ok": True, "command": "processed.stats", "db": config.storage.processed_db,
                    "total": sum(stats.values()), "stats": stats})
        return

    click.echo("\n📊 处理记录统计:\n")
    total = sum(stats.values())
    for status, count in stats.items():
        pct = count / total * 100 if total else 0
        click.echo(f"   {status:12s} {count:5d} ({pct:.1f}%)")
    click.echo(f"   {'total':12s} {total:5d}")


@processed.command("reset")
@click.argument("bvid")
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def processed_reset(bvid: str, config_path: str | None, as_json: bool) -> None:
    """重置某视频的处理记录。"""
    try:
        config = load_config(config_path)
        store = ProcessedStore(config.storage.processed_db)
        removed = store.reset(bvid)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    if as_json:
        _emit_json({"ok": removed, "command": "processed.reset", "bvid": bvid, "removed": removed})
        return

    if removed:
        click.echo(click.style(f"✅ 已重置: {bvid}", fg="green"))
    else:
        click.echo(click.style(f"⚠️ 记录不存在: {bvid}", fg="yellow"))


# ============ doctor ============


@cli.command()
@click.option("--config", "config_path", type=click.Path(), help="配置文件路径")
@click.option("--json", "as_json", is_flag=True, help="输出机器可读 JSON")
def doctor(config_path: str | None, as_json: bool) -> None:
    """环境自检：Python 依赖 / Cookie / 输出目录 / 数据库 / 解析后的实际路径。

    换机、换平台后第一步先跑这个。
    """
    payload: dict[str, Any] = {"ok": False, "command": "doctor", "version": __version__}

    try:
        config = load_config(config_path)
    except BilibiliProcessorError as e:
        _fail(e.message, as_json=as_json, error_type="config_error")

    report = validate_environment(config, skip_cookie=False, skip_storage=False)

    payload["config_dir"] = config.config_dir
    payload["cookie_file"] = config.cookie_file
    payload["save_dir"] = config.output.save_dir
    payload["processed_db"] = config.storage.processed_db
    payload["formats"] = config.output.formats
    payload["issues"] = [
        {"level": i.level, "code": i.code, "message": i.message, "fix": i.fix} for i in report.issues
    ]
    payload["ok"] = not report.has_errors

    if as_json:
        _emit_json(payload)
        sys.exit(0 if payload["ok"] else 1)

    click.echo(f"🩺 bilibili-content-processor {__version__} 环境自检\n")
    click.echo(f"   配置目录(相对路径基准): {config.config_dir}")
    click.echo(f"   Cookie 文件: {config.cookie_file or '(未设置)'}")
    click.echo(f"   字幕输出目录: {config.output.save_dir}")
    click.echo(f"   处理记录库: {config.storage.processed_db}")
    click.echo(f"   输出格式: {', '.join(config.output.formats)}\n")
    if report.issues:
        print_report(report)
    else:
        click.echo(click.style("✅ 环境检查通过", fg="green"))
    sys.exit(0 if payload["ok"] else 1)


# ============ 入口 ============


def main() -> None:
    cli()


if __name__ == "__main__":
    main()

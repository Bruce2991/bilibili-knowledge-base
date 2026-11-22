"""字幕核心处理 - 下载 + 三层校验 + 格式化输出。

设计要点：
- 单一入口 process_video()，被 SDK / CLI / batch 共用
- 同步包装 + 异步核心（CLI 用 sync，SDK 用 async）
- 重试策略：tenacity 装饰器，自动处理 412/429
- 三层校验：异常检测（阻断）→ 时长验证（重试）→ 关键词匹配（警告）
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .api import BilibiliAPI
from .config import BilibiliProcessorConfig
from .cookie import load_cookie
from .exceptions import (
    APIError,
    CookieError,
    EmptySubtitleError,
    NeedLoginError,
    NoSubtitleError,
    RateLimitError,
    SubtitleAnomalyError,
    SubtitleDurationMismatchError,
    SubtitleError,
    VideoNotFoundError,
)
from .formatters import safe_filename, to_markdown, to_plain_text, to_srt
from .logger import logger
from .models import (
    AnomalyCheckResult,
    DurationCheckResult,
    KeywordCheckResult,
    ProcessResult,
    SubtitleItem,
    SubtitleTrack,
    ValidationResult,
    VideoInfo,
)
from .storage import ProcessedStore

ProgressCallback = Callable[[dict[str, Any]], None]


# ============ 校验函数（独立可测） ============


def detect_anomalies(items: list[SubtitleItem], config) -> AnomalyCheckResult:
    """第一层：异常检测（阻断）。"""
    issues: list[str] = []
    total = len(items)

    if total == 0:
        return AnomalyCheckResult(ok=False, issues=["字幕内容为空"])

    if total < config.validation.min_subtitle_count:
        issues.append(f"字幕条数过少（{total}条 < {config.validation.min_subtitle_count}）")

    contents = [item.content for item in items]
    unique_count = len(set(contents))
    repeat_ratio = 1 - (unique_count / total)
    if repeat_ratio > config.validation.max_repeat_ratio:
        issues.append(f"重复内容过多（{repeat_ratio * 100:.0f}% > {config.validation.max_repeat_ratio * 100:.0f}%）")

    all_text = "".join(contents)
    if all_text:
        # 有效字符 = 中文 + 英文 + 数字 + 空白 + ASCII 标点（排除 CJK 标点等生僻字符）
        valid_chars = re.findall(r"[\u4e00-\u9fa5a-zA-Z0-9\s\.,!?;:'\"()\[\]{}\-_+=/\\<>@#$%^&*`~]", all_text)
        garbled_ratio = 1 - (len(valid_chars) / len(all_text))
        if garbled_ratio > config.validation.max_garbled_ratio:
            issues.append(f"疑似乱码（{garbled_ratio * 100:.0f}% 无效字符）")

    # 时间戳递增
    for i in range(1, total):
        if items[i].from_ < items[i - 1].from_ or items[i].to < items[i - 1].to:
            issues.append("时间戳不递增")
            break

    long_lines = [item for item in items if len(item.content) > config.validation.max_line_length]
    if long_lines and len(long_lines) > total * 0.3:
        issues.append(f"超长字幕过多（{len(long_lines)}条）")

    return AnomalyCheckResult(ok=len(issues) == 0, issues=issues)


def check_duration(items: list[SubtitleItem], video_duration: int, config) -> DurationCheckResult:
    """第二层：比例制时长校验（触发轨道轮换 / 重试）。

    模型（参考 Bilibili-Obsidian-Clipper 浏览器扩展）：
      - 上界：字幕全局最大时间 > 视频时长 + max(最小绝对容差, 视频时长×比例) → too_long
      - 下界：覆盖率（字幕最大时间/视频时长）低于按视频时长分级的阈值 → too_short
      - 全局检查所有条目的 from/to，而非只看最后一条，避免末条异常漏检
    """
    vc = config.validation
    if not vc.duration_enabled:
        return DurationCheckResult(ok=True, reason="disabled")

    if not items:
        return DurationCheckResult(ok=False, reason="empty_subtitle")

    vd = float(video_duration)
    if vd <= 0:
        return DurationCheckResult(ok=False, reason="no_video_duration")

    if vd < vc.min_duration_sec:
        return DurationCheckResult(ok=True, reason="video_too_short_skipped", video_duration=vd)

    # 全局最大时间（from 与 to 都纳入）
    max_end = 0.0
    for item in items:
        if item.to > max_end:
            max_end = item.to
        if item.from_ > max_end:
            max_end = item.from_

    coverage = max_end / vd
    diff = max_end - vd

    # 上界
    upper_tolerance = max(vc.duration_upper_min_sec, vd * vc.duration_upper_ratio)
    if max_end > vd + upper_tolerance:
        return DurationCheckResult(
            ok=False, subtitle_end=max_end, video_duration=vd,
            diff=diff, coverage=coverage, reason="too_long",
        )

    # 下界：覆盖率分级（阈值 key 降序，命中第一个 vd >= key）
    min_coverage = 0.0
    for threshold in sorted(vc.coverage_thresholds, reverse=True):
        if vd >= float(threshold):
            min_coverage = vc.coverage_thresholds[threshold]
            break
    if min_coverage > 0 and max_end < vd * min_coverage:
        return DurationCheckResult(
            ok=False, subtitle_end=max_end, video_duration=vd,
            diff=diff, coverage=coverage, reason="too_short",
        )

    return DurationCheckResult(
        ok=True, subtitle_end=max_end, video_duration=vd,
        diff=diff, coverage=coverage, reason="duration_match",
    )


def _extract_keywords(text: str, max_keywords: int = 10) -> list[str]:
    """提取关键词（中文 2-4 字短语 + 英文 3+ 字符）。"""
    if not text:
        return []
    clean = re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9\s]", " ", text)
    clean = re.sub(r"\s+", " ", clean).strip()

    words: list[str] = []
    chinese_segments = re.findall(r"[\u4e00-\u9fa5]{2,4}", clean)
    if chinese_segments:
        seen: set[str] = set()
        for seg in chinese_segments:
            if seg not in seen:
                seen.add(seg)
                words.append(seg)
                if len(words) >= max_keywords:
                    break

    if len(words) < 5:
        english_words = re.findall(r"[a-zA-Z]{3,}", clean)
        seen_en: set[str] = set()
        for w in english_words:
            wl = w.lower()
            if wl not in seen_en:
                seen_en.add(wl)
                words.append(wl)
                if len(words) >= max_keywords:
                    break

    return words


def check_keywords(items: list[SubtitleItem], video_info: VideoInfo, config) -> KeywordCheckResult:
    """第三层：关键词匹配（仅警告）。"""
    if not config.validation.enabled:
        return KeywordCheckResult(score=-1, keywords=[], matched=[])

    keywords: list[str] = []
    src = config.validation.keyword_source
    if src in ("title", "both", "all"):
        keywords.extend(_extract_keywords(video_info.title))
    if src in ("desc", "both", "all") and video_info.desc:
        keywords.extend(_extract_keywords(video_info.desc))
    if src == "all" and video_info.tname:
        keywords.append(video_info.tname)
    if video_info.tag:
        tags = [t.strip() for t in re.split(r"[,，]", video_info.tag) if t.strip()]
        keywords.extend(tags)

    # 去重 + 过滤短关键词（保留 >= 2 字符，避免过滤掉有意义的双字词）
    unique_keywords = list(dict.fromkeys(keywords))
    filtered = [kw for kw in unique_keywords if len(kw) >= 2]

    if len(filtered) < 2:
        return KeywordCheckResult(score=-1, keywords=filtered[:5], matched=[])

    subtitle_text = " ".join(item.content for item in items)
    matched = [kw for kw in filtered if kw in subtitle_text]
    score = len(matched) / len(filtered)

    warning: str | None = None
    if score < config.validation.keyword_threshold:
        warning = (
            f"关键词匹配度低（{score * 100:.0f}% < {config.validation.keyword_threshold * 100:.0f}%，"
            f"ASR 识别误差可能导致）"
        )

    return KeywordCheckResult(
        score=score,
        keywords=filtered[:5],
        matched=matched[:5],
        warning=warning,
    )


def validate_subtitle(items: list[SubtitleItem], video_info: VideoInfo, config) -> ValidationResult:
    """三层校验综合。

    返回结果中：
      - passed=False：异常检测失败，不保存（会触发重试）
      - passed=True, requires_review=True：保存成功但需人工 review（例如关键词匹配度低）
      - passed=True, requires_review=False：完全自动通过
    """
    anomaly = detect_anomalies(items, config)
    duration = check_duration(items, video_info.duration, config)
    keyword = check_keywords(items, video_info, config) if config.validation.enabled else None

    warnings: list[str] = []
    if not anomaly.ok:
        warnings.append(f"异常检测: {anomaly.summary}")
    if not duration.ok:
        warnings.append(
            f"时长不匹配：字幕结束于 {duration.subtitle_end:.1f}s，视频 {duration.video_duration}s"
        )
    if keyword and keyword.warning:
        warnings.append(keyword.warning)

    # 综合分（优先级：时长匹配 > 关键词匹配 > 默认）
    if duration.ok:
        score = 1.0
        reason = "duration_match"
    elif keyword and keyword.score >= config.validation.keyword_threshold:
        score = keyword.score
        reason = "keyword_match_fallback"
    elif keyword and keyword.score >= 0:
        score = keyword.score
        reason = "low_keyword_match"
    else:
        score = 0.5
        reason = "passed_with_warnings"

    # 是否需要人工 review（关键词匹配度低）
    requires_review = False
    review_reasons: list[str] = []
    if keyword and keyword.warning:  # keyword.warning 已表达「命中率低于阈值」
        requires_review = True
        review_reasons.append(
            f"关键词匹配度低（{keyword.score * 100:.0f}% < {config.validation.keyword_threshold * 100:.0f}%），"
            f"字幕内容可能与标题/简介不匹配"
        )
    # 时长不匹配但保存了（重试耗尽）也需要人工 review
    if not duration.ok and duration.reason != "disabled":
        requires_review = True
        review_reasons.append(
            f"字幕时长与视频时长严重不匹配（差异 {duration.diff:.0f}s）"
        )

    return ValidationResult(
        passed=anomaly.ok,  # 只在异常检测失败时才 False
        score=score,
        reason=reason,
        anomaly=anomaly,
        duration=duration,
        keyword=keyword,
        warnings=warnings,
        requires_review=requires_review,
    )


# ============ 字幕保存 ============


def save_subtitle_files(
    items: list[SubtitleItem],
    video_info: VideoInfo,
    subtitle_type: str,
    output_dir: str | Path,
    config: BilibiliProcessorConfig,
    suffix: str = "",
) -> dict[str, str]:
    """保存字幕到多格式文件（写到指定目录，不做中间过程）。

    注意：推荐调用 save_subtitle_to_temp + promote_temp_to_final 实现
    “中间过程临时存储 → 完成后移到最终目录” 的原子保存流程。
    本函数保留是为了 CLI/测试使用，会直接写入到 output_dir。
    """
    output_dir = Path(output_dir).expanduser().resolve()
    author_dir = (
        output_dir / safe_filename(video_info.author)
        if config.output.organize_by_uploader
        else output_dir
    )
    author_dir.mkdir(parents=True, exist_ok=True)

    return _write_files(items, video_info, subtitle_type, author_dir, config, suffix)


def _write_files(
    items: list[SubtitleItem],
    video_info: VideoInfo,
    subtitle_type: str,
    target_dir: Path,
    config: BilibiliProcessorConfig,
    suffix: str = "",
    needs_review: bool = False,
) -> dict[str, str]:
    """实际的文件写入逻辑（供 save_subtitle_files / save_subtitle_to_temp 共用）。"""
    base_name = safe_filename(video_info.title, config.output.max_title_length) + suffix
    saved: dict[str, str] = {}

    encoding = "utf-8-sig" if config.output.encoding == "utf-8-bom" else "utf-8"
    bom_prefix = "\ufeff" if config.output.encoding == "utf-8-bom" else ""

    if "srt" in config.output.formats:
        path = target_dir / f"{base_name}.srt"
        path.write_text(bom_prefix + to_srt(items), encoding=encoding)
        saved["srt"] = str(path)

    if "markdown" in config.output.formats:
        path = target_dir / f"{base_name}.md"
        path.write_text(
            bom_prefix + to_markdown(items, video_info, subtitle_type, needs_review=needs_review),
            encoding=encoding,
        )
        saved["markdown"] = str(path)

    if "txt" in config.output.formats:
        path = target_dir / f"{base_name}.txt"
        path.write_text(bom_prefix + to_plain_text(items), encoding=encoding)
        saved["txt"] = str(path)

    return saved


def save_subtitle_to_temp(
    items: list[SubtitleItem],
    video_info: VideoInfo,
    subtitle_type: str,
    config: BilibiliProcessorConfig,
    *,
    temp_root: Path | None = None,
    attempt: int = 1,
    needs_review: bool = False,
) -> dict[str, str]:
    """保存字幕到临时目录（中间状态，不进入最终输出目录）。

    临时目录位置：
      - 默认：{save_dir}/.tmp/{bvid}_{attempt}/
      - 可通过 temp_root 覆盖（测试用）

    Args:
        items: 字幕条目列表
        video_info: 视频信息
        subtitle_type: 原生/AI
        config: 配置
        temp_root: 自定义临时根目录（None 则用默认）
        attempt: 重试序号（用于子目录名区分）
        needs_review: 是否需要人工 review（影响 Markdown 头部）

    Returns:
        保存的文件路径字典 {format: path}
    """
    save_dir = Path(config.output.save_dir).expanduser().resolve()
    if temp_root is None:
        temp_root = save_dir / ".tmp"

    temp_root.mkdir(parents=True, exist_ok=True)
    temp_subdir = temp_root / f"{video_info.bvid}_attempt{attempt}"
    temp_subdir.mkdir(parents=True, exist_ok=True)

    return _write_files(items, video_info, subtitle_type, temp_subdir, config, needs_review=needs_review)


def promote_temp_to_final(
    temp_files: dict[str, str],
    video_info: VideoInfo,
    config: BilibiliProcessorConfig,
) -> dict[str, str]:
    """把临时文件原子地移到最终目录。

    移动成功后，中间临时目录会被清理。

    Args:
        temp_files: save_subtitle_to_temp 返回的文件路径字典
        video_info: 视频信息（用于确定作者子目录）
        config: 配置

    Returns:
        移动后的最终文件路径字典 {format: path}
    """
    save_dir = Path(config.output.save_dir).expanduser().resolve()
    author_dir = (
        save_dir / safe_filename(video_info.author)
        if config.output.organize_by_uploader
        else save_dir
    )
    author_dir.mkdir(parents=True, exist_ok=True)

    final_files: dict[str, str] = {}
    for fmt, temp_path_str in temp_files.items():
        temp_path = Path(temp_path_str)
        if not temp_path.exists():
            logger.warning(f"临时文件不存在，跳过: {temp_path}")
            continue
        final_path = author_dir / temp_path.name
        # 跨盘移动不能直接 rename，使用 shutil.move
        import shutil
        shutil.move(str(temp_path), str(final_path))
        final_files[fmt] = str(final_path)

    # 清理空的临时子目录（带重试序号的）
    temp_root = save_dir / ".tmp"
    for subdir in temp_root.glob(f"{video_info.bvid}_attempt*"):
        # 删除空目录（如果还有其他文件说明是并发任务，不删）
        with contextlib.suppress(OSError):
            subdir.rmdir()

    # 如果 .tmp 根目录为空，一并清理（保持 save_dir 干净）；非空则保留（可能还有并发任务）
    with contextlib.suppress(OSError):
        temp_root.rmdir()

    return final_files


def cleanup_temp_files(temp_files: dict[str, str] | list[dict[str, str]]) -> None:
    """清理临时文件（中间状态校验失败时调用）。

    Args:
        temp_files: 单个文件字典或文件字典列表
    """
    if not temp_files:
        return
    file_dicts = temp_files if isinstance(temp_files, list) else [temp_files]
    for file_dict in file_dicts:
        for path_str in file_dict.values():
            path = Path(path_str)
            if path.exists():
                try:
                    path.unlink()
                except OSError as e:
                    logger.warning(f"删除临时文件失败 {path}: {e}")
        # 尝试移除空的临时子目录；若 .tmp 根目录也随之变空则一并清理
        # （非空则保留：可能还有其他并发任务的临时文件）
        for path_str in file_dict.values():
            parent = Path(path_str).parent
            if not (parent.name.startswith(("BV", "bv")) and parent.exists()):
                continue
            with contextlib.suppress(OSError):
                parent.rmdir()
            with contextlib.suppress(OSError):
                if parent.parent.name == ".tmp":
                    parent.parent.rmdir()


# ============ 轨道排序与逐轨道校验 ============


def _is_chinese(lan: str, lan_doc: str) -> bool:
    lan = lan.lower()
    return (
        lan in ("zh", "zh-cn", "zh-hans", "zh-hant", "ai-zh", "ai-zh-hans")
        or lan.startswith(("zh-", "ai-zh"))
        or "中文" in lan_doc
    )


def _is_english(lan: str, lan_doc: str) -> bool:
    lan = lan.lower()
    return (
        lan in ("en", "en-us", "en-gb", "ai-en", "ai-en-us")
        or lan.startswith(("en-", "ai-en"))
        or "英文" in lan_doc
        or "英语" in lan_doc
    )


def _track_priority(track: SubtitleTrack) -> int:
    """轨道优先级（数值越小越优先）。

    顺序：原生中文 > AI中文 > 原生英文 > AI英文 > 原生其他语言 > AI其他语言。
    """
    chinese = _is_chinese(track.lan, track.lan_doc)
    english = (not chinese) and _is_english(track.lan, track.lan_doc)

    if track.is_native:
        if chinese:
            return 0
        if english:
            return 10
        return 20
    if chinese:
        return 1
    if english:
        return 11
    return 30


def _order_tracks(tracks: list[SubtitleTrack]) -> list[SubtitleTrack]:
    """按优先级稳定排序（同优先级保持接口返回顺序）。"""
    return sorted(tracks, key=_track_priority)


def _retry_delay(config: BilibiliProcessorConfig, attempt: int) -> float:
    """计算第 attempt 轮失败后的退避秒数。"""
    factor = 2 ** (attempt - 1) if config.retry.exponential else 1
    delay = config.retry.base_delay_sec * factor
    return min(delay, config.retry.max_delay_sec)


def _error_code(err: BaseException | None) -> str:
    """把内部异常映射成稳定的机器可读错误码（写进 ProcessResult.error_code）。

    上游 skill 靠它分支，不再依赖日志关键字猜测——CP 的 stderr 日志里
    会印“Cookie 有效: xxx”，按 "cookie" 关键字猜会把无字幕误判成 Cookie 过期。
    """
    if err is None:
        return "unknown"
    if isinstance(err, NoSubtitleError):
        return "no_subtitle"
    if isinstance(err, NeedLoginError):
        return "cookie_expired"
    if isinstance(err, EmptySubtitleError):
        return "subtitle_empty"
    if isinstance(err, SubtitleAnomalyError):
        return "subtitle_anomaly"
    if isinstance(err, SubtitleDurationMismatchError):
        return "subtitle_duration_mismatch"
    if isinstance(err, RateLimitError):
        return "rate_limited"
    if isinstance(err, VideoNotFoundError):
        return "video_not_found"
    if isinstance(err, CookieError):
        return "cookie_expired"
    if isinstance(err, APIError):
        return "api_error"
    if isinstance(err, SubtitleError):
        return "subtitle_error"
    return "unknown"


async def _try_tracks_in_round(
    api: BilibiliAPI,
    tracks: list[SubtitleTrack],
    video_info: VideoInfo,
    config: BilibiliProcessorConfig,
) -> tuple[
    list[SubtitleItem] | None,
    SubtitleTrack | None,
    list[str],
    list[SubtitleItem] | None,
    SubtitleTrack | None,
]:
    """一轮内按优先级逐个轨道下载，并做异常 + 时长校验。

    首个通过两项校验的轨道即采用；任一失败则换下一条轨道（不同语言轨道是
    相互独立的生成/存储对象，同时串轨概率极低）。

    Returns:
        (selected_items, selected_track, reject_reasons, last_items, last_track)
        全部被拒时前两个为 None；last_* 为本轮最后试到的内容（耗尽兜底保存用）。
    """
    reject_reasons: list[str] = []
    last_items: list[SubtitleItem] | None = None
    last_track: SubtitleTrack | None = None

    for track in _order_tracks(tracks):
        label = track.lan_doc or track.lan
        try:
            raw_body = await api.download_subtitle(track.url)
        except APIError as e:
            reject_reasons.append(f"{label}: 下载失败({e.message})")
            continue

        items = [SubtitleItem.from_api(raw) for raw in raw_body]
        last_items, last_track = items, track

        anomaly = detect_anomalies(items, config)
        if not anomaly.ok:
            reject_reasons.append(f"{label}: {anomaly.summary}")
            continue

        duration = check_duration(items, video_info.duration, config)
        if not duration.ok:
            reject_reasons.append(
                f"{label}: 时长{duration.reason}"
                f"（字幕{duration.subtitle_end:.0f}s/视频{duration.video_duration:.0f}s）"
            )
            continue

        return items, track, reject_reasons, last_items, last_track

    return None, None, reject_reasons, last_items, last_track


async def _process_video_async(
    bvid: str,
    config: BilibiliProcessorConfig,
    *,
    page: int = 1,
    require_confirmation: bool = False,
    on_progress: ProgressCallback | None = None,
    processed_store: ProcessedStore | None = None,
) -> ProcessResult:
    """异步单视频处理主流程。

    字幕获取策略（参考 Bilibili-Obsidian-Clipper 浏览器扩展）：
      1. 前置闸门：拿不到视频时长直接终止，不冒串轨风险
      2. 每轮重新拉取字幕轨道（签名 URL 会过期），按优先级排序
      3. 轮内逐轨道下载 + 异常/时长校验，首个通过即采用；某轨道串轨则换下一条
      4. 本轮所有轨道均失败 → 指数退避后整体重拉
      5. 重拉耗尽且最后一轮有内容 → 保存最后一次并标记需人工确认
    """
    cookie_str = load_cookie(config.cookie_file) if config.cookie_file else ""
    if not cookie_str and not config.cookie_file:
        logger.warning("未配置 Cookie，部分字幕（AI 字幕）可能无法获取")

    last_error: Exception | None = None
    subtitle_count = 0
    subtitle_type = "未知"
    preview_lines: list[str] = []
    final_files: dict[str, str] = {}
    attempts_used = 0
    validation: ValidationResult | None = None
    last_items: list[SubtitleItem] | None = None
    last_track: SubtitleTrack | None = None

    async with BilibiliAPI(config.http, cookie_str) as api:
        # 1. Cookie 校验
        if cookie_str:
            cookie_info = await api.validate_cookie()
            if cookie_info.valid:
                logger.info(f"Cookie 有效: {cookie_info.uname} (UID: {cookie_info.uid})")
            else:
                logger.warning(f"Cookie 无效: {cookie_info.reason}")

        # 2. 获取视频信息
        try:
            video_info = await api.get_video_info(bvid, page=page)
        except APIError as e:
            return ProcessResult(success=False, bvid=bvid, error=str(e), attempts=0)

        # 3. 前置闸门：时长缺失直接终止（避免保存错误字幕）
        if video_info.duration <= 0:
            logger.error("无法获取视频时长，终止处理以避免串到错误字幕")
            if processed_store:
                processed_store.upsert(
                    bvid=bvid, status="failed", title=video_info.title,
                    mid=video_info.mid, retry_count=0,
                    error="无法获取视频时长",
                )
            return ProcessResult(
                success=False, bvid=bvid, title=video_info.title,
                author=video_info.author, duration=0,
                error="无法获取视频时长，已终止处理以避免串到错误字幕",
                attempts=0,
            )

        logger.info(f"开始处理: {video_info.title} ({video_info.bvid})")

        # 4. 轮次循环
        max_attempts = config.retry.max_attempts if config.retry.enabled else 1
        for attempt in range(1, max_attempts + 1):
            attempts_used = attempt
            if on_progress:
                on_progress({
                    "event": "attempt_start",
                    "bvid": bvid,
                    "title": video_info.title,
                    "attempt": attempt,
                    "max_attempts": max_attempts,
                })

            # 4.1 每轮重新拉取轨道列表
            try:
                tracks = await api.get_subtitle_tracks(
                    video_info.bvid, video_info.cid, video_info.aid
                )
            except (NeedLoginError, APIError) as e:
                last_error = e
                logger.warning(f"尝试 {attempt}/{max_attempts} 获取字幕轨道失败: {e.message}")
                if attempt < max_attempts:
                    delay = _retry_delay(config, attempt)
                    logger.info(f"等待 {delay:.1f}s 后重试...")
                    await asyncio.sleep(delay)
                continue

            if not tracks:
                # 无字幕是确定性结果：重试不会变出字幕，立即结束，
                # 否则会白等 max_attempts 轮退避（默认 5 轮 × 60s），把上游调用方拖到超时。
                last_error = NoSubtitleError(f"视频无字幕: {bvid}")
                logger.warning(f"尝试 {attempt}/{max_attempts}: 视频无字幕（确定性结果，不再重试）")
                break

            # 4.2 轮内逐轨道下载 + 校验
            (
                items, track, reject_reasons,
                last_items, last_track,
            ) = await _try_tracks_in_round(api, tracks, video_info, config)

            if items is None or track is None:
                # 本轮所有轨道均被拒
                for reason in reject_reasons:
                    logger.warning(f"  轨道被拒: {reason}")
                last_error = APIError(
                    "所有字幕轨道校验失败: " + ("; ".join(reject_reasons) or "未知原因")
                )
                if attempt < max_attempts:
                    delay = _retry_delay(config, attempt)
                    logger.info(f"等待 {delay:.1f}s 后重试...")
                    await asyncio.sleep(delay)
                continue

            # 4.3 选中轨道：完整校验（含关键词）后保存
            subtitle_count = len(items)
            subtitle_type = "原生" if track.is_native else "AI"
            logger.info(
                f"选中字幕: {subtitle_type} ({track.lan_doc or track.lan}), "
                f"{subtitle_count} 条"
            )

            if config.validation.enabled:
                validation = validate_subtitle(items, video_info, config)
            else:
                validation = ValidationResult(
                    passed=True, score=1.0, reason="validation_disabled",
                    anomaly=AnomalyCheckResult(ok=True),
                    duration=check_duration(items, video_info.duration, config),
                )

            temp_files = save_subtitle_to_temp(
                items, video_info, subtitle_type, config,
                attempt=attempt,
                needs_review=validation.requires_review,
            )
            final_files = promote_temp_to_final(temp_files, video_info, config)
            preview_lines = [
                f"[{int(item.from_) // 60:02d}:{int(item.from_) % 60:02d}] {item.content}"
                for item in items[:2]
            ]
            logger.info(
                f"字幕校验通过（{validation.reason}），保存到 {config.output.save_dir}"
            )
            break

        # 5. 兜底：轮次耗尽、未选中任何轨道，但最后一轮拿到过内容 → 保存最后一次
        if not final_files and last_items is not None and last_track is not None:
            subtitle_count = len(last_items)
            subtitle_type = "原生" if last_track.is_native else "AI"
            duration = check_duration(last_items, video_info.duration, config)
            keyword = (
                check_keywords(last_items, video_info, config)
                if config.validation.enabled
                else None
            )
            warnings = [
                f"重试 {attempts_used} 轮后所有轨道仍未通过校验，保存最后一次结果，请人工确认"
            ]
            if not duration.ok:
                warnings.append(
                    f"字幕时长不匹配：字幕{duration.subtitle_end:.0f}s，"
                    f"视频{duration.video_duration:.0f}s"
                )
            validation = ValidationResult(
                passed=True, score=max(0.0, keyword.score if keyword else 0.0),
                reason="saved_last_after_exhausted",
                anomaly=AnomalyCheckResult(ok=True),
                duration=duration, keyword=keyword,
                warnings=warnings, requires_review=True,
            )
            logger.warning(warnings[0])
            temp_files = save_subtitle_to_temp(
                last_items, video_info, subtitle_type, config,
                attempt=attempts_used, needs_review=True,
            )
            final_files = promote_temp_to_final(temp_files, video_info, config)
            preview_lines = [
                f"[{int(item.from_) // 60:02d}:{int(item.from_) % 60:02d}] {item.content}"
                for item in last_items[:2]
            ]

        # 6. 记录到 SQLite
        if processed_store:
            if final_files:
                status = (
                    "needs_review"
                    if validation and validation.requires_review
                    else "success"
                )
            else:
                status = "failed"
            error_msg = (
                ""
                if status in ("success", "needs_review")
                else (str(last_error) if last_error else "unknown")
            )
            processed_store.upsert(
                bvid=bvid,
                status=status,
                title=video_info.title,
                mid=video_info.mid,
                retry_count=max(0, attempts_used - 1),
                error=error_msg or None,
            )

        if not final_files:
            return ProcessResult(
                success=False,
                bvid=bvid,
                title=video_info.title,
                author=video_info.author,
                duration=video_info.duration,
                error=str(last_error) if last_error else "处理失败",
                error_code=_error_code(last_error),
                attempts=attempts_used,
            )

        return ProcessResult(
            success=True,
            bvid=bvid,
            title=video_info.title,
            author=video_info.author,
            duration=video_info.duration,
            subtitle_count=subtitle_count,
            subtitle_type=subtitle_type,
            validation=validation,
            files=final_files,
            preview_lines=preview_lines,
            attempts=attempts_used,
            requires_review=validation.requires_review if validation else False,
            review_reasons=validation.warnings if validation else [],
        )


# ============ 公开 API（SDK 入口） ============


async def process_video(
    bvid_or_url: str,
    config: BilibiliProcessorConfig,
    *,
    page: int = 1,
    on_progress: ProgressCallback | None = None,
    processed_store: ProcessedStore | None = None,
) -> ProcessResult:
    """异步处理单个视频。

    Args:
        bvid_or_url: BV 号或完整 URL（自动解析）
        config: 已加载的配置对象
        on_progress: 进度回调函数（可选，用于外部监听）
        processed_store: 处理记录存储（可选，None=不记录）

    Returns:
        ProcessResult 对象，包含文件路径、校验结果、错误信息等
    """
    bvid = _parse_bvid(bvid_or_url)
    if not bvid:
        return ProcessResult(success=False, bvid="", error=f"无法解析 BV 号: {bvid_or_url}")

    return await _process_video_async(
        bvid, config, page=page,
        on_progress=on_progress,
        processed_store=processed_store,
    )


def process_video_sync(
    bvid_or_url: str,
    config: BilibiliProcessorConfig,
    *,
    page: int = 1,
    processed_store: ProcessedStore | None = None,
) -> ProcessResult:
    """同步处理单个视频（CLI 友好）。

    `page`（KB 合并版新增）：多 P 视频取第几 P 的字幕，默认 1。
    """
    return asyncio.run(
        process_video(bvid_or_url, config, page=page, processed_store=processed_store)
    )


# BV 号：固定 12 位（BV + 10 位字母数字），大小写敏感。
# 旧版用 re.IGNORECASE 会把 url 里的 `bvid=` 片段（甚至 `no-bvid-here`）误当 BV 号。
_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{9,11})(?![0-9A-Za-z])")


def _parse_bvid(input_str: str) -> str | None:
    """从 URL 或裸 BV 号中提取 BV 号（大小写敏感，避免误匹配 `bvid=` 之类片段）。"""
    m = _BVID_RE.search(input_str)
    return m.group(1) if m else None

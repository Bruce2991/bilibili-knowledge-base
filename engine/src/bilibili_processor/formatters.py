"""字幕格式输出 - SRT / Markdown / TXT / JSON。

设计要点：
- 纯函数，输入 SubtitleItem 列表，输出字符串
- 编码由调用方决定（utf-8 或 utf-8-bom）
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .models import SubtitleItem, VideoInfo


def _fmt_srt_time(seconds: float) -> str:
    """秒 → SRT 时间戳格式 HH:MM:SS,mmm"""
    hours, remainder = divmod(seconds, 3600)
    minutes, remainder = divmod(remainder, 60)
    secs, ms = divmod(remainder, 1)
    return f"{int(hours):02d}:{int(minutes):02d}:{int(secs):02d},{int(ms * 1000):03d}"


def _fmt_display_time(seconds: float) -> str:
    """秒 → 显示用时间戳 [MM:SS]"""
    m, s = divmod(int(seconds), 60)
    return f"{m:02d}:{s:02d}"


def to_srt(items: list[SubtitleItem]) -> str:
    """转 SRT 格式。

    输出示例：
        1
        00:00:00,000 --> 00:00:03,000
        第一句字幕

        2
        ...
    """
    if not items:
        return ""
    blocks: list[str] = []
    for i, item in enumerate(items, 1):
        blocks.append(f"{i}\n{_fmt_srt_time(item.from_)} --> {_fmt_srt_time(item.to)}\n{item.content}")
    return "\n\n".join(blocks) + "\n"


def to_markdown(
    items: list[SubtitleItem],
    video_info: VideoInfo,
    subtitle_type: str = "AI",
    *,
    needs_review: bool = False,
) -> str:
    """转 Markdown 格式（含视频元信息头部）。

    Args:
        items: 字幕条目列表
        video_info: 视频信息
        subtitle_type: 原生/AI
        needs_review: 是否需要人工 review（会在头部添加警告标记）
    """
    review_warning = ""
    if needs_review:
        review_warning = (
            "> ⚠️ **需要人工确认**：本字幕可能与视频内容不匹配（关键词匹配度低/时长不匹配）。\n"
            "> 请手动核对内容是否正确，必要时重新处理。\n\n"
        )

    header = (
        f"# {video_info.title}\n\n"
        f"{review_warning}"
        f"> **BV号**: {video_info.bvid}  \n"
        f"> **UP主**: {video_info.author}  \n"
        f"> **时长**: {video_info.duration_str}  \n"
        f"> **发布日期**: {video_info.pubdate_str}  \n"
        f"> **字幕来源**: B站{subtitle_type}字幕  \n"
        f"> **导出时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  \n\n"
        f"## 逐字稿\n\n"
    )
    body = "\n\n".join(
        f"**[{_fmt_display_time(item.from_)}]** {item.content}"
        for item in items
    )
    return header + body + "\n"


def to_plain_text(items: list[SubtitleItem]) -> str:
    """转纯文本（每行一条）。"""
    return "\n".join(item.content for item in items)


def to_json_metadata(video_info: VideoInfo, items: list[SubtitleItem], subtitle_type: str) -> str:
    """转 JSON 元数据（含完整字幕数据 + 视频信息）。"""
    import json

    data: dict[str, Any] = {
        "bvid": video_info.bvid,
        "title": video_info.title,
        "author": video_info.author,
        "mid": video_info.mid,
        "duration": video_info.duration,
        "pubdate": video_info.pubdate,
        "subtitle_type": subtitle_type,
        "subtitle_count": len(items),
        "export_time": datetime.now().isoformat(),
        "subtitles": [
            {"from": item.from_, "to": item.to, "content": item.content}
            for item in items
        ],
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


# ============ 工具 ============


def safe_filename(name: str, max_len: int = 80) -> str:
    """清理文件名非法字符 + 截断。"""
    cleaned = "".join(c if c.isalnum() or c in " -_—（）()【】" else "_" for c in name).strip()
    # 如果清理后全是下划线/横线等特殊字符（如 "///"），返回兜底名
    if not cleaned or not any(c.isalnum() for c in cleaned):
        return "untitled"
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned

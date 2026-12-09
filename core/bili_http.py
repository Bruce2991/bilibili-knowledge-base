"""B站 HTTP 接口基础层 —— 从 scripts/bilibili_knowledge_base.py 抽出（阶段 3 第 3 轮）。

把 B站接口相关的模块级纯函数 / 常量集中到本模块：依赖缺失提示表、按需导入、
HTTP 统一入口、接口 `pages[]` / `ugc_season` 字段归一、`--pages` 参数解析与
时间字符串解析。

本模块只依赖标准库；禁止 import 主脚本，也禁止 import core.config（避免不必要
耦合）。主脚本通过 `from core.bili_http import (...)` 把这些名字原样 re-export，
调用方与测试无需改动。
"""

from datetime import datetime
from typing import Dict, List, Optional


# B 站限流类状态码：403/412 是风控，429 是明确限流，567 是 CDN 拒绝（无 Range 时会出现）。
# 这四类不要用秒级短退避：B 站限流窗口通常要 30 秒以上才恢复。
RATE_LIMIT_STATUS = frozenset({403, 412, 429, 567})

# 限流时的退避序列（秒）。第 N 次重试取第 N 项，超出取最后一项（保持长等待）。
RATE_LIMIT_DELAYS = (15, 45, 90)


# ==================== 延迟导入工具 ====================
_MISSING_HINT = {
    "requests": "pip install requests",
    "whisper": "pip install -r requirements-ml.txt (openai-whisper, 需要 torch)",
    "torch": "pip install -r requirements-ml.txt (torch)",
    "bilibili_api": "pip install bilibili-api-python",
}


class MissingDependency(RuntimeError):
    """可选依赖缺失。携带可执行的修复提示。"""

    def __init__(self, module: str, reason: str = ""):
        self.module = module
        self.hint = _MISSING_HINT.get(module, f"pip install {module}")
        msg = f"缺少可选依赖 '{module}'"
        if reason:
            msg += f" ({reason})"
        msg += f"。修复: {self.hint}"
        super().__init__(msg)


def require(module: str):
    """按需导入可选依赖,失败时给出可执行的修复提示。"""
    try:
        return __import__(module)
    except Exception as exc:  # ImportError / OSError(torch DLL) 等
        raise MissingDependency(module, str(exc)) from exc


def _http_get(url: str, **kwargs):
    """requests.get 的延迟封装(所有 HTTP 调用统一走这里)。"""
    requests = require("requests")
    return requests.get(url, **kwargs)


def _norm_pages(raw) -> List[Dict]:
    """把接口的 `pages[]` 归一成 [{page, cid, title, duration}]。

    单 P 视频 B 站也会返回长度为 1 的 pages；这里原样保留条数，
    上层按 `len(pages) > 1` 判断是否真的分P，不要用"有没有 pages"来判断。
    """
    out: List[Dict] = []
    for idx, item in enumerate(raw or [], 1):
        if not isinstance(item, dict):
            continue
        try:
            page_no = int(item.get("page") or idx)
        except (TypeError, ValueError):
            page_no = idx
        out.append({
            "page": page_no,
            "cid": str(item.get("cid") or ""),
            "title": str(item.get("part") or "").strip(),
            "duration": int(item.get("duration") or 0),
        })
    return out


def _strip_season_prefix(name: str) -> str:
    """去掉合集名的展示前缀（`合集·` / `系列·` / `合集：` 等）。

    同一个合集在两个接口里名字不一致：`seasons_series_list` 返回
    `合集·【从零开始的 AI 学习】`，`ugc_season.title` 返回 `【从零开始的 AI 学习】`。
    两种来源都会进目录名，不统一就会出现「同一个合集两个文件夹」。
    """
    text = str(name or "").strip()
    for prefix in ("合集·", "合集:", "合集：", "系列·", "系列:", "系列：",
                   "合集 ", "系列 "):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text


def _norm_season(raw) -> Optional[Dict]:
    """把详情的 `ugc_season` 归一成 {season_id, title, mid, section}；没有合集返回 None。

    注意：`sections[].episodes[].title` 是**合集内**的标题（形如 `S1-0 引言…`），
    和视频自己的标题不是一回事。目录名只用合集名，视频文件名用视频自己的标题。
    """
    if not isinstance(raw, dict):
        return None
    season_id = str(raw.get("id") or "").strip()
    if not season_id:
        return None
    title = _strip_season_prefix(raw.get("title") or "")
    sections = raw.get("sections") or []
    section_title = ""
    if sections and isinstance(sections[0], dict):
        section_title = str(sections[0].get("title") or "").strip()
    return {
        "season_id": season_id,
        "title": title,
        "mid": str(raw.get("mid") or "").strip(),
        "section": section_title,
        "ep_count": int(raw.get("ep_count") or 0),
    }


def _parse_pages(text: str) -> Optional[List[int]]:
    """解析 `--pages`：支持 `1,3` 与 `2-4`，返回排好序的 P 序号列表。"""
    if not text:
        return None
    wanted: set = set()
    for chunk in str(text).replace("，", ",").split(","):
        piece = chunk.strip()
        if not piece:
            continue
        if "-" in piece:
            left, _, right = piece.partition("-")
            try:
                start, end = int(left), int(right)
            except ValueError:
                raise ValueError(f"--pages 格式不对: {piece}；应形如 1,3 或 2-4") from None
            if start < 1 or end < start:
                raise ValueError(f"--pages 区间不合法: {piece}")
            wanted.update(range(start, end + 1))
        else:
            try:
                value = int(piece)
            except ValueError:
                raise ValueError(f"--pages 格式不对: {piece}；应形如 1,3 或 2-4") from None
            if value < 1:
                raise ValueError(f"--pages 不能小于 1: {piece}")
            wanted.add(value)
    return sorted(wanted)


def _publish_date_of(video_info: Dict) -> str:
    """发布时间 → YYYYMMDD，供 {publish_date} 命名变量使用。"""
    raw_value = (video_info or {}).get("publish_time")
    if not raw_value:
        return ""
    if isinstance(raw_value, datetime):
        return raw_value.strftime("%Y%m%d")
    return str(raw_value)[:10].replace("-", "")


def _parse_datetime(raw_value) -> Optional[datetime]:
    """把库里 / 接口里的时间值统一成 datetime；认不出返回 None。"""
    if not raw_value:
        return None
    if isinstance(raw_value, datetime):
        return raw_value
    text = str(raw_value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None

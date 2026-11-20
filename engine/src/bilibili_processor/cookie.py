"""Cookie 加载 - 统一处理 Netscape / JSON / 纯文本三种格式。

设计要点：
- 单一入口 load_cookie(file_path, base_dir=None) -> str
- 缓存：同一文件路径只读一次
- 必需字段校验：SESSDATA（没有无法获取 AI 字幕）
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from .exceptions import CookieError
from .logger import logger

# 缓存：路径 -> (mtime, size, content)。文件被修改（重新导出 Cookie）后自动失效，
# 避免长驻进程（agent 会话）内一直用旧 Cookie。
_CACHE: dict[str, tuple[float, int, str]] = {}
_CACHE_LOCK = threading.Lock()


def clear_cookie_cache() -> None:
    """清空 Cookie 文件缓存（一般无需手动调用，文件变更会自动失效）。"""
    with _CACHE_LOCK:
        _CACHE.clear()


def _read_file_cached(path_str: str) -> str:
    """读取文件内容，按 mtime + size 缓存（文件变更后自动重读）。"""
    path = Path(path_str)
    if not path.exists():
        raise CookieError(f"Cookie 文件不存在: {path}")
    if not path.is_file():
        raise CookieError(f"Cookie 路径不是文件: {path}")

    st = path.stat()
    key = str(path)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]

    content = path.read_text(encoding="utf-8", errors="replace").strip()
    with _CACHE_LOCK:
        _CACHE[key] = (st.st_mtime, st.st_size, content)
    return content


def load_cookie(file_path: str | None) -> str:
    """加载 Cookie 字符串。

    Args:
        file_path: Cookie 文件路径，None 或空字符串返回 ""（无登录模式）

    Returns:
        形如 "SESSDATA=xxx; bili_jct=yyy; ..." 的 Cookie 字符串

    Raises:
        CookieError: 文件存在但格式完全无法解析
    """
    if not file_path:
        return ""

    path = Path(file_path).expanduser().resolve()
    content = _read_file_cached(str(path))

    if not content:
        raise CookieError(f"Cookie 文件为空: {path}")

    cookie_str = _parse_cookie_content(content)

    if not cookie_str:
        raise CookieError(f"无法从 Cookie 文件解析出有效字段: {path}")

    if "SESSDATA" not in cookie_str:
        logger.warning(f"Cookie 中未找到 SESSDATA（必需字段），文件: {path}")

    logger.debug(f"Cookie 加载完成: {path.name}（长度 {len(cookie_str)}）")
    return cookie_str


def _parse_cookie_content(content: str) -> str:
    """解析 Cookie 内容为 name=value 字符串。

    支持三种格式：
    1. Netscape 格式（浏览器插件导出）
    2. JSON 数组：`[{"name": "...", "value": "..."}]`
    3. JSON 对象：`{"name": "value", ...}`
    4. 纯文本：`name1=value1; name2=value2`（兜底）
    """
    # 1. Netscape 格式：以 # 开头的注释行，或包含 tab 分隔
    #    （注释行是 Netscape 格式的标志性特征）
    if content.startswith("#") or "\t" in content:
        return _parse_netscape(content)

    # 2. JSON 格式
    if content.startswith(("[", "{")):
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            logger.warning("Cookie 内容以 [ 或 { 开头但 JSON 解析失败，尝试当纯文本处理")
            return content.strip()
        return _parse_json(data)

    # 3. 纯文本（兜底）
    logger.debug("Cookie 内容未识别为 Netscape 或 JSON，按纯文本处理")
    return content.strip()


def _parse_netscape(content: str) -> str:
    """解析 Netscape 格式 Cookie。

    每行格式：domain\tflag\tpath\tsecure\texpiration\tname\tvalue
    前缀 #HttpOnly_ 表示该 Cookie 仅 HTTP（不是注释），需特殊处理。
    """
    pairs: list[str] = []
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        # 去除 #HttpOnly_ 前缀（这不是注释，是 Chrome 的 HttpOnly 标记）
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue  # 真注释行
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        name = parts[5].strip()
        value = parts[6].strip().replace("\r", "").replace("\n", "")
        if name and value:
            pairs.append(f"{name}={value}")
    if not pairs:
        raise CookieError("Netscape 格式 Cookie 未解析出任何有效条目")
    return "; ".join(pairs)


def _parse_json(data: object) -> str:
    """解析 JSON 格式 Cookie（数组或对象）。"""
    pairs: list[str] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            value = str(item.get("value", "")).strip()
            if name and value:
                pairs.append(f"{name}={value}")
    elif isinstance(data, dict):
        for name, value in data.items():
            name = str(name).strip()
            value = str(value).strip()
            if name and value:
                pairs.append(f"{name}={value}")
    else:
        raise CookieError(f"JSON 格式 Cookie 根节点必须是数组或对象，实际为 {type(data).__name__}")
    if not pairs:
        raise CookieError("JSON 格式 Cookie 未解析出任何有效条目")
    return "; ".join(pairs)

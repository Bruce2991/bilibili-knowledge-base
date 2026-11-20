"""产物探测与处理类型反推。

设计原则（来自业务确认）：
- **文件是否存在是事实，数据库标签只是索引。**
- 判断某个产物是否已存在：先查数据库记录的路径 → 文件不在就按命名规则探测一次 → 都没有才算缺。
- `processing_type` 由产物反推写入，仅用于展示/统计，**不再作为跳过依据**
  （旧逻辑用 `processing_type == 'full'` 直接短路，文件被删后会误判"已完成"）。

只做本地文件与 SQLite 读取，不发网络请求。
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

# 产物种类 → (目录配置键, 数据库列, 文件命名模板键)
_KIND_MAP: dict[str, tuple[str, str, str]] = {
    "video": ("download_dir", "download_path", "video"),
    "audio": ("audio_dir", "audio_path", "audio_extracted"),
    "transcript": ("transcript_dir", "transcript_path", "transcript_raw"),
    "summary": ("summary_dir", "summary_path", "summary"),
}

# 处理类型取值（对外保持与旧版一致，避免破坏已有查询/展示）
TYPE_NONE = "none"
TYPE_DOWNLOAD_ONLY = "download_only"
TYPE_SUBTITLE_ONLY = "subtitle_only"
TYPE_FULL = "full"


def render_filename(template: str, bvid: str, safe_title: str = "", ext: str = "", **extra: Any) -> str:
    """按模板渲染文件名；缺变量时退化为安全默认名（与旧实现一致）。"""
    vars_dict = {"bvid": bvid, "safe_title": safe_title, "ext": ext}
    vars_dict.update(extra)
    try:
        return template.format(**vars_dict)
    except (KeyError, IndexError):
        return f"{safe_title}_{bvid}.md" if safe_title else f"{bvid}.md"


def _pattern_of(template: str, bvid: str) -> str:
    """把命名模板变成 fnmatch 模式：除 bvid 外全部当通配符。"""
    out = template
    for token in ("{safe_title}", "{ext}", "{creator_name}", "{publish_date}"):
        out = out.replace(token, "*")
    out = out.replace("{bvid}", bvid)
    # 模板里若还有别的占位符，一并视作通配
    while "{" in out and "}" in out:
        start = out.index("{")
        end = out.index("}", start)
        out = out[:start] + "*" + out[end + 1 :]
    return out


class ArtifactProbe:
    """判断各阶段产物是否已在磁盘上。

    用法：
        probe = ArtifactProbe(config)
        path = probe.probe("transcript", bvid)   # 有则返回绝对路径，无则 None
        probe.exists("summary", bvid)            # bool
    """

    def __init__(self, config: dict):
        self.config = config or {}
        self._db = self.config.get("database_path")

    # ---------- 内部 ----------

    def _dir_of(self, kind: str) -> str:
        dir_key, _, _ = _KIND_MAP[kind]
        return str(self.config.get(dir_key) or "")

    def _column_of(self, kind: str) -> str:
        return _KIND_MAP[kind][1]

    def _template_of(self, kind: str) -> str:
        naming = self.config.get("file_naming") or {}
        return str(naming.get(_KIND_MAP[kind][2]) or "")

    def _db_path(self, kind: str, bvid: str) -> Optional[str]:
        """从数据库取记录的路径；无记录/无库时返回 None（不抛异常）。"""
        if not self._db or not os.path.isfile(self._db):
            return None
        column = self._column_of(kind)
        try:
            conn = sqlite3.connect(self._db)
            try:
                row = conn.execute(
                    f"SELECT {column} FROM videos WHERE bvid = ?", (bvid,)
                ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        if row and row[0]:
            return str(row[0])
        return None

    def _scan(self, kind: str, bvid: str) -> Optional[str]:
        """按命名规则在目标目录里找文件（DB 没记时的兜底）。"""
        directory = self._dir_of(kind)
        template = self._template_of(kind)
        if not directory or not template or not os.path.isdir(directory):
            return None
        pattern = _pattern_of(template, bvid)
        try:
            names = os.listdir(directory)
        except OSError:
            return None
        hits = [
            os.path.join(directory, name)
            for name in names
            if fnmatch.fnmatch(name, pattern) and os.path.isfile(os.path.join(directory, name))
        ]
        if not hits:
            return None
        # 多个命中取最新修改的（历史遗留文件可能同名多份）
        return max(hits, key=lambda p: os.path.getmtime(p))

    # ---------- 对外 ----------

    def probe(self, kind: str, bvid: str) -> Optional[str]:
        """返回产物路径：DB 记录优先，其次按命名规则扫描，都没有则 None。"""
        if kind not in _KIND_MAP:
            raise ValueError(f"未知产物类型: {kind}")

        recorded = self._db_path(kind, bvid)
        if recorded and os.path.isfile(recorded):
            return recorded

        # 音频有一层特例：可能是 .mp3（提取）也可能是 .m4a（直接下的音频流）
        found = self._scan(kind, bvid)
        if found:
            return found
        if kind == "audio":
            naming = self.config.get("file_naming") or {}
            stream_template = str(naming.get("audio_stream") or "")
            directory = self._dir_of("audio")
            if directory and stream_template and os.path.isdir(directory):
                pattern = _pattern_of(stream_template, bvid)
                hits = [
                    os.path.join(directory, n)
                    for n in os.listdir(directory)
                    if fnmatch.fnmatch(n, pattern)
                ]
                if hits:
                    return max(hits, key=os.path.getmtime)
        return None

    def exists(self, kind: str, bvid: str) -> bool:
        return self.probe(kind, bvid) is not None

    def snapshot(self, bvid: str) -> dict[str, Optional[str]]:
        """一次性拿到四类产物路径，便于日志与结果里展示。"""
        return {kind: self.probe(kind, bvid) for kind in _KIND_MAP}


def infer_processing_type(probe: ArtifactProbe, bvid: str) -> str:
    """由产物反推处理类型（派生字段，不用于控制流程）。

    有总结 → full；有文字稿 → subtitle_only；只有媒体 → download_only；都没有 → none
    """
    if probe.exists("summary", bvid):
        return TYPE_FULL
    if probe.exists("transcript", bvid):
        return TYPE_SUBTITLE_ONLY
    if probe.exists("video", bvid) or probe.exists("audio", bvid):
        return TYPE_DOWNLOAD_ONLY
    return TYPE_NONE


# ==================== 写入侧（把 SQL 收在一处） ====================


def _connect(config: dict):
    db = (config or {}).get("database_path")
    if not db or not os.path.isfile(db):
        return None
    return sqlite3.connect(db)


# 表结构缓存：老库/测试库里可能缺某些列（例如 uid、duration），
# 直接 UPDATE 会整条失败，连带把同批其它字段也丢掉。这里先查一次列名再过滤。
_COLUMN_CACHE: dict[str, set[str]] = {}


def _columns(conn, table: str, cache_key: str) -> set[str]:
    if cache_key not in _COLUMN_CACHE:
        try:
            _COLUMN_CACHE[cache_key] = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.Error:
            _COLUMN_CACHE[cache_key] = set()
    return _COLUMN_CACHE[cache_key]


def update_video(config: dict, bvid: str, **fields: Any) -> bool:
    """更新 videos 表的若干字段（值为 None 的忽略，表里没有的列自动跳过）。"""
    allowed = {"download_path", "audio_path", "transcript_path", "summary_path",
               "status", "processing_type", "subtitle_source", "title",
               # 元数据：以前只有「全流程」写，导致先跑 --mode subtitle 的视频标题一直是 NULL
               "uid", "description", "publish_time", "duration", "view_count"}
    wanted = [(k, v) for k, v in fields.items() if k in allowed and v is not None]
    if not wanted:
        return False
    conn = _connect(config)
    if conn is None:
        return False
    try:
        existing = _columns(conn, "videos", f"{config.get('database_path')}::videos")
        pairs = [(k, v) for k, v in wanted if not existing or k in existing]
        if not pairs:
            return False
        sets = ", ".join(f"{k} = ?" for k, _ in pairs)
        values = [v for _, v in pairs] + [bvid]
        conn.execute(
            f"UPDATE videos SET {sets}, updated_at = CURRENT_TIMESTAMP WHERE bvid = ?",
            values,
        )
        conn.commit()
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def needs_metadata(config: dict, bvid: str) -> bool:
    """该视频是否需要补元数据（行不存在，或 title 为空）。

    用于避免「已经抓过标题还每次都打一次网络接口」。
    """
    conn = _connect(config)
    if conn is None:
        return False
    try:
        row = conn.execute("SELECT title FROM videos WHERE bvid = ?", (bvid,)).fetchone()
        return row is None or not (row[0] or "").strip()
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def has_knowledge_entry(config: dict, bvid: str) -> bool:
    """知识库是否已有该视频的总结条目。"""
    conn = _connect(config)
    if conn is None:
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM knowledge_entries WHERE bvid = ? AND content_type = 'summary' LIMIT 1",
            (bvid,),
        ).fetchone()
        return bool(row)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


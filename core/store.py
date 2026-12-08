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
from typing import Any, Optional

# 命名/路径规则统一由 core.paths 提供；这里 re-export 是为了不破坏既有导入点
# （scripts/ 与 tests/ 里既有 `from core.store import render_filename` 的用法）。
from .paths import (  # noqa: F401
    DEFAULT_TEMPLATES,
    KINDS as _KIND_MAP,
    artifact_path,
    base_dir,
    column_of,
    part_group,
    part_path,
    part_patterns,
    pattern_candidates,
    render_filename,
    safe_title,
    season_dir_name,
    template_of,
)

# 处理类型取值（对外保持与旧版一致，避免破坏已有查询/展示）
TYPE_NONE = "none"
TYPE_DOWNLOAD_ONLY = "download_only"
TYPE_SUBTITLE_ONLY = "subtitle_only"
TYPE_FULL = "full"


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
        return base_dir(self.config, kind)

    def _column_of(self, kind: str) -> str:
        return column_of(kind)

    def _template_of(self, kind: str) -> str:
        return template_of(self.config, kind)

    def _db_path(self, kind: str, bvid: str, page: Optional[int] = None) -> Optional[str]:
        """从数据库取记录的路径；无记录/无库时返回 None（不抛异常）。

        `page` 为 None 时查 `videos`（单 P 视频）；给了 page 就查 `video_parts`
        （多 P 视频的每一 P 各有一行）。表不存在时按"没记录"处理，不崩。
        """
        if not self._db or not os.path.isfile(self._db):
            return None
        column = self._column_of(kind)
        try:
            conn = sqlite3.connect(self._db)
            try:
                if page is None:
                    row = conn.execute(
                        f"SELECT {column} FROM videos WHERE bvid = ?", (bvid,)
                    ).fetchone()
                else:
                    row = conn.execute(
                        f"SELECT {column} FROM video_parts WHERE bvid = ? AND page = ?",
                        (bvid, page),
                    ).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        if row and row[0]:
            return str(row[0])
        return None

    def _db_title(self, bvid: str) -> str:
        """取视频标题（用来拼多 P 汇总文件夹名）。"""
        if not self._db or not os.path.isfile(self._db):
            return ""
        try:
            conn = sqlite3.connect(self._db)
            try:
                row = conn.execute("SELECT title FROM videos WHERE bvid = ?", (bvid,)).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return ""
        return str(row[0] or "") if row else ""

    def _scan(self, kind: str, bvid: str) -> Optional[str]:
        """按命名规则在目标目录里找文件（DB 没记时的兜底）。

        两个变化（0.7.0）：
        - **递归**扫子目录。产物现在可能落在博主目录或多 P 汇总文件夹里，
          只 listdir 顶层会漏掉它们，进而把已有产物判成缺失、重下一遍。
        - **多模式**匹配。同时认可当前模板与 0.7.0 之前的命名，
          老文件（如 `BV1xx_raw.md`）升级后仍然算「已存在」。
        """
        directory = self._dir_of(kind)
        if not directory or not os.path.isdir(directory):
            return None
        patterns = pattern_candidates(self.config, kind, bvid)
        if not patterns:
            return None

        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(directory):
            # 跳过 .engine_* 这类隐藏临时目录与 .kb-backup：里面是同名副本，
            # 命中会让人误以为产物已经归档好了。
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if any(fnmatch.fnmatch(name, p) for p in patterns):
                    hits.append(os.path.join(dirpath, name))
        if not hits:
            return None
        # 多个命中取最新修改的（历史遗留文件可能同名多份）
        return max(hits, key=lambda p: os.path.getmtime(p))

    # ---------- 对外 ----------

    def probe(self, kind: str, bvid: str, page: Optional[int] = None) -> Optional[str]:
        """返回产物路径：DB 记录优先，其次按命名规则扫描，都没有则 None。

        `page` 为 None 走单 P 逻辑（`videos` 表 + 平铺/递归扫描）；
        给了 page 走多 P 逻辑（`video_parts` 表 + 汇总文件夹里的 `P{n}.*`）。
        """
        if kind not in _KIND_MAP:
            raise ValueError(f"未知产物类型: {kind}")

        if page is not None:
            recorded = self._db_path(kind, bvid, page)
            if recorded and os.path.isfile(recorded):
                return recorded
            return self._scan_part(kind, bvid, page)

        recorded = self._db_path(kind, bvid)
        if recorded and os.path.isfile(recorded):
            return recorded

        # 音频不用再单开分支：可能是 .mp3（提取）也可能是 .m4a（直接下的音频流），
        # pattern_candidates 已经把 audio_stream 模板一并纳入了。
        return self._scan(kind, bvid)

    def _scan_part(self, kind: str, bvid: str, page: int) -> Optional[str]:
        """在多 P 汇总文件夹里找第 page P 的产物。

        只看「文件夹名正好等于 `{标题20}_{BV}`」的目录，这样带不带博主层都能命中，
        又不会误抓同名的其它文件（比如单 P 版本的标题同名文件）。
        """
        directory = self._dir_of(kind)
        if not directory or not os.path.isdir(directory):
            return None
        patterns = part_patterns(kind, page, bvid)
        if not patterns:
            return None
        group = part_group(self._db_title(bvid), bvid)

        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(directory):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            if os.path.basename(dirpath) != group:
                continue
            for name in filenames:
                if any(fnmatch.fnmatch(name, p) for p in patterns):
                    hits.append(os.path.join(dirpath, name))
        if not hits:
            return None
        return max(hits, key=lambda p: os.path.getmtime(p))

    def exists(self, kind: str, bvid: str, page: Optional[int] = None) -> bool:
        return self.probe(kind, bvid, page) is not None

    def snapshot(self, bvid: str, page: Optional[int] = None) -> dict[str, Optional[str]]:
        """一次性拿到四类产物路径，便于日志与结果里展示。"""
        return {kind: self.probe(kind, bvid, page) for kind in _KIND_MAP}


def infer_processing_type(probe: ArtifactProbe, bvid: str, page: Optional[int] = None) -> str:
    """由产物反推处理类型（派生字段，不用于控制流程）。

    有总结 → full；有文字稿 → subtitle_only；只有媒体 → download_only；都没有 → none
    """
    if probe.exists("summary", bvid, page):
        return TYPE_FULL
    if probe.exists("transcript", bvid, page):
        return TYPE_SUBTITLE_ONLY
    if probe.exists("video", bvid, page) or probe.exists("audio", bvid, page):
        return TYPE_DOWNLOAD_ONLY
    return TYPE_NONE


# ==================== 写入侧（把 SQL 收在一处） ====================


def _connect(config: dict):
    db = (config or {}).get("database_path")
    if not db or not os.path.isfile(db):
        return None
    conn = sqlite3.connect(db, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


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


def season_dir_for(config: dict, bvid: str) -> str:
    """按库里记录的合集名算出目录名；没有记录/没有合集返回空串。

    为什么放在 store 而不是 paths：paths 只做纯字符串规则，
    「这个视频属于哪个合集」是数据库里的事实。
    **不缓存**：调用方（主脚本 / 流水线）各自持有一次运行内的缓存，
    这里再加一层只会让两处缓存的失效时机不一致。
    """
    conn = _connect(config)
    if conn is None:
        return ""
    try:
        row = conn.execute(
            "SELECT season_title FROM videos WHERE bvid = ?", (bvid,)).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    title = str((row[0] if row else "") or "").strip()
    if not title:
        return ""
    return season_dir_name(title)


def needs_season_metadata(config: dict, bvid: str) -> bool:
    """该视频的合集归属是否需要（重新）确定。

    和 `needs_metadata` 的区别：那个看 title，这个看 `season_id` 是否为 NULL。
    「已经查过、确实没有合集」会写成空串，所以不会每次运行都去问一遍接口——
    否则每个视频每次都多打一次详情接口，触发 412 只是时间问题。
    表里没有这两列（老库）时直接返回 False，让调用方跳过。
    """
    conn = _connect(config)
    if conn is None:
        return False
    try:
        existing = _columns(conn, "videos", f"{config.get('database_path')}::videos")
        if existing and "season_id" not in existing:
            return False
        row = conn.execute(
            "SELECT season_id FROM videos WHERE bvid = ?", (bvid,)).fetchone()
        return row is None or row[0] is None
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def update_video(config: dict, bvid: str, **fields: Any) -> bool:
    """更新 videos 表的若干字段（值为 None 的忽略，表里没有的列自动跳过）。"""
    allowed = {"download_path", "audio_path", "transcript_path", "summary_path",
               "status", "processing_type", "subtitle_source", "title",
               # 元数据：以前只有「全流程」写，导致先跑 --mode subtitle 的视频标题一直是 NULL
               "uid", "description", "publish_time", "duration", "view_count",
               # 合集（0.7.2）：记下视频属于哪个合集，离线也能算出目录 / 查合集归属
               "season_id", "season_title"}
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
    except sqlite3.Error as e:
        print(f"[update_video] SQLite 写入失败: {e}")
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


def has_knowledge_entry(config: dict, bvid: str, page: int = 1) -> bool:
    """知识库是否已有该视频（该 P）的总结条目。

    `page` 列是 0.7.0 为分P新增的。老库/测试库没有这一列时不能直接报错，
    否则会被当成"没有条目"→ 每次都重复入库；这里显式降级为按 bvid 判重。
    """
    conn = _connect(config)
    if conn is None:
        return False
    try:
        columns = _columns(conn, "knowledge_entries",
                           f"{config.get('database_path')}::knowledge_entries")
        where = "bvid = ? AND content_type = 'summary'"
        params: list[Any] = [bvid]
        if "page" in columns:
            where += " AND COALESCE(page, 1) = ?"
            params.append(page)
        elif page != 1:
            # 没有 page 列就无法区分第几 P，按"没有"处理，让入库照常发生
            return False
        row = conn.execute(
            f"SELECT 1 FROM knowledge_entries WHERE {where} LIMIT 1", params
        ).fetchone()
        return bool(row)
    except sqlite3.Error:
        return False
    finally:
        conn.close()


# ==================== 多 P 的每一 P 各一行 ====================

_PART_FIELDS = {
    "cid", "title", "download_path", "audio_path", "transcript_path", "summary_path",
    "subtitle_source", "processing_type", "status",
}


def ensure_part_row(config: dict, bvid: str, page: int, **fields: Any) -> bool:
    """确保 (bvid, page) 有一行；已存在则什么都不做（不覆盖已有路径）。"""
    if not bvid or not page:
        return False
    conn = _connect(config)
    if conn is None:
        return False
    try:
        conn.execute(
            "INSERT OR IGNORE INTO video_parts (bvid, page, cid, title) VALUES (?, ?, ?, ?)",
            (bvid, int(page), fields.get("cid") or None, fields.get("title") or None),
        )
        conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"[ensure_part_row] SQLite 写入失败: {e}")
        return False
    finally:
        conn.close()


def update_part(config: dict, bvid: str, page: int, **fields: Any) -> bool:
    """更新某一 P 的字段（表里没有的列自动跳过）。"""
    wanted = [(k, v) for k, v in fields.items() if k in _PART_FIELDS and v is not None]
    if not wanted:
        return False
    conn = _connect(config)
    if conn is None:
        return False
    try:
        sets = ", ".join(f"{k} = ?" for k, _ in wanted)
        values = [v for _, v in wanted] + [bvid, int(page)]
        conn.execute(
            f"UPDATE video_parts SET {sets}, updated_at = CURRENT_TIMESTAMP"
            f" WHERE bvid = ? AND page = ?",
            values,
        )
        conn.commit()
        return True
    except sqlite3.Error as e:
        print(f"[update_part] SQLite 写入失败: {e}")
        return False
    finally:
        conn.close()


def sync_video_status(config: dict, bvid: str, total: Optional[int] = None) -> Optional[str]:
    """把视频级状态按各分P 的实际结果收敛一次，返回写入的状态。

    分P 只写 `video_parts` 的话，`videos.status` 会永远停在 `pending`：
    一个 18 P 全做完的视频，在库里却显示"还没处理"，统计和排查都被误导。
    收敛规则（任一 P 还没做完，就不算完成）：
        needs_user > 未完成 > completed

    `total` 是视频的总 P 数。必须传，否则「只跑了 1 P 的视频」会因为
    `video_parts` 里就一行、且这行是 completed，被误判成整体完成。
    """
    if not bvid:
        return None
    conn = _connect(config)
    if conn is None:
        return None
    try:
        rows = conn.execute(
            "SELECT status, processing_type FROM video_parts WHERE bvid = ?", (bvid,)
        ).fetchall()
        statuses = [str(row[0] or "pending").strip().lower() for row in rows]
        if not statuses:
            return None
        if "needs_user" in statuses:
            target = "needs_user"
        elif total and len(statuses) < int(total):
            target = "processing"      # 还有 P 没跑过
        elif all(s == "completed" for s in statuses):
            target = "completed"
        elif any(s in ("completed", "processing", "running") for s in statuses):
            target = "processing"
        else:
            target = "pending"

        # 顺带汇总处理类型：各 P 一致就用那个值，混合过就记 full。
        # 留成 none 的话，按类型查库会整批漏掉多 P 视频。
        kinds = {str(row[1] or "").strip().lower() for row in rows}
        kinds.discard("")
        kinds.discard("none")
        if len(kinds) == 1:
            ptype = kinds.pop()
        elif kinds:
            ptype = "full"
        else:
            ptype = ""

        conn.execute(
            "UPDATE videos SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE bvid = ?",
            (target, bvid))
        if ptype:
            conn.execute("UPDATE videos SET processing_type = ? WHERE bvid = ?", (ptype, bvid))
        conn.commit()
        return target
    except sqlite3.Error as e:
        print(f"[sync_video_status] SQLite 写入失败: {e}")
        return None
    finally:
        conn.close()


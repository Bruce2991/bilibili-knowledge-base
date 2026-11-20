"""处理记录存储 - SQLite 替代 JSON 文件。

设计要点：
- 原子写入（事务）
- 索引查询（按 bvid / status / mid）
- 状态机：success / failed / exhausted / skipped
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from .logger import logger

StatusType = Literal["success", "failed", "exhausted", "skipped", "needs_review"]


class ProcessedStore:
    """处理记录存储。

    Schema:
        CREATE TABLE processed (
            bvid TEXT PRIMARY KEY,
            mid INTEGER,
            title TEXT,
            status TEXT,
            retry_count INTEGER DEFAULT 0,
            error TEXT,
            processed_at TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed (
                    bvid TEXT PRIMARY KEY,
                    mid INTEGER,
                    title TEXT,
                    status TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    error TEXT,
                    processed_at TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON processed(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mid ON processed(mid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_processed_at ON processed(processed_at)")

    def get(self, bvid: str) -> dict[str, Any] | None:
        """获取某视频的处理记录。"""
        with self._lock, self._get_conn() as conn:
            row = conn.execute("SELECT * FROM processed WHERE bvid = ?", (bvid,)).fetchone()
            return dict(row) if row else None

    def upsert(
        self,
        *,
        bvid: str,
        status: StatusType,
        title: str = "",
        mid: int | None = None,
        retry_count: int = 0,
        error: str | None = None,
    ) -> None:
        """插入或更新处理记录。"""
        processed_at = datetime.now().isoformat()
        with self._lock, self._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO processed (bvid, mid, title, status, retry_count, error, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(bvid) DO UPDATE SET
                    mid = excluded.mid,
                    title = excluded.title,
                    status = excluded.status,
                    retry_count = excluded.retry_count,
                    error = excluded.error,
                    processed_at = excluded.processed_at
                """,
                (bvid, mid, title, status, retry_count, error, processed_at),
            )
        logger.debug(f"processed record updated: bvid={bvid} status={status}")

    def list_records(
        self,
        *,
        status: StatusType | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """列出处理记录。"""
        with self._lock, self._get_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM processed WHERE status = ? ORDER BY processed_at DESC LIMIT ? OFFSET ?",
                    (status, limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM processed ORDER BY processed_at DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict[str, int]:
        """统计各状态数量。"""
        with self._lock, self._get_conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM processed GROUP BY status"
            ).fetchall()
            return {r["status"]: r["cnt"] for r in rows}

    def reset(self, bvid: str) -> bool:
        """重置某视频记录（重新处理）。返回是否存在。"""
        with self._lock, self._get_conn() as conn:
            cur = conn.execute("DELETE FROM processed WHERE bvid = ?", (bvid,))
            return cur.rowcount > 0

"""批量处理 - asyncio + Semaphore 控制并发。

设计要点：
- 异步并发 + 信号量控制并发数
- 进度回调（on_progress）供外部监听
- 入参去重（同一 bvid 只处理一次）
- 跳过已成功处理（除非 force=True）
- 统计汇总
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import BilibiliProcessorConfig
from .logger import logger
from .models import BatchSummary, ProcessResult
from .storage import ProcessedStore
from .subtitle import process_video

ProgressCallback = Callable[[dict[str, Any]], None]

# BV 号：固定 12 位（BV + 10 位字母数字），大小写敏感（不误匹配 `bvid=` 片段）
_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{9,11})(?![0-9A-Za-z])")


class BatchProcessor:
    """批量处理器。

    使用示例：
        config = load_config(...)
        store = ProcessedStore(config.storage.processed_db)
        async with BatchProcessor(config, store) as batch:
            batch.enqueue(["BV1xxx", "BV2xxx"])
            summary = await batch.run()

        # 带进度回调
        def on_progress(event): print(event)
        async with BatchProcessor(config, store, on_progress=on_progress) as batch:
            ...
    """

    def __init__(
        self,
        config: BilibiliProcessorConfig,
        processed_store: ProcessedStore | None = None,
        *,
        on_progress: ProgressCallback | None = None,
        force: bool = False,
    ):
        self.config = config
        self.processed_store = processed_store or ProcessedStore(config.storage.processed_db)
        self.on_progress = on_progress
        self.force = force

        self._queue: list[tuple[str, str, int | None]] = []  # (bvid, title, mid)
        self._results: list[ProcessResult] = []
        self._semaphore = asyncio.Semaphore(config.batch.max_concurrent)
        self._stats = {"success": 0, "failed": 0, "skipped": 0, "retried": 0, "needs_review": 0}
        self._claimed = 0  # 已开始处理的 worker 数（用于进度上报）

    async def __aenter__(self) -> BatchProcessor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        pass

    # ============ 入参管理 ============

    def enqueue(self, bvid: str, title: str = "", mid: int | None = None) -> None:
        """添加一个视频到队列。"""
        parsed = self._parse_bvid(bvid)
        if not parsed:
            logger.warning(f"跳过无效 BV 号: {bvid}")
            return
        # 去重
        if any(b == parsed for b, _, _ in self._queue):
            return
        self._queue.append((parsed, title or parsed, mid))
    def enqueue_many(self, bvids: list[str]) -> None:
        """批量添加。"""
        for bv in bvids:
            self.enqueue(bv)

    def enqueue_from_file(self, file_path: str | Path) -> int:
        """从文件读取（每行一个 BV 号或 URL）。返回成功读取的数量。"""
        path = Path(file_path).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"文件不存在: {path}")

        count = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parsed = self._parse_bvid(line)
            if parsed:
                self.enqueue(parsed)
                count += 1
        return count

    @staticmethod
    def _parse_bvid(s: str) -> str | None:
        m = _BVID_RE.search(s)
        return m.group(1) if m else None

    # ============ 执行 ============

    async def run(self) -> BatchSummary:
        """执行批量处理。"""
        if not self._queue:
            logger.warning("批量队列为空，跳过执行")
            return BatchSummary(total=0, success=0, failed=0, skipped=0, retried=0)

        # 跳过已成功的（除非 force）
        work_list: list[tuple[str, str, int | None]] = []
        for bvid, title, mid in self._queue:
            if not self.force and self.processed_store:
                prev = self.processed_store.get(bvid)
                if prev and prev.get("status") == "success":
                    logger.info(f"⏭️  已成功处理，跳过: {title} ({bvid})")
                    self._stats["skipped"] += 1
                    continue
            work_list.append((bvid, title, mid))

        total = len(work_list)
        logger.info(f"🚀 开始批量处理: 总数 {total}，并发 {self.config.batch.max_concurrent}")
        start_time = time.time()

        # 并发执行
        tasks = [self._worker(bvid, title, mid, total) for bvid, title, mid in work_list]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 收集结果
        for r in results:
            if isinstance(r, Exception):
                self._stats["failed"] += 1
                logger.error(f"任务异常: {r}")
                continue
            self._results.append(r)
            if r.success:
                self._stats["success"] += 1
                if r.requires_review:
                    self._stats["needs_review"] += 1
            else:
                self._stats["failed"] += 1
            if r.attempts > 1:
                self._stats["retried"] += 1

        duration = time.time() - start_time
        summary = BatchSummary(
            total=total,
            success=self._stats["success"],
            failed=self._stats["failed"],
            skipped=self._stats["skipped"],
            retried=self._stats["retried"],
            needs_review=self._stats["needs_review"],
            duration_sec=duration,
            results=self._results,
        )

        self._emit({"event": "batch_complete", **self._stats, "duration_sec": duration})
        self._log_summary(summary)
        return summary

    async def _worker(self, bvid: str, title: str, mid: int | None, total: int) -> ProcessResult:
        """单个 worker。"""
        async with self._semaphore:
            self._claimed += 1
            self._emit({
                "event": "worker_start",
                "bvid": bvid,
                "title": title,
                "completed": self._claimed - 1,
                "total": total,
            })

            def child_progress(event: dict[str, Any]) -> None:
                event["bvid"] = bvid
                event["title"] = title
                self._emit(event)

            try:
                result = await process_video(
                    bvid, self.config,
                    on_progress=child_progress,
                    processed_store=self.processed_store,
                )

                # 处理后等待（反爬）
                if self.config.batch.process_interval_sec > 0:
                    await asyncio.sleep(self.config.batch.process_interval_sec)

                return result
            except Exception as e:
                logger.error(f"❌ {title} ({bvid}): {e}")
                return ProcessResult(
                    success=False, bvid=bvid, title=title, error=str(e),
                )

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_progress:
            try:
                self.on_progress(event)
            except Exception as e:
                logger.warning(f"进度回调异常: {e}")

    def _log_summary(self, summary: BatchSummary) -> None:
        logger.info("=" * 60)
        logger.info("📊 批量处理完成")
        nr = summary.needs_review
        nr_str = f" | 需人工 review: {nr}" if nr else ""
        logger.info(
            f"   总数: {summary.total} | 成功: {summary.success}{nr_str} | "
            f"失败: {summary.failed} | 跳过: {summary.skipped} | 重试过: {summary.retried}"
        )
        logger.info(f"   耗时: {summary.duration_sec:.1f}s")
        logger.info("=" * 60)

        failed = [r for r in self._results if not r.success]
        if failed:
            logger.warning(f"❌ 失败视频 ({len(failed)} 个):")
            for r in failed[:10]:  # 最多列 10 个
                logger.warning(f"   • {r.title} ({r.bvid}): {r.error[:100] if r.error else ''}")

        # 列出需人工 review 的视频
        needs_review = [r for r in self._results if r.requires_review]
        if needs_review:
            logger.warning(f"⚠️ 需人工 review 的视频 ({len(needs_review)} 个):")
            for r in needs_review[:10]:
                logger.warning(f"   • {r.title} ({r.bvid})")
                for reason in r.review_reasons[:2]:
                    logger.warning(f"       - {reason}")


def run_batch_sync(
    bvids: list[str],
    config: BilibiliProcessorConfig,
    *,
    file_path: str | Path | None = None,
    on_progress: ProgressCallback | None = None,
    force: bool = False,
) -> BatchSummary:
    """同步批量处理入口（CLI 友好）。"""
    return asyncio.run(
        _run_batch_async(bvids, config, file_path=file_path, on_progress=on_progress, force=force)
    )


async def _run_batch_async(
    bvids: list[str],
    config: BilibiliProcessorConfig,
    *,
    file_path: str | Path | None = None,
    on_progress: ProgressCallback | None = None,
    force: bool = False,
) -> BatchSummary:
    store = ProcessedStore(config.storage.processed_db)
    async with BatchProcessor(config, store, on_progress=on_progress, force=force) as batch:
        if file_path:
            count = batch.enqueue_from_file(file_path)
            logger.info(f"📋 从文件读取到 {count} 个视频")
        else:
            batch.enqueue_many(bvids)
        return await batch.run()

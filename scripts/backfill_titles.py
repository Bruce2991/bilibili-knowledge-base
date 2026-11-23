#!/usr/bin/env python3
"""从已有文件名回推视频标题，补进 `videos.title`。

为什么需要它：合并多份老库后，大量记录的 `title` 是空的（老版本只管下载和转写，
不写标题），于是列表/搜索里全是 `BV1xx`。其实标题一直躺在文件名里——
`{标题}_{BV}_raw.md` 的 `{标题}` 就是。既然本地有，就不该再去请求接口。

安全性：
- 只填空标题，已有标题一行都不覆盖；
- 只在对应文件真实存在时才用它的文件名，凭空的路径不采信；
- 反推不出来（文件名里只有 BV、或反推结果就是 BV）就跳过，留空不猜；
- 本地推不出来的才走接口（`--from-api`），一次一条、带间隔，不并发猛打；
- `--dry-run` 不写库。

用法：
    python scripts/backfill_titles.py --dry-run
    python scripts/backfill_titles.py
    python scripts/backfill_titles.py --from-api        # 本地推不出的再问一次接口
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

# `{标题}_{BV}[_P{n}][_raw].ext`；标题部分用惰性匹配，避免把 `_` 吃进标题
_FILENAME_RE = re.compile(
    r"^(?P<title>.+?)_(?P<bvid>BV[0-9A-Za-z]{10})(?:_P\d+(?:_raw)?|_raw)?\.[^.]+$"
)

# 按可信度排序：转录稿和总结的文件名都是从视频标题生成的
_SOURCES = ("transcript_path", "summary_path", "audio_path", "download_path")


def title_from_filename(path: str, bvid: str = "") -> str:
    """从产物文件名反推标题；推不出来返回空串。"""
    if not path:
        return ""
    match = _FILENAME_RE.match(os.path.basename(path))
    if not match:
        return ""
    title = match.group("title").strip()
    if not title or title == match.group("bvid") or title == bvid:
        return ""
    return title


def _empty_title(row: sqlite3.Row) -> bool:
    title = (row["title"] or "").strip()
    return not title


def backfill(config: dict, *, dry_run: bool = False, limit: int = 0,
             quiet: bool = False, from_api: bool = False,
             interval: float = 0.4) -> int:
    db_path = config.get("database_path") or ""
    if not db_path or not os.path.isfile(db_path):
        print(f"找不到数据库: {db_path or '(未配置)'}")
        return 1

    if not dry_run:
        backup_dir = os.path.join(config.get("data_root") or os.path.dirname(db_path),
                                  ".kb-archive", "db-backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(backup_dir, f"{os.path.basename(db_path)}.bak-{stamp}")
        shutil.copy2(db_path, backup)
        print(f"数据库已备份: {backup}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    columns = ", ".join(_SOURCES)
    rows = conn.execute(
        f"SELECT bvid, title, {columns} FROM videos"
        f" WHERE title IS NULL OR trim(title) = ''"
    ).fetchall()
    total_empty = len(rows)

    filled: list[tuple[str, str]] = []
    unresolved: list[str] = []
    for row in rows:
        title = ""
        for column in _SOURCES:
            path = row[column]
            if path and os.path.isfile(path):
                title = title_from_filename(path, row["bvid"])
                if title:
                    break
        if title:
            filled.append((row["bvid"], title))
        else:
            unresolved.append(row["bvid"])

    print(f"空标题 {total_empty} 条；本地可回填 {len(filled)} 条；本地推不出 {len(unresolved)} 条")

    if from_api and unresolved:
        from bilibili_knowledge_base import BilibiliKnowledgeBase

        kb = BilibiliKnowledgeBase(config)
        got = 0
        for i, bvid in enumerate(unresolved, 1):
            if limit and len(filled) >= limit:
                break
            try:
                info = kb.get_video_info(bvid) or {}
            except Exception as exc:  # 网络/接口异常不该中断整批
                print(f"  [接口失败] {bvid}: {exc}")
                continue
            title = str(info.get("title") or "").strip()
            if title:
                filled.append((bvid, title))
                got += 1
                print(f"  接口 {bvid}  {title[:60]}")
            if interval and i < len(unresolved):
                time.sleep(interval)
        print(f"接口补齐 {got} 条")

    if not quiet:
        for bvid, title in filled[:20]:
            print(f"  {bvid}  {title[:60]}")
        if len(filled) > 20:
            print(f"  ... 其余 {len(filled) - 20} 条略")

    if dry_run:
        print("\n预演（未写库）")
        conn.close()
        return 0

    with conn:
        conn.executemany(
            "UPDATE videos SET title = ? WHERE bvid = ? AND (title IS NULL OR trim(title) = '')",
            [(title, bvid) for bvid, title in filled],
        )
    left = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE title IS NULL OR trim(title) = ''"
    ).fetchone()[0]
    conn.close()

    print(f"\n完成：写入 {len(filled)} 条；仍为空 {left} 条")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从文件名回填视频标题")
    ap.add_argument("--config", help="配置文件路径（默认自动搜索）")
    ap.add_argument("--data-root", help="数据根目录（覆盖配置）")
    ap.add_argument("--dry-run", action="store_true", help="只报告，不写库")
    ap.add_argument("--limit", type=int, default=0, help="最多写入多少条（0=不限）")
    ap.add_argument("--quiet", action="store_true", help="不逐条打印")
    ap.add_argument("--from-api", action="store_true",
                    help="本地推不出来的再逐条问 B 站接口")
    ap.add_argument("--interval", type=float, default=0.4, help="接口调用间隔秒数")
    args = ap.parse_args(argv)

    from bilibili_knowledge_base import load_config

    config = load_config(args.config, args.data_root, verbose=True)
    return backfill(config, dry_run=args.dry_run, limit=args.limit,
                    quiet=args.quiet, from_api=args.from_api,
                    interval=args.interval)


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""把已有产物迁到当前布局：`<根>/<博主>/[<合集>]/[<标题_BV>/]<文件名>`。

为什么需要它：0.7.0 之前产物平铺在根目录、文件名也不带标题；0.7.1/0.7.2 加了
博主层、合集层、带标题的文件名。新产物按新规则落盘，老产物留在老位置，于是同一个
知识库里三套布局并存。探测是递归的，**不迁也不会重下**，这个脚本纯粹是为了
「目录看起来是一套规则」。

关键设计：目标路径**直接用运行时的 `kb._artifact()` 算**，不在这里重写一遍模板规则——
两套规则一旦有分歧，就会迁到「运行时找不到」的位置，下次必然重下。

用法：
    python scripts/migrate_layout.py --data-root /d/B站知识库 --dry-run
    python scripts/migrate_layout.py --data-root /d/B站知识库
    python scripts/migrate_layout.py --data-root /d/B站知识库 --only BV1fsbH6iEyq,BV1THKyzBER6

安全性：
- 改前自动备份数据库；
- 目标已存在时不动（只报告冲突）；
- 拿不到博主名就整条跳过（宁可少迁，不可迁错目录）；
- dry-run 不建目录、不动文件、不写库。
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from core.paths import KINDS  # noqa: E402

# 产物种类 → 数据库列
COLUMNS = {kind: meta[1] for kind, meta in KINDS.items()}


@contextmanager
def _no_mkdir():
    """dry-run 期间禁掉 os.makedirs。

    `artifact_path()` 会顺手建目录（这是它修 ffmpeg 静默失败的一部分），
    dry-run 不该留下空目录，但也不能为了 dry-run 复制一套路径规则。
    """
    real = os.makedirs
    os.makedirs = lambda *a, **k: None  # type: ignore[assignment]
    try:
        yield
    finally:
        os.makedirs = real


def _suffix(filename: str) -> str:
    return os.path.splitext(filename)[1].lstrip(".").lower()


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _move(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)


def migrate(config: dict, *, dry_run: bool = False, only: set[str] | None = None,
            kb=None) -> int:
    db_path = config.get("database_path") or ""
    if not db_path or not os.path.isfile(db_path):
        print(f"找不到数据库: {db_path or '(未配置)'}")
        return 1

    if not dry_run:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = f"{db_path}.bak-{stamp}"
        shutil.copy2(db_path, backup)
        print(f"数据库已备份: {backup}")

    from bilibili_knowledge_base import BilibiliKnowledgeBase

    kb = kb or BilibiliKnowledgeBase(config)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    moved = skipped = conflicts = failed = 0
    rows: list[tuple[str, str, int | None, sqlite3.Row]] = []

    def target_of(kind: str, bvid: str, title: str, page, ext: str, creator: str) -> str:
        return kb._artifact(kind, bvid, title, page, ext=ext, creator_name=creator)

    ctx = _no_mkdir() if dry_run else None
    if ctx:
        ctx.__enter__()
    try:
        # ---------- 单 P（videos 表） ----------
        for row in conn.execute("SELECT * FROM videos").fetchall():
            bvid = row["bvid"]
            if only and bvid not in only:
                continue
            title = (row["title"] or "").strip()
            if not title or title == bvid:
                title = kb._title_of(bvid)
            creator = kb._creator_of(bvid)
            if not creator:
                print(f"  [跳过] {bvid}: 取不到博主名，宁可不动")
                skipped += 1
                continue

            print(f"\n{bvid}  {title[:30]}  博主={creator}")
            for kind, column in COLUMNS.items():
                current = row[column]
                if not current or not os.path.isfile(current):
                    continue
                ext = _suffix(current)
                target = target_of(kind, bvid, title, None, ext, creator)
                if not target:
                    print(f"  {kind}: 算不出目标路径，跳过")
                    skipped += 1
                    continue
                if _same(current, target):
                    continue
                if os.path.exists(target):
                    print(f"  {kind}: 目标已存在，跳过 → {os.path.basename(target)}")
                    conflicts += 1
                    continue
                print(f"  {kind}: {os.path.relpath(current, config['data_root'])}")
                print(f"      → {os.path.relpath(target, config['data_root'])}")
                if not dry_run:
                    try:
                        _move(current, target)
                    except OSError as exc:
                        print(f"      移动失败: {exc}")
                        failed += 1
                        continue
                    cursor = conn.cursor()
                    cursor.execute(
                        f"UPDATE videos SET {column} = ?, updated_at = CURRENT_TIMESTAMP"
                        f" WHERE bvid = ?", (target, bvid))
                    conn.commit()
                moved += 1

        # ---------- 多 P（video_parts 表） ----------
        part_rows = conn.execute(
            "SELECT bvid, page, download_path, audio_path, transcript_path, summary_path"
            " FROM video_parts ORDER BY bvid, page").fetchall()
        by_video: dict[str, list[sqlite3.Row]] = {}
        for row in part_rows:
            if only and row["bvid"] not in only:
                continue
            by_video.setdefault(row["bvid"], []).append(row)

        for bvid, parts in by_video.items():
            title = kb._title_of(bvid)
            creator = kb._creator_of(bvid)
            if not creator:
                print(f"  [跳过] {bvid} 的分P: 取不到博主名")
                skipped += len(parts)
                continue
            print(f"\n{bvid}  {title[:30]}  博主={creator}  分P {len(parts)} 个")
            for row in parts:
                page = int(row["page"])
                for kind, column in COLUMNS.items():
                    current = row[column]
                    if not current or not os.path.isfile(current):
                        continue
                    ext = _suffix(current)
                    target = target_of(kind, bvid, title, page, ext, creator)
                    if not target:
                        skipped += 1
                        continue
                    if _same(current, target):
                        continue
                    if os.path.exists(target):
                        print(f"  P{page} {kind}: 目标已存在，跳过 → {os.path.basename(target)}")
                        conflicts += 1
                        continue
                    print(f"  P{page} {kind}: {os.path.basename(current)} → "
                          f"{os.path.relpath(target, config['data_root'])}")
                    if not dry_run:
                        try:
                            _move(current, target)
                        except OSError as exc:
                            print(f"      移动失败: {exc}")
                            failed += 1
                            continue
                        conn.execute(
                            f"UPDATE video_parts SET {column} = ?, updated_at = CURRENT_TIMESTAMP"
                            f" WHERE bvid = ? AND page = ?", (target, bvid, page))
                        conn.commit()
                    moved += 1
    finally:
        if ctx:
            ctx.__exit__(None, None, None)
        conn.close()

    head = "预演（未改动任何文件）" if dry_run else "完成"
    print(f"\n{head}: 迁移 {moved} 个文件，跳过 {skipped}，目标冲突 {conflicts}，失败 {failed}")
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把已有产物迁到当前目录布局与命名")
    ap.add_argument("--config", help="配置文件路径（默认自动搜索）")
    ap.add_argument("--data-root", help="数据根目录（覆盖配置）")
    ap.add_argument("--dry-run", action="store_true", help="只打印会怎么迁，不动文件")
    ap.add_argument("--only", help="只处理这些 BV（逗号分隔）")
    args = ap.parse_args(argv)

    from bilibili_knowledge_base import load_config

    config = load_config(args.config, args.data_root, verbose=True)
    only = {b.strip() for b in (args.only or "").split(",") if b.strip()} or None
    return migrate(config, dry_run=args.dry_run, only=only)


if __name__ == "__main__":
    sys.exit(main())

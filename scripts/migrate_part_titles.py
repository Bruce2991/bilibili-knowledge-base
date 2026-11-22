#!/usr/bin/env python3
"""把 0.7.0 时代的分P 产物改名，并补上「这一 P 是哪一集」。

背景：0.7.0 的多 P 产物叫 `P2.mp4` / `P2_raw.md`，文件名里既没有视频标题、
也没有分P标题；`video_parts.title` 同样一直是空的。结果就是磁盘上一堆 P2、P3，
数据库里一排 P1..P18，事后完全认不出哪一集是什么。0.7.1 起新产物叫
`{标题前20字}_{BV}_P2.mp4`，这个脚本负责把老产物迁到新命名上。

用法：
    python scripts/migrate_part_titles.py --data-root /d/B站知识库            # 迁移
    python scripts/migrate_part_titles.py --data-root /d/B站知识库 --dry-run  # 只看会改什么
    python scripts/migrate_part_titles.py --data-root /d/B站知识库 --no-rename # 只补标题

安全性：
- 改名前自动备份数据库（`<db>.bak-<时间戳>`）；
- 目标文件已存在时不动，避免覆盖；
- 老命名仍能被探测识别，所以**不迁移也不会重复下载**，这个脚本纯粹是为了
  「文件名/数据库里看得出是哪个视频的哪一集」这个可读性。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from core.paths import KINDS, PART_TEMPLATES, safe_title  # noqa: E402
from core.store import sync_video_status  # noqa: E402

# DB 列 ← 产物种类
COLUMNS = {kind: meta[1] for kind, meta in KINDS.items()}


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _legacy_re(page: int) -> re.Pattern:
    """只认 `P2.mp4` / `P2_raw.md` 这种「纯 P 序号」的名字。

    刻意不用 `startswith("P2")`：那样 `P20.mp4` 会被当成 `P2` 的产物。
    """
    return re.compile(rf"^P{page}(?:_raw)?\.[^.]+$")


def _target_name(kind: str, title: str, bvid: str, page: int, suffix: str) -> str:
    """按新命名算出目标文件名（扩展名沿用原文件，不乱猜容器格式）。"""
    template = PART_TEMPLATES[kind]
    clean = safe_title(title)
    if not clean:
        # 拿不到标题时退化成 `{BV}_P2.mp4`，与新产物降级规则一致
        template = template.replace("{safe_title}_", "")
    name = (template.replace("{bvid}", bvid)
                    .replace("{safe_title}", clean)
                    .replace("{page}", str(page)))
    if "{ext}" in name:
        name = name.replace("{ext}", suffix)
    return name


def _suffix_of(filename: str) -> str:
    return os.path.splitext(filename)[1].lstrip(".").lower()


def _online_meta(kb, bvid: str) -> tuple[str, dict[int, str], dict[int, str]]:
    """联网取「视频标题 + 每 P 的标题 + 每 P 的 cid」；失败就返回空，让调用方保留原样。"""
    try:
        info = kb._meta_of(bvid) or {}
    except Exception as exc:  # 网络/Cookie 问题都不该让迁移失败
        print(f"  [警告] 取 {bvid} 元数据失败（{type(exc).__name__}: {exc}），将跳过联网补全")
        return "", {}, {}
    video_title = str(info.get("title") or "").strip()
    names: dict[int, str] = {}
    cids: dict[int, str] = {}
    for chunk in info.get("pages") or []:
        try:
            page = int(chunk.get("page") or 0)
        except (TypeError, ValueError):
            continue
        if not page:
            continue
        name = str(chunk.get("part") or chunk.get("title") or "").strip()
        if name:
            names[page] = name
        cid = str(chunk.get("cid") or "").strip()
        if cid:
            cids[page] = cid
    return video_title, names, cids


def migrate(config: dict, *, dry_run: bool = False, rename: bool = True,
            kb=None) -> int:
    """执行迁移。`kb` 可注入（测试用），不传就按配置现造一个。"""
    db_path = config.get("database_path") or ""
    if not db_path or not os.path.isfile(db_path):
        print(f"找不到数据库: {db_path or '(未配置)'}")
        return 1

    conn = _connect(db_path)
    if not _has_table(conn, "video_parts"):
        print("这个库里没有 video_parts 表 —— 说明还没有跑过多 P 视频，无需迁移。")
        conn.close()
        return 0

    rows = conn.execute(
        "SELECT bvid, page, title, cid, download_path, audio_path, transcript_path,"
        " summary_path FROM video_parts ORDER BY bvid, page").fetchall()
    if not rows:
        print("video_parts 是空表，无需迁移。")
        conn.close()
        return 0

    if not dry_run:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = f"{db_path}.bak-{stamp}"
        shutil.copy2(db_path, backup)
        print(f"数据库已备份: {backup}")

    from bilibili_knowledge_base import BilibiliKnowledgeBase  # noqa: E402

    kb = kb or BilibiliKnowledgeBase(config)

    renamed = filled = skipped = 0
    dirty = False
    by_bvid: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_bvid.setdefault(row["bvid"], []).append(row)

    for bvid, parts in by_bvid.items():
        online_title, names, cids = _online_meta(kb, bvid)
        video_title = str(config_title(conn, bvid) or "").strip() or online_title
        print(f"\n{bvid}  {video_title[:40] or '(拿不到标题，将只补数据库)'}  共 {len(parts)} P")

        for row in parts:
            page = int(row["page"] or 1)
            updates: dict[str, object] = {}

            part_title = names.get(page)
            if part_title and not (row["title"] or "").strip():
                updates["title"] = part_title
                filled += 1
                print(f"  P{page}: 标题 → {part_title}")
            part_cid = cids.get(page)
            if part_cid and not (row["cid"] or "").strip():
                updates["cid"] = part_cid

            for kind, column in COLUMNS.items():
                current = row[column]
                if not current:
                    continue
                path = Path(current)
                if not path.is_file():
                    continue
                if not _legacy_re(page).match(path.name):
                    continue        # 已经是新命名/用户自定义名字，不动
                if not rename:
                    continue
                title = video_title
                suffix = _suffix_of(path.name)
                target = path.with_name(_target_name(kind, title, bvid, page, suffix))
                if target.exists():
                    skipped += 1
                    print(f"  P{page} {kind}: 目标已存在，跳过 → {target.name}")
                    continue
                if dry_run:
                    print(f"  P{page} {kind}: {path.name} → {target.name}")
                else:
                    try:
                        os.replace(path, target)
                    except OSError as exc:
                        print(f"  P{page} {kind}: 改名失败 {exc}")
                        continue
                    updates[column] = str(target)
                renamed += 1

            if updates and not dry_run:
                sets = ", ".join(f"{k} = ?" for k in updates)
                conn.execute(
                    f"UPDATE video_parts SET {sets}, updated_at = CURRENT_TIMESTAMP"
                    f" WHERE bvid = ? AND page = ?",
                    (*updates.values(), bvid, page))
                dirty = True

        # 顺手把视频级状态收敛一次：老版本分P 只写 video_parts，
        # videos.status 会一直停在 pending，全做完的视频看着像没处理。
        if not dry_run:
            sync_video_status(config, bvid, total=len(parts))

    if not dry_run and dirty:
        conn.commit()
    conn.close()

    head = "预演（未改动任何文件）" if dry_run else "完成"
    print(f"\n{head}: 改名 {renamed} 个文件，补标题 {filled} 行，跳过 {skipped} 个同名目标")
    return 0


def config_title(conn: sqlite3.Connection, bvid: str) -> str:
    """视频标题优先取库里的（离线可用），没有就让联网元数据补。"""
    if not _has_table(conn, "videos"):
        return ""
    row = conn.execute("SELECT title FROM videos WHERE bvid = ?", (bvid,)).fetchone()
    return (row["title"] if row else "") or ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="迁移分P 产物命名并补全分P 标题")
    parser.add_argument("--config", help="配置文件路径（默认自动搜索 config.yaml/json）")
    parser.add_argument("--data-root", help="数据根目录（覆盖配置里的 data_root）")
    parser.add_argument("--dry-run", action="store_true", help="只打印会做什么，不改文件")
    parser.add_argument("--no-rename", action="store_true", help="只补数据库标题，不改文件名")
    args = parser.parse_args(argv)

    from bilibili_knowledge_base import load_config  # noqa: E402

    config = load_config(args.config, args.data_root, verbose=True)
    return migrate(config, dry_run=args.dry_run, rename=not args.no_rename)


if __name__ == "__main__":
    sys.exit(main())

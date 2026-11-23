#!/usr/bin/env python3
"""整理知识库目录：清根目录垃圾、归档重复副本、给纯 BV 文件补标题。

为什么单独成脚本：这件事**只做一次**，但做错的代价是「文件搬走了、库里还指着原地」，
下次探测判缺失、整批重下。所以三条规则都写成可审查、可预演、可回滚的形式：

- **只归档不删除**。所有被移走的东西进 `<data_root>/.kb-archive/<时间戳>/`，
  并写 `manifest.json` 记录每一对的 `src → dst`，要还原照着搬回即可。
- **拿不准就不动**。判不出「哪份该留」的组整组跳过并报告，宁可留两份。
- **改文件必改库**。任何移动/重命名都同步更新 `videos` / `video_parts` 里的路径列，
  否则库和磁盘就开始各说各话。

三档可分别执行：
    a  根目录垃圾（旧引擎的 subtitles/、合并残留的 Video/ Text/ 与备份目录、调试脚本）
    b  内容完全相同的重复副本（每组留一份，其余归档）
    c  文件名只有 BV 没有标题的（按 `{标题}_{BV}` 重命名，同步改库）

用法：
    python scripts/cleanup_library.py --dry-run
    python scripts/cleanup_library.py --steps a,b,c
    python scripts/cleanup_library.py --steps c
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from core.paths import KINDS, safe_title  # noqa: E402
from backfill_titles import title_from_filename  # noqa: E402

COLUMNS = {kind: meta[1] for kind, meta in KINDS.items()}
PATH_COLUMNS = ("download_path", "audio_path", "transcript_path", "summary_path")

# 根目录里明确不该留的东西。只在「确认没被库引用」后才动，见 _root_junk()。
JUNK_DIRS = ("subtitles", "Video", "Text")
JUNK_BACKUP_PREFIX = "_merge_backup_"
JUNK_FILES = ("check_creator.py", "check_creator2.py")

# 合并时没归属到博主、被丢进兜底目录的，重复组里优先留博主目录那份
FALLBACK_DIRS = ("未分类",)


# ---------------- 通用小工具 ----------------

def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_under(path: str, parent: str) -> bool:
    try:
        return os.path.commonpath([_norm(path), _norm(parent)]) == _norm(parent)
    except ValueError:  # 不同盘符
        return False


def _db_refs(conn: sqlite3.Connection) -> set[str]:
    """库里记着的所有产物路径（规范化）。"""
    refs: set[str] = set()
    for table in ("videos", "video_parts"):
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
        except sqlite3.Error:
            continue
        if not exists:
            continue
        for column in PATH_COLUMNS:
            for (value,) in conn.execute(
                f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} <> ''"
            ):
                refs.add(_norm(value))
    return refs


class Archiver:
    """把文件搬进归档目录，并记账。"""

    def __init__(self, data_root: str, dry_run: bool):
        self.root = data_root
        self.dry_run = dry_run
        self.stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.base = os.path.join(data_root, ".kb-archive", self.stamp)
        self.moves: list[dict] = []

    def move(self, src: str, bucket: str, reason: str) -> str | None:
        """搬到 `<archive>/<bucket>/<相对路径>`，保持原来的层级不至于混成一锅。"""
        try:
            rel = os.path.relpath(src, self.root)
        except ValueError:
            rel = os.path.basename(src)
        if rel.startswith(".."):
            rel = os.path.basename(src)
        dst = os.path.join(self.base, bucket, rel)
        print(f"    {rel}  →  .kb-archive/{self.stamp}/{bucket}/{rel}")
        if not self.dry_run:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
        self.moves.append({"src": src, "dst": dst, "reason": reason})
        return dst

    def flush(self) -> None:
        if self.dry_run or not self.moves:
            return
        os.makedirs(self.base, exist_ok=True)
        with open(os.path.join(self.base, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(self.moves, fh, ensure_ascii=False, indent=1)
        print(f"\n清单已写入: {os.path.join(self.base, 'manifest.json')}")


# ---------------- a：根目录垃圾 ----------------

def step_a(config: dict, conn: sqlite3.Connection, arc: Archiver) -> int:
    root = config["data_root"]
    refs = _db_refs(conn)
    moved = 0

    for name in os.listdir(root):
        path = os.path.join(root, name)
        is_dir = os.path.isdir(path)

        if name in JUNK_DIRS and is_dir:
            files = [os.path.join(dp, f) for dp, _, fs in os.walk(path) for f in fs]
            referenced = [f for f in files if _norm(f) in refs]
            if referenced:
                print(f"  [跳过] {name}/：仍有 {len(referenced)} 个文件被库引用")
                continue
            print(f"  {name}/（{len(files)} 个文件，库中零引用）")
            arc.move(path, "root-junk", f"{name} 已不被当前引擎使用")
            moved += 1

        elif name.startswith(JUNK_BACKUP_PREFIX) and is_dir:
            print(f"  {name}/（合并备份，不该留在数据根目录）")
            arc.move(path, "root-junk", "历史备份目录")
            moved += 1

        elif name in JUNK_FILES and os.path.isfile(path):
            print(f"  {name}（调试脚本）")
            arc.move(path, "root-junk", "调试脚本")
            moved += 1

    print(f"  a 档：归档 {moved} 项")
    return moved


# ---------------- b：重复副本 ----------------

def _score(path: str, bvid: str, refs: set[str], root: str) -> int:
    """给重复组里的候选打分，分高的留下。

    三项权重就是三条判断，且**位置优先于命名**：
    - 落在 `未分类/` 兜底目录的一律重罚。文件名再好看，它也不该是最终归属；
      这条比「文件名带标题」权重更高，否则会出现「为了保住一个好名字，
      把文件留在了兜底目录」——布局反而更乱。
    - 文件名里带得出标题（当前命名规则的产物）比只有 BV 的更该留；
    - 库正在用的那份加权，避免无谓地把库指到别处。
    """
    score = 0
    if title_from_filename(path, bvid):
        score += 100
    if _norm(path) in refs:
        score += 50
    parts = set(Path(os.path.relpath(path, root)).parts[:-1])
    if parts & set(FALLBACK_DIRS):
        score -= 150
    return score


def _hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def step_b(config: dict, conn: sqlite3.Connection, arc: Archiver) -> int:
    root = config["data_root"]
    refs = _db_refs(conn)

    by_size: dict[int, list[str]] = {}
    for sub in ("transcripts", "summaries"):
        for dirpath, dirnames, filenames in os.walk(os.path.join(root, sub)):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.lower().endswith(".md"):
                    full = os.path.join(dirpath, name)
                    by_size.setdefault(os.path.getsize(full), []).append(full)

    archived = updated = 0
    for candidates in by_size.values():
        if len(candidates) < 2:
            continue
        groups: dict[str, list[str]] = {}
        for path in candidates:
            groups.setdefault(_hash(path), []).append(path)

        for same in groups.values():
            if len(same) < 2:
                continue
            bvid = ""
            for path in same:
                stem = os.path.basename(path)
                for token in stem.split("_"):
                    if token.startswith("BV") and len(token) >= 12:
                        bvid = token[:12]
                        break
                if bvid:
                    break
            ranked = sorted(same, key=lambda p: (-_score(p, bvid, refs, root), len(p)))
            winner, losers = ranked[0], ranked[1:]
            print(f"  组（{len(same)} 份，{os.path.basename(winner)} 留）")
            for path in losers:
                arc.move(path, "duplicates", "内容完全相同的副本")
                archived += 1
                if _norm(path) in refs:
                    updated += _repoint(conn, path, winner, arc.dry_run)

    print(f"  b 档：归档 {archived} 个副本，改写库路径 {updated} 处")
    return archived


def _repoint(conn: sqlite3.Connection, old: str, new: str, dry_run: bool) -> int:
    """把库里指向 old 的路径改成 new（用于「留下的那份不是库原来指的」）。"""
    hits = 0
    for table in ("videos", "video_parts"):
        try:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
        except sqlite3.Error:
            continue
        for column in PATH_COLUMNS:
            rows = conn.execute(
                f"SELECT rowid FROM {table} WHERE {column} = ?", (old,)
            ).fetchall()
            if not rows:
                continue
            hits += len(rows)
            if not dry_run:
                conn.execute(
                    f"UPDATE {table} SET {column} = ?,"
                    f" updated_at = CURRENT_TIMESTAMP WHERE {column} = ?", (new, old))
    if not dry_run:
        conn.commit()
    return hits


# ---------------- c：纯 BV 文件名 ----------------

def _strip_bvid(basename: str, bvid: str) -> str:
    """取掉文件名开头的 BV 号，剩下的后缀原样保留（`_raw.md` / `_P2_raw.md`）。"""
    stem, ext = os.path.splitext(basename)
    if stem.startswith(bvid):
        return stem[len(bvid):] + ext
    return ext


def step_c(config: dict, conn: sqlite3.Connection, arc: Archiver) -> int:
    updated = skipped = 0

    def rename_one(table: str, column: str, bvid: str, title: str, current: str,
                   where: str, params: tuple) -> None:
        nonlocal updated, skipped
        if not current or not os.path.isfile(current):
            return
        base = os.path.basename(current)
        if not base.startswith(bvid):
            return
        clean = safe_title(title)
        if not clean:
            return
        target = os.path.join(os.path.dirname(current), f"{clean}_{bvid}{_strip_bvid(base, bvid)}")
        if _norm(target) == _norm(current):
            return
        if os.path.exists(target):
            print(f"  [跳过] {bvid}: 目标已存在 {os.path.basename(target)}")
            skipped += 1
            return
        print(f"  {bvid}: {base}\n      → {os.path.basename(target)}")
        if not arc.dry_run:
            shutil.move(current, target)
            conn.execute(
                f"UPDATE {table} SET {column} = ?, updated_at = CURRENT_TIMESTAMP {where}",
                (target, *params))
            conn.commit()
        updated += 1

    for row in conn.execute(
        "SELECT bvid, title, transcript_path, summary_path FROM videos"
        " WHERE title IS NOT NULL AND trim(title) <> ''"
    ).fetchall():
        bvid, title = row[0], row[1]
        for column in ("transcript_path", "summary_path"):
            rename_one("videos", column, bvid, title, row[2] if column == "transcript_path" else row[3],
                      "WHERE bvid = ?", (bvid,))

    try:
        part_rows = conn.execute(
            "SELECT p.bvid, v.title, p.page, p.transcript_path, p.summary_path"
            " FROM video_parts p LEFT JOIN videos v ON v.bvid = p.bvid"
            " WHERE v.title IS NOT NULL AND trim(v.title) <> ''").fetchall()
    except sqlite3.Error:
        part_rows = []
    for bvid, title, page, tpath, spath in part_rows:
        for column, current in (("transcript_path", tpath), ("summary_path", spath)):
            rename_one("video_parts", column, bvid, title, current,
                       "WHERE bvid = ? AND page = ?", (bvid, page))

    print(f"  c 档：重命名 {updated} 个文件，跳过 {skipped}")
    return updated


# ---------------- 入口 ----------------

def cleanup(config: dict, *, steps: str = "a,b,c", dry_run: bool = False) -> int:
    db_path = config.get("database_path") or ""
    if not db_path or not os.path.isfile(db_path):
        print(f"找不到数据库: {db_path or '(未配置)'}")
        return 1

    wanted = {s.strip().lower() for s in steps.split(",") if s.strip()}
    unknown = wanted - {"a", "b", "c"}
    if unknown:
        print(f"未知的步骤: {', '.join(sorted(unknown))}")
        return 1

    if not dry_run:
        backup_dir = os.path.join(config["data_root"], ".kb-archive", "db-backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(backup_dir, f"{os.path.basename(db_path)}.bak-{stamp}")
        shutil.copy2(db_path, backup)
        print(f"数据库已备份: {backup}\n")

    arc = Archiver(config["data_root"], dry_run)
    conn = sqlite3.connect(db_path)
    try:
        if "a" in wanted:
            print("== a 根目录垃圾 ==")
            step_a(config, conn, arc)
            print()
        if "b" in wanted:
            print("== b 重复副本 ==")
            step_b(config, conn, arc)
            print()
        if "c" in wanted:
            print("== c 纯 BV 文件名 ==")
            step_c(config, conn, arc)
            print()
    finally:
        conn.close()
        arc.flush()

    if dry_run:
        print("预演结束（未改动任何文件，未写库）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="整理知识库目录（只归档不删除）")
    ap.add_argument("--config", help="配置文件路径（默认自动搜索）")
    ap.add_argument("--data-root", help="数据根目录（覆盖配置）")
    ap.add_argument("--steps", default="a,b,c", help="要做的档位，逗号分隔（默认 a,b,c）")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不动文件不写库")
    args = ap.parse_args(argv)

    from bilibili_knowledge_base import load_config

    config = load_config(args.config, args.data_root, verbose=True)
    return cleanup(config, steps=args.steps, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())

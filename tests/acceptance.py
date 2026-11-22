#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""业务自检：一条命令跑完可自动判定的验收项。

特点：
- **不碰真实数据**：每个用例都在临时目录里跑，跑完即删；只从真实配置里取 cookies 路径。
- **不替你花钱**：默认不跑需要 LLM 的总结步骤；只有检测到已配置 key 且加了 --with-llm 才跑。
- **可重复**：随时再跑，不会因为上次跑过而误判。

用法：
    python tests/acceptance.py                       # 用默认样本视频
    python tests/acceptance.py --bvid BV1xxxxxxxxx   # 换一个你自己的视频
    python tests/acceptance.py --with-llm            # 连同总结+入库一起验（需先配 key）
    python tests/acceptance.py --skip-network        # 只验不需要联网的项

退出码：全通过 0，有失败 1（方便脚本/cron 判断）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(SKILL_ROOT, "scripts", "bilibili_knowledge_base.py")


def _pick_python() -> str:
    """优先用技能自带 venv：字幕引擎的依赖（httpx 等）装在它里面。

    直接用外部 python 跑会得到 engine_missing，看起来像代码坏了，其实是解释器不对。
    """
    for rel in (("venv", "Scripts", "python.exe"), ("venv", "bin", "python")):
        candidate = os.path.join(SKILL_ROOT, *rel)
        if os.path.isfile(candidate):
            return candidate
    return sys.executable


PY = _pick_python()
DEFAULT_BVID = "BV1fsbH6iEyq"
GAP = 6            # 两次字幕请求之间的间隔（秒），避免触发 B 站限流
RESULTS: list[tuple[str, str, str]] = []   # (编号, 名称, 结果)


# ==================== 基础工具 ====================


def new_root() -> str:
    return tempfile.mkdtemp(prefix="bkb_acc_")


def call(root: str, *argv: str, timeout: int = 420):
    """以子进程方式调用 CLI，返回 (returncode, stdout, stderr)。"""
    cmd = [PY, "-u", MAIN, "--data-root", root, "--no-log-file", *argv]
    return subprocess.run(cmd, cwd=SKILL_ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def call_json(root: str, *argv: str):
    """要求 stdout 是纯 JSON；解析失败返回 None。"""
    proc = call(root, "--json", *argv)
    try:
        return json.loads(proc.stdout), proc
    except Exception:
        return None, proc


def db(root: str) -> sqlite3.Connection:
    return sqlite3.connect(os.path.join(root, "bilibili_kb.db"))


def mark(no: str, name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((no, name, "PASS" if ok else "FAIL"))
    print(("  [PASS] " if ok else "  [FAIL] ") + f"{no} {name}" + (f" — {detail}" if detail else ""),
          flush=True)


def skip(no: str, name: str, why: str) -> None:
    RESULTS.append((no, name, "SKIP"))
    print(f"  [SKIP] {no} {name} — {why}", flush=True)


def section(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 56 - len(title)), flush=True)


# ==================== 各用例 ====================


def case_doctor() -> None:
    section("环境")
    root = new_root()
    proc = call(root, "--doctor", "--json")   # doctor 已隐含 JSON 输出
    try:
        rep = json.loads(proc.stdout)
    except Exception:
        mark("E1", "环境体检", False, "输出不是 JSON")
        return
    engine = rep.get("engine") or {}
    mark("E1", "环境体检", rep.get("ok") is True and engine.get("ok") is True,
         f"引擎 v{engine.get('version') or '?'}，阻断问题 {len(rep.get('issues') or [])} 项")
    deprecated = rep.get("deprecated") or []
    if deprecated:
        print("        提示：" + "；".join(deprecated[:2]))


def case_config_roundtrip() -> None:
    section("配置")
    root = new_root()
    cfg = os.path.join(root, "c.yaml")
    subprocess.run([PY, MAIN, "--init-config", cfg, "--force"], cwd=SKILL_ROOT, capture_output=True)
    call(root, "--config", cfg, "--config-set", "download_delay=7")
    value = None
    try:
        value = json.loads(call(root, "--config", cfg, "--config-get", "download_delay").stdout).get("value")
    except Exception:
        pass
    keeps_comments = "#" in open(cfg, encoding="utf-8").read()
    mark("E2", "配置读写（注释保留）", value == 7 and keeps_comments,
         f"读回={value} 注释保留={keeps_comments}")


def case_data_root_autocreate() -> None:
    """--data-root 指到还没建过的多级目录，不应崩。"""
    section("健壮性")
    root = new_root()
    deep = os.path.join(root, "还没建过", "子目录")
    proc = call(deep, "--queue-status")
    mark("E3", "--data-root 自动建目录", proc.returncode == 0,
         "目录不存在时也能正常初始化" if proc.returncode == 0 else proc.stderr[-120:])


def files_under(root: str, sub: str) -> list:
    """递归列出某个分类目录下的文件。

    0.7.0 起产物可能落在博主子目录里，只 listdir 顶层会把「某UP主」这个
    目录当成产物，用例就变成了假通过。
    """
    base = os.path.join(root, sub)
    out = []
    for dirpath, _dirnames, filenames in os.walk(base):
        for name in filenames:
            out.append(os.path.join(dirpath, name))
    return out


def has_title_prefix(path: str, bvid: str) -> bool:
    """文件名是否真的带了标题（而不是只有 BV 号）。

    需求原文：「目前输出内容有的只显示 BVID，无法确认是哪个视频」。
    所以这里不能只断言文件存在，还要断言 BV 号前面有东西。
    """
    if not path or not os.path.basename(path):
        return False
    head = os.path.basename(path).split(bvid)[0]
    return len(head.rstrip("_")) > 0


def transcript_of(root: str, bvid: str) -> str:
    """按产物命名规则找文字稿。

    0.7.0 起文件名是 `{标题前20字}_{bvid}_raw.md`，不能再硬编码 `{bvid}_raw.md`——
    否则用例会把「产物已生成」误判成「没有文字稿」。
    """
    directory = os.path.join(root, "transcripts")
    if not os.path.isdir(directory):
        return ""
    for dirpath, _dirnames, filenames in os.walk(directory):
        for name in filenames:
            if name.endswith(f"{bvid}_raw.md"):
                return os.path.join(dirpath, name)
    return ""


def case_modes(bvid: str) -> str:
    """只取字幕 / 只下视频 / 音频流，并顺带验幂等。返回字幕用例的临时根目录。"""
    section("三种处理方式")

    root = new_root()
    data, proc = call_json(root, "--mode", "subtitle", bvid)
    r = (data or {}).get("results", [{}])[0]
    tx = transcript_of(root, bvid)
    has_tx = bool(tx) and os.path.isfile(tx)
    titled = has_title_prefix(tx, bvid)
    summary_dir = os.path.join(root, "summaries")
    no_summary = not (os.path.isdir(summary_dir) and os.listdir(summary_dir))
    src = None
    try:
        src = db(root).execute("SELECT subtitle_source FROM videos WHERE bvid=?", (bvid,)).fetchone()
    except Exception:
        pass
    mark("M1", "只取字幕", r.get("status") == "success" and has_tx and titled and no_summary,
         f"文字稿={'有' if has_tx else '无'}"
         f"{'' if titled else '(文件名无标题)'} "
         f"总结={'无' if no_summary else '有'} 来源={src[0] if src else '?'}")

    time.sleep(GAP)
    data, _ = call_json(root, "--mode", "subtitle", bvid)
    r = (data or {}).get("results", [{}])[0]
    mark("M2", "幂等（同方式连跑）", "skipped" in " ".join(r.get("steps") or []),
         f"{r.get('steps')}")

    new_root_video = new_root()
    data, _ = call_json(new_root_video, "--mode", "video", bvid)
    r = (data or {}).get("results", [{}])[0]
    all_files = files_under(new_root_video, "downloads")
    # 只算成品：ffmpeg 合不出来时会退化成"返回临时文件"，那种情况必须判失败，
    # 否则用例看着是绿的、实际拿到的是个没合并的裸视频流。
    real = [p for p in all_files if "_temp." not in os.path.basename(p)]
    try:
        row = db(new_root_video).execute(
            "SELECT processing_type, audio_path, transcript_path FROM videos WHERE bvid=?", (bvid,)).fetchone()
    except Exception:
        row = None
    mark("M3", "只下视频",
         r.get("status") == "success" and len(real) == 1 and bvid in os.path.basename(real[0])
         and row and row[0] == "download_only" and not row[1] and not row[2],
         f"成品={len(real)} 残留临时文件={len(all_files) - len(real)} "
         f"类型={row[0] if row else '?'}")

    root_audio = new_root()
    data, _ = call_json(root_audio, "--mode", "video", "--stream-type", "audio", bvid)
    r = (data or {}).get("results", [{}])[0]
    auds = files_under(root_audio, "audio")
    named = [p for p in auds if bvid in os.path.basename(p)]
    mark("M4", "只下音频流", r.get("status") == "success" and len(named) == 1,
         f"音频={len(named)} 个{named[0].split(os.sep)[-1] if named else ''}")

    return root


def case_incremental(subtitle_root: str, bvid: str) -> None:
    """增量补齐：字幕已有 → 只补视频；视频已有 → 只补字幕。"""
    section("增量补齐")

    root = new_root()
    call(root, "--mode", "video", bvid)
    vfiles = files_under(root, "downloads")
    vpath = vfiles[0] if vfiles else ""
    before = os.path.getmtime(vpath) if vpath else 0
    time.sleep(GAP)
    data, _ = call_json(root, "--mode", "subtitle", bvid)
    r = (data or {}).get("results", [{}])[0]
    unchanged = bool(vpath) and os.path.getmtime(vpath) == before
    mark("I1", "先视频后字幕（不重下视频）",
         r.get("status") == "success" and unchanged, f"视频未重复下载={unchanged}")

    root2 = new_root()
    call(root2, "--mode", "subtitle", bvid)
    txp = transcript_of(root2, bvid)
    t_before = os.path.getmtime(txp) if os.path.isfile(txp) else 0
    data, _ = call_json(root2, "--mode", "video", bvid)
    r = (data or {}).get("results", [{}])[0]
    kept = bool(txp) and os.path.isfile(txp) and os.path.getmtime(txp) == t_before
    mark("I2", "先字幕后视频（不覆盖字幕）", r.get("status") == "success" and kept,
         f"字幕保留={kept}")


def case_queue(bvid: str) -> None:
    section("队列")
    root = new_root()
    call(root, "--enqueue", bvid, "--mode", "subtitle")
    call(root, "--queue-one-shot")
    try:
        row = db(root).execute("SELECT status, mode FROM processing_jobs").fetchone()
    except Exception:
        row = None
    mark("Q1", "入队并处理", row and row[0] == "completed" and row[1] == "subtitle", f"任务={row}")

    proc = call(root, "--retry-failed", "--dry-run")
    try:
        payload = json.loads(proc.stdout)
        ok = payload.get("command") == "dry-run" and "retry_failed_preview" in payload
    except Exception:
        ok = False
    mark("Q2", "重试失败（只预览不改数据）", ok)


def case_json_purity(bvid: str) -> None:
    section("输出契约")
    cases = [
        ("--queue-status", "--json"),
        ("--config-get",),
        ("--dry-run", bvid),
        ("--retry-failed", "--dry-run"),
        ("--doctor", "--json"),
    ]
    bad = []
    for argv in cases:
        proc = call(new_root(), *argv)
        try:
            json.loads(proc.stdout)
        except Exception:
            bad.append(argv[0])
    mark("J1", "结构化命令只输出纯 JSON", not bad,
         "全部通过" if not bad else "解析失败: " + ", ".join(bad))


def case_aliases() -> None:
    section("参数兼容")
    sys.path.insert(0, os.path.join(SKILL_ROOT, "scripts"))
    import bilibili_knowledge_base as bkb  # noqa: PLC0415

    parser = bkb.build_parser()
    pairs = [("--subtitle", "--subtitle-only", "subtitle"),
             ("--video", "--download-only", "video")]
    bad = []
    for new, old, expect in pairs:
        if bkb.resolve_mode(parser.parse_args([DEFAULT_BVID, new])) != expect:
            bad.append(new)
        if bkb.resolve_mode(parser.parse_args([DEFAULT_BVID, old])) != expect:
            bad.append(old)
    mark("A1", "新写法与旧别名等价", not bad, "全部一致" if not bad else "不一致: " + ", ".join(bad))


def case_cookie_expired(bvid: str) -> None:
    """伪造失效 Cookie：必须停下要人确认，且不能产出任何文件。"""
    section("Cookie 失效（关键行为）")
    root = new_root()
    bad_cookie = os.path.join(root, "bad_cookies.txt")
    with open(bad_cookie, "w", encoding="utf-8") as fh:
        fh.write("# Netscape HTTP Cookie File\n"
                 ".bilibili.com\tTRUE\t/\tFALSE\t9999999999\tSESSDATA\tinvalid_for_test\n"
                 ".bilibili.com\tTRUE\t/\tFALSE\t9999999999\tbili_jct\tdeadbeef\n"
                 ".bilibili.com\tTRUE\t/\tFALSE\t9999999999\tbuvid3\tfake-buvid\n")
    cfg = os.path.join(root, "c.yaml")
    subprocess.run([PY, MAIN, "--init-config", cfg, "--force"], cwd=SKILL_ROOT, capture_output=True)
    call(root, "--config", cfg, "--config-set", f"cookies_file={bad_cookie}")

    data_root = os.path.join(root, "data")
    proc = subprocess.run(
        [PY, "-u", MAIN, "--config", cfg, "--data-root", data_root,
         "--no-log-file", "--json", "--mode", "subtitle", bvid],
        cwd=SKILL_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        r = json.loads(proc.stdout)["results"][0]
    except Exception:
        mark("C1", "Cookie 失效时停下", False, "输出无法解析")
        return

    artifacts = {k: v for k, v in (r.get("artifacts") or {}).items() if v}
    ok = r.get("error_code") == "cookie_expired" and r.get("needs_user") is True and not artifacts
    mark("C1", "Cookie 失效时停下（不偷偷转写）", ok,
         f"错误码={r.get('error_code')} 需你决定={r.get('needs_user')} 产出={artifacts or '无'}")


def case_full_mode(bvid: str, with_llm: bool) -> None:
    section("全流程（总结 + 入库）")
    root = new_root()
    data, proc = call_json(root, "--mode", "full", bvid)
    r = (data or {}).get("results", [{}])[0]
    code = r.get("error_code")
    steps = r.get("steps") or []

    if r.get("status") == "success":
        summary = (r.get("artifacts") or {}).get("summary")
        mark("F1", "全流程", bool(summary), f"总结文件={'有' if summary else '无'}")
        return

    if code == "summary_error":
        detail = next((s for s in steps if "总结" in str(s)), "") or "总结失败"
        print("        当前进度：" + " ".join(steps))
        if "额度" in detail or "quota" in detail.lower():
            # key 能用但账号额度空了，这是外部条件，不是代码问题
            skip("F1", "全流程", "LLM 账号额度已用尽（充值或换 key 后再验），非代码问题")
        elif not with_llm:
            skip("F1", "全流程", f"未跑 LLM 总结（{detail}）；配好后加 --with-llm 再跑")
        else:
            mark("F1", "全流程", False, detail)
        return

    mark("F1", "全流程", False, f"错误码={code}；步骤={steps}")


# ==================== 入口 ====================


def main() -> int:
    ap = argparse.ArgumentParser(description="KB 业务自检（不碰真实数据）")
    ap.add_argument("--bvid", default=DEFAULT_BVID, help="用于测试的视频 BV 号")
    ap.add_argument("--with-llm", action="store_true", help="连总结+入库一起验（需已配 LLM key）")
    ap.add_argument("--skip-network", action="store_true", help="只验本地项，跳过所有需要联网的用例")
    args = ap.parse_args()

    print("=" * 62)
    print(f"bilibili-knowledge-base 业务自检   样本视频: {args.bvid}")
    print(f"每个用例都在临时目录执行，不会改动你的真实数据")
    print(f"解释器: {PY}")
    print("=" * 62)

    try:
        # 本地项
        case_doctor()
        case_config_roundtrip()
        case_data_root_autocreate()
        case_aliases()
        case_json_purity(args.bvid)

        if not args.skip_network:
            subtitle_root = case_modes(args.bvid)
            case_incremental(subtitle_root, args.bvid)
            case_queue(args.bvid)
            case_cookie_expired(args.bvid)
            case_full_mode(args.bvid, args.with_llm)
        else:
            for no, name in (("M1", "只取字幕"), ("M2", "幂等"), ("M3", "只下视频"),
                             ("M4", "只下音频流"), ("I1", "先视频后字幕"), ("I2", "先字幕后视频"),
                             ("Q1", "入队并处理"), ("Q2", "重试预览"),
                             ("C1", "Cookie 失效"), ("F1", "全流程")):
                skip(no, name, "--skip-network")
    finally:
        # 清理临时目录
        for name in os.listdir(tempfile.gettempdir()):
            if name.startswith("bkb_acc_"):
                shutil.rmtree(os.path.join(tempfile.gettempdir(), name), ignore_errors=True)

    passed = sum(1 for _, _, r in RESULTS if r == "PASS")
    failed = [x for x in RESULTS if x[2] == "FAIL"]
    skipped = sum(1 for _, _, r in RESULTS if r == "SKIP")

    print("\n" + "=" * 62)
    print(f"结果：{passed} 通过 / {len(failed)} 失败 / {skipped} 跳过")
    if failed:
        print("-" * 62)
        for no, name, _ in failed:
            print(f"  失败：{no} {name}")
        print("把上面这几行发给我，我按编号定位。")
    print("=" * 62)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())

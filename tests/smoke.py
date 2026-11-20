#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bilibili-knowledge-base 冒烟测试。

设计原则
--------
* **全程隔离**：使用临时目录作 data_root 与临时配置文件，绝不触碰真实数据
* **离线可跑**：不依赖网络；ffmpeg / whisper / bilibili_api 装了就顺带验证，
  没装也不影响通过
* **纯标准库**：不需要 pytest，`python tests/smoke.py` 直接运行

用法
----
    python tests/smoke.py           # 跑全部用例
    python tests/smoke.py -v        # 同时打印每条断言
    python tests/smoke.py -k yaml   # 只跑用例名包含 yaml 的
"""

import argparse
import importlib.util
import json
import os
import py_compile
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bilibili_knowledge_base.py"
RUN_PY = ROOT / "scripts" / "run.py"
EXAMPLE_CONFIG = ROOT / "config.example.yaml"

CASES = []
_MODULE = None


# ============================================================ 基础设施

def case(fn):
    """注册一个测试用例。"""
    CASES.append(fn)
    return fn


class Check:
    """断言助手：失败即抛异常，由 runner 捕获记为失败。"""

    def __init__(self, verbose=False):
        self.verbose = verbose
        self.count = 0

    def _log(self, msg):
        if self.verbose:
            print(f"      \u2713 {msg}")

    def ok(self, cond, msg):
        self.count += 1
        if not cond:
            raise AssertionError(msg)
        self._log(msg)

    def eq(self, actual, expected, msg=""):
        self.count += 1
        if actual != expected:
            raise AssertionError(f"{msg}: 期望 {expected!r}，实际 {actual!r}")
        self._log(f"{msg} = {actual!r}")

    def contains(self, needle, haystack, msg=""):
        self.count += 1
        if needle not in haystack:
            raise AssertionError(f"{msg}: 未找到 {needle!r}")
        self._log(f"{msg}: 包含 {needle!r}")

    def in_(self, value, seq, msg=""):
        self.count += 1
        if value not in seq:
            raise AssertionError(f"{msg}: {value!r} 不在 {seq!r} 中")
        self._log(f"{msg}: {value!r} 属于集合")


def load_module():
    """把主脚本当模块加载（用于纯函数单元测试）。"""
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("_bkb_under_test", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        sys.argv = ["bilibili_knowledge_base.py"]
        spec.loader.exec_module(mod)
        _MODULE = mod
    return _MODULE


def run_cli(args, timeout=120):
    """以子进程方式跑主脚本，返回 CompletedProcess。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT)] + [str(a) for a in args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )


def run_cli_json(args, timeout=120):
    """跑主脚本并解析 stdout 的 JSON。"""
    proc = run_cli(list(args) + ["--json"], timeout=timeout)
    text = (proc.stdout or "").strip()
    start = text.find("{")
    if start == -1:
        raise AssertionError(f"输出中没有 JSON。stdout={text[:300]!r} stderr={proc.stderr[:300]!r}")
    return json.loads(text[start:]), proc


def make_env(base: Path):
    """在临时目录里造一套隔离环境：data_root + config.yaml。"""
    data = base / "data"
    data.mkdir(parents=True, exist_ok=True)
    cfg = base / "config.yaml"
    cfg.write_text(
        "# 测试用配置（临时）\n"
        f"data_root: '{data.as_posix()}'\n"
        "keep_video: false\n"
        "use_external_llm: false\n"
        "whisper_model: base\n"
        "download_dir: null        # 行尾注释，用于回归\n"
        "max_downloads_per_session: 20\n",
        encoding="utf-8",
    )
    return data, cfg


def db_path(data: Path) -> Path:
    return data / "bilibili_kb.db"


# ============================================================ 用例

@case
def test_sources_compile(_, tmp):
    """两个脚本都能通过编译。"""
    for f in (SCRIPT, RUN_PY):
        py_compile.compile(str(f), doraise=True)
    _.ok(True, "bilibili_knowledge_base.py / run.py 编译通过")


@case
def test_mini_yaml_parser(_, tmp):
    """内置极简 YAML 解析器：注释、嵌套、列表、引号、类型转换。"""
    m = load_module()
    text = (
        "# 顶层注释\n"
        "data_root: 'D:/我的库'      # 行尾注释\n"
        "keep_video: false\n"
        "max_downloads_per_session: 20\n"
        "download_delay: 5.5\n"
        "empty_val: null\n"
        "quoted: \"含 空格 的值\"\n"
        "download:\n"
        "  max_concurrent: 2\n"
        "  global_interval: 1.0\n"
        "tags:\n"
        "  - alpha\n"
        "  - beta\n"
    )
    d = m._mini_yaml_load(text)
    _.eq(d["data_root"], "D:/我的库", "中文路径")
    _.eq(d["keep_video"], False, "布尔")
    _.eq(d["max_downloads_per_session"], 20, "整数")
    _.eq(d["download_delay"], 5.5, "浮点")
    _.eq(d["empty_val"], None, "null")
    _.eq(d["quoted"], "含 空格 的值", "双引号字符串")
    _.eq(d["download"]["max_concurrent"], 2, "嵌套-整数")
    _.eq(d["download"]["global_interval"], 1.0, "嵌套-浮点")
    _.eq(d["tags"], ["alpha", "beta"], "块列表")
    _.ok("data_root" in d and "下载" not in d, "注释未被当作配置项")


@case
def test_yaml_dual_path(_, tmp):
    """两条解析路径（PyYAML / 内置）对同一份文本结果一致。"""
    m = load_module()
    text = "data_root: 'D:/a/b'\nkeep_video: true\nnum: 3\n"
    try:
        import yaml  # noqa
        has_pyyaml = True
        via_pyyaml = yaml.safe_load(text)
    except ImportError:
        has_pyyaml = False
        via_pyyaml = None
    via_mini = m._mini_yaml_load(text)

    _.eq(via_mini["data_root"], "D:/a/b", "内置解析器-路径")
    _.eq(via_mini["keep_video"], True, "内置解析器-布尔")
    _.eq(via_mini["num"], 3, "内置解析器-整数")
    if has_pyyaml:
        _.eq(via_pyyaml["data_root"], via_mini["data_root"], "PyYAML 与内置结果一致")
        _.ok(True, "本机已安装 PyYAML，走 PyYAML 路径")
    else:
        _.ok(True, "本机未安装 PyYAML，走内置解析器路径（属正常降级）")


@case
def test_yaml_loader_dispatch(_, tmp):
    """load_yaml_file 能正确读取真实模板文件。"""
    m = load_module()
    d = m.load_yaml_file(str(EXAMPLE_CONFIG))
    _.ok(isinstance(d, dict) and d, "解析 config.example.yaml 得到非空 dict")
    _.ok("data_root" in d, "包含 data_root 键")
    _.contains("file_naming", d, "包含 file_naming 键")
    _.ok(isinstance(d.get("download"), dict), "嵌套节点解析为 dict")


@case
def test_scalar_quoting(_, tmp):
    """YAML 标量序列化：该加引号才加，路径恒加引号。"""
    m = load_module()
    _.eq(m._format_scalar("base"), "base", "普通裸标量不加引号")
    _.eq(m._format_scalar(True), "true", "布尔")
    _.eq(m._format_scalar(20), "20", "整数")
    _.eq(m._format_scalar(None), "null", "空值")
    _.eq(m._format_scalar("D:\\a\\b"), "'D:/a/b'", "Windows 路径转正斜杠+引号")
    _.eq(m._format_scalar("D:/a/b"), "'D:/a/b'", "路径加引号")
    _.eq(m._format_scalar("true"), "'true'", "像布尔的字符串必须加引号")
    _.eq(m._format_scalar("123"), "'123'", "像数字的字符串必须加引号")
    _.eq(m._format_scalar("a: b"), "'a: b'", "含冒号空格必须加引号")
    _.eq(m._format_scalar("#c"), "'#c'", "井号开头必须加引号")
    _.eq(m._format_scalar(""), '""', "空串")
    # 解析回来应保持原义
    roundtrip = m._mini_yaml_load("k: " + m._format_scalar("true"))
    _.eq(roundtrip["k"], "true", "加引号后往返仍是字符串")


@case
def test_apply_yaml_value_keeps_comments(_, tmp):
    """写配置时保留行尾注释、文件换行符与既有格式。"""
    m = load_module()
    original = (
        "# 头部注释\n"
        "download_dir: null        # 视频下载目录\n"
        "whisper_model: base\n"
        "download:\n"
        "  max_concurrent: 2           # 同时下载任务数\n"
    )
    out = m._apply_yaml_value(original, "download_dir", "D:/x")
    _.contains("download_dir: 'D:/x'        # 视频下载目录", out, "行尾注释被保留")

    out2 = m._apply_yaml_value(out, "whisper_model", "small")
    _.contains("whisper_model: small", out2, "裸标量不加引号")
    _.ok("whisper_model: 'small'" not in out2, "未画蛇添足加引号")

    out3 = m._apply_yaml_value(out2, "max_concurrent", 3)
    _.contains("max_concurrent: 3           # 同时下载任务数", out3, "嵌套键+行尾注释")

    out4 = m._apply_yaml_value(out3, "brand_new", "hello")
    _.contains("brand_new: hello", out4, "新键追加")
    _.ok(out4.startswith("# 头部注释"), "头部注释未被破坏")

    # 换行符保持：CRLF 文件写回后不能退化成 LF
    crlf_text = "a: 1\r\nb: 2\r\n"
    out5 = m._apply_yaml_value(crlf_text, "b", 3)
    _.eq(out5, "a: 1\r\nb: 3\r\n", "CRLF 文件改数值后仍是 CRLF")

    crlf2 = "a: 1\r\nb: null        # 行尾注释\r\n"
    out6 = m._apply_yaml_value(crlf2, "b", "D:/x")
    _.eq(out6, "a: 1\r\nb: 'D:/x'        # 行尾注释\r\n",
         "CRLF + 行尾注释同时保留")

    # 字符串 "3" 必须加引号，否则会被解析成数字 3，类型就变了
    out7 = m._apply_yaml_value(crlf_text, "b", "3")
    _.contains("b: '3'", out7, "像数字的字符串加引号以保持类型")


@case
def test_config_roundtrip_isolated(_, tmp):
    """--config-get / --config-set 往返，且不破坏注释与换行符。"""
    data, cfg = make_env(tmp)
    before = cfg.read_bytes()

    proc = run_cli(["--config", str(cfg), "--config-set", "whisper_model=tiny"])
    _.eq(proc.returncode, 0, "config-set 退出码")
    payload = json.loads(proc.stdout[proc.stdout.find("{"):])
    _.eq(payload["status"], "success", "config-set 状态")

    proc = run_cli(["--config", str(cfg), "--config-get", "whisper_model"])
    got = json.loads(proc.stdout[proc.stdout.find("{"):])
    _.eq(got["value"], "tiny", "读回新值")

    text = cfg.read_text(encoding="utf-8")
    _.contains("# 测试用配置（临时）", text, "头部注释保留")
    _.contains("download_dir: null        # 行尾注释，用于回归", text, "行尾注释保留")
    _.eq(cfg.read_bytes().count(b"\r\n"), before.count(b"\r\n"), "换行符风格未被改写")

    # 还原
    run_cli(["--config", str(cfg), "--config-set", "whisper_model=base"])
    proc = run_cli(["--config", str(cfg), "--config-get", "whisper_model"])
    got = json.loads(proc.stdout[proc.stdout.find("{"):])
    _.eq(got["value"], "base", "改回后值正确")


@case
def test_init_config_uses_template(_, tmp):
    """--init-config 产出带中文注释的模板，且沿用模板换行符。"""
    data, _cfgfile = make_env(tmp)
    out = tmp / "new_config.yaml"
    proc = run_cli(["--config", str(out), "--init-config", "--force",
                    "--data-root", str(data)])
    _.eq(proc.returncode, 0, "init-config 退出码")
    _.ok(out.is_file(), "配置文件已生成")
    text = out.read_text(encoding="utf-8")
    _.contains("需要你填写", text, "保留了「需要你填写」标记")
    _.contains("数据存储根目录", text, "保留了中文注释")
    tpl = EXAMPLE_CONFIG.read_bytes()
    gen = out.read_bytes()
    _.eq(gen.count(b"\r\n"), tpl.count(b"\r\n"), "换行符与模板一致")


@case
def test_url_parsing(_, tmp):
    """输入解析：BV 号 / 视频链接 / 空间主页 / 非法输入。"""
    m = load_module()
    # 用临时配置文件，确保连子目录也全部落在临时区，不碰真实 data_root
    _data, cfgfile = make_env(tmp)
    conf = m.load_config(config_file=str(cfgfile), verbose=False)
    kb = m.BilibiliKnowledgeBase(config=conf)
    _.eq(kb.parse_bilibili_url("https://www.bilibili.com/video/BV1xx411c7mD"),
         ("video", "BV1xx411c7mD"), "视频链接")
    _.eq(kb.parse_bilibili_url("BV1xx411c7mD"), ("video", "BV1xx411c7mD"), "裸 BV 号")
    _.eq(kb.parse_bilibili_url("https://space.bilibili.com/123456"),
         ("creator", "123456"), "空间主页")
    _.eq(kb.parse_bilibili_url("123456"), ("creator", "123456"), "纯数字 UID")
    _.eq(kb.parse_bilibili_url("https://space.bilibili.com/123456?spm=x"),
         ("creator", "123456"), "带查询参数的主页")
    _.eq(kb.parse_bilibili_url("这不是链接"), (None, None), "非法输入")


@case
def test_db_init_and_queue(_, tmp):
    """首次运行自动建库建表；入队、去重、状态统计正确。"""
    data, cfg = make_env(tmp)
    _.ok(not db_path(data).exists(), "起始时数据库不存在")

    q, proc = run_cli_json(["--config", str(cfg), "--queue-status"])
    _.eq(proc.returncode, 0, "queue-status 退出码")
    _.ok(db_path(data).is_file(), "自动创建了数据库")
    _.eq(q["queue"]["total"], 0, "空队列 total")
    _.eq(q["queue"]["failed"], 0, "空队列 failed")

    conn = sqlite3.connect(str(db_path(data)))
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    for t in ("creators", "videos", "knowledge_entries", "processing_jobs"):
        _.ok(t in tables, f"建表 {t}")

    for d in ("downloads", "audio", "transcripts", "summaries"):
        _.ok((data / d).is_dir(), f"创建目录 {d}")

    # 入队 + 去重
    p1 = run_cli(["--config", str(cfg), "--enqueue", "BV1TEST00001"])
    _.eq(p1.returncode, 0, "enqueue 退出码")
    p2 = run_cli(["--config", str(cfg), "--enqueue", "BV1TEST00001"])
    _.contains("已在队列中", p2.stdout, "重复入队被跳过")

    q, _p = run_cli_json(["--config", str(cfg), "--queue-status"])
    _.eq(q["queue"]["total"], 1, "队列总数")
    _.eq(q["queue"]["pending"], 1, "pending 数")

    # 非法 BV
    p3 = run_cli(["--config", str(cfg), "--enqueue", "NOTABV"])
    _.eq(p3.returncode, 1, "非法 BV 退出码")


@case
def test_retry_failed(_, tmp):
    """--retry-failed 把 permanent_failed 拉回 pending，可限定 BV。"""
    data, cfg = make_env(tmp)
    run_cli(["--config", str(cfg), "--queue-status"])  # 先建库

    conn = sqlite3.connect(str(db_path(data)))
    conn.executemany(
        "INSERT INTO processing_jobs (bvid, status, priority, retry_count, error_message) "
        "VALUES (?, 'permanent_failed', 0, 3, 'PROCESS_FAILED')",
        [("BV1DEAD00001",), ("BV1DEAD00002",)])
    conn.commit()
    conn.close()

    # dry-run 只预览不改
    p, _proc = run_cli_json(["--config", str(cfg), "--retry-failed", "--dry-run"])
    _.eq(p["retry_failed_preview"]["count"], 2, "dry-run 预览到 2 条")
    conn = sqlite3.connect(str(db_path(data)))
    still = conn.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='permanent_failed'").fetchone()[0]
    conn.close()
    _.eq(still, 2, "dry-run 未修改数据")

    # 限定单条
    p1 = run_cli(["--config", str(cfg), "--retry-failed", "BV1DEAD00001"])
    _.eq(p1.returncode, 0, "retry-failed 退出码")
    conn = sqlite3.connect(str(db_path(data)))
    row = conn.execute("SELECT status, retry_count, error_message FROM processing_jobs "
                       "WHERE bvid='BV1DEAD00001'").fetchone()
    rest = conn.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='permanent_failed'").fetchone()[0]
    conn.close()
    _.eq(row[0], "pending", "目标任务已重置为 pending")
    _.eq(row[1], 0, "retry_count 归零")
    _.eq(row[2], None, "error_message 清空")
    _.eq(rest, 1, "未指定的那条不受影响")

    # 全量重试
    p2 = run_cli(["--config", str(cfg), "--retry-failed"])
    _.eq(p2.returncode, 0, "全量 retry-failed 退出码")
    conn = sqlite3.connect(str(db_path(data)))
    remain = conn.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='permanent_failed'").fetchone()[0]
    pend = conn.execute(
        "SELECT COUNT(*) FROM processing_jobs WHERE status='pending'").fetchone()[0]
    conn.close()
    _.eq(remain, 0, "全部失败任务已重置")
    _.eq(pend, 2, "pending 数量")

    # 没有可重试任务时应正常返回
    p3 = run_cli(["--config", str(cfg), "--retry-failed"])
    _.eq(p3.returncode, 0, "无失败任务时退出码仍为 0")


@case
def test_queue_status_counts_permanent_failed(_, tmp):
    """queue-status 的 failed 必须把 permanent_failed 统计进去。"""
    m = load_module()
    _data, cfgfile = make_env(tmp)
    conf = m.load_config(config_file=str(cfgfile), verbose=False)
    kb = m.BilibiliKnowledgeBase(config=conf)
    conn = sqlite3.connect(conf["database_path"])
    conn.executemany(
        "INSERT INTO processing_jobs (bvid, status, priority, retry_count) VALUES (?,?,0,0)",
        [("BV1A00000001", "completed"), ("BV1B00000001", "permanent_failed"),
         ("BV1C00000001", "pending")])
    conn.commit()
    conn.close()
    st = kb.get_queue_status()
    _.eq(st["failed"], 1, "failed 计入 permanent_failed")
    _.eq(st["permanent_failed"], 1, "单独暴露 permanent_failed")
    _.eq(st["completed"], 1, "completed")
    _.eq(st["pending"], 1, "pending")




@case
def test_doctor_output(_, tmp):
    """--doctor 输出结构完整；缺少可选依赖也不能崩。"""
    report, proc = run_cli_json(["--doctor"])
    _.in_(proc.returncode, (0, 1), "doctor 退出码（0=环境就绪，1=有阻断项）")
    _.ok(isinstance(report.get("ok"), bool), "ok 字段为布尔")
    for key in ("platform", "config", "executables", "optional_deps"):
        _.ok(key in report, f"包含 {key} 段")
    _.ok("data_root_writable" in report["config"], "配置段含可写性检查")
    # 密钥不能明文出现
    dumped = json.dumps(report, ensure_ascii=False)
    _.ok("llm_api_key" in report["config"], "配置段含 llm_api_key（应为脱敏值）")
    masked = report["config"]["llm_api_key"]
    _.ok(masked is None or "*" in str(masked) or len(str(masked)) < 12,
          f"密钥已脱敏：{masked!r}")
    _.ok("issues" in report, "含 issues（阻断项）列表")


@case
def test_exit_codes(_, tmp):
    """退出码契约：0=成功 / 1=失败。"""
    data_dir = Path(tempfile.mkdtemp(prefix="bkb_ec_"))
    try:
        _data, cfg = make_env(data_dir)
        matrix = [
            (["--config", str(cfg), "--queue-status"], 0, "queue-status"),
            (["--config", str(cfg), "--config-get", "data_root"], 0, "config-get"),
            (["--config", str(cfg), "--dry-run", "BV1xx411c7mD"], 0, "dry-run"),
            (["--config", str(cfg)], 1, "无输入"),
            (["--config", str(cfg), "--enqueue", "NOTABV"], 1, "非法 BV"),
            (["--config", str(cfg), "--subscribe", "BV1xx411c7mD"], 1, "订阅非博主"),
        ]
        for args, expect, label in matrix:
            proc = run_cli(args)
            _.eq(proc.returncode, expect, f"{label} 退出码")
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)


@case
def test_dry_run_has_no_side_effect(_, tmp):
    """--dry-run 不建库、不建目录、不下载。"""
    data, cfg = make_env(tmp)
    proc = run_cli(["--config", str(cfg), "--dry-run", "BV1xx411c7mD"])
    _.eq(proc.returncode, 0, "dry-run 退出码")
    _.ok(not db_path(data).exists(), "dry-run 未创建数据库")
    _.ok(not (data / "downloads").exists(), "dry-run 未创建 downloads 目录")
    payload = json.loads(proc.stdout[proc.stdout.find("{"):])
    _.eq(payload["command"], "dry-run", "输出命令名")
    _.eq(payload["inputs"], ["BV1xx411c7mD"], "回显输入")


@case
def test_find_executable(_, tmp):
    """可执行文件探测：返回 None 或真实存在的路径，且不抛异常。"""
    m = load_module()
    for name in ("ffmpeg", "node", "yt-dlp"):
        path = m.find_executable(name)
        if path is None:
            _.ok(True, f"{name}: 未找到（允许，属可选/未安装）")
        else:
            _.ok(os.path.isfile(path), f"{name}: 探测到 {path}")
    # 探测目录里不能出现空串
    dirs = m._platform_search_dirs()
    _.ok(all(d for d in dirs), "平台搜索目录无空值")


@case
def test_missing_dependency_hint(_, tmp):
    """缺少可选依赖时，报错信息里必须带可执行的修复命令。"""
    m = load_module()
    try:
        m.require("_definitely_not_a_real_module_")
    except m.MissingDependency as exc:
        _.contains("修复", str(exc), "提示含「修复」")
        _.contains("pip install", str(exc), "提示含 pip install 命令")
    else:
        raise AssertionError("缺失依赖时未抛出 MissingDependency")


@case
def test_run_py_entry(_, tmp):
    """run.py 自举入口可用。"""
    proc = subprocess.run([sys.executable, str(RUN_PY), "--print-python"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180)
    _.eq(proc.returncode, 0, "run.py --print-python 退出码")
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    # stdout 必须只有一行路径，否则 agent 无法直接解析
    _.eq(len(lines), 1, "stdout 只有一行（供 agent 直接解析）")
    path = lines[0] if lines else ""
    _.ok(path.lower().endswith("python.exe") or path.endswith("python"),
         f"输出的是解释器路径：{path}")
    _.ok(os.path.isfile(path), "输出的解释器真实存在")


# ============================================================ Runner

def main():
    parser = argparse.ArgumentParser(description="bilibili-knowledge-base 冒烟测试")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每条断言")
    parser.add_argument("-k", "--keyword", default="", help="只跑名字含该关键字的用例")
    args = parser.parse_args()

    selected = [c for c in CASES if args.keyword.lower() in c.__name__.lower()]
    if not selected:
        print(f"没有匹配 '{args.keyword}' 的用例")
        return 1

    print(f"运行 {len(selected)} 个用例（临时目录隔离，不影响真实数据）\n")
    passed, failed = 0, []

    for fn in selected:
        chk = Check(args.verbose)
        with tempfile.TemporaryDirectory(prefix="bkb_test_") as tmpdir:
            tmp = Path(tmpdir)
            # 复用同一个 tmp 目录，但每个用例内部自行开子目录，互不干扰
            workdir = tmp / fn.__name__
            workdir.mkdir(parents=True, exist_ok=True)
            try:
                fn(chk, workdir)
                passed += 1
                print(f"PASS  {fn.__name__}  ({chk.count} 项断言)")
            except Exception as exc:
                failed.append((fn.__name__, exc))
                print(f"FAIL  {fn.__name__}")
                print(f"        {type(exc).__name__}: {exc}")

    print()
    print("=" * 64)
    print(f"结果: {passed} 通过 / {len(failed)} 失败 / 共 {len(selected)}")
    print("=" * 64)
    if failed:
        print("\n失败详情:")
        for name, exc in failed:
            print(f"  - {name}: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

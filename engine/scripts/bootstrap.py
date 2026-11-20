#!/usr/bin/env python3
"""依赖自举：检测优先，安装需显式授权（默认不自动建 venv、不自动安装）。

只使用标准库，因此在"一个依赖都没装"的全新机器上也能运行。

环境策略（v1.4.0 起）：
  1) 优先直接使用「系统 Python」，不自动为 skill 建 venv
  2) 默认只检测、不安装，区分情形：
       - 未找到 Python       -> status=no_python
       - Python 版本 < 3.10  -> status=python_too_old
       - 缺依赖              -> status=missing_deps（列出缺失包）
       - 版本冲突            -> status=dependency_conflict（列出 要求 / 已装）
  3) 诊断支持 --json，供调用 agent 在「对话」中向用户说明、由用户确认方案
  4) 安装动作必须显式授权（用户确认后 agent 才调用）：
       --install-system  往系统 Python 安装 requirements（各 skill 共享）
       --install-venv    在 skill 内创建独立 venv 并安装（隔离备选）

输出约定（供 agent / 其他 skill 使用）：
  - 进度/提示信息一律走 stderr，stdout 保持干净
  - --print-python：就绪时 stdout 输出解释器路径；配合 --json 输出完整诊断对象
  - 退出码：0=就绪；10=环境需用户处理（对话确认）；2=安装失败；3=建 venv 失败

环境变量：
  BCP_PIP_INDEX=<url>  指定 pip 源，例如 https://pypi.tuna.tsinghua.edu.cn/simple
  BCP_PYTHON=<path>    指定优先使用的系统解释器
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = SKILL_DIR / "src"
REQ_FILE = SKILL_DIR / "requirements.txt"
VENV_DIR = SKILL_DIR / "venv"


def _load_envcheck():
    """按文件路径加载纯标准库诊断模块。

    不能 ``import bilibili_processor._envcheck``：那会先执行包的 ``__init__.py``，
    其中导入 httpx 等第三方依赖，在"零依赖"机器上直接失败。
    按路径加载可完全绕开包初始化。
    """
    ec_path = SRC_DIR / "bilibili_processor" / "_envcheck.py"
    spec = importlib.util.spec_from_file_location("bcp_envcheck", ec_path)
    assert spec and spec.loader, f"无法加载 {ec_path}"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ec = _load_envcheck()
best_effort_diagnosis = _ec.best_effort_diagnosis
build_options = _ec.build_options
find_ready_interpreter = _ec.find_ready_interpreter
probe_interpreter = _ec.probe_interpreter
self_diagnose = _ec.self_diagnose
skill_dir = _ec.skill_dir

EXIT_OK = 0
EXIT_NEED_USER = 10
EXIT_INSTALL_FAILED = 2
EXIT_VENV_FAILED = 3


# ---------- 输出 ----------


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[bootstrap] {msg}", file=sys.stderr, flush=True)


def _err(msg: str) -> None:
    print(f"[bootstrap] {msg}", file=sys.stderr, flush=True)


def _human_message(diag: dict) -> str:
    """把诊断转成人类可读说明（走 stderr）。"""
    status = diag.get("status")
    if status == "no_python":
        return "未检测到 Python。请先安装 Python 3.10+：https://www.python.org/downloads/"
    py = diag.get("python", {})
    if status == "python_too_old":
        return (
            f"Python 版本过低：当前 {py.get('version')}（{py.get('path')}），"
            f"需要 {py.get('min_required')}+，请升级 Python。"
        )
    lines: list[str] = []
    if status == "missing_deps":
        lines.append(
            f"系统 Python {py.get('version')} 缺少运行依赖：{', '.join(diag.get('missing', []))}"
        )
    elif status == "dependency_conflict":
        lines.append(f"系统 Python {py.get('version')} 存在依赖版本冲突：")
        for c in diag.get("conflicts", []):
            lines.append(f"  - {c['package']} 需要 {c['required']}，已装 {c['found']}")
    lines.append("不会自动安装；请在对话中确认处理方案（安装到系统 Python / 创建独立 venv）。")
    return "\n".join(lines)


# ---------- 安装（显式授权后才走到这里） ----------


def _venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def _ensure_venv(*, quiet: bool) -> str | None:
    """创建或复用 skill 内 venv，返回其解释器路径。"""
    vpy = _venv_python()
    if vpy.exists():
        _log(f"使用已有 venv：{VENV_DIR}", quiet=quiet)
        return str(vpy)
    base = sys.executable
    _log(f"创建 skill 内独立 venv：{VENV_DIR}（基础解释器：{base}）", quiet=quiet)
    try:
        r = subprocess.run([base, "-m", "venv", str(VENV_DIR)])
    except OSError as e:
        _err(f"创建 venv 失败：{e}")
        return None
    if r.returncode != 0 or not vpy.exists():
        _err("创建 venv 失败。")
        return None
    return str(vpy)


def _pip_install(python_exe: str, *, quiet: bool) -> bool:
    cmd = [python_exe, "-m", "pip", "install", "-r", str(REQ_FILE)]
    extra: list[str] = []
    index = os.environ.get("BCP_PIP_INDEX")
    if index:
        extra += ["-i", index]
    if quiet:
        extra.append("--quiet")
    cmd += extra
    _log(f"执行：{' '.join(cmd)}", quiet=quiet)
    try:
        r = subprocess.run(cmd)
    except OSError as e:
        _err(f"无法启动 pip：{e}")
        return False
    return r.returncode == 0


def do_install(*, use_venv: bool, quiet: bool, as_json: bool, print_python: bool) -> int:
    """显式授权后的安装流程。返回退出码。"""
    if use_venv:
        target = _ensure_venv(quiet=quiet)
        if not target:
            return EXIT_VENV_FAILED
    else:
        target = sys.executable
        _log(f"安装到当前系统解释器：{target}", quiet=quiet)

    if not _pip_install(target, quiet=quiet):
        _err("依赖安装失败。常见原因与对策：")
        _err("  - 网络不通/被墙 -> 设置镜像：BCP_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple")
        _err("  - 权限不足      -> 改用隔离 venv：--install-venv")
        return EXIT_INSTALL_FAILED

    pd = probe_interpreter(target, REQ_FILE)
    if not pd or pd.get("status") != "ready":
        _err("安装后复检仍未通过，请手动执行：pip install -r requirements.txt")
        return EXIT_INSTALL_FAILED

    _err("依赖安装完成。")
    if as_json:
        print(json.dumps({"status": "ready", "interpreter": target}, ensure_ascii=False))
    elif print_python:
        print(target)
    return EXIT_OK


# ---------- 主流程 ----------


def _emit_ready(py: str, *, print_python: bool, as_json: bool, quiet: bool) -> int:
    _log(f"依赖已就绪（解释器：{py}）", quiet=quiet)
    if as_json:
        print(json.dumps({"status": "ready", "interpreter": py}, ensure_ascii=False))
    elif print_python:
        print(py)
    return EXIT_OK


def _emit_need_user(diag: dict, *, as_json: bool, quiet: bool) -> int:
    _err(_human_message(diag))
    # 未就绪时无论是否 --json，stdout 都给出诊断 JSON：
    # run 脚本/agent 据此在对话中向用户说明（--print-python 此时无路径可给）。
    print(json.dumps(diag, ensure_ascii=False))
    return EXIT_NEED_USER


def _contract_error(diag: dict) -> str:
    """简短英文错误，用于 launcher 契约的顶层 error 字段。"""
    status = diag.get("status")
    if status == "no_python":
        return "Python not found. Install Python 3.10+ and retry."
    py = diag.get("python", {})
    if status == "python_too_old":
        return f"Python {py.get('version')} is too old; {py.get('min_required')}+ required."
    if status == "missing_deps":
        return "Missing dependencies: " + ", ".join(diag.get("missing", []))
    if status == "dependency_conflict":
        names = ", ".join(c.get("package", "?") for c in diag.get("conflicts", []))
        return f"Dependency version conflict: {names}. See environment.conflicts."
    return "Runtime environment not ready."


def launcher_json(*, quiet: bool, force: bool) -> int:
    """供 run 启动脚本使用：直接输出最终 ``{"ok": ...}`` 契约 JSON。

    JSON 完全在 Python 侧构造（可靠），启动脚本只需透传，不在 shell 里拼接。
    """
    ready = None if force else find_ready_interpreter(REQ_FILE)
    if ready:
        _log(f"依赖已就绪（解释器：{ready}）", quiet=quiet)
        print(json.dumps(
            {"ok": True, "status": "ready", "interpreter": ready}, ensure_ascii=False))
        return EXIT_OK

    diag = best_effort_diagnosis(REQ_FILE)
    diag["options"] = build_options(REQ_FILE)
    _err(_human_message(diag))
    print(json.dumps(
        {"ok": False, "error_type": "environment",
         "error": _contract_error(diag), "environment": diag},
        ensure_ascii=False))
    return EXIT_NEED_USER


def resolve(
    *,
    print_python: bool,
    as_json: bool,
    install_system: bool,
    install_venv: bool,
    quiet: bool,
    force: bool,
) -> int:
    """核心：默认检测系统 Python；只有显式授权才安装。"""
    if not REQ_FILE.exists():
        _err(f"未找到依赖清单：{REQ_FILE}")
        return EXIT_INSTALL_FAILED

    # 1) 显式安装（用户已在对话中确认）
    if install_system:
        return do_install(use_venv=False, quiet=quiet, as_json=as_json, print_python=print_python)
    if install_venv:
        return do_install(use_venv=True, quiet=quiet, as_json=as_json, print_python=print_python)

    # 2) 优先：找依赖齐全的系统解释器
    ready = None if force else find_ready_interpreter(REQ_FILE)
    if ready:
        return _emit_ready(ready, print_python=print_python, as_json=as_json, quiet=quiet)

    # 3) 未就绪：诊断 + 处理方案（不安装，等用户对话确认）
    diag = best_effort_diagnosis(REQ_FILE)
    diag["options"] = build_options(REQ_FILE)
    return _emit_need_user(diag, as_json=as_json, quiet=quiet)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="bilibili-content-processor 依赖自举（检测优先；安装需显式授权）",
    )
    p.add_argument("--print-python", action="store_true",
                   help="就绪时在 stdout 输出解释器路径（配合 --json 输出完整诊断）")
    p.add_argument("--json", action="store_true", help="stdout 输出结构化 JSON 诊断")
    p.add_argument("--launcher-json", action="store_true",
                   help="供 run 启动脚本：输出最终 {ok,...} 契约 JSON（ready/未就绪统一格式）")
    p.add_argument("--probe-self", action="store_true", help="只诊断当前解释器（内部递归探测用）")
    p.add_argument("--check", "--no-install", dest="check_only", action="store_true",
                   help="只检测不安装（默认行为，显式语义）")
    p.add_argument("--install-system", "--system", dest="install_system", action="store_true",
                   help="【需用户确认】往当前系统 Python 安装 requirements")
    p.add_argument("--install-venv", dest="install_venv", action="store_true",
                   help="【需用户确认】在 skill 内创建独立 venv 并安装")
    p.add_argument("--force", action="store_true", help="安装时跳过缓存/候选，强制重装")
    p.add_argument("--quiet", action="store_true", help="只输出错误信息")
    args = p.parse_args(argv)

    if args.launcher_json:
        return launcher_json(quiet=args.quiet, force=args.force)

    if args.probe_self:
        diag = self_diagnose(REQ_FILE)
        if args.json:
            print(json.dumps(diag, ensure_ascii=False))
        else:
            _err(_human_message(diag))
        return EXIT_OK if diag.get("status") == "ready" else EXIT_NEED_USER

    return resolve(
        print_python=args.print_python,
        as_json=args.json,
        install_system=args.install_system,
        install_venv=args.install_venv,
        quiet=args.quiet,
        force=args.force,
    )


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""bilibili-knowledge-base bootstrap entry point.

Purpose: make this skill usable with a single command from an AI agent or a
human, without asking them to set up a virtualenv or install packages by hand.

What it does, in order:
  1. pick a Python interpreter (python-env.txt > in-venv > venv/ > system)
  2. create ./venv if missing
  3. install requirements-core.txt once (tracked by venv/.deps-core.ok)
  4. forward every argument to bilibili_knowledge_base.py
  5. pass through the exit code

Extra flags handled here (not forwarded):
  --install-ml              install requirements-ml.txt (Whisper / torch, large)
  --python PATH             pin the interpreter used to create the venv
  --no-bootstrap            skip venv creation and dependency install
  --print-python            print the interpreter path and exit (useful for agents)
  --reuse-system-packages   create the venv with --system-site-packages so it can
                            reuse a torch already installed on the machine
                            (auto-enabled for --install-ml when torch is present)

Notes:
  * If the machine-wide pip index is unreachable, installs fall back through
    PyPI / Aliyun / Tencent mirrors. Override the first choice with BILIKB_PIP_INDEX.

Usage:
  python scripts/run.py --doctor
  python scripts/run.py BV1xx411c7mD --download-only
  python scripts/run.py --install-ml
"""

import os
import sys
import subprocess

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT_DIR = os.path.join(SKILL_DIR, "scripts")
VENV_DIR = os.path.join(SKILL_DIR, "venv")
MAIN_SCRIPT = os.path.join(SCRIPT_DIR, "bilibili_knowledge_base.py")
CORE_REQ = os.path.join(SKILL_DIR, "requirements-core.txt")
ML_REQ = os.path.join(SKILL_DIR, "requirements-ml.txt")
PYTHON_ENV_FILE = os.path.join(SKILL_DIR, "python-env.txt")
IS_WINDOWS = os.name == "nt"

# 用户机器上的全局 pip 源可能已失效(国内常见的镜像停服/被墙),
# 装依赖时按顺序回退到这些源,避免"环境明明配好了却装不上包"。
# 可用 BILIKB_PIP_INDEX 指定优先使用的源。
PIP_INDEX_FALLBACKS = [
    "https://pypi.org/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://mirrors.cloud.tencent.com/pypi/simple",
]


def _log(message: str, stream=None):
    """Print and flush.

    Flushing matters: when stdout is a pipe (AI agent / cron), buffered parent
    output would otherwise appear after the child's output and look out of order.
    """
    print(message, file=stream or sys.stdout, flush=True)


def venv_python(venv_dir: str) -> str:
    if IS_WINDOWS:
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


def read_pinned_python() -> str:
    """Read the interpreter path recorded by a previous bootstrap run."""
    try:
        with open(PYTHON_ENV_FILE, "r", encoding="utf-8") as handle:
            value = handle.read().strip()
        if value and os.path.isfile(value):
            return value
    except OSError:
        pass
    return ""


def find_base_python() -> str:
    """Choose the interpreter used to create the venv."""
    pinned = read_pinned_python()
    if pinned:
        return pinned
    for candidate in ("python3", "python"):
        found = _which(candidate)
        if found:
            return found
    return sys.executable


def _which(name: str) -> str:
    from shutil import which

    return which(name) or ""


def find_python_with_torch() -> str:
    """找一个已经装了 torch 的解释器。

    PATH 里的第一个 python 往往不是装了 torch 的那个（比如托管环境排在前面），
    所以装 ML 依赖前主动扫一遍常见的系统 Python 安装位置，
    找到就直接复用，避免多下几个 GB 的 torch。
    """
    cands = []
    if IS_WINDOWS:
        local = os.environ.get("LOCALAPPDATA", "")
        pkg_root = os.path.join(local, "Programs", "Python")
        if os.path.isdir(pkg_root):
            for name in sorted(os.listdir(pkg_root), reverse=True):
                exe = os.path.join(pkg_root, name, "python.exe")
                if os.path.isfile(exe):
                    cands.append(exe)
    else:
        for name in ("python3", "python"):
            found = _which(name)
            if found:
                cands.append(found)
    for exe in cands:
        if _base_has_torch(exe):
            return exe
    return ""


def venv_is_usable(python_exe: str) -> bool:
    """A copied venv points at the Python path of the machine that built it.

    After migration that path usually does not exist, so the venv looks present
    but is broken. Probe it instead of trusting the file.
    """
    try:
        result = subprocess.run(
            [python_exe, "-c", "import sys; sys.exit(0)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        return result.returncode == 0
    except Exception:
        return False


def python_version_of(python_exe: str) -> str:
    """返回 '3.12' 这样的主次版本号，取不到返回空串。"""
    try:
        result = subprocess.run(
            [python_exe, "-c", "import sys;print('%d.%d'%sys.version_info[:2])"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _remember_interpreter(python_exe: str) -> None:
    """把当前实际使用的解释器记下来，供 --no-bootstrap 直接调用。"""
    try:
        with open(PYTHON_ENV_FILE, "w", encoding="utf-8") as handle:
            handle.write(python_exe)
    except OSError:
        pass


def _site_packages_of(python_exe: str) -> str:
    """取解释器的 site-packages 目录。"""
    try:
        result = subprocess.run(
            [python_exe, "-c", "import site;print(site.getsitepackages()[0])"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""
    except Exception:
        return ""


def _bridge_system_packages(venv_python_exe: str, base_python: str) -> bool:
    """在同版本的 venv 里放一个 .pth，把基础解释器的 site-packages 接进来。

    效果等同于 --system-site-packages，但**不需要删除重建 venv**
    （重建要批量删文件，在受限环境里会被安全策略拦下）。
    """
    venv_site = _site_packages_of(venv_python_exe)
    base_site = _site_packages_of(base_python)
    if not venv_site or not base_site or venv_site == base_site:
        return False
    if not os.path.isdir(venv_site):
        return False
    pth = os.path.join(venv_site, "_bkb_reuse_system_packages.pth")
    try:
        with open(pth, "w", encoding="utf-8") as handle:
            handle.write(base_site + "\n")
        return True
    except OSError:
        return False


def _venv_has_system_site(python_exe: str) -> bool:
    """venv 是否启用了 --system-site-packages（即是否能看到系统已装的包）。"""
    cfg = os.path.join(os.path.dirname(os.path.dirname(python_exe)), "pyvenv.cfg")
    try:
        with open(cfg, "r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip().lower().startswith("include-system-site-packages"):
                    return line.split("=", 1)[1].strip().lower() == "true"
    except (OSError, IndexError):
        pass
    return False


def _base_has_torch(python_exe: str) -> bool:
    """基础解释器是否已经有 torch（决定要不要复用，避免重复下载 2GB+）。"""
    try:
        result = subprocess.run(
            [python_exe, "-c", "import torch"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180,
        )
        return result.returncode == 0
    except Exception:
        return False


def ensure_venv(base_python: str, quiet: bool = False, reuse_system: bool = False) -> str:
    """Create ./venv if needed and return the venv interpreter path.

    reuse_system=True 时用 --system-site-packages 创建：
    这样能直接复用系统已装的 torch（几个 GB），只额外装 whisper 本体这类小包。
    """
    import shutil

    # base_python 不能是 venv 自己：一旦重建 venv，它就被删掉了，后续就没法再调用
    try:
        if os.path.abspath(base_python).lower().startswith(
                os.path.abspath(VENV_DIR).lower() + os.sep):
            base_python = sys.executable
    except Exception:
        pass

    target = venv_python(VENV_DIR)
    if os.path.isfile(target):
        if venv_is_usable(target):
            if not reuse_system:
                return target
            # 已启用 system-site-packages：直接复用
            if _venv_has_system_site(target):
                return target

            v_ver = python_version_of(target)
            b_ver = python_version_of(base_python)
            if v_ver and b_ver and v_ver != b_ver:
                # venv 与基础解释器是不同大版本：torch 这类二进制扩展无法跨版本加载，
                # 硬塞进去也没用。直接改用基础解释器，避免"删除 + 重建"这一步。
                if not quiet:
                    _log(f"[bootstrap] venv 为 Python {v_ver}，基础解释器为 Python {b_ver}；"
                         f"二进制包无法跨版本共享，改用基础解释器")
                _remember_interpreter(base_python)
                return base_python

            # 同版本：用 .pth 桥接系统 site-packages，同样不必删除重建
            if _bridge_system_packages(target, base_python):
                if not quiet:
                    _log("[bootstrap] 已让 venv 复用系统 site-packages（写入 .pth）")
                return target

            # 桥接失败才退回重建（受限环境可能不允许批量删除）
            if not quiet:
                _log("[bootstrap] .pth 桥接失败，改为重建 venv")
            try:
                shutil.rmtree(VENV_DIR)
            except OSError:
                pass
        else:
            # broken venv (usually copied from another machine): rebuild it
            if not quiet:
                _log("[bootstrap] existing venv is unusable, recreating it")
            try:
                shutil.rmtree(VENV_DIR)
            except OSError:
                pass

    if not quiet:
        _log(f"[bootstrap] creating virtualenv: {VENV_DIR}")
    cmd = [base_python, "-m", "venv"]
    if reuse_system:
        cmd.append("--system-site-packages")
    cmd.append(VENV_DIR)
    result = subprocess.run(cmd)
    if result.returncode != 0 or not os.path.isfile(target):
        _log("[bootstrap] venv creation failed, falling back to base interpreter")
        return base_python
    try:
        with open(PYTHON_ENV_FILE, "w", encoding="utf-8") as handle:
            handle.write(target)
    except OSError:
        pass
    return target


def install_requirements(python_exe: str, req_file: str, marker: str, quiet: bool = False) -> bool:
    """Install a requirements file once, tracked by a marker file.

    A failure here is NOT fatal: the main script loads heavy dependencies
    lazily, so query/download commands still work without them.
    """
    if not os.path.isfile(req_file):
        return True
    ok_marker = os.path.join(VENV_DIR, marker)
    if os.path.isfile(ok_marker):
        return True
    if not quiet:
        _log(f"[bootstrap] installing {os.path.basename(req_file)} ...")

    # 依次尝试：环境变量指定的源 -> 用户自己的 pip 配置 -> 内置备用源
    env_index = os.environ.get("BILIKB_PIP_INDEX", "").strip()
    cands = ([env_index] if env_index else []) + [""] + PIP_INDEX_FALLBACKS
    seen, attempts = set(), []
    for cand in cands:
        if cand not in seen:
            seen.add(cand)
            attempts.append(cand)

    result = None
    for idx_url in attempts:
        cmd = [python_exe, "-m", "pip", "install", "-r", req_file]
        if idx_url:
            cmd += ["-i", idx_url]
        try:
            result = subprocess.run(cmd, cwd=SKILL_DIR,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except Exception as exc:  # 解释器/环境异常，换下一个源也无用
            _log(f"[bootstrap] pip 启动失败: {exc}", sys.stderr if quiet else None)
            return False
        if result.returncode == 0:
            if idx_url and not quiet:
                _log(f"[bootstrap] installed via {idx_url}")
            break
        if not quiet:
            _log(f"[bootstrap] 该源安装失败，换下一个：{idx_url or '(用户 pip 配置)'}")

    if result is not None and result.returncode == 0:
        try:
            with open(ok_marker, "w", encoding="utf-8") as handle:
                handle.write("ok")
        except OSError:
            pass
        return True

    output = ((result.stdout if result is not None else b"") or b"").decode("utf-8", errors="replace")
    tail = "\n".join(output.strip().splitlines()[-6:])
    # --print-python 要求 stdout 只有一行解释器路径供 agent 直接解析,
    # 所以 quiet 模式下把失败详情改投 stderr:既不污染 stdout,也不丢信息
    dest = sys.stderr if quiet else None
    _log(f"[bootstrap] WARNING: failed to install {os.path.basename(req_file)}"
         f" (已尝试 {len(attempts)} 个源)", dest)
    if tail:
        for line in tail.splitlines():
            _log(f"    {line}", dest)
    _log(f"    Fix manually: {python_exe} -m pip install -r {os.path.basename(req_file)}", dest)
    _log("    Continuing anyway - commands that need these packages will report clearly.", dest)
    return False


def main(argv) -> int:
    args = list(argv)

    install_ml = "--install-ml" in args
    no_bootstrap = "--no-bootstrap" in args
    print_python = "--print-python" in args
    reuse_system = "--reuse-system-packages" in args
    pinned = None
    if "--python" in args:
        idx = args.index("--python")
        if idx + 1 < len(args):
            pinned = args[idx + 1]
            del args[idx:idx + 2]
        else:
            args.pop(idx)

    # flags consumed here must not reach the main script
    for flag in ("--install-ml", "--no-bootstrap", "--print-python",
                 "--reuse-system-packages"):
        while flag in args:
            args.remove(flag)

    if no_bootstrap:
        python_exe = read_pinned_python() or sys.executable
    else:
        base = pinned or find_base_python()
        # 装 ML 依赖时，PATH 里的第一个 python 未必是装了 torch 的那个，
        # 先主动找一个已装 torch 的解释器来当 base，省下几个 GB 的重复下载
        if install_ml and not pinned and not _base_has_torch(base):
            alt = find_python_with_torch()
            if alt:
                if not print_python:
                    _log(f"[bootstrap] 改用已装 torch 的解释器: {alt}")
                base = alt
        # 若基础解释器已经有 torch（动辄 2GB+），
        # 自动复用系统包，而不是在 venv 里再下一份 —— 也顺带保证用的是已有的 CUDA 版
        if install_ml and not reuse_system and _base_has_torch(base):
            reuse_system = True
            if not print_python:
                _log("[bootstrap] 检测到基础解释器已装 torch，自动启用 "
                     "--system-site-packages 复用它（省去数 GB 下载）")
        python_exe = ensure_venv(base, quiet=print_python, reuse_system=reuse_system)
        install_requirements(python_exe, CORE_REQ, ".deps-core.ok", quiet=print_python)
        if install_ml:
            install_requirements(python_exe, ML_REQ, ".deps-ml.ok", quiet=print_python)

    if print_python:
        print(python_exe)
        return 0

    if not os.path.isfile(MAIN_SCRIPT):
        _log(f"[bootstrap] main script not found: {MAIN_SCRIPT}")
        return 1

    result = subprocess.run([python_exe, MAIN_SCRIPT] + args, cwd=SKILL_DIR)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

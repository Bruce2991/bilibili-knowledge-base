"""运行环境诊断（纯标准库，零第三方依赖）。

职责：
  - 解析 requirements.txt（分发包名 + 版本要求）
  - 发现「系统 Python」解释器（默认排除 skill 内 venv）
  - 诊断某个解释器：Python 版本是否达标、依赖缺失 / 版本冲突
  - 在候选解释器中找出第一个「依赖齐全」的

被两处共用（单一事实源）：
  - scripts/bootstrap.py（零依赖自举：把 src 加入 sys.path 后导入本模块）
  - validate.py（doctor 环境自检）

本模块只用标准库：即便机器上一个第三方包都没装，也能正常运行。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from shutil import which

MIN_PYTHON = (3, 10)

# 分发包名(pip 安装名) -> import 名；其余默认同名
DIST_TO_IMPORT: dict[str, str] = {"pyyaml": "yaml"}

# requirements.txt 单行：包名 + 可选操作符 + 版本
_REQ_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*"
    r"(===|==|>=|<=|~=|!=|>|<)?\s*"
    r"([0-9][0-9A-Za-z.\-+!]*)?"
)


# ---------- requirements 解析 ----------


def parse_requirements(req_file: str | Path) -> list[dict[str, str]]:
    """解析 requirements.txt。

    返回 [{"dist": "httpx", "imp": "httpx", "op": ">=", "spec": "0.27"}, ...]
    跳过注释、空行；环境标记(``;``)前的包名仍解析。
    """
    reqs: list[dict[str, str]] = []
    for raw in Path(req_file).read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        m = _REQ_RE.match(line)
        if not m:
            continue
        dist = m.group(1)
        op = m.group(2) or ""
        spec = m.group(3) or ""
        imp = DIST_TO_IMPORT.get(dist.lower(), dist.lower())
        reqs.append({"dist": dist, "imp": imp, "op": op, "spec": spec})
    return reqs


# ---------- 版本比较 ----------


def _version_parts(v: str) -> tuple:
    """版本字符串 -> 可比较元组。

    数字段按 int；预发布标记(a/b/rc/dev)用 ``(0, str)`` 表示，排在正式版前。
    """
    parts: list = []
    for seg in re.split(r"[.]", v.strip()):
        m = re.match(r"(\d+)(.*)", seg)
        if m:
            parts.append(int(m.group(1)))
            tail = re.sub(r"[^0-9A-Za-z]", "", m.group(2)).lower()
            if tail:
                parts.append((0, tail))
        else:
            parts.append((0, re.sub(r"[^0-9A-Za-z]", "", seg).lower()))
    return tuple(parts)


def _norm_cell(x):
    """正式数字段 n -> (1, n)，预发布段保持 (0, str)。

    这样同位置 正式段(1,*) 恒大于预发布段(0,*)，同时保留数字大小用于比较；
    缺失补的 int 0 归一为 (1, 0)。
    """
    return (1, x) if isinstance(x, int) else x


def _cmp_versions(a: str, b: str) -> int:
    """比较两个版本：-1 / 0 / 1。"""
    pa, pb = _version_parts(a), _version_parts(b)
    n = max(len(pa), len(pb))
    for i in range(n):
        x = _norm_cell(pa[i] if i < len(pa) else 0)
        y = _norm_cell(pb[i] if i < len(pb) else 0)
        if x < y:
            return -1
        if x > y:
            return 1
    return 0


def satisfies(found: str, op: str, spec: str) -> bool:
    """found 版本是否满足 ``op spec``。无 op/spec 视为只要求已安装。"""
    if not op or not spec:
        return True
    c = _cmp_versions(found, spec)
    if op == ">=":
        return c >= 0
    if op == ">":
        return c > 0
    if op in ("==", "==="):
        return c == 0
    if op == "<=":
        return c <= 0
    if op == "<":
        return c < 0
    if op == "~=":
        if c < 0:
            return False
        spec_parts = _version_parts(spec)
        found_parts = _version_parts(found)
        if len(spec_parts) >= 2:
            upper = list(spec_parts[:-1])
            if isinstance(upper[-1], int):
                upper[-1] += 1
            for i, u in enumerate(upper):
                fv = _norm_cell(found_parts[i] if i < len(found_parts) else 0)
                uu = _norm_cell(u)
                if fv >= uu:
                    return False
            return True
        return c >= 0
    return True  # 未识别操作符不阻断


# ---------- 解释器发现 ----------


def skill_dir() -> Path:
    """skill 根目录（本文件位于 src/bilibili_processor/）。"""
    return Path(__file__).resolve().parent.parent.parent


def venv_python() -> Path:
    """skill 内 venv 的解释器路径（不保证存在）。"""
    d = skill_dir() / "venv"
    if os.name == "nt":
        return d / "Scripts" / "python.exe"
    return d / "bin" / "python"


def system_candidates() -> list[str]:
    """系统解释器候选（去重、保序），默认不含 skill 内 venv。

    顺序：BCP_PYTHON -> PATH 的 python / python3 / py -> sys.executable。
    """
    cands: list[str] = []
    env_py = os.environ.get("BCP_PYTHON")
    if env_py:
        cands.append(env_py)
    for name in ("python", "python3", "py"):
        p = which(name)
        if p:
            cands.append(p)
    cands.append(sys.executable)

    venv_key = os.path.normcase(os.path.abspath(str(venv_python())))
    uniq: list[str] = []
    seen: set[str] = set()
    for c in cands:
        key = os.path.normcase(os.path.abspath(c))
        if key in seen or key == venv_key:
            continue
        seen.add(key)
        uniq.append(c)
    return uniq


# ---------- 诊断 ----------


def _installed_version(dist: str) -> str:
    """取已装分发包版本（importlib.metadata），失败返回 ''。"""
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version(dist)
        except PackageNotFoundError:
            return ""
    except Exception:
        return ""


def self_diagnose(req_file: str | Path) -> dict:
    """诊断当前解释器：Python 版本、缺失依赖、版本冲突。"""
    v = sys.version_info
    py_ok = (v.major, v.minor) >= MIN_PYTHON
    missing: list[str] = []
    conflicts: list[dict[str, str]] = []

    if py_ok:
        for r in parse_requirements(req_file):
            if importlib.util.find_spec(r["imp"]) is None:
                missing.append(r["dist"])
                continue
            if r["op"] and r["spec"]:
                found = _installed_version(r["dist"])
                if not found or not satisfies(found, r["op"], r["spec"]):
                    conflicts.append({
                        "package": r["dist"],
                        "required": f"{r['op']}{r['spec']}",
                        "found": found or "unknown",
                    })

    return {
        "status": _derive_status(py_ok, missing, conflicts),
        "python": {
            "path": sys.executable,
            "version": f"{v.major}.{v.minor}.{v.micro}",
            "min_required": f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}",
            "ok": py_ok,
        },
        "missing": missing,
        "conflicts": conflicts,
    }


def _derive_status(py_ok: bool, missing: list[str], conflicts: list[dict]) -> str:
    if not py_ok:
        return "python_too_old"
    if missing:
        return "missing_deps"
    if conflicts:
        return "dependency_conflict"
    return "ready"


def probe_interpreter(python_exe: str, req_file: str | Path, timeout: float = 30) -> dict | None:
    """让指定解释器跑 ``bootstrap --probe-self --json``，返回其诊断 dict。"""
    boot = skill_dir() / "scripts" / "bootstrap.py"
    try:
        r = subprocess.run(
            [python_exe, str(boot), "--probe-self", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None


def find_ready_interpreter(req_file: str | Path) -> str | None:
    """候选系统解释器中第一个依赖齐全的路径；都没有则 None。"""
    for c in system_candidates():
        d = probe_interpreter(c, req_file)
        if d and d.get("status") == "ready":
            return c
    return None


def best_effort_diagnosis(req_file: str | Path) -> dict:
    """没有 ready 解释器时给出最有价值的诊断。

    优先报告「Python 达标但缺依赖/冲突」的解释器（用户装包即可），
    同类取版本更高者；一个解释器都探测不到时返回 no_python。
    """
    diags: list[dict] = []
    for c in system_candidates():
        d = probe_interpreter(c, req_file)
        if d:
            diags.append(d)
    if not diags:
        return {"status": "no_python", "missing": [], "conflicts": []}

    def rank(d: dict):
        s = d.get("status")
        ver = [int(x) for x in re.findall(r"\d+", d.get("python", {}).get("version", "0"))[:3]]
        base = 0 if s in ("missing_deps", "dependency_conflict") else 1
        return (base, *[-x for x in ver])

    return sorted(diags, key=rank)[0]


# ---------- 处理方案（供对话呈现） ----------


def build_options(req_file: str | Path) -> list[dict[str, str]]:
    """环境未就绪时可提供给用户的处理方案（agent 在对话中让用户选择）。"""
    return [
        {
            "id": "install_system",
            "label": "安装依赖到系统 Python（各 skill 共享，不自动建 venv）",
            "action": f'pip install -r "{req_file}"',
        },
        {
            "id": "install_venv",
            "label": "在 skill 内创建独立 venv（隔离、不碰系统；需显式要求）",
            "action": "python scripts/bootstrap.py --install-venv",
        },
        {
            "id": "install_python",
            "label": "安装或升级 Python 到 3.10+",
            "action": "https://www.python.org/downloads/",
        },
    ]

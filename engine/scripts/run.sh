#!/usr/bin/env bash
# bilibili-content-processor launcher (Linux / macOS)
#
# 环境策略（v1.4.0 起）：
#   1) 直接使用「系统 Python」，不自动建 venv
#   2) bootstrap 只检测，并直接产出 {"ok":...} 契约 JSON。Python 缺失 / 版本过低 /
#      依赖缺失或冲突时退出码 10，本脚本原样透传该 JSON（含 options）；
#      调用方 agent 应先在「对话」中向用户说明并取得确认，再执行显式安装：
#        python scripts/bootstrap.py --install-system   # 装到系统 Python
#        python scripts/bootstrap.py --install-venv     # 或创建独立 venv 隔离
#   3) 环境就绪后用该解释器 + PYTHONPATH + UTF-8 调用 CLI
#
# 指定优先解释器：export BCP_PYTHON=/path/to/python3
#
# 用法:
#   scripts/run.sh doctor
#   scripts/run.sh process BV1xx411c7mD --no-confirm --json
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BOOT="$SKILL_DIR/scripts/bootstrap.py"

want_json=0
for a in "$@"; do [ "$a" = "--json" ] && want_json=1; done

find_launcher() {
  if [ -n "${BCP_PYTHON:-}" ]; then echo "$BCP_PYTHON"; return; fi
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1; then command -v "$cand"; return; fi
  done
  echo ""
}

LAUNCHER="$(find_launcher)"
if [ -z "$LAUNCHER" ]; then
  if [ "$want_json" = 1 ]; then
    echo '{"ok": false, "error_type": "environment", "error": "Python not found. Install Python 3.10+ and retry.", "environment": {"status": "no_python", "options": [{"id": "install_python", "label": "Install Python 3.10+", "action": "https://www.python.org/downloads/"}]}}'
  else
    echo "[run] 未找到 python3。请先安装 Python 3.10+：https://www.python.org/downloads/" >&2
  fi
  exit 127
fi

# ---- 依赖检测：bootstrap 直接产出契约 JSON（stdout），人类提示走 stderr ----
set +e
OUT="$("$LAUNCHER" "$BOOT" --launcher-json)"
rc=$?
set -e

if [ "$rc" -eq 0 ]; then
  PY="$("$LAUNCHER" -c 'import sys,json; print(json.load(sys.stdin)["interpreter"])' <<<"$OUT")"
elif [ "$rc" -eq 10 ]; then
  if [ "$want_json" = 1 ]; then
    # 契约 JSON 已由 bootstrap 生成，原样透传给 agent
    printf '%s\n' "$OUT"
  else
    echo "[run] 运行环境未就绪（见上方诊断）。不自动安装，请在对话中确认处理方案。" >&2
  fi
  exit 10
else
  echo "[run] bootstrap 失败（退出码 $rc），请按上方提示处理。" >&2
  exit "$rc"
fi

export PYTHONPATH="$SKILL_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

exec "$PY" -m bilibili_processor "$@"

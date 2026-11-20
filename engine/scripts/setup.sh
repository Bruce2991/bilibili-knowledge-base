#!/usr/bin/env bash
# bilibili-content-processor 环境安装 / 迁移自检（Linux / macOS，换机第一步，可选）
#
# 环境策略（v1.4.0 起）：默认直接把依赖装到「系统 Python」（各 skill 共享），
# 不自动建 venv。建议先跑 scripts/run.sh doctor 看诊断，确认后再跑本脚本。
#   1) 往系统 Python 安装 requirements（--venv 时改为创建 skill 内独立 venv）
#   2) 环境自检（依赖 / 配置文件 / Cookie / 输出目录 / 数据库）
#
# 用法:
#   scripts/setup.sh              # 装到系统 Python + 自检（默认）
#   scripts/setup.sh --venv       # 创建独立 venv 隔离安装
#   scripts/setup.sh --force      # 强制重装依赖
#   scripts/setup.sh --skip-check # 安装完不跑 doctor
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BOOTSTRAP="$SKILL_DIR/scripts/bootstrap.py"
USE_VENV=0
FORCE=0
SKIP_CHECK=0

for arg in "$@"; do
  case "$arg" in
    --venv) USE_VENV=1 ;;
    --system) USE_VENV=0 ;;
    --force) FORCE=1 ;;
    --skip-check) SKIP_CHECK=1 ;;
    *) echo "未知参数: $arg" >&2; exit 2 ;;
  esac
done

[ -f "$BOOTSTRAP" ] || { echo "未找到 scripts/bootstrap.py: $BOOTSTRAP" >&2; exit 1; }

echo "== bilibili-content-processor setup =="
echo "Skill 目录: $SKILL_DIR"

PY="${BCP_PYTHON:-}"
if [ -z "$PY" ]; then
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1; then PY="$(command -v "$cand")"; break; fi
  done
fi
[ -n "$PY" ] || { echo "未找到 python3，请先安装 Python 3.10+：https://www.python.org/downloads/" >&2; exit 1; }
echo "[1/2] 系统解释器: $PY"

BOOT_ARGS=()
if [ "$USE_VENV" -eq 1 ]; then BOOT_ARGS+=("--install-venv"); else BOOT_ARGS+=("--install-system"); fi
[ "$FORCE" -eq 1 ] && BOOT_ARGS+=("--force")

echo "[2/2] 安装依赖（模式: $([ "$USE_VENV" -eq 1 ] && echo 'venv 隔离' || echo '系统 Python')）"
set +e
CHOSEN="$("$PY" "$BOOTSTRAP" "${BOOT_ARGS[@]}" --print-python)"
rc=$?
set -e
if [ "$rc" -ne 0 ]; then
  echo "依赖安装失败（退出码 $rc）。国内网络可先设置镜像：export BCP_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple" >&2
  exit "$rc"
fi
CHOSEN="$(printf '%s\n' "$CHOSEN" | tail -n 1)"
if [ -n "$CHOSEN" ]; then PY="$CHOSEN"; fi
echo "使用的解释器: $PY"

if [ "$SKIP_CHECK" -eq 1 ]; then
  echo "自检已跳过（--skip-check）"
else
  echo
  echo "环境自检："
  PYTHONPATH="$SKILL_DIR/src" PYTHONIOENCODING=utf-8 PYTHONUTF8=1 \
    "$PY" -m bilibili_processor doctor || true
  echo "（上面报错时按提示修复，通常是缺 config.yaml 或 Cookie 文件）"
fi

echo
echo "完成。日常调用统一走: scripts/run.sh <子命令> [参数]"
echo "例如: scripts/run.sh doctor"

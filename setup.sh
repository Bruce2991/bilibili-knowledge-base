#!/usr/bin/env bash
# ============================================================
# bilibili-knowledge-base 一键安装脚本 (macOS / Linux)
# 用法: bash setup.sh [--with-ml] [--venv]
#   --with-ml  同时安装 Whisper 语音转写依赖(约 +800MB)
#   --venv     在 ./venv 中创建独立虚拟环境(推荐,避免污染系统 Python)
# ============================================================
set -euo pipefail

SKILL_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WITH_ML=0
USE_VENV=0
for arg in "$@"; do
    case "$arg" in
        --with-ml) WITH_ML=1 ;;
        --venv)    USE_VENV=1 ;;
        -h|--help) echo "用法: bash setup.sh [--with-ml] [--venv]"; exit 0 ;;
    esac
done

PYTHON="python3"
command -v "$PYTHON" >/dev/null 2>&1 || { echo "未找到 python3,请先安装 Python 3.9+"; exit 1; }
echo "Python: $($PYTHON --version)"

# ---- 1. 虚拟环境 ----
if [ "$USE_VENV" -eq 1 ]; then
    if [ ! -d "$SKILL_DIR/venv" ]; then
        echo "创建虚拟环境 venv/ ..."
        "$PYTHON" -m venv "$SKILL_DIR/venv"
    fi
    # shellcheck disable=SC1091
    source "$SKILL_DIR/venv/bin/activate"
    PYTHON="python"
    echo "已激活虚拟环境: $SKILL_DIR/venv"
fi

# ---- 2. Python 依赖 ----
echo "安装核心依赖 ..."
"$PYTHON" -m pip install --upgrade pip -q
"$PYTHON" -m pip install -r "$SKILL_DIR/requirements-core.txt"

if [ "$WITH_ML" -eq 1 ]; then
    echo "安装语音转写依赖 (体积较大,请耐心等待) ..."
    "$PYTHON" -m pip install -r "$SKILL_DIR/requirements-ml.txt"
else
    echo "跳过语音转写依赖。需要 Whisper 时再执行:"
    echo "  $PYTHON -m pip install -r $SKILL_DIR/requirements-ml.txt"
fi

# ---- 3. 外部工具检测 ----
echo ""
echo "外部工具检测:"
for tool in ffmpeg yt-dlp node; do
    if command -v "$tool" >/dev/null 2>&1; then
        echo "  [OK]      $tool -> $(command -v "$tool")"
    else
        case "$tool" in
            ffmpeg) echo "  [必需]    $tool 未找到。安装: brew install ffmpeg (macOS) / sudo apt install ffmpeg (Linux)" ;;
            yt-dlp) echo "  [可选]    $tool 未找到。安装: $PYTHON -m pip install -U yt-dlp" ;;
            node)   echo "  [可选]    $tool 未找到(仅 --subtitle-only 需要)。安装: brew install node / sudo apt install nodejs" ;;
        esac
    fi
done

# ---- 4. 生成配置 ----
if [ ! -f "$SKILL_DIR/config.json" ]; then
    echo ""
    echo "生成 config.json ..."
    "$PYTHON" "$SKILL_DIR/scripts/bilibili_knowledge_base.py" --init-config
else
    echo ""
    echo "config.json 已存在,跳过生成(如需重置: 加 --force 重新 --init-config)"
fi

# ---- 5. 自检 ----
echo ""
echo "运行环境自检:"
"$PYTHON" "$SKILL_DIR/scripts/bilibili_knowledge_base.py" --doctor || true

cat <<'EOF'

============================================================
安装完成。下一步:
  1. 编辑 config.json: 至少填 data_root 和 cookies_file
  2. 再次自检: python3 scripts/bilibili_knowledge_base.py --doctor
  3. 试运行: python3 scripts/bilibili_knowledge_base.py BV1xx411c7mD --download-only
============================================================
EOF

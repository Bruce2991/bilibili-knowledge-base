# ============================================================
# bilibili-knowledge-base 一键安装脚本 (Windows PowerShell)
# 用法: powershell -ExecutionPolicy Bypass -File setup.ps1 [-WithMl] [-UseVenv]
#   -WithMl   同时安装 Whisper 语音转写依赖(约 +800MB)
#   -UseVenv  在 .\venv 中创建独立虚拟环境(推荐)
# ============================================================
param(
    [switch]$WithMl,
    [switch]$UseVenv
)

$ErrorActionPreference = "Continue"
$SkillDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Write-Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }

# ---- 1. Python ----
$python = "python"
if (-not (Get-Command $python -ErrorAction SilentlyContinue)) {
    Write-Host "未找到 python,请先安装 Python 3.9+ 并勾选 Add to PATH" -ForegroundColor Red
    exit 1
}
Write-Step "Python: $(& $python --version)"

# ---- 2. 虚拟环境 ----
if ($UseVenv) {
    if (-not (Test-Path "$SkillDir\venv")) {
        Write-Step "创建虚拟环境 venv\ ..."
        & $python -m venv "$SkillDir\venv"
    }
    $python = "$SkillDir\venv\Scripts\python.exe"
    Write-Step "使用虚拟环境: $python"
}

# ---- 3. Python 依赖 ----
Write-Step "安装核心依赖 ..."
& $python -m pip install --upgrade pip -q
& $python -m pip install -r "$SkillDir\requirements-core.txt"

if ($WithMl) {
    Write-Step "安装语音转写依赖(体积较大,请耐心等待) ..."
    & $python -m pip install -r "$SkillDir\requirements-ml.txt"
}
else {
    Write-Host "跳过语音转写依赖。需要 Whisper 时再执行:" -ForegroundColor Yellow
    Write-Host "  $python -m pip install -r `"$SkillDir\requirements-ml.txt`""
}

# ---- 4. 外部工具检测 ----
Write-Step "外部工具检测"
foreach ($tool in @("ffmpeg", "yt-dlp", "node")) {
    $cmd = Get-Command $tool -ErrorAction SilentlyContinue
    if ($cmd) {
        Write-Host "  [OK]      $tool -> $($cmd.Source)" -ForegroundColor Green
    }
    else {
        switch ($tool) {
            "ffmpeg" { Write-Host "  [必需]    ffmpeg 未找到。安装: winget install Gyan.FFmpeg" -ForegroundColor Red }
            "yt-dlp" { Write-Host "  [可选]    yt-dlp 未找到。安装: $python -m pip install -U yt-dlp" -ForegroundColor Yellow }
            "node"   { Write-Host "  [可选]    node 未找到(仅 --subtitle-only 需要)。安装: winget install OpenJS.NodeJS.LTS" -ForegroundColor Yellow }
        }
    }
}

# ---- 5. 生成配置 ----
if (-not (Test-Path "$SkillDir\config.json")) {
    Write-Step "生成 config.json ..."
    & $python "$SkillDir\scripts\bilibili_knowledge_base.py" --init-config
}
else {
    Write-Step "config.json 已存在,跳过生成"
}

# ---- 6. 自检 ----
Write-Step "运行环境自检"
& $python "$SkillDir\scripts\bilibili_knowledge_base.py" --doctor

Write-Host @"

============================================================
安装完成。下一步:
  1. 编辑 config.json: 至少填 data_root 和 cookies_file
     (注意 JSON 中反斜杠需写成 \\, 或直接用 / 正斜杠)
  2. 再次自检: python scripts\bilibili_knowledge_base.py --doctor
  3. 试运行: python scripts\bilibili_knowledge_base.py BV1xx411c7mD --download-only
============================================================
"@ -ForegroundColor Green

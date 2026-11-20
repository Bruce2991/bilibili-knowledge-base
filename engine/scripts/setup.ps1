<#
.SYNOPSIS
    bilibili-content-processor 环境安装 / 迁移自检（换机第一步，可选）

.DESCRIPTION
    环境策略（v1.4.0 起）：默认直接把依赖装到「系统 Python」（各 skill 共享），
    不自动建 venv。建议先跑 scripts\run.ps1 doctor 看诊断，确认后再跑本脚本。

      1) 往系统 Python 安装 requirements（-Venv 时改为创建 skill 内独立 venv）
      2) 环境自检（依赖 / 配置文件 / Cookie / 输出目录 / 数据库）

    换机流程：复制 skill 目录（不带 venv）-> 跑 run.ps1 doctor 看诊断 ->
              对话确认后跑本脚本 -> 改 config.yaml -> 完成

.PARAMETER Venv
    在 skill 内创建独立 venv 并安装（隔离、不碰系统 Python）

.PARAMETER System
    装到系统 Python（v1.4.0 起这是默认行为，参数保留为显式语义/兼容）

.PARAMETER Force
    强制重新安装依赖

.PARAMETER SkipCheck
    安装完不跑 doctor 自检

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
    powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -Venv
#>
[CmdletBinding()]
param(
    [switch]$Venv,
    [switch]$System,
    [switch]$Force,
    [switch]$SkipCheck
)

$ErrorActionPreference = "Stop"

$SkillDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$bootstrap = Join-Path $SkillDir "scripts\bootstrap.py"
if (-not (Test-Path $bootstrap)) { throw "未找到 scripts\bootstrap.py：$bootstrap" }

Write-Host "== bilibili-content-processor setup ==" -ForegroundColor Cyan
Write-Host "Skill 目录: $SkillDir"

function Resolve-BasePython {
    if ($env:BCP_PYTHON -and (Test-Path $env:BCP_PYTHON)) { return $env:BCP_PYTHON }
    foreach ($cand in @("python", "python3", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

$python = Resolve-BasePython
if (-not $python) {
    throw "未找到 Python。请先安装 Python 3.10+：https://www.python.org/downloads/"
}
Write-Host "[1/2] 系统解释器: $python" -ForegroundColor Yellow

$bootArgs = @()
if ($Venv) { $bootArgs += "--install-venv" } else { $bootArgs += "--install-system" }
if ($Force) { $bootArgs += "--force" }

Write-Host "[2/2] 安装依赖（模式: $(if ($Venv) { 'venv 隔离' } else { '系统 Python' })）" -ForegroundColor Yellow
$out = & $python $bootstrap @bootArgs --print-python
if ($LASTEXITCODE -ne 0) {
    throw "依赖安装失败（退出码 $LASTEXITCODE）。国内网络可先设置镜像：`$env:BCP_PIP_INDEX='https://pypi.tuna.tsinghua.edu.cn/simple'"
}
$chosen = ($out | Where-Object { $_ -and $_.ToString().Trim() } | Select-Object -Last 1)
if ($chosen) { $python = $chosen.ToString().Trim() }
Write-Host "使用的解释器: $python" -ForegroundColor DarkGray

if ($SkipCheck) {
    Write-Host "自检已跳过（-SkipCheck）" -ForegroundColor DarkGray
} else {
    Write-Host ""
    Write-Host "环境自检：" -ForegroundColor Yellow
    $env:PYTHONPATH = Join-Path $SkillDir "src"
    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUTF8 = "1"
    & $python -m bilibili_processor doctor
    Write-Host "（上面报错时按提示修复，通常是缺 config.yaml 或 Cookie 文件）" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "完成。日常调用统一走: scripts\run.ps1 <子命令> [参数]" -ForegroundColor Green
Write-Host "例如: scripts\run.ps1 doctor" -ForegroundColor Green

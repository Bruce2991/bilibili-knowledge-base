<#
.SYNOPSIS
    bilibili-content-processor 统一启动器（推荐所有调用方使用）

.DESCRIPTION
    环境策略（v1.4.0 起）：
      1) 直接使用「系统 Python」，不自动建 venv
      2) bootstrap 只检测，并直接产出 {"ok":...} 契约 JSON。Python 缺失 / 版本过低 /
         依赖缺失或冲突时退出码 10，本脚本原样透传该 JSON（含 options）；
         调用方 agent 应先在「对话」中向用户说明并取得确认，再执行显式安装：
           python scripts/bootstrap.py --install-system   # 装到系统 Python
           python scripts/bootstrap.py --install-venv     # 或创建独立 venv 隔离
      3) 环境就绪后用该解释器 + PYTHONPATH + UTF-8 调用 CLI

    指定优先解释器：$env:BCP_PYTHON="C:\path\to\python.exe"

.EXAMPLE
    scripts/run.ps1 doctor
    scripts/run.ps1 process BV1xx411c7mD --no-confirm --json
    scripts/run.ps1 batch --file videos.txt --json
#>
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

$SkillDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$bootstrap = Join-Path $SkillDir "scripts\bootstrap.py"
$wantJson = $CliArgs -contains "--json"

function Resolve-SystemPython {
    if ($env:BCP_PYTHON -and (Test-Path $env:BCP_PYTHON)) { return $env:BCP_PYTHON }
    foreach ($cand in @("python", "python3", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    return $null
}

$launcher = Resolve-SystemPython
if (-not $launcher) {
    if ($wantJson) {
        [Console]::Out.WriteLine(@'
{"ok": false, "error_type": "environment", "error": "Python not found. Install Python 3.10+ and retry.", "environment": {"status": "no_python", "options": [{"id": "install_python", "label": "Install Python 3.10+", "action": "https://www.python.org/downloads/"}]}}
'@)
    } else {
        [Console]::Error.WriteLine("[run] 未找到 Python。请先安装 Python 3.10+：https://www.python.org/downloads/")
    }
    exit 127
}

# ---- 依赖检测：bootstrap 直接产出契约 JSON（stdout），人类提示走 stderr ----
$out = & $launcher $bootstrap --launcher-json
$rc = $LASTEXITCODE

if ($rc -eq 0) {
    $python = (($out -join "`n") | ConvertFrom-Json).interpreter
}
elseif ($rc -eq 10) {
    if ($wantJson) {
        # 契约 JSON 已由 bootstrap 生成，原样透传给 agent
        [Console]::Out.WriteLine(($out -join "`n"))
    } else {
        [Console]::Error.WriteLine("[run] 运行环境未就绪（见上方诊断）。不自动安装，请在对话中确认处理方案。")
    }
    exit 10
}
else {
    [Console]::Error.WriteLine("[run] bootstrap 失败（退出码 $rc），请按上方提示处理。")
    exit $rc
}

$src = Join-Path $SkillDir "src"
$env:PYTHONPATH = if ($env:PYTHONPATH) { "$src$([IO.Path]::PathSeparator)$env:PYTHONPATH" } else { $src }
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUTF8 = "1"

& $python -m bilibili_processor @CliArgs
exit $LASTEXITCODE

@echo off
REM bilibili-content-processor launcher (thin wrapper for CMD / other-language subprocess callers)
REM
REM Environment policy (v1.4.0+):
REM   - Use the SYSTEM Python directly; never auto-create a venv.
REM   - bootstrap only DETECTS. If Python is missing / too old / deps missing or conflicting,
REM     it exits 10 with a ready-to-show {"ok":false,...} contract JSON (incl. options); the
REM     caller (agent) should ask the user in conversation before an explicit install:
REM       python scripts/bootstrap.py --install-system   (or --install-venv for isolation)
REM
REM Usage: scripts\run.cmd doctor
REM        scripts\run.cmd process BV1xx411c7mD --no-confirm --json
REM NOTE: keep this file ASCII-only; cmd.exe reads .cmd using the OEM codepage.
setlocal EnableExtensions
set "SKILL_DIR=%~dp0.."
set "BOOT=%SKILL_DIR%\scripts\bootstrap.py"

REM --- detect --json in the forwarded args ---
set "WANT_JSON=0"
for %%A in (%*) do if /I "%%~A"=="--json" set "WANT_JSON=1"

REM --- find a SYSTEM python (no skill venv) ---
set "PY="
for %%I in (python.exe)  do if not defined PY set "PY=%%~$PATH:I"
for %%I in (python3.exe) do if not defined PY set "PY=%%~$PATH:I"
for %%I in (py.exe)      do if not defined PY set "PY=%%~$PATH:I"

if defined PY goto :detect
if "%WANT_JSON%"=="1" (
  echo {"ok":false,"error_type":"environment","error":"Python not found. Install Python 3.10+ and retry.","environment":{"status":"no_python","options":[{"id":"install_python","label":"Install Python 3.10+","action":"https://www.python.org/downloads/"}]}}
) else (
  echo [run] Python not found. Install Python 3.10+: https://www.python.org/downloads/ 1>&2
)
exit /b 127

:detect
REM --- bootstrap detection: stdout = final {"ok":...} contract JSON ---
set "PYTMP=%TEMP%\bcp_%RANDOM%%RANDOM%.json"
"%PY%" "%BOOT%" --launcher-json 1>"%PYTMP%"
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto :ready
if "%RC%"=="10" goto :needuser
goto :bootfail

:ready
REM ask bootstrap (plain mode) for the interpreter path, read first line
set "P2=%TEMP%\bcp_p_%RANDOM%%RANDOM%.txt"
"%PY%" "%BOOT%" --print-python 1>"%P2%" 2>nul
set "CHOSEN="
set /p CHOSEN=<"%P2%"
del "%P2%" >nul 2>&1
if defined CHOSEN set "PY=%CHOSEN%"
del "%PYTMP%" >nul 2>&1
goto :run

:needuser
REM --json: pass the ready-made contract JSON through; otherwise a short human hint
if "%WANT_JSON%"=="1" (
  type "%PYTMP%"
) else (
  echo [run] Runtime environment not ready ^(see diagnosis above^). No auto-install; confirm the fix in conversation. 1>&2
)
del "%PYTMP%" >nul 2>&1
exit /b 10

:bootfail
del "%PYTMP%" >nul 2>&1
echo [run] bootstrap failed with exit %RC%. See messages above. 1>&2
exit /b %RC%

:run
set "PYTHONPATH=%SKILL_DIR%\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
"%PY%" -m bilibili_processor %*
exit /b %ERRORLEVEL%

@echo off
rem ===========================================================================
rem  check-ready.bat -- agent readiness check
rem
rem  Checks: is any Agent registered and online, is a master Agent chosen,
rem  are the CLIs actually able to answer (login / API key / balance).
rem
rem  All human-readable text lives in tools/check_ready.py (UTF-8, printed
rem  through Python). This .bat file is intentionally 100% ASCII: cmd.exe
rem  mis-parses multi-byte UTF-8 in batch files. A "rem" line containing
rem  Chinese can get truncated, and the leftover fragment is then executed as
rem  a command -> "'xyz' is not recognized as an internal or external command".
rem  The failure is intermittent (same file, same run, different result), which
rem  makes it a nightmare to debug. Keeping the .bat pure ASCII removes the
rem  whole class of problem.
rem
rem  Exit code: 0 = everything ready, 1 = at least one item blocked.
rem ===========================================================================
chcp 65001 >nul 2>&1
cd /d "%~dp0"
title RabbitAgents Agent Check

python "%~dp0tools\check_ready.py" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
  echo [OK] Everything ready.
) else (
  echo [BLOCK] Something still needs one step. See the fix hint above.
  echo         Fix it, then run this script again.
)
echo.
pause >nul
exit /b %RC%

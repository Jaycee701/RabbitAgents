@echo off
rem ===========================================================================
rem  fix_permissions.bat -- repair the launcher's Windows integrity label.
rem
rem  Symptom it fixes:
rem    the start-platform button says it was requested but /api/health never
rem    answers; the log shows "attempt to write a readonly database" or
rem    "Permission denied".
rem
rem  Cause: Windows picks the process integrity level from the exe file's own
rem  mandatory label. A workspace sandbox (DSH etc.) labels the project root
rem  "Low"; the launcher built inside it inherits Low, so it -- and every
rem  python child it spawns -- cannot write data/ (Medium). The platform then
rem  dies on its first database write.
rem
rem  Fix: put the exe back to Medium and make the data/config writable.
rem  Run by double-click only (explorer starts cmd.exe at Medium).
rem  Keep this file pure ASCII: cmd.exe mis-parses multi-byte UTF-8.
rem  The exe is now named RabbitAgents<CJK>.exe, so it is located by wildcard
rem  instead of a literal name -- a CJK literal here would break parsing.
rem ===========================================================================
setlocal
chcp 65001 >nul 2>&1
cd /d "%~dp0.."

echo.
echo   RabbitAgents launcher permission repair
echo   ============================================================
echo   Project: %CD%
echo.

set "LAUNCHER="
for %%F in ("RabbitAgents*.exe") do set "LAUNCHER=%%~fF"

if not defined LAUNCHER (
  echo   [x] No RabbitAgents*.exe found here.
  goto done
)

echo   [1/3] launcher exe  -^>  Medium integrity
echo         %LAUNCHER%
icacls "%LAUNCHER%" /setintegritylevel Medium
if errorlevel 1 (
  echo   [x] Failed. Close the launcher first, then run this file again.
) else (
  echo   [OK]
)

echo   [2/3] data directory  -^>  Medium integrity
if exist "data" (
  icacls "data" /setintegritylevel "(OI)(CI)Medium" /T /C >nul 2>&1
  echo   [OK]
) else (
  echo   [--] data\ does not exist yet, skipped
)

echo   [3/3] config files  -^>  Medium integrity
if exist "bridges.json" icacls "bridges.json" /setintegritylevel Medium >nul 2>&1
if exist ".env" icacls ".env" /setintegritylevel Medium >nul 2>&1
echo   [OK]

echo.
echo   Done. Re-open the RabbitAgents launcher.
echo.

:done
pause

@echo off
rem ===========================================================================
rem  start_platform.bat -- launch ONLY the platform (no bridges).
rem
rem  Invoked two ways:
rem    1. start_platform.vbs  (hidden window, --no-pause)  <- GUI path
rem    2. double-clicked by a human (keeps the window on exit)
rem
rem  Why the GUI goes vbs -> explorer.exe: the unsigned PyInstaller launcher
rem  has its file writes blocked on some machines. Anything it spawns directly
rem  inherits that block, and python then cannot create SQLite's -wal/-shm
rem  ("unable to open database file"). Handing the path to the running explorer
rem  makes it start the script with its own token -- same as a manual
rem  double-click, which was measured to work.
rem
rem  The checkpoint line heals a leftover WAL lock: closing the platform
rem  without a graceful shutdown leaves -wal/-shm behind and makes the NEXT
rem  start fail. It must run before python touches the database.
rem
rem  Keep this file 100%% ASCII. cmd.exe mis-parses multi-byte UTF-8.
rem ===========================================================================
chcp 65001 >nul 2>&1
cd /d "%~dp0.."
title RabbitAgents Platform

rem Keep platform output UTF-8: the GUI log window reads UTF-8; GBK shows mojibake.
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1

set NO_PAUSE=
if /i "%~1"=="--no-pause" set NO_PAUSE=1

set LOGDIR=%LOCALAPPDATA%\RabbitAgents
if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
set LOGFILE=%LOGDIR%\platform.log

rem Data dir: the launcher may pass RABBIT_DATA_DIR; checkpoint must hit the
rem same database the platform will open.
set "DBPATH=%~dp0..\data\rabbit.db"
if defined RABBIT_DATA_DIR set "DBPATH=%RABBIT_DATA_DIR%\rabbit.db"

rem --- heal leftover WAL lock (errors ignored: a live instance must not block us)
python -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1],timeout=3);c.execute('PRAGMA wal_checkpoint(TRUNCATE)');c.close()" "%DBPATH%" >nul 2>&1

if defined NO_PAUSE goto run_hidden

echo.
echo   RabbitAgents Platform
echo   ---------------------------------------------------
echo   Console:   http://127.0.0.1:8000
echo   Log file:  %LOGFILE%
echo.
python -u "%~dp0..\run.py"
echo.
echo   [platform exited] press any key to close this window.
pause >nul
REM 把 run.py 的退出码传回调用方：以前无论平台是崩溃还是正常退出都返回 0，
REM 启动器和计划任务都看不出「平台根本没起来」。
exit /b %ERRORLEVEL%

:run_hidden
python -u "%~dp0..\run.py" >> "%LOGFILE%" 2>&1
exit /b %ERRORLEVEL%

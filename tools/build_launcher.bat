@echo off
rem Build standalone RabbitAgents launcher GUI (PyInstaller onedir).
rem All human-readable text is emitted by the Python helper (UTF-8 safe).
setlocal
cd /d "%~dp0.."

rem 别写死某台机器的用户目录：分发出去的仓库不该带 C:\Users\<某人>。
rem 顺序：常见安装位置 → py 启动器 → PATH 上的 python。
set "PY="
for %%V in (Python314 Python313 Python312 Python311 Python310) do (
  if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
)
if not defined PY (
  where py >nul 2>nul && set "PY=py -3"
)
if not defined PY set "PY=python"

"%PY%" tools\build_launcher.py %*
exit /b %ERRORLEVEL%

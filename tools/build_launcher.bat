@echo off
rem Build standalone RabbitAgents launcher GUI (PyInstaller onefile).
rem All human-readable text is emitted by the Python helper (UTF-8 safe).
setlocal
cd /d "%~dp0.."

set "PY=C:\Users\21977\AppData\Local\Programs\Python\Python313\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" tools\build_launcher.py %*
exit /b %ERRORLEVEL%

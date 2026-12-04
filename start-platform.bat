@echo off
REM RabbitAgents platform server (web UI, standard library only)
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto NO_PYTHON

python run.py
set "RC=%errorlevel%"
if not "%RC%"=="0" pause
exit /b %RC%

:NO_PYTHON
echo [x] Python not found.
echo     Install Python 3.10+ from https://www.python.org/downloads/
echo     Remember to tick "Add Python to PATH" during install.
pause
exit /b 1

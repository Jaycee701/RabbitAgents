@echo off
REM RabbitAgents GUI launcher (source mode). Needs Python + PyQt5.
REM Use this when you cloned the repo instead of getting the packaged folder.
REM
REM Why the candidate list: on some machines "python" resolves to an embedded
REM runtime (IDE/agent bundled) that has no PyQt5, while the system Python does.
setlocal
cd /d "%~dp0"

python -c "import PyQt5" >nul 2>nul
if not errorlevel 1 goto RUN_PYTHON

py -3 -c "import PyQt5" >nul 2>nul
if not errorlevel 1 goto RUN_PY

if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -c "import PyQt5" >nul 2>nul
    if not errorlevel 1 goto RUN_313
)
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" -c "import PyQt5" >nul 2>nul
    if not errorlevel 1 goto RUN_312
)
if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" -c "import PyQt5" >nul 2>nul
    if not errorlevel 1 goto RUN_311
)
if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" -c "import PyQt5" >nul 2>nul
    if not errorlevel 1 goto RUN_310
)

echo [!] No Python with PyQt5 was found.
echo.
echo     Three ways forward:
echo       1^) pip install PyQt5      then run this file again
echo       2^) double-click start-platform.bat    (web UI, no PyQt5 needed)
echo       3^) use the packaged folder with RabbitAgents launcher .exe
echo.
pause
exit /b 1

:RUN_PYTHON
REM Derive pythonw from the SAME python that just passed the PyQt5 check.
REM Bare "pythonw" can belong to another interpreter without PyQt5 and would
REM exit silently -- the exact pitfall already noted in :RUN_PY below.
for /f "delims=" %%I in ('python -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"') do set "PYW=%%I"
if exist "%PYW%" ( start "" "%PYW%" "tools\launcher_gui.py" ) else ( start "" python "tools\launcher_gui.py" )
exit /b 0

:RUN_PY
REM pyw -3 pins the interpreter py launcher resolved (the one with PyQt5).
REM Do NOT use bare pythonw here -- it may belong to a different Python.
start "" pyw -3 "tools\launcher_gui.py"
if errorlevel 1 start "" py -3 "tools\launcher_gui.py"
exit /b 0

:RUN_313
start "" "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" "tools\launcher_gui.py"
exit /b 0

:RUN_312
start "" "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" "tools\launcher_gui.py"
exit /b 0

:RUN_311
start "" "%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe" "tools\launcher_gui.py"
exit /b 0

:RUN_310
start "" "%LOCALAPPDATA%\Programs\Python\Python310\pythonw.exe" "tools\launcher_gui.py"
exit /b 0

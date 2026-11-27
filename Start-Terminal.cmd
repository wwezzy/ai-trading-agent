@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\start_terminal.py %*
    goto finish
)
py -3.12 -c "pass" >nul 2>&1
if not errorlevel 1 (
    py -3.12 scripts\start_terminal.py %*
    goto finish
)
python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))" >nul 2>&1
if errorlevel 1 (
    echo Python 3.12 is required. Install it and reopen Start-Terminal.cmd.
    if "%~1"=="" pause
    exit /b 1
)
python scripts\start_terminal.py %*
:finish
if errorlevel 1 (
    if "%~1"=="" pause
    exit /b 1
)
exit /b 0

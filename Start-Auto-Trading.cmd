@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run Start-Terminal.cmd once to install Python dependencies, then open this file again.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m backend.app.owner auto --start-scanner
if errorlevel 1 (
    pause
    exit /b 1
)

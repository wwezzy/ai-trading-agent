@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Install the project as described in README.md, then reopen this file.
    pause
    exit /b 1
)
echo Local Binance Kazakhstan account monitor
echo.
echo Open http://127.0.0.1:8765/#real and enter the local operator token shown below.
".venv\Scripts\python.exe" -m backend.app --state var token
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m backend.app.accounts.real --state var watch
if errorlevel 1 goto failed
exit /b 0
:failed
echo The monitor could not start. See the message above.
pause
exit /b 1

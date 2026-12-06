@echo off
rem ASCII-only launcher (cmd may decode this file with a non-UTF8 codepage).
rem See README.md for details.
setlocal
cd /d "%~dp0"

where pythonw.exe >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw.exe "vpet_trainer.py"
    exit /b 0
)

where python.exe >nul 2>nul
if %errorlevel%==0 (
    start "" python.exe "vpet_trainer.py"
    exit /b 0
)

echo Python 3.8+ was not found. Please install Python from https://www.python.org/
pause
exit /b 1

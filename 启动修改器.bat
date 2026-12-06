@echo off
rem VPet Trainer launcher (ASCII only: cmd may read this file with a non-UTF8 codepage)
setlocal
cd /d "%~dp0"

if exist "D:\Python\Python314\pythonw.exe" (
    start "" "D:\Python\Python314\pythonw.exe" "vpet_trainer.py"
    exit /b 0
)

for %%P in (pythonw.exe) do if not "%%~$PATH:P"=="" (
    start "" "%%~$PATH:P" "vpet_trainer.py"
    exit /b 0
)

for %%P in (python.exe) do if not "%%~$PATH:P"=="" (
    start "" "%%~$PATH:P" "vpet_trainer.py"
    exit /b 0
)

echo Python 3.8+ was not found. Please install Python first.
pause
exit /b 1

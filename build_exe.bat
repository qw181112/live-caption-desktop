@echo off
setlocal
title Live Caption - Build Standalone EXE
cd /d "%~dp0"

if not exist ".venv\Scripts\pip.exe" (
    echo [ERROR] Please run start.bat once first.
    pause
    exit /b 1
)

echo [1/2] Installing PyInstaller...
".venv\Scripts\pip.exe" install -U pyinstaller
echo [2/2] Building LiveCaptionDesktop.exe...
".venv\Scripts\pyinstaller.exe" --noconfirm --windowed --onefile --name LiveCaptionDesktop --icon app_icon.ico app.py
echo.
echo [DONE] Check the dist folder for LiveCaptionDesktop.exe
pause
exit /b 0

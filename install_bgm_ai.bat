@echo off
setlocal
title Live Caption - Optional AI Vocal Separator (RTX GPU)
cd /d "%~dp0"

echo ============================================================
echo   Installing Optional AI Vocal Separator (audio-separator)
echo   (Note: Built-in stereo BGM removal works without this!)
echo ============================================================
echo.

if not exist ".venv\Scripts\pip.exe" (
    echo [ERROR] .venv not found. Please run start.bat once first.
    pause
    exit /b 1
)

".venv\Scripts\pip.exe" install -U "audio-separator[gpu]"
if errorlevel 1 (
    echo [WARN] GPU build failed, trying CPU/default build...
    ".venv\Scripts\pip.exe" install -U audio-separator
)

echo.
echo [DONE] Optional AI vocal separator setup finished.
pause
exit /b 0

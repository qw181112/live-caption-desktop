@echo off
setlocal
title Live Caption - Install VOD + RTX GPU Acceleration
cd /d "%~dp0"

echo ============================================================
echo   Installing yt-dlp + faster-whisper + NVIDIA CUDA 12 DLLs
echo ============================================================
echo.

if not exist ".venv\Scripts\pip.exe" (
    echo [ERROR] .venv not found. Please run start.bat once first.
    pause
    exit /b 1
)

echo [1/2] Installing yt-dlp and faster-whisper...
".venv\Scripts\pip.exe" install -U yt-dlp faster-whisper
if errorlevel 1 (
    echo [ERROR] Failed to install yt-dlp / faster-whisper.
    pause
    exit /b 1
)

echo.
echo [2/2] Installing NVIDIA CUDA 12 cuBLAS / cuDNN for RTX GPU...
".venv\Scripts\pip.exe" install -U nvidia-cublas-cu12 nvidia-cudnn-cu12
if errorlevel 1 (
    echo [WARN] GPU packages skipped; Whisper will fall back to CPU.
)

echo.
echo [DONE] Installation complete! Please restart start.bat now.
pause
exit /b 0

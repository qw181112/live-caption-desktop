@echo off
setlocal
title Live Caption Desktop v2.3.1
cd /d "%~dp0"

echo ==================================================
echo   Live Caption Desktop v2.3.1 - Free Unlimited API
echo ==================================================
echo.

set "PY_CMD="
py -3 --version >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
    goto :found_py
)
python --version >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=python"
    goto :found_py
)

echo [ERROR] Python 3.10+ was not found on this PC.
echo Please install Python from https://www.python.org/downloads/
echo Check "Add python.exe to PATH" during installation.
echo.
pause
exit /b 1

:found_py
echo [OK] Found Python: %PY_CMD%

if exist ".venv\Scripts\python.exe" goto :launch

echo [1/3] Creating virtual environment...
%PY_CMD% -m venv .venv
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    pause
    exit /b 1
)

echo [2/3] Installing required packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\pip.exe" install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Package installation failed.
    pause
    exit /b 1
)

:launch
echo [3/3] Launching Live Caption Desktop v2.3.1...
if exist "startup_error.log" del /f /q "startup_error.log"
start "" ".venv\Scripts\pythonw.exe" app.py
timeout /t 2 /nobreak >nul
if exist "startup_error.log" (
    echo.
    echo [ERROR] Startup failed. Details:
    type "startup_error.log"
    echo.
    pause
)
exit /b 0

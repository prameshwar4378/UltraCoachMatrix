@echo off
setlocal enabledelayedexpansion
title UltraCoachMatrix - WhatsApp Bridge Server

set "ROOT_DIR=%~dp0"
if "%ROOT_DIR:~-1%"=="\" set "ROOT_DIR=%ROOT_DIR:~0,-1%"
set "BRIDGE_DIR=%ROOT_DIR%\whatsapp_bridge_service"

echo ========================================================
echo   UltraCoachMatrix - WhatsApp Bridge Launcher
echo ========================================================
echo.

where node >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Node.js is not installed or not in PATH.
    echo Please install Node.js 20.19+ (Node 22/24 LTS recommended) from https://nodejs.org/ and re-run this file.
    pause
    exit /b 1
)

if not exist "%BRIDGE_DIR%\server.js" (
    echo [ERROR] Could not find "%BRIDGE_DIR%\server.js".
    pause
    exit /b 1
)

REM Pick virtual environment Python if available, otherwise system python
set "PYTHON_BIN=python"
if exist "%ROOT_DIR%\.venv\Scripts\python.exe" set "PYTHON_BIN=%ROOT_DIR%\.venv\Scripts\python.exe"
if exist "%ROOT_DIR%\venv\Scripts\python.exe" set "PYTHON_BIN=%ROOT_DIR%\venv\Scripts\python.exe"

echo [1/3] Checking shared .env configuration...
set "ENV_WAS_UPDATED=0"
for /f "delims=" %%L in ('"%PYTHON_BIN%" "%ROOT_DIR%\manage.py" init_whatsapp_bridge 2^>nul') do (
    echo   %%L
    if "%%L"=="ENV_UPDATED=1" set "ENV_WAS_UPDATED=1"
)

echo.
echo [2/3] Checking Node.js dependencies...
cd /d "%BRIDGE_DIR%"
if not exist "node_modules" (
    echo   First-time setup: running npm install...
    call npm install
    if errorlevel 1 (
        echo [ERROR] npm install failed. Check your internet connection and retry.
        pause
        exit /b 1
    )
) else (
    echo   Dependencies already installed.
)

echo.
echo [3/3] Starting WhatsApp Bridge (reads key automatically from ..\.env)...
if "%ENV_WAS_UPDATED%"=="1" (
    echo.
    echo [IMPORTANT] .env was updated! Restart your Django runserver once,
    echo             then open http://127.0.0.1:8000/institute/whatsapp/
)
echo.
echo Keep this window open while using WhatsApp Bridge. Press Ctrl+C to stop.
echo ========================================================
echo.

node server.js
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] WhatsApp Bridge stopped with exit code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%

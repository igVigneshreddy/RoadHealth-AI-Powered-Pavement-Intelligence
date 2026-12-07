@echo off
title RoadHealth AI - Launcher
color 0E
echo ================================================================
echo               RoadHealth AI Platform
echo ================================================================
echo.

cd /d "%~dp0\ROADHEALTH_AI"

echo [1/2] Starting Python AI Microservice on Port 8001...
if exist "python-api\venv\Scripts\python.exe" (
    start "RoadHealth AI - Python API" cmd /k "cd python-api && .\venv\Scripts\python.exe main.py"
) else if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
    start "RoadHealth AI - Python API" cmd /k "cd python-api && %LOCALAPPDATA%\Programs\Python\Python310\python.exe main.py"
) else (
    start "RoadHealth AI - Python API" cmd /k "cd python-api && python main.py"
)

echo [2/2] Starting Web Application on Port 8000...
start "RoadHealth AI - Web Server" cmd /k "php -S 127.0.0.1:8000 -t public"

timeout /t 3 /nobreak >nul

echo.
echo Opening RoadHealth AI in your browser...
start http://127.0.0.1:8000

echo.
echo ================================================================
echo RoadHealth AI is running at: http://127.0.0.1:8000
echo Python AI API is running at: http://127.0.0.1:8001
echo ================================================================
pause

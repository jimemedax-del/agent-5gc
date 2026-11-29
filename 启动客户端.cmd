@echo off
setlocal
chcp 65001 >nul
title 5GC Orchestrator

pushd "%~dp0"
if errorlevel 1 exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Project Python environment was not found.
    echo Please restore .venv and install services\cnf_agent\requirements.txt.
    goto failed
)

echo Starting the 5GC client service...
".venv\Scripts\python.exe" "scripts\start-cluster-dashboard.py"
if errorlevel 1 goto failed

echo Opening http://127.0.0.1:8765/#agent
start "" "http://127.0.0.1:8765/#agent"
if errorlevel 1 goto failed

popd
exit /b 0

:failed
echo.
echo [ERROR] The client could not be opened. See the message above.
echo Service logs: %CD%\.work\cluster-dashboard\runtime
pause
popd
exit /b 1

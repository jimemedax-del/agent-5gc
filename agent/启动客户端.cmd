@echo off
setlocal
chcp 65001 >nul
title 5GC Orchestrator

pushd "%~dp0"
if errorlevel 1 exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Project Python environment was not found.
    echo Please run setup-agent.cmd to create the Python environment.
    goto failed
)

echo Starting the 5GC client service...
".venv\Scripts\python.exe" -m services.cluster_dashboard.launcher --open-browser
if errorlevel 1 goto failed


popd
exit /b 0

:failed
echo.
echo [ERROR] The client could not be opened. See the message above.
echo Check the runtime log path printed by the launcher above.
pause
popd
exit /b 1

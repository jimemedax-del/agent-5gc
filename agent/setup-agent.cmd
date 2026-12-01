@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 exit /b 1
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv
    if errorlevel 1 goto failed
)
set "AGENT_REQUIREMENTS=requirements.txt"
".venv\Scripts\python.exe" -m pip install -r "%AGENT_REQUIREMENTS%"
if errorlevel 1 goto failed
echo Agent Python environment is ready. Open the client with 启动客户端.cmd.
popd
exit /b 0
:failed
echo Environment setup failed. Check the Python and pip output above.
pause
popd
exit /b 1

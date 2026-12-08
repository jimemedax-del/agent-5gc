@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0"
if errorlevel 1 exit /b 1
if not exist ".venv\Scripts\python.exe" (
    where python >nul 2>&1
    if errorlevel 1 goto missing_python
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
    if errorlevel 1 goto missing_python
    python -m venv .venv
    if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import sys; from pathlib import Path; sys.exit(0 if sys.version_info >= (3, 10) and Path(sys.prefix).resolve() == Path('.venv').resolve() else 1)"
if errorlevel 1 goto invalid_environment
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto failed
if not exist "config\model.local.json" (
    copy "config\model.example.json" "config\model.local.json" >nul
    if errorlevel 1 goto failed
)
where ssh >nul 2>&1
if errorlevel 1 echo [TODO] Install the Windows OpenSSH Client and reopen your terminal.
echo.
echo Agent Python environment is ready.
echo Model credential: fill api_key in config\model.local.json.
if not exist "config\kubeconfig.yaml" echo [TODO] Provide config\kubeconfig.yaml for cluster access.
echo SSH: merge the project .ssh\config into your user SSH config and provide the private key separately.
echo Next: open 启动客户端.cmd.
if not defined CNF_AGENT_NO_PAUSE pause
popd
exit /b 0
:missing_python
echo [ERROR] Install 64-bit Python 3.13 with Add python.exe to PATH, then run this script again.
goto failed
:invalid_environment
echo [ERROR] The existing agent\.venv cannot run correctly on this computer.
echo Recreate only agent\.venv on this computer instead of copying it from another computer.
goto failed
:failed
echo Environment setup failed. Check the Python and pip output above.
if not defined CNF_AGENT_NO_PAUSE pause
popd
exit /b 1

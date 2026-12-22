@echo off
setlocal
cd /d "%~dp0"
set "WX_MANAGER_PYTHON=%USERPROFILE%\.conda\envs\Test311\python.exe"
if not exist "%WX_MANAGER_PYTHON%" set "WX_MANAGER_PYTHON=python"
set "PYTHONUTF8=1"
"%WX_MANAGER_PYTHON%" -c "import flask, pandas, openpyxl" >nul 2>&1
if errorlevel 1 (
    echo The WX manager requires Flask, pandas and openpyxl.
    echo Run "%WX_MANAGER_PYTHON%" -m pip install -r requirements-wx-manager.txt
    pause
    exit /b 1
)
"%WX_MANAGER_PYTHON%" -m wx_manager --open-browser
if errorlevel 1 pause

@echo off
cd /d "%~dp0"
set "HOTEL_PYTHON=.venv-hotel\Scripts\python.exe"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import flask, playwright, openpyxl, openai, dotenv, loguru, PIL, rapidocr_onnxruntime, requests" >nul 2>&1
    if not errorlevel 1 (
        set "HOTEL_PYTHON=.venv\Scripts\python.exe"
        goto browser_setup
    )
)
if not exist ".venv-hotel\Scripts\python.exe" (
    python -m venv .venv-hotel
    if errorlevel 1 goto failed
)
".venv-hotel\Scripts\python.exe" -c "import flask, playwright, openpyxl, openai, dotenv, loguru, PIL, rapidocr_onnxruntime, requests" >nul 2>&1
if errorlevel 1 (
    ".venv-hotel\Scripts\python.exe" -c "import sys; sys.exit(0 if (3,10) <= sys.version_info[:2] < (3,13) else 1)"
    if errorlevel 1 (
        echo Screenshot OCR requires Python 3.10-3.12. Use the project's .venv or recreate .venv-hotel with a supported Python.
        goto failed
    )
    ".venv-hotel\Scripts\python.exe" -m pip install -r requirements-hotel.txt
    if errorlevel 1 goto failed
)
:browser_setup
set "PLAYWRIGHT_BROWSERS_PATH=%~dp0.hotel-browsers"
rem Ensure browser revision matches the selected Python environment.
"%HOTEL_PYTHON%" -m playwright install chromium
if errorlevel 1 goto failed
"%HOTEL_PYTHON%" hotel_price_app.py --open-browser
if errorlevel 1 goto failed
exit /b 0
:failed
echo Hotel price app failed. See the message above.
pause
exit /b 1

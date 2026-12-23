@echo off
REM ESP32 Logic Analyzer - Windows Launcher
REM Uses .venv (or an existing venv); creates .venv on first run.

cd /d "%~dp0"

set VENV=
if exist .venv\Scripts\activate.bat set VENV=.venv
if "%VENV%"=="" if exist venv\Scripts\activate.bat set VENV=venv
if "%VENV%"=="" (
    echo Creating virtual environment ^(.venv^)...
    python -m venv .venv || goto :error
    set VENV=.venv
)
call %VENV%\Scripts\activate.bat

REM Check dependencies
python -c "import pyqtgraph, PyQt6, numpy" 2>nul || (
    echo Dependencies not found. Installing...
    pip install -r requirements.txt || goto :error
)

REM Run the application (needs Python 3.10 or newer)
echo Starting ESP32 Logic Analyzer...
python main.py %*
exit /b %errorlevel%

:error
echo Setup failed. Python 3.10 or newer is required.
pause
exit /b 1


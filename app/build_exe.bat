@echo off
REM Builds dist\ESP32Instrument.exe (needs Python 3.10+ on PATH)
cd /d "%~dp0"
python -m venv .venv-build || goto :error
call .venv-build\Scripts\activate.bat
pip install -r requirements.txt pyinstaller || goto :error
python build_exe.py || goto :error
echo.
echo Done: %~dp0dist\ESP32Instrument.exe
pause
exit /b 0
:error
echo Build failed, see the messages above.
pause
exit /b 1

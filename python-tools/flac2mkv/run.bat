@echo off
cd /d "%~dp0"
set "PY="
py -3.11 -c "import PyQt5" >nul 2>nul && set "PY=py -3.11"
if not defined PY (
    python -c "import PyQt5" >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [flac2mkv] No Python with PyQt5 found. Install it first:
    echo   py -3.11 -m pip install PyQt5
    pause
    exit /b 1
)
%PY% main.py
if errorlevel 1 pause

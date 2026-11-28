@echo off
chcp 65001 >nul
python "%~dp0qoder_move_sessions_to_workspace.py" %*
echo.
pause

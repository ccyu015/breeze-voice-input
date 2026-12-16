@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting Breeze-ASR-25 Local Voice Input (console mode)...
echo (Tray icon appears in bottom-right; default hotkey: Right Alt)
echo.
"%~dp0.venv\Scripts\python.exe" "%~dp0ptt_app.py"
if errorlevel 1 (
    echo.
    echo Application exited with an error. Check ptt_voice_input.log for details.
    pause
)

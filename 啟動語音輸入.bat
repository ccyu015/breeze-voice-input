@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在啟動 Breeze-ASR-25 Push-to-Talk 繁中語音輸入工具...
echo （啟動後將常駐在右下角系統匣，按住 Right Alt 說話、放開自動貼上）
echo.
"%~dp0.venv\Scripts\python.exe" "%~dp0ptt_app.py"
if errorlevel 1 (
    echo.
    echo 程式異常結束，請查看 ptt_voice_input.log。
    pause
)

@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在啟動 Breeze Voice Input 繁中語音輸入工具...
echo （啟動後將常駐在右下角系統匣，預設按一下 Right Alt 開始／結束錄音）
echo.
"%~dp0.venv\Scripts\python.exe" "%~dp0app.py"
if errorlevel 1 (
    echo.
    echo 程式異常結束，請查看 voice_input.log。
    pause
)

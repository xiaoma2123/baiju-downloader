@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 视频下载器
set "PY=python"
if exist "python-path.txt" (
    set /p PY=<python-path.txt
)
echo.
echo   视频下载器启动中，稍等几秒浏览器会自动打开...
echo   关闭这个黑窗口即停止服务。
echo.
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep 3; Start-Process 'http://127.0.0.1:8765'"
"%PY%" app.py
pause

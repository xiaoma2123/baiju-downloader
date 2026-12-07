@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 白驹 · 视频下载器
set "PY=python"
if exist "python-path.txt" (
    set /p PY=<python-path.txt
)

"%PY%" -c "import fastapi, uvicorn, yt_dlp, imageio_ffmpeg" >nul 2>&1
if errorlevel 1 (
    echo   第一次运行，先安装依赖...
    call "%~dp0安装依赖.bat"
)

echo.
echo   视频下载器启动中，稍等几秒浏览器会自动打开...
echo   关闭这个黑窗口即停止服务。
echo.
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep 3; Start-Process 'http://127.0.0.1:8765'"
"%PY%" app.py
pause

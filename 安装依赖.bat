@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 白驹 · 安装依赖
set "PY=python"
if exist "python-path.txt" (
    set /p PY=<python-path.txt
)

echo.
echo   第一次运行要装几个组件，大约半分钟，请不要关这个窗口。
echo.

"%PY%" --version >nul 2>&1
if errorlevel 1 (
    echo   [错误] 找不到 Python。
    echo.
    echo   请先装 Python 3.10 或更高版本：https://www.python.org/downloads/
    echo   安装第一步务必勾上 "Add python.exe to PATH"。
    echo.
    pause
    exit /b 1
)

echo   [1/2] 更新安装工具...
"%PY%" -m pip install --upgrade pip --quiet
echo   [2/2] 安装依赖...
"%PY%" -m pip install -r requirements.txt

if errorlevel 1 (
    echo.
    echo   直连较慢或失败，换国内镜像重试...
    "%PY%" -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
)

if errorlevel 1 (
    echo.
    echo   [错误] 依赖没装上。把上面的报错截图发出来即可。
    echo.
    pause
    exit /b 1
)

echo.
echo   依赖已就绪，窗口马上自动关闭。
timeout /t 2 >nul
exit /b 0

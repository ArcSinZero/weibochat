@echo off
chcp 936 >nul
cd /d "%~dp0"
title 微博群聊查看器

netstat -ano | findstr ":8765" | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo 查看器已经在运行了，请直接切到它的窗口。
    timeout /t 2 >nul
    exit /b
)

where py >nul 2>&1
if errorlevel 1 (
    echo 找不到 py 命令，请确认本机已安装 Python。
    pause
    exit /b 1
)

start "" /min py app.py
exit /b

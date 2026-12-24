@echo off
chcp 65001 >nul
title 停止 ClearMark
echo 正在停止 ClearMark 服务...

REM 交由 PowerShell 精确匹配进程，避免误杀别人的 pythonw.exe
if exist "%~dp0停止运行.ps1" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0停止运行.ps1"
) else (
    echo [错误] 缺少 停止运行.ps1，请确认压缩包已完整解压。
    pause
    exit /b 1
)

echo.
timeout /t 2 >nul

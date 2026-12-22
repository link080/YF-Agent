@echo off
chcp 65001 >nul
title 闲鱼智能客服后台 - 启动器
cd /d "%~dp0"
echo.
echo  ============================================
echo     🐟 闲鱼智能客服后台
echo  ============================================
echo.
echo  此入口用于修改配置，保存或跳过后将启动正式客服。
echo  模拟对话请使用「启动闲鱼客服测试.bat」。
echo.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -X utf8 launcher.py
) else (
    "%USERPROFILE%\.conda\envs\Test311\python.exe" -X utf8 launcher.py
)
pause

@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 闲鱼客服 - 自动化测试
set "HF_HUB_OFFLINE=1"
echo 正在运行项目自动化测试，请稍候。
".venv\Scripts\python.exe" -X utf8 -m unittest discover -s tests
set "result=%errorlevel%"
if "%result%"=="0" (echo 自动化测试通过。) else (echo 测试失败，请查看上方输出。)
pause
exit /b %result%

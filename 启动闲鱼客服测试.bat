@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 闲鱼客服 - 模拟测试
echo [模拟测试] 正在打开网页模拟聊天，请保留此窗口，不会连接闲鱼。
".venv\Scripts\python.exe" -X utf8 -u test_chat_graph.py --open-browser
if not errorlevel 1 exit /b 0
echo 测试启动失败，请检查上方提示及项目 .venv 环境。
pause
exit /b 1

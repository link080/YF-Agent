@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 闲鱼客服 - 正式运行
echo [正式运行] 将连接闲鱼并自动回复真实客户。关闭此窗口可停止客服。
".venv\Scripts\python.exe" -X utf8 -u launcher.py --live
if not errorlevel 1 exit /b 0
echo 正式启动失败，请检查上方提示。修改配置请双击「启动后台.bat」。
pause
exit /b 1

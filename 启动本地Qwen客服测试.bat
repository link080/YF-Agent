@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "CHAT_LOCAL_QWEN=1"
set "CHAT_LLM_REPLIES=1"
set "HF_HUB_OFFLINE=1"
set "HF_HUB_DISABLE_TELEMETRY=1"
set "CHAT_TEST_PORT=8084"
echo 本地模型模拟客服，不连接闲鱼，查价仍可能联网。
".venv\Scripts\python.exe" -X utf8 -u test_chat_graph.py --open-browser
if errorlevel 1 pause

@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 启动 Nanobot 智能决策工作台 (Antigravity CLI -gy · gemini-4-neon-high): http://127.0.0.1:8765
start "" "http://127.0.0.1:8765"
".venv\Scripts\python.exe" app.py -gy --model gemini-4-neon-high
pause

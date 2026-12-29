@echo off
cd /d "%~dp0"
set TEMP=D:\kinodub-tmp
set TMP=D:\kinodub-tmp
set XDG_CACHE_HOME=D:\kinodub-cache
set TORCH_HOME=D:\kinodub-cache\torch
set HF_HOME=D:\kinodub-cache\hf
if not exist D:\kinodub-venv\Scripts\python.exe (
    python -m venv --system-site-packages D:\kinodub-venv
    D:\kinodub-venv\Scripts\pip.exe install --no-cache-dir -r requirements.txt
)
echo KINODUB BOT ishga tushmoqda...
D:\kinodub-venv\Scripts\python.exe bot.py
pause

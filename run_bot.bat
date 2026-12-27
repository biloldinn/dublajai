@echo off
cd /d "%~dp0"
echo Kerakli kutubxonalar tekshirilmoqda...
pip install -r requirements.txt
echo KINODUB BOT ishga tushmoqda...
python bot.py
pause

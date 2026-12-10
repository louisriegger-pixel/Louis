@echo off
cd /d "%~dp0"
python aktien_alarm.py
if errorlevel 1 py aktien_alarm.py
pause

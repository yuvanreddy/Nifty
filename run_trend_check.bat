@echo off
REM Task Scheduler: weekdays 10:01 (trend check) -- and optionally 15:45 with --close
cd /d "%~dp0"
if exist venv\Scripts\activate.bat call venv\Scripts\activate.bat
python trend_check.py %*

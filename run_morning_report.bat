@echo off
REM ---------------------------------------------------------
REM Pre-market report -- run by Windows Task Scheduler at 08:45.
REM Output of each run is kept in reports\last_morning_run.log
REM ---------------------------------------------------------
cd /d "%~dp0"
if not exist reports mkdir reports
call venv\Scripts\activate.bat
python morning_report.py %* > reports\last_morning_run.log 2>&1

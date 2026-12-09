@echo off
rem Called by the Windows Scheduled Task "FinanceDocDaily9AM".
rem Smart-skips if today's video already exists.
cd /d "%~dp0"
if not exist output mkdir output
"%~dp0venv\Scripts\python.exe" -u "%~dp0scripts\pipeline.py" --mode auto --skip-if-exists >> "%~dp0output\scheduler.log" 2>&1

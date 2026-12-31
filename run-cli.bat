@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=C:\Users\A\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if not exist "%PY%" set "PY=python"
echo Starting Feishu attendance reminder CLI (Ctrl+C to stop)...
"%PY%" attendance_reminder.py %*
pause

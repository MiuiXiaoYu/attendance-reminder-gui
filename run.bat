@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYW=C:\Users\A\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\pythonw.exe"
set "PY=C:\Users\A\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if exist "%PYW%" (
  start "" "%PYW%" attendance_gui.py
) else if exist "%PY%" (
  start "" "%PY%" attendance_gui.py
) else (
  start "" pythonw attendance_gui.py
)

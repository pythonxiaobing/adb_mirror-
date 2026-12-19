@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYW=C:\Program Files\Python38\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw"
start "" "%PYW%" "%~dp0mirror.py" %*

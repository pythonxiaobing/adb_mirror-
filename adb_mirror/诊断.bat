@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=C:\Program Files\Python38\python.exe"
if not exist "%PY%" set "PY=python"
echo ============ 设备探测 + 抓一帧 ============
"%PY%" -u mirror.py --diag
echo.
echo ============ 按键/触摸自检 ============
"%PY%" -u mirror.py --selftest
echo.
pause

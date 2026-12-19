@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title adb_mirror - 依赖安装
cd /d "%~dp0"

echo ==================================================
echo    adb_mirror  依赖安装
echo    本项目只依赖 Pillow（其余全是 Python 标准库）
echo ==================================================
echo.

rem ---------------- 1. 找 Python ----------------
set "PY="
for %%C in ("C:\Program Files\Python38\python.exe" "C:\Program Files (x86)\Python38-32\python.exe") do (
    if not defined PY if exist "%%~C" set "PY=%%~C"
)
if not defined PY (
    where py >nul 2>nul
    if not errorlevel 1 (
        for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
    )
)
if not defined PY (
    where python >nul 2>nul
    if not errorlevel 1 (
        for /f "delims=" %%p in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%p"
    )
)

if not defined PY (
    echo [X] 没找到 Python 3。
    echo.
    echo     请先装 Python 3.8（和本工具验证过的环境一致）：
    echo     https://www.python.org/downloads/release/python-3810/
    echo     安装时务必勾选：Add Python 3.8 to PATH、tcl/tk and IDLE
    echo.
    goto :end
)

echo [1/4] Python：
"%PY%" -V
echo       路径：%PY%
echo.

rem ---------------- 2. 检查 tkinter ----------------
echo [2/4] 检查图形库 tkinter（不通过 pip 安装，随 Python 打包）
"%PY%" -c "import tkinter" >nul 2>nul
if errorlevel 1 (
    echo       [!] 这个 Python 缺少 tkinter，界面无法启动。
    echo           重装 Python 时勾上 "tcl/tk and IDLE" 即可；Microsoft Store 版通常没有。
) else (
    echo       [OK] tkinter 可用
)
echo.

rem ---------------- 3. 检查 pip ----------------
echo [3/4] 检查 pip
"%PY%" -m pip --version >nul 2>nul
if errorlevel 1 (
    echo       pip 缺失，尝试用 ensurepip 修好...
    "%PY%" -m ensurepip --upgrade
    "%PY%" -m pip --version >nul 2>nul
    if errorlevel 1 (
        echo       [X] pip 修不好，请重装 Python（勾选 pip）。
        goto :end
    )
)
for /f "delims=" %%v in ('"%PY%" -m pip --version') do echo       %%v
echo.

rem ---------------- 4. 安装 Pillow ----------------
echo [4/4] 安装 Pillow
"%PY%" -m pip install --upgrade "Pillow"
if errorlevel 1 (
    echo.
    echo       官方源失败，改用清华镜像重试...
    "%PY%" -m pip install --upgrade -i https://pypi.tuna.tsinghua.edu.cn/simple "Pillow"
    if errorlevel 1 (
        echo.
        echo       [X] 仍然失败。常见原因：网络被墙 / 需要代理 / Python 太老。
        echo           手动试： "%PY%" -m pip install Pillow -i https://mirrors.aliyun.com/pypi/simple/
        goto :end
    )
)
echo.

rem ---------------- 收尾自检 ----------------
echo ---------------- 安装结果 ----------------
"%PY%" -c "import PIL; from PIL import Image, ImageTk; print('       [OK] Pillow', PIL.__version__, '  ', PIL.__file__)"
if errorlevel 1 (
    echo       [X] Pillow 装了但导入失败，把上面的报错发我
    goto :end
)

set "ADB=C:\AdbSDK\adb.exe"
if exist "%ADB%" (
    echo       [OK] adb: %ADB%
) else (
    where adb >nul 2>nul
    if errorlevel 1 (
        echo       [!] 没找到 adb，程序里「设置」可以手动指定 adb.exe 路径
    ) else (
        for /f "delims=" %%a in ('where adb') do echo       [OK] adb: %%a
    )
)

echo.
echo ==================================================
echo    完成。双击 运行.bat 开界面；点 诊断.bat 先自检。
echo ==================================================

:end
echo.
pause
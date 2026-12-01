@echo off
setlocal
cd /d "%~dp0"

rem 改注册表开按键数据、装驱动都要管理员，这里先自我提权
net session >nul 2>&1
if errorlevel 1 (
    echo 正在请求管理员权限（开启蓝牙按键数据需要）...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

title 遥控搭子 · 新电脑准备

echo ============================================
echo   遥控搭子 · 一次性环境准备
echo ============================================
echo.

rem ---------- 1. 找 Python ----------
rem 优先 3.11~3.13：winrt / sounddevice 这些包在太新的版本上可能还没有轮子。
set "PYEXE="
for %%V in (3.13 3.12 3.11) do (
    if not defined PYEXE for /f "delims=" %%I in ('py -%%V -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%I"
)
if not defined PYEXE for /f "delims=" %%I in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%I"
if not defined PYEXE for /f "delims=" %%I in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PYEXE=%%I"

if not defined PYEXE (
    echo [缺] 这台电脑没装 Python。
    echo.
    echo      装 Python 3.12（安装第一步务必勾选 "Add python.exe to PATH"），
    echo      装完重新运行本文件。
    echo.
    start "" "https://www.python.org/downloads/release/python-3129/"
    pause
    exit /b 1
)
echo [有] Python：%PYEXE%
"%PYEXE%" -c "import sys;print('      版本 ' + sys.version.split()[0])"
echo.

rem ---------- 2. 建独立环境，不污染系统 Python ----------
set "VENV=%CD%\.venv"
if exist "%VENV%\Scripts\python.exe" (
    echo [有] 已有独立环境 .venv
) else (
    echo 正在创建独立环境 .venv ...
    "%PYEXE%" -m venv "%VENV%"
    if errorlevel 1 (
        echo [注意] 创建失败，改用系统 Python 直接装依赖
        set "VENV="
    )
)
if defined VENV set "PYEXE=%VENV%\Scripts\python.exe"
echo.

rem ---------- 3. 装依赖 ----------
echo 正在安装依赖（第一次要下载几十 MB，耐心等）...
"%PYEXE%" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 (
    echo.
    echo [注意] 有依赖没装上。可以手动重试：
    echo        "%PYEXE%" -m pip install -r requirements.txt
)
echo.

rem ---------- 4. 开按键数据（改注册表，已提权）----------
echo 正在开启蓝牙按键数据...
"%PYEXE%" etw_setup.py
echo.

rem ---------- 5. 自检 ----------
"%PYEXE%" setup_check.py

echo.
echo 准备完成后：右键 run_lite.bat - 以管理员身份运行
pause

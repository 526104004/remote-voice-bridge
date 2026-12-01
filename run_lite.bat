@echo off
cd /d "%~dp0"

net session >nul 2>&1
if errorlevel 1 (
    echo �����������ԱȨ�ޣ�ץң����������Ҫ��...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

rem ��̨�����Ͽ���װ�źü��� Python��ֻ��һ��װ��������
rem ��������ԣ��õ�һ���� import �ɹ��ģ������ǡ��ҵ����á���
set "PYEXE="
set "FALLBACK="

if exist ".venv\Scripts\python.exe" call :try_python "%CD%\.venv\Scripts\python.exe"

if not defined PYEXE for /f "delims=" %%I in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do call :try_python "%%I"
if not defined PYEXE for /f "delims=" %%I in ('python -c "import sys;print(sys.executable)" 2^>nul') do call :try_python "%%I"

rem �ϻ����ϵĹ̶�·����������
if not defined PYEXE if exist "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" call :try_python "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"

if not defined PYEXE goto :no_deps

if not exist "button_map.json" echo �״����У�ʹ��Ĭ�ϰ���ӳ��...

echo ʹ�� Python��%PYEXE%
"%PYEXE%" "%~dp0main.py"

if errorlevel 1 (
    echo.
    echo ����ʧ�ܣ�������ı�����Ϣ��
    pause
)
exit /b

:try_python
rem �������˲�����ã�����ļ��������������û�Ҫװʲô
"%~1" -c "import sounddevice, numpy, comtypes, winrt.windows.devices.bluetooth" >nul 2>&1
if errorlevel 1 (
    if not defined FALLBACK set "FALLBACK=%~1"
    exit /b
)
set "PYEXE=%~1"
exit /b

:no_deps
echo.
if defined FALLBACK (
    echo �ҵ� Python��%FALLBACK%
    echo ����ûװ���������������� setup_lite.bat ��һ�λ���׼����
) else (
    echo ��̨����û�ҵ� Python��
    echo �������� setup_lite.bat�������������ôװ��
)
echo.
pause
exit /b 1

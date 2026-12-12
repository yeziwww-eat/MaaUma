@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 65001 >nul
rem 以脚本目录为工作目录，以便从任意目录调用。
cd /d "%~dp0" || exit /b 1
rem 本机可设置 MAA_CONSOLE_PYTHON_DIR（不带引号的绝对目录），否则按 PATH 查找。
if not defined MAA_CONSOLE_PYTHON_DIR goto python_from_path
if not "%MAA_CONSOLE_PYTHON_DIR:~1,2%"==":\" if not "%MAA_CONSOLE_PYTHON_DIR:~0,2%"=="\\" goto no_python
set "_MAA_PYTHON=%MAA_CONSOLE_PYTHON_DIR%\python.exe"
goto check_python

:python_from_path
if not defined PATH goto no_python
set "_MAA_SEARCH_PATH=%PATH:"=%"
for %%I in (python.exe) do set "_MAA_PYTHON=%%~$_MAA_SEARCH_PATH:I"

:check_python
if not defined _MAA_PYTHON goto no_python
if not exist "%_MAA_PYTHON%" goto no_python
"%_MAA_PYTHON%" -I -S -c "import sys; raise SystemExit(sys.version_info[:2] != (3, 15))" || goto no_python

set "PYTHONPATH=%~dp0py_libs;%~dp0MaaUma\assets\agent"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
echo 启动 MaaUma 控制台…
"%_MAA_PYTHON%" "%~dp0tools\webui\launcher.py" --device-config "%~dp0device.local.json"
set "_MAA_RC=%errorlevel%"
if not "%_MAA_RC%"=="0" pause
exit /b %_MAA_RC%

:no_python
echo 找不到可用的 Python 3.15。请检查 MAA_CONSOLE_PYTHON_DIR 或 PATH。 1>&2
pause
exit /b 1

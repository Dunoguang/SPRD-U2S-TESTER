@echo off
setlocal
set "PYTHON=%~dp0runtime\python"
if not "%~1"=="" goto cli
start "" "%PYTHON%\pythonw.exe" -B "%~dp0main.py"
exit /b %errorlevel%

:cli
"%PYTHON%\python.exe" -B "%~dp0main.py" %*
exit /b %errorlevel%

@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
py -3.12 -c "import sys" >nul 2>&1
if errorlevel 1 goto try_python
py -3.12 start_dramaforge.py %*
goto result
:try_python
python -c "import sys; sys.exit(sys.version_info[:2] != (3,12))" >nul 2>&1
if errorlevel 1 goto prerequisites
python start_dramaforge.py %*
:result
if not errorlevel 1 exit /b 0
pause
exit /b 1
:prerequisites
echo Install Python 3.12 from https://www.python.org/downloads/ with python on PATH.
echo Also install Node.js 22 or later from https://nodejs.org/ then reopen this launcher.
pause
exit /b 1

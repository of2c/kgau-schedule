@echo off
setlocal
cd /d "%~dp0"

set "PY=%USERPROFILE%\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if exist "%PY%" goto run

set "PY="
where py >nul 2>nul && set "PY=py"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto nopython

"%PY%" -c "import lxml" >nul 2>nul
if errorlevel 1 goto nolxml
goto run

:nopython
echo.
echo [!] Python 3.10+ not found. Install it from https://www.python.org/downloads/
echo.
pause
exit /b 1

:nolxml
echo.
echo [!] Python found, but the lxml library is missing. Run this once:
echo     "%PY%" -m pip install lxml
echo.
pause
exit /b 1

:run
echo Starting schedule server...
"%PY%" app.py %*
pause

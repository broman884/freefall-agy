@echo off
setlocal
set "FREEFALL_PY=C:\Program Files\Freefall\brain\python\python.exe"
if not exist "%FREEFALL_PY%" (
    echo Freefall bundled Python not found at "%FREEFALL_PY%".
    echo Please install Freefall-windows-x64.msi first.
    exit /b 1
)
"%FREEFALL_PY%" -I -B "%~dp0run_launcher.py" %*

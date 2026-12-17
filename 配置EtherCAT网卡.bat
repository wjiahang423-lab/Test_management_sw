@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
"%CD%\runtime\python.exe" -B "%CD%\tools\configure_ethercat_windows.py" %*
set "CONFIG_EXIT_CODE=%ERRORLEVEL%"
echo.
pause
popd
exit /b %CONFIG_EXIT_CODE%

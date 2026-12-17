@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "QT5_DIR=%CD%\runtime\packages\PyQt5\Qt5"
set "PATH=%QT5_DIR%\bin;%CD%\runtime;%PATH%"
set "QT_PLUGIN_PATH=%QT5_DIR%\plugins"
set "QT_QPA_PLATFORM_PLUGIN_PATH=%QT5_DIR%\plugins\platforms"
set "QTWEBENGINEPROCESS_PATH=%QT5_DIR%\bin\QtWebEngineProcess.exe"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONFAULTHANDLER=1"
echo 正在启动 EOL 测试软件，请稍候...
"%CD%\runtime\python.exe" -B "%CD%\main.py"
set "EOL_EXIT_CODE=%ERRORLEVEL%"
if "%EOL_EXIT_CODE%"=="0" goto :end
echo.
echo ==== 程序异常退出，退出码 %EOL_EXIT_CODE% ====
echo 请把本窗口内容以及 data\logs 下最新的 system_*.log / crash_*.txt 发给开发人员。
echo.
powershell -NoProfile -Command "$f = Get-ChildItem 'data\logs\system_*.log' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1; if ($f) { Write-Host ('---- ' + $f.Name + ' 最后 40 行 ----'); Get-Content -Encoding UTF8 -Tail 40 $f.FullName }"
pause
:end
popd
exit /b %EOL_EXIT_CODE%

@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
".venv-gpu\Scripts\python.exe" -B -X utf8 -u -m autostory.sami_loop --adaptive --from-home
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
popd
exit /b %RC%

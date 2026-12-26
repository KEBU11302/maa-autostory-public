@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
echo 银凇止境连刷。请保持游戏首页或银凇入口，双击“停止银凇连刷”可停止。
".venv-gpu\Scripts\python.exe" -B -X utf8 -u -m autostory.sami_loop --from-home
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
popd
exit /b %RC%

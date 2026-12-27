@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
echo 请先进入对应主题的常规行动「开始探索」页面。不会接管已保存的探索。
echo 1. 傀影    2. 水月    3. 萨卡兹    4. 界园    Q. 退出
choice /C 1234Q /N /M "选择主题 "
set "PICK=%ERRORLEVEL%"
set "THEME="
if "%PICK%"=="1" set "THEME=Phantom"
if "%PICK%"=="2" set "THEME=Mizuki"
if "%PICK%"=="3" set "THEME=Sarkaz"
if "%PICK%"=="4" set "THEME=JieGarden"
if not defined THEME goto end
choice /C 15Q /N /M "保留当前难度，1 单局，5 最多五局，Q 退出 "
set "PICK=%ERRORLEVEL%"
set "RUNS="
if "%PICK%"=="1" set "RUNS=1"
if "%PICK%"=="2" set "RUNS=5"
if not defined RUNS goto end
".venv-gpu\Scripts\python.exe" -B -X utf8 -u -m autostory.rogue_loop --run --theme %THEME% --runs %RUNS%
set "RC=%ERRORLEVEL%"
pause
popd
exit /b %RC%
:end
popd
exit /b 0

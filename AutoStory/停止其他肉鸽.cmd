@echo off
setlocal
if not exist "%~dp0runtime" exit /b 1
> "%~dp0runtime\rogue_standard.stop" echo stop
exit /b %ERRORLEVEL%

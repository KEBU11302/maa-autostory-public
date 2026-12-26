@echo off
setlocal
if not exist "%~dp0runtime\blackflow" exit /b 1
> "%~dp0runtime\blackflow\STOP" echo stop
exit /b %errorlevel%

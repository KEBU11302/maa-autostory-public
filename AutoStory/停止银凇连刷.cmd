@echo off
setlocal
if not exist "%~dp0runtime\sami" exit /b 1
> "%~dp0runtime\sami\stop-current" echo stop
exit /b %errorlevel%

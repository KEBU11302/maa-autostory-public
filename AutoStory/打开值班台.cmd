@echo off
cd /d "%~dp0"
if exist ".venv-gpu\Scripts\python.exe" (
  ".venv-gpu\Scripts\python.exe" -X utf8 -m autostory.ops page
) else (
  python -X utf8 -m autostory.ops page
)
start "" "%~dp0runtime\ops\index.html"

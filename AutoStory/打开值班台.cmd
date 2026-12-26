@echo off
cd /d "%~dp0"
if exist ".venv-gpu\Scripts\pythonw.exe" (
  start "" ".venv-gpu\Scripts\pythonw.exe" -X utf8 -m autostory.ops_view --open
) else (
  start "" pythonw.exe -X utf8 -m autostory.ops_view --open
)

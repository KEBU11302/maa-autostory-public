@echo off
pushd "%~dp0"
start "" ".venv-gpu\Scripts\pythonw.exe" -X utf8 -m autostory.blackflow_view --open
popd

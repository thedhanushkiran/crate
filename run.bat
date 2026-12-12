@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run python setup.py first.& exit /b 1
)
".venv\Scripts\python.exe" "server.py"

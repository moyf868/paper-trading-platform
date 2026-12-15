@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run the Python 3.12 setup from docs/15-implementation.md first.
  exit /b 1
)
".venv\Scripts\python.exe" -m paper.cli live-local --port 8000

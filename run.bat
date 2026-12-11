@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Set up .venv first. See README.md for Windows installation instructions.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" app.py
if errorlevel 1 (
  echo Check dependencies using README.md.
  pause
  exit /b 1
)

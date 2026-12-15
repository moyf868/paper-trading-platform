@echo off
cd /d "%~dp0"
node "%~dp0demo\server.cjs"
if errorlevel 1 pause

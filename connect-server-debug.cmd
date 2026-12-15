@echo off
cd /d "%~dp0"
echo Connecting maintenance SSH tunnel. Public portals work without this window.
echo Student: https://43.246.198.211/student
echo Teacher: https://43.246.198.211/teacher
echo Connection log: data\server-debug-tunnel.log
".venv\Scripts\python.exe" qa\deployment\keep_debug_tunnel.py

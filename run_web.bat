@echo off
REM Starts the Zscaler digest web app at http://127.0.0.1:8765
cd /d "%~dp0"
python web.py %*

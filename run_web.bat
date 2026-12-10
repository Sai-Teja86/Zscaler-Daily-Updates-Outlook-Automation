@echo off
REM Starts the Zscaler digest web app on the network: http://<this-pc-ip>:8443
cd /d "%~dp0"
python web.py %*

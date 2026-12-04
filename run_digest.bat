@echo off
REM Runs the Zscaler daily digest. Used by Windows Task Scheduler.
cd /d "%~dp0"
python zscaler_digest.py %*
exit /b %ERRORLEVEL%

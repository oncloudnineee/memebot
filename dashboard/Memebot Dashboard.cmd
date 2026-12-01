@echo off
rem Fetches fresh numbers from the memebot server and opens the dashboard in your browser.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0memebot-dashboard.ps1"
if errorlevel 1 pause

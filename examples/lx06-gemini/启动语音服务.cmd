@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -File "%~dp0run_gemini.ps1" -Mode serve
if errorlevel 1 pause

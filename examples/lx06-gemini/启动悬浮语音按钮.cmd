@echo off
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -NonInteractive -File "%~dp0install_widget_autostart.ps1" -StartOnly
if errorlevel 1 pause

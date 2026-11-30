@echo off
cd /d "%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" pythonw "%~dp0taskbar_speed_monitor.pyw" --restart
) else (
    start "" python "%~dp0taskbar_speed_monitor.pyw" --restart
)

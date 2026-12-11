@echo off
chcp 65001 >nul
cd /d "%~dp0root"
title Cuu Video 12s tu SSD Stage (MuseAI)
echo.
if exist "%~dp0venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" cuu_video_ssd_stage.py %*
) else if exist "%~dp0root\venv\Scripts\python.exe" (
    "%~dp0root\venv\Scripts\python.exe" cuu_video_ssd_stage.py %*
) else (
    python cuu_video_ssd_stage.py %*
)
echo.
pause

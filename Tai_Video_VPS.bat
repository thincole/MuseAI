@echo off
chcp 65001 >nul
title Dong Bo Video 12s tu VPS (muse.aptm.io.vn) ve May Tinh
cd /d "%~dp0root"
python vps_video_sync.py %*
pause

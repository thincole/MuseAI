@echo off
chcp 65001 > nul
title Cai Dat API Vong 2 (PH_V2) len May Master (db.aptm.io.vn)
cd /d "%~dp0"

where node >nul 2>nul
if %errorlevel% neq 0 (
    echo [LOI] Khong tim thay Node.js trong PATH!
    pause
    exit /b 1
)

echo ====================================================================
echo   CAI DAT API VONG 2 (PH_V2) CHO SERVER DB MASTER (:3000)
echo ====================================================================
echo.
node "%~dp0patch_master_v2.js" %*
echo.
pause

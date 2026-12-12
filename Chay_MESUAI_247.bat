@echo off
title MuseAI 24/7 Watchdog Launcher

:: Tu xin quyen Administrator 1 lan (de chay OpenVPN DCO + Auto-Heal)
net session >nul 2>&1
if errorlevel 1 if /i not "%~1"=="--elevated" goto :do_elevate
goto :after_elevate

:do_elevate
echo [*] Dang xin quyen Administrator cho MuseAI 24/7 Watchdog...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '--elevated' -Verb RunAs"
exit /b 0

:after_elevate
if exist "%~dp0root\desktop_app.py" (
    cd /d "%~dp0root"
) else if exist "%~dp0desktop_app.py" (
    cd /d "%~dp0"
)

set "PY_EXE="
set "PY_ARGS="
where python >nul 2>nul
if not errorlevel 1 (
    set "PY_EXE=python"
    goto :py_found
)
for %%V in (312 313 311 310) do (
    if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" (
        set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
        goto :py_found
    )
)
if exist "C:\Python312\python.exe" (
    set "PY_EXE=C:\Python312\python.exe"
    goto :py_found
)
echo [LOI] Khong tim thay Python 3.10+ tren may!
pause
exit /b 1

:py_found
if not exist "logs" mkdir "logs"
echo ====================================================================
echo   MuseAI Video Studio Pro - Che Do 24/7 Watchdog (Tu Mo Lai Khi Crash)
echo   - Thoat bang nut "Thoat han" -> dung sach, khong tu mo lai.
echo   - Crash / sap bat ngo (exit != 0) -> tu ghi auto_start va mo lai sau 5s.
echo ====================================================================

:loop
echo [%date% %time%] [*] Khoi dong desktop_app.py... >> logs\watchdog_247.log
echo [%date% %time%] [*] Dang chay MuseAI Studio...
"%PY_EXE%" %PY_ARGS% desktop_app.py
set "EC=%errorlevel%"

if "%EC%"=="0" (
    echo [%date% %time%] [OK] MuseAI da dong chu dong (exit=0). Ket thuc Watchdog. >> logs\watchdog_247.log
    echo [*] MuseAI da dong chu dong. Thoat Watchdog.
    exit /b 0
)

echo [%date% %time%] [!] MuseAI thoat bat ngo (exit=%EC%) -> tu arm auto_start va mo lai sau 5s... >> logs\watchdog_247.log
echo [!] MuseAI thoat bat ngo (ma loi %EC%) - tu khoi dong lai va chay tiep sau 5 giay...
"%PY_EXE%" %PY_ARGS% -c "import json, os, time; os.makedirs('data', exist_ok=True); open('data/remote_autostart.json','w',encoding='utf-8').write(json.dumps({'id':'wd247','action':'start_batch','params':{'auto_load':True,'skip_check_clips':True},'created_at':time.time(),'expires_at':time.time()+300}))"
timeout /t 5 /nobreak >nul
goto :loop

@echo off
title MuseAI Video Studio Pro

:: Tu xin quyen Administrator 1 lan (de cai OpenVPN va mo card mang ao DCO)
net session >nul 2>&1
if errorlevel 1 if /i not "%~1"=="--elevated" goto :do_elevate
goto :after_elevate

:do_elevate
echo [*] Dang xin quyen Administrator de chay MuseAI + OpenVPN...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '--elevated' -Verb RunAs"
exit /b 0

:after_elevate
if exist "%~dp0root\desktop_app.py" (
    cd /d "%~dp0root"
) else if exist "%~dp0desktop_app.py" (
    cd /d "%~dp0"
)

echo ====================================================================
echo         MuseAI Video Studio Pro - Video Generator AI
echo                  Desktop Windows Edition
echo ====================================================================
echo.

:: Tim Python 3
set "PY_EXE="
set "PY_ARGS="

where python >nul 2>nul
if not errorlevel 1 (
    set "PY_EXE=python"
    goto :py_found
)

if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
    set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    goto :py_found
)
if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
    set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    goto :py_found
)
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    goto :py_found
)
if exist "C:\Python312\python.exe" (
    set "PY_EXE=C:\Python312\python.exe"
    goto :py_found
)

where py >nul 2>nul
if not errorlevel 1 (
    set "PY_EXE=py"
    set "PY_ARGS=-3"
    goto :py_found
)

echo [LOI] Khong tim thay Python tren he thong!
echo Vui long cai dat Python 3.10 tro len va tich vao "Add Python to PATH".
echo Nhan phim bat ky de thoat...
pause > nul
exit /b 1

:py_found
call :ensure_webview2
call :ensure_openvpn

echo [*] Trinh thuc thi Python: %PY_EXE% %PY_ARGS%
echo [*] Thu muc hoat dong: %CD%
echo [*] Dang khoi dong ung dung Desktop...
echo.

if /i "%~1"=="--check-only" exit /b 0
if /i "%~2"=="--check-only" exit /b 0

if not exist "desktop_app.py" (
    echo [LOI] Khong tim thay file desktop_app.py tai thu muc: %CD%
    pause
    exit /b 1
)

"%PY_EXE%" %PY_ARGS% desktop_app.py

if %errorlevel% neq 0 (
    echo.
    echo [THONG BAO] Ung dung da dung lai voi ma loi %errorlevel%.
    pause
)
exit /b %errorlevel%

:has_webview2
reg query "HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2>nul | findstr /R /C:"REG_SZ.*[1-9][0-9]*\." >nul 2>&1
if not errorlevel 1 exit /b 0
reg query "HKLM\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2>nul | findstr /R /C:"REG_SZ.*[1-9][0-9]*\." >nul 2>&1
if not errorlevel 1 exit /b 0
reg query "HKCU\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2>nul | findstr /R /C:"REG_SZ.*[1-9][0-9]*\." >nul 2>&1
if not errorlevel 1 exit /b 0
exit /b 1

:ensure_webview2
call :has_webview2
if not errorlevel 1 exit /b 0
echo [!] Chua co Microsoft Edge WebView2 Runtime - dang tu dong tai va cai dat...
set "WV2_SETUP=%TEMP%\MicrosoftEdgeWebview2Setup.exe"
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile '%WV2_SETUP%' } catch { Write-Host $_.Exception.Message; exit 1 }"
if exist "%WV2_SETUP%" (
    echo [*] Dang cai dat Microsoft Edge WebView2 Runtime ^(vui long cho 20-60 giay^)...
    start "" /wait "%WV2_SETUP%" /silent /install
    del /q "%WV2_SETUP%" >nul 2>nul
)
call :has_webview2
if not errorlevel 1 exit /b 0
where winget >nul 2>nul
if not errorlevel 1 (
    winget install --id Microsoft.EdgeWebView2Runtime -e --silent --accept-package-agreements --accept-source-agreements
)
exit /b 0

:ensure_openvpn
if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" exit /b 0
if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" exit /b 0
where openvpn >nul 2>nul
if not errorlevel 1 exit /b 0

where winget >nul 2>nul
if not errorlevel 1 (
    echo [*] Chua thay OpenVPN - dang tu dong cai dat qua winget...
    winget install --id OpenVPNTechnologies.OpenVPN -e --silent --accept-package-agreements --accept-source-agreements
)

if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" exit /b 0
if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" exit /b 0

echo [*] Dang tai bo cai OpenVPN MSI chinh chu...
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri 'https://swupdate.openvpn.org/community/releases/OpenVPN-2.7.9-I002-amd64.msi' -OutFile '%TEMP%\OpenVPN-2.7.9-amd64.msi'"
if not exist "%TEMP%\OpenVPN-2.7.9-amd64.msi" exit /b 0
echo [*] Dang cai dat OpenVPN MSI...
msiexec /i "%TEMP%\OpenVPN-2.7.9-amd64.msi" /qn /norestart
del /q "%TEMP%\OpenVPN-2.7.9-amd64.msi" >nul 2>nul
exit /b 0

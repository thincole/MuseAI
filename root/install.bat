@echo off
chcp 65001 > nul
title MuseAI Video Studio Pro - Cai Dat Moi Truong
cd /d "%~dp0"

echo ====================================================================
echo         MuseAI Video Studio Pro - Cai Dat Moi Truong Tu Dong
echo            (Ho tro che do Khong Chrome - Noise Gateway)
echo ====================================================================
echo.

set "PY_VER=3.12.10"
set "PY_URL=https://www.python.org/ftp/python/%PY_VER%/python-%PY_VER%-amd64.exe"
set "PY_SETUP=%TEMP%\python-%PY_VER%-amd64.exe"
set "PY_CMD="

call :find_python
if not "%PY_CMD%"=="" goto :has_python

echo [!] Chua co Python tren may nay (hoac chi co loi tat gia cua Windows Store).
echo [*] Dang tu dong cai dat Python %PY_VER% (ban 64-bit, cai cho nguoi dung hien tai, tu them vao PATH)...
echo.

REM --- Cach 1: tai bo cai tu python.org va cai im lang ---
echo [*] Dang tai bo cai Python tu python.org ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri '%PY_URL%' -OutFile '%PY_SETUP%' } catch { Write-Host $_.Exception.Message; exit 1 }"
if exist "%PY_SETUP%" (
    echo [*] Dang cai dat Python, vui long cho 1-3 phut ...
    "%PY_SETUP%" /quiet InstallAllUsers=0 PrependPath=1 Include_pip=1 Include_launcher=1 Include_test=0 Include_doc=0 Shortcuts=0
    del /q "%PY_SETUP%" > nul 2>nul
)
call :find_python
if not "%PY_CMD%"=="" goto :python_ready

REM --- Cach 2: dung winget neu cach 1 that bai ---
where winget >nul 2>nul
if not errorlevel 1 (
    echo [*] Thu cai Python bang winget ...
    winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
    call :find_python
    if not "%PY_CMD%"=="" goto :python_ready
)

echo ====================================================================
echo [LOI] Khong tu cai duoc Python.
echo.
echo Vui long cai thu cong:
echo   1. Tai Python 3.12 (64-bit): https://www.python.org/downloads/
echo   2. Khi cai, TICH vao o: [v] Add python.exe to PATH
echo   3. Windows Settings - Apps - Advanced app settings - App execution aliases:
echo      tat 2 dong python.exe va python3.exe (App Installer)
echo   4. Chay lai file install.bat nay
echo ====================================================================
echo.
pause
exit /b 1

:python_ready
echo [V] Da cai xong Python.
echo.

:has_python
echo [*] Su dung trinh thuc thi Python: %PY_CMD%
"%PY_CMD%" --version
echo.

if /i "%~1"=="--check" exit /b 0
if /i "%~1"=="--verify-only" goto :verify_env

echo [*] [1/6] Dang nang cap Pip, Setuptools va Wheel...
"%PY_CMD%" -m pip install --upgrade pip setuptools wheel --no-warn-script-location
if errorlevel 1 goto :pip_fail
echo.

echo [*] [2/6] Dang cai dat thu vien nen + Zero-Chrome Noise (FastAPI, Uvicorn, PyWebView, PyQt6, DrissionPage, curl_cffi, noiseprotocol, protobuf, muse-cli)...
"%PY_CMD%" -m pip install --upgrade -r requirements.txt --no-warn-script-location
if errorlevel 1 (
    echo.
    echo [!] Cai thu vien that bai lan 1, thu lai lan 2 ...
    "%PY_CMD%" -m pip install --upgrade -r requirements.txt --no-warn-script-location
    if errorlevel 1 goto :pip_fail
)
echo.

echo [*] [3/6] Dang kiem tra goi Zero-Chrome Noise Gateway...
"%PY_CMD%" -c "import curl_cffi, noise, google.protobuf, muse_cli.gateway" >nul 2>nul
if errorlevel 1 (
    echo [!] Chua nap du goi Noise -> dang cai bo sung rieng...
    "%PY_CMD%" -m pip install --upgrade "curl_cffi>=0.17.0" "cryptography>=42.0.0" "noiseprotocol>=0.3.1" "protobuf>=7.36.2" "muse-cli @ https://github.com/nikships/muse-cli/archive/65a8e24.zip" --no-warn-script-location
    if errorlevel 1 goto :pip_fail
)

echo.
echo [*] [4/6] Dang kiem tra Microsoft Edge WebView2 Runtime (giao dien Desktop)...
call :ensure_webview2

echo.
echo [*] [5/6] Dang kiem tra FFmpeg / FFprobe (de ghep Outro 12s / noi clip 16s)...
call :ensure_ffmpeg

echo.
echo [*] [6/6] Dang kiem tra OpenVPN (Multi-Tunnel co lap)...
call :ensure_openvpn

echo.
echo [*] Dang khoi tao cac thu muc du lieu...
if not exist "data" mkdir "data"
if not exist "data\media" mkdir "data\media"
if not exist "data\downloads" mkdir "data\downloads"
if not exist "data\vpn" mkdir "data\vpn"
if not exist "..\OpenVPN" mkdir "..\OpenVPN"

if not exist ".env" (
    if exist ".env.example" (
        echo [*] Dang tao file .env tu mau .env.example...
        copy ".env.example" ".env" > nul
    )
)

:verify_env
echo.
echo [*] Dang kiem tra tong the moi truong MuseAI...
"%PY_CMD%" -c "import fastapi, uvicorn, psutil, PIL, psycopg2, curl_cffi, noise, google.protobuf, muse_cli.gateway, noise_backend; print(f'  [OK] Python libs + Noise Gateway san sang (curl_cffi={curl_cffi.__version__}, protobuf={google.protobuf.__version__}, routes={len(muse_cli.gateway.ROUTES)})')"
if errorlevel 1 goto :pip_fail

call :has_webview2
if not errorlevel 1 (
    echo   [OK] Microsoft Edge WebView2 Runtime da san sang
) else (
    echo   [!] Chua thay Edge WebView2 Runtime ^(tai thu cong: https://go.microsoft.com/fwlink/p/?LinkId=2124703^)
)
"%PY_CMD%" -c "import winreg; k=winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full'); r,_=winreg.QueryValueEx(k,'Release'); exit(0 if int(r)>=394802 else 1)" >nul 2>nul
if errorlevel 1 (
    echo   [!] .NET Framework duoi 4.6.2 ^(can cai .NET Framework 4.8 de WebView2 hoat dong^)
)

where ffmpeg >nul 2>nul
if not errorlevel 1 (
    echo   [OK] FFmpeg / FFprobe da san sang
) else if exist "C:\ffmpeg\bin\ffmpeg.exe" (
    echo   [OK] FFmpeg / FFprobe da san sang ^(C:\ffmpeg\bin^)
) else (
    echo   [!] Chua thay FFmpeg trong PATH ^(co the mo lai CMD/app hoac cai thu cong^)
)

if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" (
    echo   [OK] OpenVPN da san sang ^(Program Files^)
) else if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" (
    echo   [OK] OpenVPN da san sang ^(Program Files x86^)
) else (
    where openvpn >nul 2>nul
    if not errorlevel 1 (
        echo   [OK] OpenVPN da san sang ^(PATH^)
    ) else (
        echo   [!] Chua thay OpenVPN ^(neu dung Proxy tay hoac HMA toan may thi khong can^)
    )
)

if /i "%~1"=="--verify-only" exit /b 0

echo.
echo ====================================================================
echo  [V] CAI DAT MOI TRUONG THANH CONG!
echo.
echo  Ban co the bat dau su dung:
echo    - Chay ung dung Desktop : Chay file "Chay_MESUAI.bat"
echo    - Chay May Chu Hub      : Chay file "Chay_Server_May_Chu.bat"
echo    - Thu hoach Cookie      : Chay file "Lay Cookie1.bat"
echo    - Cap nhat phien ban    : Chay file "update.bat"
echo ====================================================================
echo.
pause
exit /b 0

:pip_fail
echo.
echo ====================================================================
echo [LOI] Cai dat thu vien KHONG thanh cong (xem thong bao do o tren).
echo   - Kiem tra ket noi Internet roi chay lai install.bat
echo   - Neu MuseAI dang mo, hay TAT han MuseAI roi chay lai install.bat
echo   - Neu van loi, chup man hinh nay gui cho nguoi ho tro
echo ====================================================================
echo.
pause
exit /b 1

REM ====================================================================
REM  Tim Python THAT: chay thu "--version", bo qua loi tat gia cua Windows Store
REM ====================================================================
:find_python
set "PY_CMD="
call :try_py "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
call :try_py "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
call :try_py "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
call :try_py "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
call :try_py "C:\Python312\python.exe"
call :try_py "C:\Program Files\Python312\python.exe"
call :try_py "python"
exit /b 0

:try_py
if not "%PY_CMD%"=="" exit /b 0
"%~1" --version >nul 2>nul
if not errorlevel 1 set "PY_CMD=%~1"
exit /b 0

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
if not errorlevel 1 (
    echo   [OK] Da co Microsoft Edge WebView2 Runtime.
    exit /b 0
)
echo [!] Chua co Microsoft Edge WebView2 Runtime - dang tu dong tai va cai dat...
set "WV2_SETUP=%TEMP%\MicrosoftEdgeWebview2Setup.exe"
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://go.microsoft.com/fwlink/p/?LinkId=2124703' -OutFile '%WV2_SETUP%' } catch { Write-Host $_.Exception.Message; exit 1 }"
if exist "%WV2_SETUP%" (
    echo [*] Dang cai dat Microsoft Edge WebView2 Runtime ^(vui long cho 20-60 giay^)...
    start "" /wait "%WV2_SETUP%" /silent /install
    del /q "%WV2_SETUP%" >nul 2>nul
)
call :has_webview2
if not errorlevel 1 (
    echo   [V] Da cai xong Microsoft Edge WebView2 Runtime.
    exit /b 0
)
where winget >nul 2>nul
if not errorlevel 1 (
    echo [*] Thu cai Edge WebView2 Runtime bang winget...
    winget install --id Microsoft.EdgeWebView2Runtime -e --silent --accept-package-agreements --accept-source-agreements
)
call :has_webview2
if not errorlevel 1 (
    echo   [V] Da cai xong Microsoft Edge WebView2 Runtime ^(winget^).
    exit /b 0
)
echo [!] Khong tu cai duoc WebView2. Neu giao dien bi loi mau, tai thu cong: https://go.microsoft.com/fwlink/p/?LinkId=2124703
exit /b 0

:ensure_ffmpeg
where ffmpeg >nul 2>nul
if not errorlevel 1 exit /b 0
if exist "C:\ffmpeg\bin\ffmpeg.exe" exit /b 0
where winget >nul 2>nul
if not errorlevel 1 (
    echo [*] Chua thay FFmpeg - dang cai qua winget ^(Gyan.FFmpeg^)...
    winget install --id Gyan.FFmpeg -e --silent --accept-package-agreements --accept-source-agreements
)
where ffmpeg >nul 2>nul
if not errorlevel 1 exit /b 0
echo [*] Dang tai FFmpeg essentials zip tu gyan.dev vao C:\ffmpeg ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; try { $z=Join-Path $env:TEMP 'ffmpeg.zip'; Invoke-WebRequest -UseBasicParsing -Uri 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile $z; $tmp=Join-Path $env:TEMP 'ffmpeg_ext'; Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue; Expand-Archive -Path $z -DestinationPath $tmp -Force; $bin=Get-ChildItem -Path $tmp -Recurse -Filter 'ffmpeg.exe' | Select-Object -First 1 -ExpandProperty DirectoryName; if ($bin) { New-Item -ItemType Directory -Force -Path 'C:\ffmpeg\bin' | Out-Null; Copy-Item (Join-Path $bin '*.exe') 'C:\ffmpeg\bin\' -Force; $up=[Environment]::GetEnvironmentVariable('Path','User'); if ($up -notlike '*C:\ffmpeg\bin*') { [Environment]::SetEnvironmentVariable('Path', ($up.TrimEnd(';') + ';C:\ffmpeg\bin'), 'User') } }; Remove-Item -Force $z -ErrorAction SilentlyContinue; Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue } catch { Write-Host $_.Exception.Message }"
exit /b 0

:ensure_openvpn
if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" exit /b 0
if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" exit /b 0
where openvpn >nul 2>nul
if not errorlevel 1 exit /b 0
where winget >nul 2>nul
if not errorlevel 1 (
    winget install --id OpenVPNTechnologies.OpenVPN -e --silent --accept-package-agreements --accept-source-agreements
)
if exist "C:\Program Files\OpenVPN\bin\openvpn.exe" exit /b 0
if exist "C:\Program Files (x86)\OpenVPN\bin\openvpn.exe" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -Uri 'https://swupdate.openvpn.org/community/releases/OpenVPN-2.7.9-I002-amd64.msi' -OutFile '%TEMP%\OpenVPN-2.7.9-amd64.msi'"
if not exist "%TEMP%\OpenVPN-2.7.9-amd64.msi" exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process msiexec.exe -ArgumentList '/i','%TEMP%\OpenVPN-2.7.9-amd64.msi','/qn','/norestart' -Verb RunAs -Wait"
del /q "%TEMP%\OpenVPN-2.7.9-amd64.msi" >nul 2>nul
exit /b 0

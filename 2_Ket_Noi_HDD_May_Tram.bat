@echo off
title Ket Noi 2 O HDD 4TB May Chu - May Tram MuseAI
setlocal

:: ===================== CAU HINH =====================
set "SERVER_IP=192.168.1.115"
set "SHARE_USER=muse_smb"
set "SHARE_PASS=MuseLan_2026"
set "SHARE_1=4TB-01"
set "SHARE_2=4TB-02"
:: ====================================================

:: Tu dong xin quyen Administrator (cung ngu canh Admin voi Chay_MESUAI.bat)
net session >nul 2>&1
if errorlevel 1 if /i not "%~1"=="--elevated" (
    echo [*] Dang xin quyen Administrator...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '--elevated' -Verb RunAs"
    exit /b 0
)

echo ====================================================================
echo       KET NOI 2 O HDD 4TB QUA LAN - MAY TRAM MUSEAI
echo ====================================================================
echo [*] May chu: %SERVER_IP%
echo [*] Share  : \\%SERVER_IP%\%SHARE_1%  va  \\%SERVER_IP%\%SHARE_2%
echo.

set "_BAT_SELF=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$raw = [IO.File]::ReadAllText($env:_BAT_SELF); $m = '::###PS_START###'; & ([ScriptBlock]::Create($raw.Substring($raw.LastIndexOf($m) + $m.Length)))"
set "RC=%errorlevel%"

echo.
if "%RC%"=="0" (
    echo [OK] San sang! Dan duong dan \\%SERVER_IP%\... o tren vao o Thu muc xuat trong MuseAI.
    echo      ^(Khuyen nghi: May 1 ghi D:\... , May 2 ghi \\%SERVER_IP%\%SHARE_2%\... de tranh tranh dau tu HDD.^)
) else (
    echo [LOI] Ket noi chua thanh cong ^(ma %RC%^). Kiem tra thong bao mau do phia tren.
)
echo.
pause
endlocal
exit /b %RC%

::###PS_START###
$ErrorActionPreference = 'Continue'

$ip     = $env:SERVER_IP
$user   = $env:SHARE_USER
$pass   = $env:SHARE_PASS
$shares = @($env:SHARE_1, $env:SHARE_2)

Write-Host "[1/5] Kiem tra cong SMB 445 toi $ip..." -ForegroundColor Cyan
$tcpOk = $false
try {
    $client = New-Object System.Net.Sockets.TcpClient
    $ar = $client.BeginConnect($ip, 445, $null, $null)
    if ($ar.AsyncWaitHandle.WaitOne(3000, $false) -and $client.Connected) {
        $client.EndConnect($ar)
        $tcpOk = $true
    }
    $client.Close()
} catch {}

if (-not $tcpOk) {
    Write-Host "  [LOI] Khong ket noi duoc ${ip}:445!" -ForegroundColor Red
    Write-Host "        Kiem tra: 1) Da chay 1_Mo_Share_HDD_May_Chu.bat tren may chu chua?" -ForegroundColor Yellow
    Write-Host "                  2) Hai may co cung mang LAN (day mang) chua?" -ForegroundColor Yellow
    exit 1
}
Write-Host "  -> TCP 445 OK." -ForegroundColor Green

Write-Host "[2/5] Xoa phien SMB cu va luu credential co dinh (cmdkey)..." -ForegroundColor Cyan
& net use "\\$ip\IPC$" /delete /y 2>$null | Out-Null
foreach ($sh in $shares) {
    & net use "\\$ip\$sh" /delete /y 2>$null | Out-Null
}
& cmdkey "/delete:$ip" 2>$null | Out-Null
& cmdkey "/add:$ip" "/user:$user" "/pass:$pass" | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "  [LOI] Khong luu duoc thong tin dang nhap vao Credential Manager." -ForegroundColor Red
    exit 2
}
Write-Host "  -> Da luu credential cho $ip." -ForegroundColor Green

Write-Host "[3/5] Toi uu SMB client LAN + mo EnableLinkedConnections cho app Admin..." -ForegroundColor Cyan
Set-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name 'EnableLinkedConnections' -Type DWord -Value 1
try {
    Set-SmbClientConfiguration -RequireSecuritySignature $false -Confirm:$false -ErrorAction Stop
} catch {}

Write-Host "[4/5] Mo ket noi toi 2 share HDD..." -ForegroundColor Cyan
foreach ($sh in $shares) {
    $unc = "\\$ip\$sh"
    & net use $unc "/user:$user" $pass /persistent:yes | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "  [CANH BAO] net use $unc tra ve ma $LASTEXITCODE" -ForegroundColor Yellow
    } else {
        Write-Host "  -> Da ket noi: $unc" -ForegroundColor Green
    }
}

Write-Host "[5/5] Test ghi/xoa file that qua UNC va liet ke thu muc thi truong..." -ForegroundColor Cyan
$allOk = $true
foreach ($sh in $shares) {
    $unc = "\\$ip\$sh"
    $tmp = Join-Path $unc "_muse_lan_test_$PID.tmp"
    try {
        [System.IO.File]::WriteAllText($tmp, 'ok')
        Remove-Item -LiteralPath $tmp -Force
        Write-Host "  [OK] Doc/Ghi/Xoa thanh cong: $unc" -ForegroundColor Green
        $dirs = Get-ChildItem -LiteralPath $unc -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -notmatch '^\$|System Volume Information|RECYCLE' } |
            Select-Object -ExpandProperty Name
        foreach ($d in $dirs) {
            Write-Host "       -> $unc\$d" -ForegroundColor White
        }
    } catch {
        $allOk = $false
        Write-Host "  [LOI] Khong ghi duoc vao ${unc}: $($_.Exception.Message)" -ForegroundColor Red
    }
}

if (-not $allOk) { exit 3 }
exit 0

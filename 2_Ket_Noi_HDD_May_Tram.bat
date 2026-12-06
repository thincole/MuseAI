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

function Invoke-ExeTimeout {
    param(
        [string]$FileName,
        [string]$Arguments,
        [int]$TimeoutMs = 10000
    )
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FileName
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $p = New-Object System.Diagnostics.Process
    $p.StartInfo = $psi
    [void]$p.Start()
    $p.StandardInput.Close()
    $outTask = $p.StandardOutput.ReadToEndAsync()
    $errTask = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutMs)) {
        try { $p.Kill() } catch {}
        return @{ Code = -1; TimedOut = $true; Out = ''; Err = 'TIMEOUT' }
    }
    return @{ Code = $p.ExitCode; TimedOut = $false; Out = $outTask.Result.Trim(); Err = $errTask.Result.Trim() }
}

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
[void](Invoke-ExeTimeout 'net.exe' "use `"\\$ip\IPC$`" /delete /y" 5000)
foreach ($sh in $shares) {
    [void](Invoke-ExeTimeout 'net.exe' "use `"\\$ip\$sh`" /delete /y" 5000)
}
[void](Invoke-ExeTimeout 'cmdkey.exe' "/delete:$ip" 5000)
$ck = Invoke-ExeTimeout 'cmdkey.exe' "/add:$ip /user:$user /pass:$pass" 5000
if ($ck.Code -ne 0) {
    Write-Host "  [LOI] Khong luu duoc credential: $($ck.Err) $($ck.Out)" -ForegroundColor Red
    exit 2
}
Write-Host "  -> Da luu credential cho $ip." -ForegroundColor Green

Write-Host "[3/5] Toi uu SMB client LAN + mo EnableLinkedConnections cho app Admin..." -ForegroundColor Cyan
Set-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System' -Name 'EnableLinkedConnections' -Type DWord -Value 1
try {
    Set-SmbClientConfiguration -RequireSecuritySignature $false -Confirm:$false -ErrorAction Stop
} catch {}

Write-Host "[4/5] Mo ket noi toi 2 share HDD (timeout 10s, tu reset SMB client neu treo)..." -ForegroundColor Cyan
$needReset = $false
foreach ($sh in $shares) {
    $unc = "\\$ip\$sh"
    $r = Invoke-ExeTimeout 'net.exe' "use `"$unc`" `"$pass`" /user:`"$user`" /persistent:yes" 10000
    if ($r.TimedOut -or $r.Err -match '1219') {
        $needReset = $true
        Write-Host "  [TREO/1219] Phien SMB cu dang ket tren Windows ($($r.Err)) -> dang reset LanmanWorkstation..." -ForegroundColor Yellow
        break
    } elseif ($r.Code -ne 0) {
        Write-Host "  [CANH BAO] $unc -> ma $($r.Code): $($r.Err) $($r.Out)" -ForegroundColor Yellow
    } else {
        Write-Host "  -> Da ket noi: $unc" -ForegroundColor Green
    }
}

if ($needReset) {
    try {
        Restart-Service -Name LanmanWorkstation -Force -ErrorAction Stop
        Start-Sleep -Seconds 2
        Write-Host "  -> Da reset dich vu SMB client (LanmanWorkstation)." -ForegroundColor Cyan
    } catch {
        Write-Host "  [CANH BAO] Khong reset duoc LanmanWorkstation: $($_.Exception.Message)" -ForegroundColor Yellow
    }
    foreach ($sh in $shares) {
        $unc = "\\$ip\$sh"
        $r2 = Invoke-ExeTimeout 'net.exe' "use `"$unc`" `"$pass`" /user:`"$user`" /persistent:yes" 10000
        if ($r2.Code -ne 0) {
            Write-Host "  [LOI] $unc -> ma $($r2.Code): $($r2.Err) $($r2.Out)" -ForegroundColor Red
        } else {
            Write-Host "  -> Da ket noi sau reset: $unc" -ForegroundColor Green
        }
    }
}

Write-Host "[5/5] Test ghi/xoa file 4MB qua LAN va liet ke thu muc thi truong..." -ForegroundColor Cyan
$allOk = $true
$buf = New-Object byte[] (4 * 1024 * 1024)
foreach ($sh in $shares) {
    $unc = "\\$ip\$sh"
    $tmp = Join-Path $unc "_muse_lan_test_$PID.tmp"
    try {
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        [System.IO.File]::WriteAllBytes($tmp, $buf)
        $sw.Stop()
        Remove-Item -LiteralPath $tmp -Force
        $mbs = [math]::Round(4.0 / [math]::Max(0.001, $sw.Elapsed.TotalSeconds), 1)
        Write-Host "  [OK] Ghi 4MB thanh cong: $unc (~$mbs MB/s)" -ForegroundColor Green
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

@echo off
title Mo Share 2 O HDD 4TB - May Chu MuseAI
setlocal

:: ===================== CAU HINH =====================
set "SHARE_USER=muse_smb"
set "SHARE_PASS=MuseLan_2026"
set "DRIVE_1=D:\"
set "SHARE_1=4TB-01"
set "DRIVE_2=G:\"
set "SHARE_2=4TB-02"
set "LAN_ADAPTER=Ethernet"
:: ====================================================

:: Tu dong xin quyen Administrator
net session >nul 2>&1
if errorlevel 1 if /i not "%~1"=="--elevated" (
    echo [*] Dang xin quyen Administrator...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '--elevated' -Verb RunAs"
    exit /b 0
)

echo ====================================================================
echo       MO SHARE SMB3 CHO 2 O HDD 4TB - MAY CHU MUSEAI
echo ====================================================================
echo.

set "_BAT_SELF=%~f0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$raw = [IO.File]::ReadAllText($env:_BAT_SELF); $m = '::###PS_START###'; & ([ScriptBlock]::Create($raw.Substring($raw.LastIndexOf($m) + $m.Length)))"
set "RC=%errorlevel%"

echo.
if "%RC%"=="0" (
    echo [OK] May chu da san sang. Copy file 2_Ket_Noi_HDD_May_Tram.bat sang May 2 va chay 1 lan.
) else (
    echo [LOI] Co loi xay ra ^(ma %RC%^). Kiem tra thong bao phia tren.
)
echo.
pause
endlocal
exit /b %RC%

::###PS_START###
$ErrorActionPreference = 'Stop'

$user    = $env:SHARE_USER
$pass    = $env:SHARE_PASS
$adapter = $env:LAN_ADAPTER
$shares  = @(
    @{ Name = $env:SHARE_1; Path = $env:DRIVE_1 },
    @{ Name = $env:SHARE_2; Path = $env:DRIVE_2 }
)

Write-Host '[1/6] Kiem tra dich vu SMB Server (LanmanServer)...' -ForegroundColor Cyan
Set-Service -Name LanmanServer -StartupType Automatic
if ((Get-Service LanmanServer).Status -ne 'Running') {
    Start-Service LanmanServer
}

Write-Host '[2/6] Chuyen mang LAN sang Private va mo Firewall SMB-In...' -ForegroundColor Cyan
$profiles = @(Get-NetConnectionProfile -InterfaceAlias $adapter -ErrorAction SilentlyContinue)
if ($profiles.Count -eq 0) {
    $profiles = @(Get-NetConnectionProfile | Where-Object {
        $_.InterfaceAlias -notmatch 'Loopback|vEthernet|Tailscale|OpenVPN|Wintun|WireGuard'
    })
}
foreach ($p in $profiles) {
    Set-NetConnectionProfile -InterfaceIndex $p.InterfaceIndex -NetworkCategory Private
    Write-Host "  -> Private: $($p.InterfaceAlias)"
}
Set-NetFirewallRule -Name 'FPS-SMB-In-TCP' -Profile Private -Enabled True

Write-Host '[3/6] Tao / cap nhat tai khoan SMB rieng...' -ForegroundColor Cyan
$secPass = ConvertTo-SecureString $pass -AsPlainText -Force
$existingUser = Get-LocalUser -Name $user -ErrorAction SilentlyContinue
if (-not $existingUser) {
    New-LocalUser -Name $user -Password $secPass -PasswordNeverExpires -UserMayNotChangePassword -Description 'MuseAI LAN SMB' | Out-Null
    Write-Host "  -> Da tao user: $user"
} else {
    Set-LocalUser -Name $user -Password $secPass -PasswordNeverExpires $true
    Enable-LocalUser -Name $user
    Write-Host "  -> Da cap nhat mat khau user: $user"
}

Write-Host '[4/6] Cap quyen NTFS goc o dia va tao SMB Share...' -ForegroundColor Cyan
foreach ($s in $shares) {
    if (-not (Test-Path -LiteralPath $s.Path)) {
        Write-Host "  [BO QUA] Khong tim thay $($s.Path)" -ForegroundColor Yellow
        continue
    }
    $acl = Get-Acl -LiteralPath $s.Path
    $hasWrite = $acl.Access | Where-Object {
        $_.AccessControlType -eq 'Allow' -and
        ($_.IdentityReference.Value -match '(Authenticated Users|Everyone)$' -or $_.IdentityReference.Value -like "*\$user") -and
        ($_.FileSystemRights -band [Security.AccessControl.FileSystemRights]::Modify) -ne 0
    }
    if (-not $hasWrite) {
        & icacls $s.Path /grant "${user}:(OI)(CI)M" | Out-Null
    }

    $ex = Get-SmbShare -Name $s.Name -ErrorAction SilentlyContinue
    if ($ex -and ($ex.Path.TrimEnd('\') -ne $s.Path.TrimEnd('\'))) {
        Remove-SmbShare -Name $s.Name -Force
        $ex = $null
    }
    if (-not $ex) {
        New-SmbShare -Name $s.Name -Path $s.Path -FullAccess $user, 'Administrators' | Out-Null
    } else {
        Grant-SmbShareAccess -Name $s.Name -AccountName $user -AccessRight Full -Force | Out-Null
    }
    Write-Host "  -> Share OK: $($s.Name) => $($s.Path)" -ForegroundColor Green
}

Write-Host '[5/6] Tat che do ngu HDD va loai tru Windows Defender...' -ForegroundColor Cyan
& powercfg /change disk-timeout-ac 0 | Out-Null
foreach ($s in $shares) {
    if (Test-Path -LiteralPath $s.Path) {
        try { Add-MpPreference -ExclusionPath $s.Path -ErrorAction Stop } catch {}
    }
}
try {
    Set-SmbServerConfiguration -RequireSecuritySignature $false -EncryptData $false -Force -ErrorAction Stop
} catch {}

Write-Host '[6/6] Hoan tat! Duong dan LAN cho May 2:' -ForegroundColor Green
$ips = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.InterfaceAlias -notmatch 'Loopback|vEthernet|Tailscale|OpenVPN|Wintun|WireGuard' -and
    $_.IPAddress -notlike '169.254.*'
})
foreach ($ip in $ips) {
    Write-Host "  IP May Chu ($($ip.InterfaceAlias)): $($ip.IPAddress)" -ForegroundColor Yellow
    foreach ($s in $shares) {
        if (-not (Test-Path -LiteralPath $s.Path)) { continue }
        $unc = "\\$($ip.IPAddress)\$($s.Name)"
        Write-Host "    $unc" -ForegroundColor White
        $dirs = Get-ChildItem -LiteralPath $s.Path -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -notmatch '^\$|System Volume Information|RECYCLE' } |
            Select-Object -ExpandProperty Name
        foreach ($d in $dirs) {
            Write-Host "      -> $unc\$d" -ForegroundColor Gray
        }
    }
}
exit 0

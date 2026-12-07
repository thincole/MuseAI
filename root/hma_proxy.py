"""Cầu nối HTTP Proxy cục bộ (127.0.0.1:18888) gắn riêng vào card mạng ảo VPN (OpenVPN / WireGuard chuẩn) trên Windows.

Cơ chế:
  1. Phát hiện card mạng ảo VPN chuẩn (OpenVPN DCO/Wintun/TAP, WireGuard Tunnel) — ưu tiên trước app HMA Desktop
     vì app HMA Desktop gắn tường lửa nhân WFP 'IPv4 Block Out' chặn card mạng gốc Ethernet/Tailscale.
  2. Hỗ trợ khởi chạy trực tiếp OpenVPN (.ovpn) ở chế độ cô lập hoàn toàn (--pull-filter ignore redirect-gateway /
     dhcp-option DNS / block-outside-dns + --route 0.0.0.0 0.0.0.0 vpn_gateway 4000) hoặc chuẩn hoá & khởi chạy
     WireGuard (.conf) với AllowedIPs = 0.0.0.0/1, 128.0.0.0/1 (tắt WFP kill-switch mặc định của WireGuard Windows).
  3. Cô lập route của card VPN (InterfaceMetric=5000, RouteMetric=4000, gỡ cặp 0.0.0.0/1 + 128.0.0.0/1) để toàn bộ
     Windows (Tailscale, Shopee DB :3000, PhoneSign, LAN, trình duyệt thường) luôn đi thẳng mạng gốc VN.
  4. Mở HTTP/HTTPS CONNECT proxy trên 127.0.0.1:<port>, ép mọi socket outbound đi qua ĐÚNG card ảo VPN bằng
     Winsock IP_UNICAST_IF (IPPROTO_IP=0, opt=31, htonl(ifIndex)) + bind((vpn_local_ip, 0)).
  5. Watchdog nền tự phát hiện khi VPN đổi IP hoặc bơm lại route mặc định -> tự cập nhật IP/ifIndex và giữ cô lập route.

Chạy làm tiến trình con của MuseAI (nhận 1 dòng JSON từ stdin, in "PORT <n>" ra stdout, tự thoát khi stdin đóng)
hoặc chạy độc lập: `python hma_proxy.py --port 18888`.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

BUF = 65536
HANDSHAKE_TIMEOUT = 20.0
CONNECT_TIMEOUT = 20.0
DEFAULT_HMA_PORT = 18888
# Winsock2 ws2ipdef.h: IP_UNICAST_IF = 31 (nhận 4-byte ifIndex ở thứ tự big-endian / htonl)
WIN_IP_UNICAST_IF = 31

_HMA_DESKTOP_RE = re.compile(r"\b(hma|hidemyass|privax|avast\s*vpn)\b|hma[!_-]", re.I)
_STANDARD_VPN_RE = re.compile(r"(openvpn|ovpn[-_ ]?dco|tap-windows|wintun|wireguard\s*tunnel)", re.I)
_NON_VPN_EXCLUDE_RE = re.compile(
    r"tailscale|zerotier|vmware|virtualbox|hyper-v|vethernet|wsl|loopback|"
    r"radmin|hamachi|cloudflare|warp|cisco|fortinet|sangfor|softether|bluetooth|teredo|isatap|npcap",
    re.I,
)
# Giữ alias cũ để tương thích ngược
_HMA_PRIMARY_RE = _HMA_DESKTOP_RE
_VPN_FALLBACK_RE = _STANDARD_VPN_RE
_NON_HMA_EXCLUDE_RE = _NON_VPN_EXCLUDE_RE

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_OPENVPN_SEARCH_PATHS = (
    r"C:\Program Files\OpenVPN\bin\openvpn.exe",
    r"C:\Program Files (x86)\OpenVPN\bin\openvpn.exe",
)
_WIREGUARD_SEARCH_PATHS = (
    r"C:\Program Files\WireGuard\wireguard.exe",
    r"C:\Program Files (x86)\WireGuard\wireguard.exe",
)


def find_openvpn_exe() -> str | None:
    """Tìm đường dẫn openvpn.exe chính chủ trên Windows."""
    for p in _OPENVPN_SEARCH_PATHS:
        if os.path.isfile(p):
            return p
    found = shutil.which("openvpn")
    return found if found and os.path.isfile(found) else None


def find_tapctl_exe(openvpn_exe: str | None = None) -> str | None:
    """Tìm đường dẫn tapctl.exe (đi kèm bộ cài OpenVPN 2.6+/2.7+) để tự tạo thêm card ovpn-dco cho Multi-Tunnel."""
    candidates: list[str] = []
    if openvpn_exe:
        candidates.append(os.path.join(os.path.dirname(openvpn_exe), "tapctl.exe"))
    candidates.extend([
        r"C:\Program Files\OpenVPN\bin\tapctl.exe",
        r"C:\Program Files (x86)\OpenVPN\bin\tapctl.exe",
    ])
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    found = shutil.which("tapctl")
    return found if found and os.path.isfile(found) else None


def list_ovpn_dco_adapters(openvpn_exe: str | None = None) -> list[str]:
    """Liệt kê tên tất cả card mạng ảo OpenVPN Data Channel Offload (ovpn-dco) hiện có trên máy qua tapctl.exe."""
    tapctl = find_tapctl_exe(openvpn_exe)
    if not tapctl or os.name != "nt":
        return []
    flags = 0x08000000
    try:
        r = subprocess.run(
            [tapctl, "list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=flags,
        )
    except Exception:
        return []
    names: list[str] = []
    for line in (r.stdout or "").splitlines():
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) >= 3 and parts[2].lower() == "ovpn-dco":
            if parts[1] not in names:
                names.append(parts[1])
    return names


def ensure_ovpn_dco_adapters(needed: int, openvpn_exe: str | None = None) -> list[str]:
    """Đảm bảo Windows có đủ tối thiểu `needed` card ovpn-dco độc lập (tự gọi `tapctl create --hwid ovpn-dco` nếu thiếu).
    Mỗi tunnel OpenVPN sẽ gắn cố định vào 1 card riêng qua `--dev-node`, loại bỏ hoàn toàn xung đột CreateFile failed."""
    want = max(1, int(needed or 1))
    names = list_ovpn_dco_adapters(openvpn_exe)
    if len(names) >= want:
        return names[:want]
    tapctl = find_tapctl_exe(openvpn_exe)
    if not tapctl or os.name != "nt" or not is_admin():
        return names
    flags = 0x08000000
    for _ in range(want - len(names)):
        try:
            r = subprocess.run(
                [tapctl, "create", "--hwid", "ovpn-dco"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=flags,
            )
            if r.returncode == 0:
                for line in (r.stdout or "").splitlines():
                    parts = [p.strip() for p in line.split("\t") if p.strip()]
                    if len(parts) >= 2 and parts[1] not in names:
                        names.append(parts[1])
        except Exception:
            break
    # Đọc lại danh sách chuẩn sau khi tạo
    refreshed = list_ovpn_dco_adapters(openvpn_exe)
    if refreshed:
        return refreshed[:want]
    return names[:want]


def find_wireguard_exe() -> str | None:
    """Tìm đường dẫn wireguard.exe chính chủ trên Windows."""
    for p in _WIREGUARD_SEARCH_PATHS:
        if os.path.isfile(p):
            return p
    found = shutil.which("wireguard")
    return found if found and os.path.isfile(found) else None


_OVPN_STRIP_DIRECTIVES = {
    "redirect-gateway",
    "redirect-private",
    "block-outside-dns",
    "register-dns",
    "route-metric",
    "daemon",
    "log",
    "log-append",
    "status",
}
_OVPN_INLINE_OPEN_RE = re.compile(r"^\s*<([a-z0-9_-]+)>\s*$", re.I)
_OVPN_INLINE_CLOSE_RE = re.compile(r"^\s*</([a-z0-9_-]+)>\s*$", re.I)


def sanitize_ovpn_config(raw_text: str, strip_auth_user_pass: bool = False) -> tuple[str, dict]:
    """Làm sạch file .ovpn để chạy ở chế độ cô lập (không chiếm default route / DNS của Windows).

    Giữ nguyên toàn bộ khối <ca>, <cert>, <key>, <tls-auth>, <tls-crypt>...; chỉ chú thích lại các dòng
    redirect-gateway, block-outside-dns, dhcp-option DNS, route 0.0.0.0/128.0.0.0, daemon/log.
    """
    if not raw_text or not raw_text.strip():
        raise ValueError("File .ovpn trống")

    out_lines: list[str] = []
    stripped: list[str] = []
    remotes: list[str] = []
    needs_auth = False
    has_inline_auth = False
    in_block: str | None = None

    for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if in_block is not None:
            out_lines.append(raw_line)
            m_close = _OVPN_INLINE_CLOSE_RE.match(raw_line)
            if m_close and m_close.group(1).lower() == in_block:
                in_block = None
            continue

        m_open = _OVPN_INLINE_OPEN_RE.match(raw_line)
        if m_open:
            tag = m_open.group(1).lower()
            in_block = tag
            if tag == "auth-user-pass":
                has_inline_auth = True
            out_lines.append(raw_line)
            continue

        s = raw_line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            out_lines.append(raw_line)
            continue

        parts = s.split()
        cmd = parts[0].lower()

        if cmd == "remote" and len(parts) >= 2:
            remotes.append(" ".join(parts[1:3]))
            out_lines.append(raw_line)
            continue

        if cmd == "auth-user-pass":
            needs_auth = True
            if strip_auth_user_pass:
                stripped.append(s)
                out_lines.append(f"# [museai-isolated] {raw_line}")
            else:
                out_lines.append(raw_line)
            continue

        if cmd in _OVPN_STRIP_DIRECTIVES:
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        # ProtonVPN Windows .ovpn thường ghi `setenv opt block-outside-dns`
        if cmd == "setenv" and "block-outside-dns" in s.lower():
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        # Tránh lỗi crash trên Windows nếu tải nhầm file .ovpn Linux có dòng up/down /etc/openvpn/...
        if cmd in ("up", "down", "route-up") and len(parts) >= 2 and parts[1].startswith("/"):
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        if cmd == "dhcp-option" and len(parts) >= 2 and parts[1].upper() in ("DNS", "DNS6", "DOMAIN", "DOMAIN-SEARCH"):
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        if cmd == "route" and len(parts) >= 2 and parts[1] in ("0.0.0.0", "128.0.0.0"):
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        if cmd == "route-ipv6":
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            continue

        # ProtonVPN đặt `tun-mtu 1500` + `mssfix 0` (tắt MSS clamping) khiến đường truyền PPPoE VN (MTU 1492)
        # bị PMTU blackhole (SSL UNEXPECTED_EOF / TLS handshake timeout / tụt còn 0.15 Mbps) -> ép 1360 an toàn.
        if cmd == "tun-mtu" and len(parts) >= 2:
            try:
                if int(parts[1]) > 1360:
                    stripped.append(s)
                    out_lines.append(f"# [museai-isolated] {raw_line}")
                    out_lines.append("tun-mtu 1360")
                    continue
            except ValueError:
                pass

        if cmd == "mssfix" and len(parts) >= 2 and parts[1] == "0":
            stripped.append(s)
            out_lines.append(f"# [museai-isolated] {raw_line}")
            out_lines.append("mssfix 1320")
            continue

        out_lines.append(raw_line)

    if not remotes:
        raise ValueError("File .ovpn không hợp lệ (không tìm thấy dòng 'remote <server> <port>')")

    # Tránh cổng UDP 80 (hay bị nhà mạng VN bóp/ngắt luồng WebSocket dài gây kẹt 600s) nếu file còn nhiều cổng khác
    non80_remotes = [r for r in remotes if not (len(r.split()) >= 2 and r.split()[1] == "80")]
    if non80_remotes and len(non80_remotes) < len(remotes):
        filtered_lines: list[str] = []
        in_blk: str | None = None
        for ln in out_lines:
            if in_blk is not None:
                filtered_lines.append(ln)
                mc = _OVPN_INLINE_CLOSE_RE.match(ln)
                if mc and mc.group(1).lower() == in_blk:
                    in_blk = None
                continue
            mo = _OVPN_INLINE_OPEN_RE.match(ln)
            if mo:
                in_blk = mo.group(1).lower()
                filtered_lines.append(ln)
                continue
            sp = ln.strip().split()
            if len(sp) >= 3 and sp[0].lower() == "remote" and sp[2] == "80":
                stripped.append(ln.strip())
                filtered_lines.append(f"# [museai-isolated] {ln}")
                continue
            filtered_lines.append(ln)
        out_lines = filtered_lines
        remotes = non80_remotes

    return "\n".join(out_lines) + "\n", {
        "remotes": remotes,
        "needs_auth": needs_auth and not has_inline_auth,
        "has_inline_auth": has_inline_auth,
        "stripped": stripped,
    }


def build_openvpn_command(
    openvpn_exe: str,
    config_path: str,
    log_path: str,
    auth_path: str | None = None,
    dev_node: str = "",
) -> list[str]:
    """Tạo lệnh chạy openvpn.exe ở chế độ cô lập hoàn toàn:
    không bao giờ đẩy redirect-gateway / DNS lên Windows, chỉ gắn 0.0.0.0/0 metric 4000 trên card ảo OpenVPN."""
    cmd = [
        openvpn_exe,
        "--config", config_path,
        "--pull-filter", "ignore", "redirect-gateway",
        "--pull-filter", "ignore", "redirect-private",
        "--pull-filter", "ignore", "dhcp-option DNS",
        "--pull-filter", "ignore", "dhcp-option DNS6",
        "--pull-filter", "ignore", "block-outside-dns",
        "--pull-filter", "ignore", "setenv opt block-outside-dns",
        "--pull-filter", "ignore", "ifconfig-ipv6",
        "--pull-filter", "ignore", "route-ipv6",
        "--pull-filter", "ignore", "route 0.0.0.0",
        "--pull-filter", "ignore", "route 128.0.0.0",
        "--pull-filter", "ignore", "tun-mtu",
        "--tun-mtu", "1360",
        "--mssfix", "1320",
        "--route", "0.0.0.0", "0.0.0.0", "vpn_gateway", "4000",
        "--route-delay", "0",
        "--verb", "3",
        "--log", log_path,
    ]
    if dev_node:
        cmd.extend(["--dev-node", str(dev_node)])
    if auth_path:
        cmd.extend(["--auth-user-pass", auth_path])
    return cmd


def sanitize_wireguard_conf(raw_text: str) -> tuple[str, dict]:
    """Chuẩn hoá file WireGuard (.conf) để KHÔNG kích hoạt tường lửa WFP Kill-Switch của WireGuard Windows.

    Quan trọng trên Windows:
      - Nếu [Peer] có `AllowedIPs = 0.0.0.0/0`, WireGuard Windows TỰ ĐỘNG cài WFP 'Block untunneled traffic'
        chặn sạch Ethernet và Tailscale (y hệt HMA!).
      - Đổi thành `AllowedIPs = 0.0.0.0/1, 128.0.0.0/1` (bỏ `0.0.0.0/0` và `::/0`) sẽ tắt WFP Kill-Switch,
        sau đó `isolate_hma_routes()` gỡ 2 route /1 và gắn `0.0.0.0/0 metric 4000` để chỉ MuseAI đi qua WireGuard.
      - Bỏ `DNS = ...` để giữ DNS gốc và Tailscale MagicDNS của máy.
    """
    if not raw_text or not raw_text.strip():
        raise ValueError("File WireGuard .conf trống")

    section = ""
    has_priv = False
    has_addr = False
    has_pub = False
    has_endpoint = False
    endpoint_val = ""
    address_val = ""
    rewrote_allowed = False
    stripped_dns = False
    out_lines: list[str] = []

    for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        s = raw_line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            out_lines.append(raw_line)
            continue
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip().lower()
            out_lines.append(raw_line)
            continue
        if "=" not in raw_line:
            out_lines.append(raw_line)
            continue

        key_raw, val_raw = raw_line.split("=", 1)
        key = key_raw.strip().lower()
        val = val_raw.strip()

        if section == "interface":
            if key == "privatekey" and val:
                has_priv = True
            elif key == "address" and val:
                # Giữ IPv4, bỏ địa chỉ IPv6 để tránh kéo lưu lượng IPv6 toàn máy
                v4_items = [x.strip() for x in val.split(",") if x.strip() and ":" not in x]
                if v4_items:
                    has_addr = True
                    address_val = ", ".join(v4_items)
                    out_lines.append(f"Address = {address_val}")
                    continue
                has_addr = True
                address_val = val
            elif key == "dns":
                stripped_dns = True
                out_lines.append(f"# [museai-isolated] {raw_line}")
                continue
        elif section == "peer":
            if key == "publickey" and val:
                has_pub = True
            elif key == "endpoint" and val:
                has_endpoint = True
                endpoint_val = val
            elif key == "allowedips":
                tokens = [t.strip() for t in val.split(",") if t.strip()]
                new_tokens: list[str] = []
                for tok in tokens:
                    if tok == "0.0.0.0/0":
                        rewrote_allowed = True
                        for split_cidr in ("0.0.0.0/1", "128.0.0.0/1"):
                            if split_cidr not in new_tokens:
                                new_tokens.append(split_cidr)
                    elif ":" in tok:
                        # Bỏ ::/0 và IPv6 để tránh WFP kill-switch IPv6
                        rewrote_allowed = True
                        continue
                    else:
                        if tok not in new_tokens:
                            new_tokens.append(tok)
                if not new_tokens:
                    new_tokens = ["0.0.0.0/1", "128.0.0.0/1"]
                    rewrote_allowed = True
                out_lines.append(f"AllowedIPs = {', '.join(new_tokens)}")
                continue

        out_lines.append(raw_line)

    if not (has_priv and has_addr and has_pub and has_endpoint):
        raise ValueError(
            "File WireGuard .conf chưa đủ trường bắt buộc ([Interface]: PrivateKey, Address; [Peer]: PublicKey, Endpoint)"
        )

    return "\n".join(out_lines) + "\n", {
        "endpoint": endpoint_val,
        "address": address_val,
        "rewrote_allowed_ips": rewrote_allowed,
        "stripped_dns": stripped_dns,
    }


def is_admin() -> bool:
    if os.name != "nt":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _run_ps(script: str, timeout: float = 15.0) -> tuple[int, str, str]:
    if os.name != "nt":
        return 1, "", "Chỉ hỗ trợ Windows"
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_CREATE_NO_WINDOW,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _run_ps_elevated(script: str, timeout: float = 35.0) -> tuple[bool, str]:
    """Chạy đoạn PowerShell cần quyền Admin: trực tiếp nếu đã Admin, ngược lại gọi UAC (RunAs)."""
    if os.name != "nt":
        return False, "Chỉ hỗ trợ Windows"
    if is_admin():
        rc, out, err = _run_ps(script, timeout=timeout)
        return rc == 0, (err or out).strip()

    tf_ps1 = None
    tf_out = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".ps1", encoding="utf-8", delete=False) as f:
            tf_ps1 = f.name
            tf_out = tf_ps1 + ".err.txt"
            wrapped = (
                "$ErrorActionPreference = 'Stop'\n"
                "try {\n"
                + script
                + "\n} catch {\n"
                f"  $_ | Out-File -FilePath '{tf_out}' -Encoding utf8\n"
                "  exit 1\n"
                "}\n"
            )
            f.write(wrapped)
        launcher = (
            f"$p = Start-Process powershell.exe -Verb RunAs -Wait -PassThru -WindowStyle Hidden "
            f"-ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File','{tf_ps1}'); "
            f"exit $p.ExitCode"
        )
        rc, out, err = _run_ps(launcher, timeout=timeout)
        detail = ""
        if tf_out and os.path.isfile(tf_out):
            try:
                detail = open(tf_out, "r", encoding="utf-8", errors="replace").read().strip()
            except Exception:  # noqa: BLE001
                pass
        if rc == 0:
            return True, detail
        return False, detail or (err or out).strip() or f"UAC/PowerShell thất bại (mã {rc})"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    finally:
        for p in (tf_ps1, tf_out):
            if p and os.path.isfile(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def list_ipv4_adapters() -> list[dict]:
    """Đọc toàn bộ card mạng IPv4 đang Up kèm InterfaceMetric và các route mặc định (/0, /1)."""
    if os.name != "nt":
        return []
    ps = r"""
$ErrorActionPreference = 'SilentlyContinue'
$adapters = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' }
$ips = Get-NetIPAddress -AddressFamily IPv4
$ifaces = Get-NetIPInterface -AddressFamily IPv4
$routes = Get-NetRoute -AddressFamily IPv4 | Where-Object {
    $_.DestinationPrefix -in @('0.0.0.0/0', '0.0.0.0/1', '128.0.0.0/1')
}
$out = @()
foreach ($a in $adapters) {
    $idx = [int]$a.ifIndex
    $ipObj = $ips | Where-Object { $_.InterfaceIndex -eq $idx -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' } | Select-Object -First 1
    $ifObj = $ifaces | Where-Object { $_.InterfaceIndex -eq $idx } | Select-Object -First 1
    $rList = @()
    foreach ($r in ($routes | Where-Object { $_.InterfaceIndex -eq $idx })) {
        $rList += [PSCustomObject]@{
            prefix = [string]$r.DestinationPrefix
            nexthop = [string]$r.NextHop
            metric = [int]$r.RouteMetric
        }
    }
    $out += [PSCustomObject]@{
        if_index = $idx
        name = [string]$a.Name
        description = [string]$a.InterfaceDescription
        ip = if ($ipObj) { [string]$ipObj.IPAddress } else { '' }
        if_metric = if ($ifObj) { [int]$ifObj.InterfaceMetric } else { 9999 }
        auto_metric = if ($ifObj) { [string]$ifObj.AutomaticMetric } else { '' }
        routes = $rList
    }
}
$out | ConvertTo-Json -Depth 4 -Compress
"""
    try:
        rc, out, _ = _run_ps(ps, timeout=12.0)
        if rc != 0 or not out.strip():
            return []
        data = json.loads(out.strip())
        if isinstance(data, dict):
            return [data]
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _adapter_default_cost(ad: dict) -> int | None:
    costs = []
    if_m = int(ad.get("if_metric") or 0)
    for r in (ad.get("routes") or []):
        if r.get("prefix") == "0.0.0.0/0":
            costs.append(if_m + int(r.get("metric") or 0))
    return min(costs) if costs else None


def _has_split_default(ad: dict) -> bool:
    return any(r.get("prefix") in ("0.0.0.0/1", "128.0.0.0/1") for r in (ad.get("routes") or []))


def detect_hma_adapter(
    preferred_name: str = "",
    adapters_override: list[dict] | None = None,
    preferred_if_index: int = 0,
) -> dict:
    """Tìm card mạng ảo VPN đang kết nối (ưu tiên OpenVPN / WireGuard chuẩn trước app HMA Desktop).

    Trả về {
      "found": bool, "adapter": {...} | None, "match_kind": str, "is_hma_desktop_app": bool,
      "hijacking_system": bool, "has_default_route": bool, "all_adapters": [...], "reason": str
    }."""
    adapters = adapters_override if adapters_override is not None else list_ipv4_adapters()
    pref = (preferred_name or "").strip().lower()
    pref_idx = int(preferred_if_index or 0)
    chosen = None
    match_kind = ""

    # 0a. Khớp chính xác if_index trước (bắt buộc khi chạy Multi-Tunnel nhiều card OpenVPN DCO song song)
    if pref_idx > 0:
        for ad in adapters:
            if int(ad.get("if_index") or 0) == pref_idx and ad.get("ip"):
                chosen = ad
                match_kind = "preferred_if"
                break

    # 0b. Khớp chính xác tên card trước, sau đó mới khớp chuỗi con (tránh 'OpenVPN DCO' khớp nhầm 'OpenVPN DCO 2')
    if chosen is None and pref:
        for ad in adapters:
            if str(ad.get("name") or "").strip().lower() == pref and ad.get("ip"):
                chosen = ad
                match_kind = "preferred"
                break
    if chosen is None and pref:
        for ad in adapters:
            blob = f"{ad.get('name', '')} {ad.get('description', '')}".lower()
            if pref in blob and ad.get("ip"):
                chosen = ad
                match_kind = "preferred"
                break

    # 1. Ưu tiên card OpenVPN / WireGuard chuẩn (không gắn WFP IPv4 Block Out của app HMA)
    if chosen is None:
        for ad in adapters:
            if not ad.get("ip"):
                continue
            blob = f"{ad.get('name', '')} {ad.get('description', '')}"
            if _NON_VPN_EXCLUDE_RE.search(blob) or _HMA_DESKTOP_RE.search(blob):
                continue
            if _STANDARD_VPN_RE.search(blob):
                chosen = ad
                match_kind = "standard_vpn"
                break

    # 2. Chỉ fallback sang app HMA Desktop khi không có card OpenVPN/WireGuard chuẩn nào
    if chosen is None:
        for ad in adapters:
            if not ad.get("ip"):
                continue
            blob = f"{ad.get('name', '')} {ad.get('description', '')}"
            if _NON_VPN_EXCLUDE_RE.search(blob):
                continue
            if _HMA_DESKTOP_RE.search(blob):
                chosen = ad
                match_kind = "hma_desktop"
                break

    all_brief = [
        {
            "if_index": a.get("if_index"),
            "name": a.get("name"),
            "description": a.get("description"),
            "ip": a.get("ip"),
            "if_metric": a.get("if_metric"),
        }
        for a in adapters
    ]

    if chosen is None:
        return {
            "found": False,
            "adapter": None,
            "match_kind": "",
            "is_hma_desktop_app": False,
            "hijacking_system": False,
            "has_default_route": False,
            "all_adapters": all_brief,
            "reason": (
                "Chưa thấy card mạng ảo OpenVPN / WireGuard nào đang kết nối "
                "(chọn file .ovpn / .conf để MuseAI tự bật, hoặc nối OpenVPN GUI / WireGuard trước)"
            ),
        }

    chosen_blob = f"{chosen.get('name', '')} {chosen.get('description', '')}"
    is_hma_desktop = bool(_HMA_DESKTOP_RE.search(chosen_blob))

    # Kiểm tra card VPN có đang chiếm default route của toàn Windows không
    other_costs = [
        c for a in adapters
        if a.get("if_index") != chosen.get("if_index") and a.get("ip")
        for c in [_adapter_default_cost(a)] if c is not None
    ]
    vpn_cost = _adapter_default_cost(chosen)
    split_def = _has_split_default(chosen)
    min_other = min(other_costs) if other_costs else 99999
    hijacking = bool(split_def or (vpn_cost is not None and vpn_cost <= min_other))

    return {
        "found": True,
        "adapter": chosen,
        "match_kind": match_kind,
        "is_hma_desktop_app": is_hma_desktop,
        "hijacking_system": hijacking,
        "has_default_route": (vpn_cost is not None) or split_def,
        "all_adapters": all_brief,
        "reason": "",
    }


detect_vpn_adapter = detect_hma_adapter


def probe_ethernet_unblocked(exclude_if_index: int = 0) -> tuple[bool, str]:
    """Kiểm tra nhanh card mạng thật (Ethernet/Wi-Fi, không phải card VPN) có bị tường lửa WFP
    (app HMA 'IPv4 Block Out' hoặc WireGuard Kill-Switch) chặn socket ra ngoài (WinError 10013) hay không."""
    ads = list_ipv4_adapters()
    eth = next(
        (
            a for a in ads
            if int(a.get("if_index") or 0) != int(exclude_if_index)
            and a.get("ip")
            and not _NON_VPN_EXCLUDE_RE.search(f"{a.get('name','')} {a.get('description','')}")
            and not _HMA_DESKTOP_RE.search(f"{a.get('name','')} {a.get('description','')}")
            and not _STANDARD_VPN_RE.search(f"{a.get('name','')} {a.get('description','')}")
            and _adapter_default_cost(a) is not None
        ),
        None,
    )
    if not eth:
        return True, ""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3.0)
    try:
        if os.name == "nt":
            s.setsockopt(socket.IPPROTO_IP, WIN_IP_UNICAST_IF, struct.pack("!I", int(eth["if_index"])))
        s.bind((str(eth["ip"]), 0))
        s.connect(("1.1.1.1", 443))
        return True, ""
    except PermissionError as exc:
        return False, f"WinError 10013 trên {eth['name']} ({eth['ip']}): {exc}"
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10013:
            return False, f"WinError 10013 trên {eth['name']} ({eth['ip']}): {exc}"
        # Timeout / mạng yếu khác không phải WFP block -> cho qua
        return True, ""
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass


def isolate_hma_routes(if_index: int, allow_uac: bool = True) -> tuple[bool, str]:
    """Cô lập route của card ảo VPN: kiểm tra trước xem tường lửa WFP có đang khoá cứng card
    Ethernet không (nếu có thì KHÔNG rút route để tránh mất mạng cả máy), sau đó đặt InterfaceMetric=5000,
    RouteMetric=4000 và gỡ cặp split-default 0.0.0.0/1 + 128.0.0.0/1."""
    idx = int(if_index)
    eth_ok, eth_err = probe_ethernet_unblocked(idx)
    if not eth_ok:
        return (
            False,
            "Bộ lọc tường lửa nhân Windows (WFP 'IPv4 Block Out') đang chặn kết nối ra card mạng gốc "
            f"({eth_err}). Nguyên nhân thường gặp: (1) App HMA Desktop đang bật — hãy TẮT app HMA Desktop; "
            "hoặc (2) WireGuard đang dùng 'AllowedIPs = 0.0.0.0/0' (bật Kill-Switch WFP) — hãy nạp file .conf "
            "qua MuseAI hoặc đổi sang 'AllowedIPs = 0.0.0.0/1, 128.0.0.0/1' / dùng OpenVPN (.ovpn) chuẩn.",
        )

    ps = f"""
$idx = {idx}
$rSplit = Get-NetRoute -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {{ $_.DestinationPrefix -in @('0.0.0.0/1', '128.0.0.0/1') }}
$rDef = Get-NetRoute -InterfaceIndex $idx -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | Select-Object -First 1
$gw = '0.0.0.0'
if ($rDef -and $rDef.NextHop) {{
    $gw = [string]$rDef.NextHop
}} elseif ($rSplit) {{
    $firstS = $rSplit | Select-Object -First 1
    if ($firstS.NextHop) {{ $gw = [string]$firstS.NextHop }}
}}
Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -InterfaceMetric 5000 -AutomaticMetric Disabled -ErrorAction Stop
Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -NlMtuBytes 1360 -ErrorAction SilentlyContinue
if ($rDef) {{
    Set-NetRoute -InterfaceIndex $idx -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -RouteMetric 4000 -ErrorAction SilentlyContinue
}} else {{
    New-NetRoute -InterfaceIndex $idx -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -NextHop $gw -RouteMetric 4000 -PolicyStore ActiveStore -ErrorAction SilentlyContinue | Out-Null
}}
foreach ($p in @('0.0.0.0/1', '128.0.0.0/1')) {{
    Remove-NetRoute -InterfaceIndex $idx -AddressFamily IPv4 -DestinationPrefix $p -Confirm:$false -ErrorAction SilentlyContinue
}}
Set-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv6 -InterfaceMetric 5000 -AutomaticMetric Disabled -ErrorAction SilentlyContinue
foreach ($p6 in @('::/1', '8000::/1')) {{
    Remove-NetRoute -InterfaceIndex $idx -AddressFamily IPv6 -DestinationPrefix $p6 -Confirm:$false -ErrorAction SilentlyContinue
}}
exit 0
"""
    if not is_admin() and not allow_uac:
        return False, "Cần quyền Administrator để tách route VPN khỏi toàn máy"
    return _run_ps_elevated(ps, timeout=35.0)


def restore_hma_routes(if_index: int, allow_uac: bool = False) -> tuple[bool, str]:
    """Khôi phục AutomaticMetric của card HMA khi tắt bridge."""
    idx = int(if_index)
    ps = (
        f"Set-NetIPInterface -InterfaceIndex {idx} -AddressFamily IPv4 -AutomaticMetric Enabled -ErrorAction SilentlyContinue\n"
        f"Set-NetIPInterface -InterfaceIndex {idx} -AddressFamily IPv6 -AutomaticMetric Enabled -ErrorAction SilentlyContinue\n"
    )
    if not is_admin() and not allow_uac:
        return False, "Không có quyền Admin để khôi phục metric (HMA sẽ tự đặt lại ở lần nối kế tiếp)"
    return _run_ps_elevated(ps, timeout=15.0)


# ==================== Asyncio HTTP/HTTPS Proxy Server (IP_UNICAST_IF) ====================

_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
DNS_CACHE_TTL = 180.0


class _BridgeState:
    def __init__(self, if_index: int, local_ip: str, adapter_name: str = "", auto_reisolate: bool = True):
        self.if_index = int(if_index)
        self.local_ip = str(local_ip or "").strip()
        self.adapter_name = str(adapter_name or "").strip()
        self.auto_reisolate = bool(auto_reisolate)
        self.last_refresh = time.time()
        self.bytes_by_host: dict[str, int] = {}
        self.block_hosts: tuple[str, ...] = ()
        self.dns_cache: dict[str, tuple[float, list[str]]] = {}
        self.dns_inflight: dict[str, asyncio.Future] = {}

    def is_blocked(self, host: str) -> bool:
        h = (host or "").lower()
        return any(h == b or h.endswith("." + b) for b in self.block_hosts)


async def _resolve_ipv4_cached(host: str, state: _BridgeState, timeout: float = 8.0) -> list[str]:
    """Phân giải DNS IPv4 có cache TTL 180s + gộp singleflight để 70+ luồng Chrome không nghẽn ThreadPool."""
    h = (host or "").strip().lower()
    if not h:
        raise OSError("Thiếu hostname")
    if _IPV4_RE.match(h):
        return [h]
    now = time.monotonic()
    hit = state.dns_cache.get(h)
    if hit and hit[0] > now:
        return hit[1]

    inflight = state.dns_inflight.get(h)
    if inflight is not None:
        return await asyncio.wait_for(asyncio.shield(inflight), timeout=timeout)

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    state.dns_inflight[h] = fut
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(h, 0, family=socket.AF_INET, type=socket.SOCK_STREAM),
            timeout=timeout,
        )
        ips = list(dict.fromkeys(sockaddr[0] for _, _, _, _, sockaddr in infos if sockaddr and sockaddr[0]))
        if not ips:
            raise OSError(f"Không có IPv4 cho {h}")
        state.dns_cache[h] = (time.monotonic() + DNS_CACHE_TTL, ips)
        if not fut.done():
            fut.set_result(ips)
        return ips
    except Exception as exc:  # noqa: BLE001
        if not fut.done():
            fut.set_exception(exc)
            fut.exception()  # tránh cảnh báo Future exception was never retrieved
        raise
    finally:
        state.dns_inflight.pop(h, None)


async def _open_via_interface(host: str, port: int, state: _BridgeState, timeout: float = CONNECT_TIMEOUT):
    """Mở kết nối TCP IPv4 đi bắt buộc qua card ảo VPN bằng Winsock IP_UNICAST_IF + bind(local_ip)."""
    if not state.if_index or not state.local_ip:
        raise OSError("Card mạng ảo VPN chưa sẵn sàng (thiếu if_index / local_ip)")
    loop = asyncio.get_running_loop()
    ips = await _resolve_ipv4_cached(host, state, timeout=min(8.0, timeout))
    last_exc: Exception | None = None
    per_try_timeout = min(10.0, timeout)
    for ip4 in ips[:4]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if os.name == "nt":
                sock.setsockopt(socket.IPPROTO_IP, WIN_IP_UNICAST_IF, struct.pack("!I", state.if_index))
            sock.bind((state.local_ip, 0))
            sock.setblocking(False)
            await asyncio.wait_for(loop.sock_connect(sock, (ip4, port)), timeout=per_try_timeout)
            return await asyncio.open_connection(sock=sock)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
    raise last_exc or OSError(f"Không kết nối được tới {host}:{port} qua card VPN #{state.if_index}")


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, state: _BridgeState, host: str | None = None):
    try:
        while True:
            data = await src.read(BUF)
            if not data:
                break
            if host:
                state.bytes_by_host[host] = state.bytes_by_host.get(host, 0) + len(data)
            dst.write(data)
            await dst.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            dst.close()
        except Exception:  # noqa: BLE001
            pass


def _close(*writers):
    for w in writers:
        if w is not None:
            try:
                w.close()
            except Exception:  # noqa: BLE001
                pass


def _parse_connect_target(target: str) -> tuple[str, int]:
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = int(rest.lstrip(":") or 443)
        return host, port
    host, _, p = target.rpartition(":")
    if not host:
        return target, 443
    return host, int(p or 443)


def make_handler(state: _BridgeState):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        r_writer = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HANDSHAKE_TIMEOUT)
            first, _, rest = head.partition(b"\r\n")
            words = first.split()
            if len(words) < 2:
                _close(writer)
                return
            method = words[0].upper()
            raw_target = words[1].decode("latin1")
            proto = words[2] if len(words) > 2 else b"HTTP/1.1"

            if method == b"CONNECT":
                host, port = _parse_connect_target(raw_target)
                if state.block_hosts and state.is_blocked(host):
                    writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    await writer.drain()
                    _close(writer)
                    return
                r_reader, r_writer = await _open_via_interface(host, port, state)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                await asyncio.gather(
                    _pipe(reader, r_writer, state, host),
                    _pipe(r_reader, writer, state, host),
                )
            else:
                # Plain HTTP proxy request: GET http://host[:port]/path HTTP/1.1
                parsed = urlsplit(raw_target)
                host = parsed.hostname or ""
                port = parsed.port or 80
                if not host:
                    for hline in rest.split(b"\r\n"):
                        if hline.lower().startswith(b"host:"):
                            hval = hline.split(b":", 1)[1].strip().decode("latin1")
                            host, _, p = hval.partition(":")
                            port = int(p or 80)
                            break
                if not host:
                    writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                    await writer.drain()
                    _close(writer)
                    return
                if state.block_hosts and state.is_blocked(host):
                    writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    await writer.drain()
                    _close(writer)
                    return
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
                # Bỏ header Proxy-Connection / Proxy-Authorization trước khi gửi trực tiếp tới máy chủ đích
                cleaned_headers = []
                for hline in rest.split(b"\r\n"):
                    low = hline.lower()
                    if low.startswith(b"proxy-connection:") or low.startswith(b"proxy-authorization:"):
                        continue
                    cleaned_headers.append(hline)
                req_bytes = method + b" " + path.encode("latin1") + b" " + proto + b"\r\n" + b"\r\n".join(cleaned_headers)
                r_reader, r_writer = await _open_via_interface(host, port, state)
                r_writer.write(req_bytes)
                await r_writer.drain()
                await asyncio.gather(
                    _pipe(reader, r_writer, state, host),
                    _pipe(r_reader, writer, state, host),
                )
        except Exception as exc:  # noqa: BLE001
            try:
                msg = f"HMA Bridge Error: {type(exc).__name__}: {str(exc)[:120]}".encode("utf-8", errors="ignore")
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: text/plain\r\nContent-Length: "
                             + str(len(msg)).encode() + b"\r\n\r\n" + msg)
                await writer.drain()
            except Exception:  # noqa: BLE001
                pass
            _close(writer, r_writer)
    return handle


def _ip_still_bound(local_ip: str) -> bool:
    """Kiểm tra cực nhanh (~0.05ms, không gọi PowerShell) xem IP ảo của card VPN còn gắn trên máy không."""
    if not local_ip:
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((local_ip, 0))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except Exception:  # noqa: BLE001
            pass


async def _watchdog_loop(state: _BridgeState):
    """Kiểm tra nhẹ IP ảo mỗi 15s (không gọi PowerShell khi card ổn định); chỉ quét lại adapter khi IP bị mất/đổi."""
    loop = asyncio.get_running_loop()
    ticks = 0
    while True:
        await asyncio.sleep(15.0)
        ticks += 1
        try:
            # Nếu IP ảo vẫn gắn ổn định -> không cần spawn PowerShell liên tục gây tốn CPU/executor
            if _ip_still_bound(state.local_ip) and (ticks % 12 != 0):
                continue
            info = await loop.run_in_executor(None, detect_hma_adapter, state.adapter_name, None, state.if_index)
            if not info.get("found") or not info.get("adapter"):
                continue
            ad = info["adapter"]
            new_idx = int(ad.get("if_index") or 0)
            new_ip = str(ad.get("ip") or "").strip()
            if new_idx and new_ip:
                state.if_index = new_idx
                state.local_ip = new_ip
                state.last_refresh = time.time()
                if state.auto_reisolate and info.get("hijacking_system") and is_admin():
                    await loop.run_in_executor(None, isolate_hma_routes, new_idx, False)
        except Exception:  # noqa: BLE001
            pass


async def _dump_stats(path: str, state: _BridgeState):
    while True:
        await asyncio.sleep(30)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"updated": int(time.time()), "bytes": state.bytes_by_host}, f)
            os.replace(tmp, path)
        except Exception:  # noqa: BLE001
            pass


async def _run_managed():
    """Chế độ tiến trình con do proxy_manager.py khởi chạy qua stdin/stdout."""
    import concurrent.futures
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=64))
    line = await loop.run_in_executor(None, sys.stdin.readline)
    if not line:
        return
    cfg = json.loads(line)
    port_req = int(cfg.get("port") or DEFAULT_HMA_PORT)
    state = _BridgeState(
        if_index=int(cfg.get("if_index") or 0),
        local_ip=str(cfg.get("local_ip") or ""),
        adapter_name=str(cfg.get("adapter_name") or ""),
        auto_reisolate=bool(cfg.get("auto_reisolate", True)),
    )
    state.block_hosts = tuple(
        str(h).strip().lower().lstrip(".") for h in (cfg.get("block_hosts") or []) if str(h).strip()
    )
    if cfg.get("stats_file"):
        os.makedirs(os.path.dirname(cfg["stats_file"]), exist_ok=True)
        asyncio.create_task(_dump_stats(cfg["stats_file"], state))
    if not cfg.get("disable_watchdog"):
        asyncio.create_task(_watchdog_loop(state))

    try:
        server = await asyncio.start_server(make_handler(state), "127.0.0.1", port_req, backlog=2048)
    except OSError:
        server = await asyncio.start_server(make_handler(state), "127.0.0.1", 0, backlog=2048)
    actual_port = server.sockets[0].getsockname()[1]
    sys.stdout.write(f"PORT {actual_port}\n")
    sys.stdout.flush()
    await loop.run_in_executor(None, sys.stdin.read)
    server.close()


async def _run_standalone(port: int, adapter_name: str, isolate: bool):
    info = detect_hma_adapter(adapter_name)
    if not info.get("found"):
        print(f"[HMA Proxy] {info.get('reason')}", file=sys.stderr)
        sys.exit(1)
    ad = info["adapter"]
    if isolate and info.get("hijacking_system"):
        ok, msg = isolate_hma_routes(int(ad["if_index"]), allow_uac=True)
        print(f"[HMA Proxy] Isolate routes: ok={ok} {msg}")
    state = _BridgeState(int(ad["if_index"]), ad["ip"], adapter_name=adapter_name or ad.get("name", ""))
    asyncio.create_task(_watchdog_loop(state))
    server = await asyncio.start_server(make_handler(state), "127.0.0.1", port, backlog=512)
    actual = server.sockets[0].getsockname()[1]
    print(f"[HMA Proxy] Listening http://127.0.0.1:{actual} -> {ad['name']} (ifIndex={ad['if_index']}, IP={ad['ip']})")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Local HTTP Proxy bridge bound to HMA VPN virtual adapter")
    ap.add_argument("--managed", action="store_true", help="Chạy dưới quyền quản lý stdin/stdout của proxy_manager")
    ap.add_argument("--port", type=int, default=DEFAULT_HMA_PORT)
    ap.add_argument("--adapter", type=str, default="")
    ap.add_argument("--no-isolate", action="store_true")
    args = ap.parse_args()
    try:
        if args.managed:
            asyncio.run(_run_managed())
        else:
            asyncio.run(_run_standalone(args.port, args.adapter, not args.no_isolate))
    except KeyboardInterrupt:
        pass

"""Quản lý Proxy cho MuseAI Studio — Tự động đồng bộ HomeProxy từ E:\\ThinAptm0707,
gán mỗi tài khoản 1 proxy cố định (Sticky Proxy), tự động kiểm tra và chỉ xoay proxy khi proxy die.
"""
from __future__ import annotations

import atexit
import base64
import json
import logging
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import requests

from config import CFG
from store import Store
store = Store(CFG)

log = logging.getLogger("proxy_manager")

THINAPTM_DIR = os.environ.get("THINAPTM_DIR", "").strip() or r"E:\ThinAptm0707"
# Token HomeProxy.vn cố định cho hệ thống nội bộ
DEFAULT_HOMEPROXY_TOKEN = "homepx42152_e21c0b975d1093642c0a6e95bd760a49a4f7bf5a2e67ba971535c18940288b1e"
HOMEPROXY_TOKEN = os.environ.get("HOMEPROXY_TOKEN", "").strip() or DEFAULT_HOMEPROXY_TOKEN
PROXY_CACHE_FILE = os.path.join(CFG.data_dir, "proxy_pool.json")
PROXY_SETTINGS_FILE = os.path.join(CFG.data_dir, "proxy_settings.json")

_forwarders: dict[str, int] = {}  # proxy_str -> local_port
_forwarder_servers: list[socket.socket] = []
_forwarder_lock = threading.Lock()
_pool_lock = threading.Lock()
_proxy_enabled_mem: bool | None = None

PROVIDER_HOMEPROXY = "homeproxy"
PROVIDER_WEBSHARE = "webshare"
PROVIDER_MANUAL = "manual"      # danh sách proxy người dùng tự dán tay (lưu trong proxy_settings.json)
PROVIDER_HMA = "hma"            # cầu nối VPN cục bộ (OpenVPN/WireGuard 127.0.0.1:18888, chỉ riêng MuseAI)
WEBSHARE_API = "https://proxy.webshare.io/api/v2"
HMA_PROXY_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hma_proxy.py")
DEFAULT_HMA_PORT = 18888
VPN_DATA_DIR = os.path.join(CFG.data_dir, "vpn")
OVPN_RAW_FILE = os.path.join(VPN_DATA_DIR, "active.ovpn")
OVPN_RUN_FILE = os.path.join(VPN_DATA_DIR, "run.ovpn")
OVPN_AUTH_FILE = os.path.join(VPN_DATA_DIR, "auth.txt")
OVPN_LOG_FILE = os.path.join(VPN_DATA_DIR, "openvpn.log")
WG_TUNNEL_NAME = "museai_wg"
WG_CONF_FILE = os.path.join(VPN_DATA_DIR, f"{WG_TUNNEL_NAME}.conf")
VPN_META_FILE = os.path.join(VPN_DATA_DIR, "meta.json")

_hma_lock = threading.Lock()
_hma_proc: subprocess.Popen | None = None
_hma_port: int | None = None
_hma_meta: dict = {}
_ovpn_proc: subprocess.Popen | None = None
_wg_service_installed: bool = False
_vpn_tunnels: list[dict] = []  # Multi-Tunnel OpenVPN: mỗi phần tử gồm {profile, code, ovpn_proc, bridge_proc, port, proxy, if_index, local_ip, adapter, isolated, started_at}
_ovpn_starting: bool = False
MAX_VPN_TUNNELS = 10


def _read_settings() -> dict:
    try:
        with open(PROXY_SETTINGS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _update_settings(**changes) -> bool:
    """Đọc-sửa-ghi proxy_settings.json (giữ nguyên các khoá khác: bật/tắt, nguồn proxy, API key)."""
    d = _read_settings()
    d.update(changes)
    d["updated_at"] = int(time.time())
    os.makedirs(os.path.dirname(PROXY_SETTINGS_FILE), exist_ok=True)
    try:
        with open(PROXY_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        return True
    except Exception as e:
        log.warning("Lỗi lưu proxy settings: %s", e)
        return False


def get_provider() -> str:
    """Nguồn proxy đang dùng để fake IP cho các luồng: 'homeproxy', 'webshare', 'manual' hoặc 'hma'."""
    p = str(_read_settings().get("provider") or PROVIDER_HOMEPROXY).strip().lower()
    return p if p in (PROVIDER_HOMEPROXY, PROVIDER_WEBSHARE, PROVIDER_MANUAL, PROVIDER_HMA) else PROVIDER_HOMEPROXY


def get_webshare_key() -> str:
    return str(_read_settings().get("webshare_key") or os.environ.get("WEBSHARE_API_KEY", "")).strip()


def set_provider(provider: str, webshare_key: str | None = None) -> bool:
    """Chọn nguồn proxy. Có webshare_key thì lưu (file data/proxy_settings.json, không đưa lên git)."""
    provider = (provider or "").strip().lower()
    if provider not in (PROVIDER_HOMEPROXY, PROVIDER_WEBSHARE, PROVIDER_MANUAL, PROVIDER_HMA):
        raise ValueError("Nguồn proxy phải là 'homeproxy', 'webshare', 'manual' hoặc 'hma'")
    changes: dict = {"provider": provider}
    if webshare_key is not None and webshare_key.strip():
        changes["webshare_key"] = webshare_key.strip()
    ok = _update_settings(**changes)
    if ok:
        log.info("🌐 [Proxy Manager] Nguồn proxy đã chuyển sang: %s",
                 {PROVIDER_WEBSHARE: "Webshare", PROVIDER_MANUAL: "Nhập tay", PROVIDER_HMA: "HMA VPN riêng MuseAI"}.get(provider, "HomeProxy"))
    return ok


def normalize_proxy_lines(raw) -> tuple[list[str], list[str]]:
    """Chuẩn hoá danh sách proxy người dùng dán vào (chuỗi nhiều dòng hoặc list) -> (hợp lệ, dòng lỗi).

    Nhận: host:port | host:port:user:pass | user:pass@host:port (có/không tiền tố http://, có/không nhãn #VN).
    Đưa hết về dạng host:port hoặc host:port:user:pass, bỏ dòng trống / dòng chú thích '#', bỏ trùng."""
    if isinstance(raw, str):
        items = re.split(r"[\r\n,;]+", raw)
    else:
        items = [str(x) for x in (raw or [])]
    good: list[str] = []
    bad: list[str] = []
    for item in items:
        s = item.strip()
        if not s or s.startswith("#"):
            continue
        try:
            body = re.sub(r"#[A-Za-z0-9_-]+\s*$", "", s).strip()
            if "://" in body:
                body = body.split("://", 1)[1]
            if "@" not in body and len(body.split(":")) == 3:
                raise ValueError("3 phần")      # host:port:user (thiếu mật khẩu) -> mơ hồ, không nhận
            p = parse_proxy_str(s)
            if not p or not p["host"] or not (1 <= int(p["port"]) <= 65535):
                raise ValueError("sai định dạng")
            line = f"{p['host']}:{int(p['port'])}" + (f":{p['user']}:{p['pass']}" if p["user"] else "")
        except Exception:  # noqa: BLE001
            bad.append(s)
            continue
        if line not in good:
            good.append(line)
    return good, bad


def get_manual_proxies() -> list[str]:
    """Danh sách proxy người dùng đã dán tay (dùng khi nguồn = 'manual')."""
    lst = _read_settings().get("manual_proxies") or []
    return [str(x) for x in lst if str(x).strip()] if isinstance(lst, list) else []


def set_manual_proxies(proxies: list[str]) -> bool:
    """Lưu danh sách proxy nhập tay (file data/proxy_settings.json, không đưa lên git)."""
    return _update_settings(manual_proxies=list(proxies))


def is_proxy_enabled() -> bool:
    """Kiểm tra xem hệ thống có đang bật fake IP / proxy hay không.
    Mặc định True, nhưng người dùng có thể tắt hoàn toàn để chạy mạng trực tiếp (Không fake IP)."""
    global _proxy_enabled_mem
    if _proxy_enabled_mem is not None:
        return _proxy_enabled_mem
    if os.path.isfile(PROXY_SETTINGS_FILE):
        try:
            with open(PROXY_SETTINGS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                _proxy_enabled_mem = bool(d.get("enabled", True))
                return _proxy_enabled_mem
        except Exception:
            pass
    _proxy_enabled_mem = True
    return _proxy_enabled_mem


def set_proxy_enabled(enabled: bool) -> bool:
    """Bật hoặc tắt toàn bộ việc sử dụng Proxy trên toàn hệ thống."""
    global _proxy_enabled_mem
    _proxy_enabled_mem = bool(enabled)
    if _update_settings(enabled=bool(enabled)):
        log.info("🌐 [Proxy Manager] Chế độ Proxy đã chuyển sang: %s", "BẬT (Fake IP)" if enabled else "TẮT (Chạy Trực Tiếp / Không Fake IP)")
        return True
    return False


def parse_proxy_str(proxy_str: str) -> dict | None:
    """Tách chuỗi proxy (host:port:user:pass hoặc host:port) thành dict."""
    if not proxy_str:
        return None
    s = str(proxy_str).strip()
    if s.startswith("#") or len(s) < 4:
        return None
    # Xóa nhãn tag #VN, #US nếu có
    s = re.sub(r"#[A-Za-z0-9_-]+\s*$", "", s).strip()
    if s.startswith("http://") or s.startswith("https://"):
        s = s.split("://", 1)[1]
    if "@" in s:
        auth_part, host_part = s.split("@", 1)
        u_p = auth_part.split(":", 1)
        h_p = host_part.split(":", 1)
        return {
            "host": h_p[0],
            "port": int(h_p[1]) if len(h_p) > 1 else 80,
            "user": u_p[0] if len(u_p) > 0 else "",
            "pass": u_p[1] if len(u_p) > 1 else "",
            "raw": proxy_str
        }
    parts = s.split(":")
    if len(parts) >= 4:
        return {
            "host": parts[0],
            "port": int(parts[1]),
            "user": parts[2],
            "pass": ":".join(parts[3:]),
            "raw": proxy_str
        }
    if len(parts) >= 2:
        return {
            "host": parts[0],
            "port": int(parts[1]),
            "user": "",
            "pass": "",
            "raw": proxy_str
        }
    return None


def test_proxy(proxy_str: str, timeout: float = 6.0) -> tuple[bool, str]:
    """Kiểm tra proxy có hoạt động không bằng request ipify. Trả về (is_alive, ip_hoặc_lỗi)."""
    p = parse_proxy_str(proxy_str)
    if not p:
        return False, "Định dạng proxy không hợp lệ"
    if p["user"] and p["pass"]:
        proxy_url = f"http://{p['user']}:{p['pass']}@{p['host']}:{p['port']}"
    else:
        proxy_url = f"http://{p['host']}:{p['port']}"
    try:
        r = requests.get(
            "https://api.ipify.org?format=json",
            proxies={"http": proxy_url, "https": proxy_url},
            timeout=timeout
        )
        if r.status_code == 200:
            ip = r.json().get("ip", "")
            return True, ip or "Alive"
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        return False, str(e)[:60]


FORWARDER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxy_forwarder.py")
_forwarder_procs: dict[str, subprocess.Popen] = {}
BW_DIR = os.path.join(CFG.data_dir, "proxy_bw")                 # số byte theo host do các forwarder ghi ra
BLOCKLIST_FILE = os.path.join(CFG.data_dir, "proxy_blocklist.txt")  # mỗi dòng 1 host (hoặc đuôi host) bị chặn, tuỳ chọn
_APP_STARTED_AT = time.time()


def load_block_hosts() -> list[str]:
    """Host bị chặn ở forwarder (không tốn băng thông proxy). File data/proxy_blocklist.txt, mỗi dòng 1 host; # là ghi chú."""
    try:
        with open(BLOCKLIST_FILE, "r", encoding="utf-8") as f:
            return [ln.strip().lower() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    except Exception:  # noqa: BLE001
        return []


def bandwidth_by_host(max_age: float | None = None) -> dict[str, int]:
    """Tổng số byte đã đi qua các forwarder (từ lúc app chạy) gộp theo host đích, lớn nhất trước."""
    totals: dict[str, int] = {}
    try:
        for name in os.listdir(BW_DIR):
            fp = os.path.join(BW_DIR, name)
            try:
                if os.path.getmtime(fp) < _APP_STARTED_AT - 5:
                    continue
                if max_age is not None and time.time() - os.path.getmtime(fp) > max_age:
                    continue
                with open(fp, "r", encoding="utf-8") as f:
                    for host, n in (json.load(f).get("bytes") or {}).items():
                        totals[host] = totals.get(host, 0) + int(n)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def start_local_forwarder(proxy_str: str) -> int:
    """Forwarder 127.0.0.1 tự chèn Basic Auth cho Chrome (Chrome không tự đăng nhập proxy user/pass).

    Mỗi proxy chạy 1 tiến trình asyncio riêng (proxy_forwarder.py): toàn bộ lưu lượng của các trình duyệt
    không còn đi qua luồng Python trong app (trước đây ~2 luồng/kết nối giành GIL làm cả app chậm).
    Không chạy được tiến trình riêng -> dùng forwarder luồng trong app như cũ."""
    p = parse_proxy_str(proxy_str)
    if not p:
        raise ValueError(f"Proxy không hợp lệ: {proxy_str}")

    # Nếu đang trỏ thẳng tới bất kỳ cầu nối VPN cục bộ nào do app quản lý (1 hoặc nhiều tunnel) -> dùng trực tiếp, không qua 2 lần forwarder
    with _hma_lock:
        if (
            p["host"] in ("127.0.0.1", "localhost")
            and not p["user"]
            and int(p["port"]) in _active_vpn_ports_unlocked()
        ):
            return int(p["port"])

    clean_key = f"{p['host']}:{p['port']}:{p['user']}:{p['pass']}"
    with _forwarder_lock:
        proc = _forwarder_procs.get(clean_key)
        if clean_key in _forwarders and (proc is None or proc.poll() is None):
            return _forwarders[clean_key]
        if proc is not None:
            log.warning("🔌 Forwarder tiến trình của %s:%s đã dừng (mã %s) -> khởi động lại",
                        p["host"], p["port"], proc.poll())
            _forwarder_procs.pop(clean_key, None)
            _forwarders.pop(clean_key, None)
        try:
            local_port = _spawn_forwarder_process(clean_key, p)
            log.info("🔌 Khởi động Proxy Forwarder (tiến trình riêng) 127.0.0.1:%d -> %s:%d",
                     local_port, p["host"], p["port"])
            return local_port
        except Exception as exc:  # noqa: BLE001
            log.warning("Không chạy được forwarder tiến trình riêng (%s) -> dùng forwarder trong app", exc)
            return _start_inprocess_forwarder(clean_key, p)


def _spawn_forwarder_process(clean_key: str, p: dict) -> int:
    """Gọi trong _forwarder_lock. Trả về cổng local của tiến trình forwarder vừa chạy."""
    if not os.path.isfile(FORWARDER_SCRIPT):
        raise FileNotFoundError(FORWARDER_SCRIPT)
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    proc = subprocess.Popen([sys.executable, "-u", FORWARDER_SCRIPT], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=flags)
    try:
        cfg = {"host": p["host"], "port": int(p["port"]), "user": p["user"] or "", "pass": p["pass"] or "",
               "stats_file": os.path.join(BW_DIR, f"fw_{proc.pid}.json"), "block_hosts": load_block_hosts()}
        proc.stdin.write((json.dumps(cfg) + "\n").encode())
        proc.stdin.flush()
        result: list[bytes] = []
        reader = threading.Thread(target=lambda: result.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(15)
        line = (result[0] if result else b"").decode(errors="replace").strip()
        if not line.startswith("PORT "):
            raise RuntimeError(f"forwarder không báo cổng (nhận: {line!r})")
        local_port = int(line.split()[1])
    except BaseException:
        proc.kill()
        raise
    _forwarder_procs[clean_key] = proc
    _forwarders[clean_key] = local_port
    return local_port


def _start_inprocess_forwarder(clean_key: str, p: dict) -> int:
    """Forwarder dự phòng bằng luồng Python trong app (cách cũ). Gọi trong _forwarder_lock."""
    if clean_key in _forwarders:
        return _forwarders[clean_key]
    remote_host = p["host"]
    remote_port = p["port"]
    username = p["user"]
    password = p["pass"]
    auth_b64 = base64.b64encode(f"{username}:{password}".encode()).decode() if (username and password) else ""

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(100)
    local_port = server.getsockname()[1]

    def handle_client(client_sock):
        try:
            req = client_sock.recv(4096)
            if not req:
                client_sock.close()
                return
            first_line = req.split(b"\r\n")[0]
            words = first_line.split()
            if len(words) < 2:
                client_sock.close()
                return
            method = words[0].upper()
            target = words[1].decode("latin1")

            remote_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            remote_sock.settimeout(20)
            remote_sock.connect((remote_host, remote_port))

            if method == b"CONNECT":
                connect_lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
                if auth_b64:
                    connect_lines.append(f"Proxy-Authorization: Basic {auth_b64}")
                connect_lines.append("Proxy-Connection: Keep-Alive")
                raw_req = "\r\n".join(connect_lines) + "\r\n\r\n"
                remote_sock.sendall(raw_req.encode("latin1"))

                resp = remote_sock.recv(4096)
                if b"200" not in resp.split(b"\r\n")[0]:
                    client_sock.close()
                    remote_sock.close()
                    return
                client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                headers_end = req.find(b"\r\n\r\n")
                if headers_end != -1 and auth_b64:
                    auth_header = f"Proxy-Authorization: Basic {auth_b64}\r\n".encode("latin1")
                    new_req = req[:headers_end + 2] + auth_header + req[headers_end + 2:]
                    remote_sock.sendall(new_req)
                else:
                    remote_sock.sendall(req)

            # QUAN TRỌNG: Gỡ bỏ timeout sau khi bắt tay thành công để không làm đứt kết nối streaming/video
            try:
                client_sock.settimeout(None)
                remote_sock.settimeout(None)
                client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                remote_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except Exception:
                pass

            def pipe(src, dst):
                try:
                    while True:
                        data = src.recv(16384)
                        if not data:
                            break
                        dst.sendall(data)
                except Exception:
                    pass
                finally:
                    try: src.close()
                    except: pass
                    try: dst.close()
                    except: pass

            threading.Thread(target=pipe, args=(client_sock, remote_sock), daemon=True).start()
            threading.Thread(target=pipe, args=(remote_sock, client_sock), daemon=True).start()
        except Exception:
            try: client_sock.close()
            except: pass

    def listen_loop():
        while True:
            try:
                sock, _ = server.accept()
                threading.Thread(target=handle_client, args=(sock,), daemon=True).start()
            except Exception:
                break

    threading.Thread(target=listen_loop, daemon=True).start()
    _forwarders[clean_key] = local_port
    _forwarder_servers.append(server)
    log.info("🔌 Khởi động Local Proxy Forwarder 127.0.0.1:%d -> %s:%d", local_port, remote_host, remote_port)
    return local_port


def stop_all_forwarders():
    """Đóng sạch sẽ toàn bộ local proxy forwarder sockets."""
    with _forwarder_lock:
        for s in _forwarder_servers:
            try:
                s.close()
            except Exception:
                pass
        for proc in _forwarder_procs.values():
            try:
                proc.kill()
            except Exception:
                pass
        _forwarder_servers.clear()
        _forwarder_procs.clear()
        _forwarders.clear()
        log.info("🔌 Đã đóng toàn bộ Local Proxy Forwarders.")


def _kill_forwarder_procs():
    for proc in list(_forwarder_procs.values()):
        try:
            proc.kill()
        except Exception:
            pass
    # Chỉ dọn cầu nối / VPN nếu chính tiến trình này thực sự đã khởi chạy chúng
    # (tránh script phụ chỉ `import proxy_manager` lúc thoát lại tắt nhầm openvpn.exe của app đang chạy).
    with _hma_lock:
        owns_vpn = bool(_hma_proc is not None or _ovpn_proc is not None or _vpn_tunnels or _wg_service_installed)
    if owns_vpn:
        try:
            stop_hma_bridge(restore_routes=False, stop_managed=True, kill_orphans=False)
        except Exception:
            pass


# Tiến trình con cũng tự thoát khi app đóng stdin; atexit để chắc chắn khi app thoát bình thường
atexit.register(_kill_forwarder_procs)


# ==================== HMA VPN Local Bridge (chỉ riêng MuseAI đi HMA) ====================

def _live_vpn_tunnels_unlocked() -> list[dict]:
    live: list[dict] = []
    for t in _vpn_tunnels:
        bproc = t.get("bridge_proc")
        oproc = t.get("ovpn_proc")
        port = t.get("port")
        if not port or bproc is None or bproc.poll() is not None:
            continue
        if oproc is not None and oproc.poll() is not None:
            continue
        live.append(t)
    return live


def _active_vpn_ports_unlocked() -> list[int]:
    ports: list[int] = []
    for t in _live_vpn_tunnels_unlocked():
        p = int(t["port"])
        if p not in ports:
            ports.append(p)
    if _hma_proc is not None and _hma_proc.poll() is None and _hma_port:
        p = int(_hma_port)
        if p not in ports:
            ports.append(p)
    return ports


def _active_vpn_proxies_unlocked() -> list[str]:
    return [f"127.0.0.1:{p}" for p in _active_vpn_ports_unlocked()]


def _hma_is_running_unlocked() -> bool:
    return bool(_active_vpn_ports_unlocked())


def _ovpn_is_running_unlocked() -> bool:
    if _ovpn_proc is not None and _ovpn_proc.poll() is None:
        return True
    return any(
        t.get("ovpn_proc") is not None and t["ovpn_proc"].poll() is None
        for t in _vpn_tunnels
    )


def _read_vpn_meta() -> dict:
    try:
        with open(VPN_META_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_vpn_meta(**changes) -> None:
    d = _read_vpn_meta()
    d.update(changes)
    d["updated_at"] = int(time.time())
    os.makedirs(VPN_DATA_DIR, exist_ok=True)
    try:
        with open(VPN_META_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        log.warning("Lỗi lưu VPN meta: %s", exc)


def _tail_text_file(path: str, max_lines: int = 25) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-max_lines:]).strip()
    except Exception:
        return ""


def _summarize_ovpn_error(log_text: str) -> str:
    low = (log_text or "").lower()
    if "auth_failed" in low or "auth-failure" in low:
        return "Sai tài khoản hoặc mật khẩu OpenVPN (AUTH_FAILED)."
    if "cannot resolve host address" in low or "resolve:" in low:
        return "Không phân giải được tên miền máy chủ VPN trong file .ovpn (kiểm tra mạng/DNS)."
    if "tls key negotiation failed" in low or "tls handshake failed" in low:
        return "Bắt tay TLS với máy chủ OpenVPN thất bại (máy chủ không phản hồi hoặc cổng UDP/TCP bị chặn)."
    if "all tap-windows adapters on this system are currently in use" in low or "all dco adapters" in low or "no tap-windows adapters" in low:
        return "Thiếu card mạng ảo OpenVPN DCO/TAP trống (các card hiện có đang bị chiếm dụng)."
    if "createfile failed" in low and "ovpn-dco" in low:
        return "Card mạng ảo OpenVPN DCO đang bận (cần thêm card DCO bằng tapctl.exe create --hwid ovpn-dco)."
    if "administrator" in low or "access is denied" in low or "createfile failed" in low:
        return "OpenVPN không mở được card mạng ảo Wintun/DCO/TAP (cần quyền Administrator hoặc card đang bị chiếm dụng)."
    lines = [ln.strip() for ln in (log_text or "").splitlines() if ln.strip()]
    key_lines = [
        ln for ln in lines
        if any(k in ln.lower() for k in ("error", "fatal", "failed", "exiting", "cannot", "auth_"))
    ]
    pick = key_lines[-3:] if key_lines else lines[-4:]
    return " | ".join(pick)[:360] if pick else "Không rõ nguyên nhân (xem data/vpn/openvpn.log)"


def _terminate_proc_safe(proc: subprocess.Popen | None) -> bool:
    if proc is None:
        return False
    try:
        if proc.stdin:
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=2.5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    return True


def _spawn_hma_bridge_proc(
    if_idx: int,
    local_ip: str,
    adapter_name: str,
    req_port: int,
    isolate: bool = True,
) -> tuple[subprocess.Popen, int]:
    """Khởi chạy 1 tiến trình hma_proxy.py --managed gắn cố định vào (if_idx, local_ip) trên cổng req_port."""
    if not os.path.isfile(HMA_PROXY_SCRIPT):
        raise FileNotFoundError(HMA_PROXY_SCRIPT)
    flags = 0x08000000 if os.name == "nt" else 0
    proc = subprocess.Popen(
        [sys.executable, "-u", HMA_PROXY_SCRIPT, "--managed"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    try:
        cfg = {
            "port": int(req_port),
            "if_index": int(if_idx),
            "local_ip": str(local_ip),
            "adapter_name": str(adapter_name or ""),
            "auto_reisolate": bool(isolate),
            "stats_file": os.path.join(BW_DIR, f"hma_{proc.pid}.json"),
            "block_hosts": load_block_hosts(),
        }
        proc.stdin.write((json.dumps(cfg) + "\n").encode())
        proc.stdin.flush()
        result: list[bytes] = []
        reader = threading.Thread(target=lambda: result.append(proc.stdout.readline()), daemon=True)
        reader.start()
        reader.join(12)
        line = (result[0] if result else b"").decode(errors="replace").strip()
        if not line.startswith("PORT "):
            raise RuntimeError(f"hma_proxy không mở được cổng (nhận: {line!r})")
        return proc, int(line.split()[1])
    except BaseException:
        proc.kill()
        raise


def _kill_orphan_managed_openvpn(exclude_pids: set[int] | None = None) -> int:
    """Dọn các tiến trình openvpn.exe mồ côi do phiên MuseAI trước để lại (cmdline trỏ vào data/vpn/).
    Tránh trường hợp restart app khiến openvpn.exe cũ giữ chặt card ovpn-dco + file openvpn.log
    làm bản mới nhận nhầm IP nước cũ (VD: giao diện chọn CA nhưng thực tế vẫn đi qua tunnel SG mồ côi)."""
    if os.name != "nt":
        return 0
    excl = set(exclude_pids or ())
    vpn_dir_norm = os.path.normcase(os.path.abspath(VPN_DATA_DIR))
    orphan_pids: list[int] = []

    used_psutil = False
    try:
        import psutil
        used_psutil = True
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = str(p.info.get("name") or "").lower()
                if name != "openvpn.exe":
                    continue
                pid = int(p.info.get("pid") or 0)
                if not pid or pid in excl:
                    continue
                cmd_str = os.path.normcase(" ".join(p.info.get("cmdline") or []))
                if vpn_dir_norm in cmd_str:
                    orphan_pids.append(pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
                continue
    except Exception:
        pass

    if not used_psutil:
        try:
            flags = 0x08000000
            ps_cmd = (
                "Get-CimInstance Win32_Process -Filter \"Name='openvpn.exe'\" "
                "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
            )
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True, text=True, timeout=6, creationflags=flags,
            )
            raw = (r.stdout or "").strip()
            if raw:
                rows = json.loads(raw)
                if isinstance(rows, dict):
                    rows = [rows]
                for row in rows:
                    pid = int(row.get("ProcessId") or 0)
                    cmd_str = os.path.normcase(str(row.get("CommandLine") or ""))
                    if pid and pid not in excl and vpn_dir_norm in cmd_str:
                        orphan_pids.append(pid)
        except Exception:
            pass

    killed = 0
    flags = 0x08000000
    for pid in orphan_pids:
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True, text=True, timeout=5, creationflags=flags,
            )
            if r.returncode == 0:
                killed += 1
        except Exception:
            pass
    if killed:
        time.sleep(0.5)
        log.info("🛡️ [OpenVPN] Đã dọn %d tiến trình openvpn.exe mồ côi từ phiên MuseAI trước (PID: %s)",
                 killed, ", ".join(str(x) for x in orphan_pids))
    return killed


def stop_managed_vpn(kill_orphans: bool = True) -> dict:
    """Dừng sạch mọi tiến trình openvpn.exe do MuseAI khởi chạy (cả đơn lẻ, Multi-Tunnel lẫn mồ côi) và gỡ dịch vụ WireGuard."""
    global _ovpn_proc, _wg_service_installed
    stopped_ovpn = False
    stopped_wg = False
    procs: list[subprocess.Popen] = []
    uninstall_wg = False
    with _hma_lock:
        if _ovpn_proc is not None:
            procs.append(_ovpn_proc)
            _ovpn_proc = None
        for t in _vpn_tunnels:
            op = t.get("ovpn_proc")
            if op is not None:
                procs.append(op)
                t["ovpn_proc"] = None
        uninstall_wg = _wg_service_installed
        _wg_service_installed = False

    seen_pids: set[int] = set()
    for proc in procs:
        pid = getattr(proc, "pid", 0) or 0
        if pid and pid in seen_pids:
            continue
        if pid:
            seen_pids.add(pid)
        if _terminate_proc_safe(proc):
            stopped_ovpn = True
    if stopped_ovpn:
        log.info("🛡️ [OpenVPN] Đã dừng %d tiến trình openvpn.exe của MuseAI", max(1, len(seen_pids)))

    if kill_orphans and _kill_orphan_managed_openvpn(exclude_pids=seen_pids) > 0:
        stopped_ovpn = True

    # Luôn kiểm tra gỡ dịch vụ museai_wg nếu đã cài trong phiên này (hoặc sót từ lần trước khi kill_orphans=True)
    if uninstall_wg or (kill_orphans and os.path.isfile(WG_CONF_FILE)):
        try:
            import hma_proxy
            wg_exe = hma_proxy.find_wireguard_exe()
            if wg_exe and hma_proxy.is_admin():
                flags = 0x08000000 if os.name == "nt" else 0
                r = subprocess.run(
                    [wg_exe, "/uninstalltunnelservice", WG_TUNNEL_NAME],
                    capture_output=True,
                    text=True,
                    timeout=12,
                    creationflags=flags,
                )
                if r.returncode == 0 or uninstall_wg:
                    stopped_wg = True
                    log.info("🛡️ [WireGuard] Đã gỡ tunnel service %s", WG_TUNNEL_NAME)
        except Exception as exc:  # noqa: BLE001
            if uninstall_wg:
                log.warning("Lỗi gỡ WireGuard tunnel %s: %s", WG_TUNNEL_NAME, exc)

    return {"stopped_ovpn": stopped_ovpn, "stopped_wg": stopped_wg}


def get_hma_adapter_pref() -> str:
    return str(_read_settings().get("hma_adapter") or "").strip()


def get_hma_port_pref() -> int:
    try:
        p = int(_read_settings().get("hma_port") or DEFAULT_HMA_PORT)
        return p if 1024 <= p <= 65535 else DEFAULT_HMA_PORT
    except Exception:
        return DEFAULT_HMA_PORT


def start_hma_bridge(
    adapter_name: str = "",
    port: int | None = None,
    isolate: bool = True,
    allow_uac: bool = True,
    persist_adapter: bool = True,
) -> dict:
    """Phát hiện card VPN (OpenVPN / WireGuard chuẩn), cô lập route để không fake toàn máy,
    và khởi chạy cầu nối proxy cục bộ 127.0.0.1:<port>."""
    global _hma_proc, _hma_port, _hma_meta
    import hma_proxy

    pref_name = (adapter_name or "").strip() or get_hma_adapter_pref()
    req_port = int(port or get_hma_port_pref() or DEFAULT_HMA_PORT)

    det = hma_proxy.detect_hma_adapter(pref_name)
    if not det.get("found") or not det.get("adapter"):
        raise RuntimeError(det.get("reason") or "Không tìm thấy card mạng ảo VPN (OpenVPN / WireGuard) đang kết nối")

    ad = det["adapter"]
    if_idx = int(ad["if_index"])
    local_ip = str(ad["ip"])
    isolated = not bool(det.get("hijacking_system"))
    isolate_msg = ""

    # Cô lập route nếu card đang chiếm default route HOẶC chưa có route 0.0.0.0/0 metric thấp trên card ảo
    if isolate and (det.get("hijacking_system") or not det.get("has_default_route")):
        ok_iso, iso_err = hma_proxy.isolate_hma_routes(if_idx, allow_uac=allow_uac)
        if not ok_iso:
            raise RuntimeError(f"Không tách được route VPN khỏi toàn máy: {iso_err}")
        time.sleep(0.4)
        det2 = hma_proxy.detect_hma_adapter(ad.get("name") or pref_name)
        if det2.get("found") and det2.get("adapter"):
            ad = det2["adapter"]
            if_idx = int(ad["if_index"])
            local_ip = str(ad["ip"])
            isolated = not bool(det2.get("hijacking_system"))
        else:
            isolated = True
        isolate_msg = "Đã cô lập route VPN (toàn máy giữ mạng gốc VN)"

    with _hma_lock:
        # Nếu bridge đang chạy đúng card & IP -> giữ nguyên luôn
        if (
            _hma_is_running_unlocked()
            and _hma_meta.get("if_index") == if_idx
            and _hma_meta.get("local_ip") == local_ip
        ):
            _hma_meta.update(isolated=isolated, adapter=ad, updated_at=int(time.time()))
            return {
                "ok": True,
                "running": True,
                "port": _hma_port,
                "proxy": f"127.0.0.1:{_hma_port}",
                "adapter": ad,
                "isolated": isolated,
                "is_admin": hma_proxy.is_admin(),
                "is_hma_desktop_app": bool(det.get("is_hma_desktop_app")),
                "message": isolate_msg or f"Cầu nối VPN đang chạy tại 127.0.0.1:{_hma_port}",
            }
        # Dừng tiến trình cũ (nếu có) trước khi mở tiến trình mới
        if _hma_proc is not None:
            try:
                _hma_proc.kill()
            except Exception:
                pass
            _hma_proc = None
            _hma_port = None

        if not os.path.isfile(HMA_PROXY_SCRIPT):
            raise FileNotFoundError(HMA_PROXY_SCRIPT)
        flags = 0x08000000 if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, "-u", HMA_PROXY_SCRIPT, "--managed"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        try:
            cfg = {
                "port": req_port,
                "if_index": if_idx,
                "local_ip": local_ip,
                "adapter_name": ad.get("name") or pref_name,
                "auto_reisolate": bool(isolate),
                "stats_file": os.path.join(BW_DIR, f"hma_{proc.pid}.json"),
                "block_hosts": load_block_hosts(),
            }
            proc.stdin.write((json.dumps(cfg) + "\n").encode())
            proc.stdin.flush()
            result: list[bytes] = []
            reader = threading.Thread(target=lambda: result.append(proc.stdout.readline()), daemon=True)
            reader.start()
            reader.join(12)
            line = (result[0] if result else b"").decode(errors="replace").strip()
            if not line.startswith("PORT "):
                raise RuntimeError(f"hma_proxy không mở được cổng (nhận: {line!r})")
            actual_port = int(line.split()[1])
        except BaseException:
            proc.kill()
            raise

        _hma_proc = proc
        _hma_port = actual_port
        _hma_meta = {
            "if_index": if_idx,
            "local_ip": local_ip,
            "adapter": ad,
            "isolated": isolated,
            "started_at": int(time.time()),
            "updated_at": int(time.time()),
        }

    if persist_adapter and adapter_name:
        _update_settings(hma_adapter=adapter_name.strip(), hma_port=actual_port)
    else:
        _update_settings(hma_port=actual_port)

    log.info("🛡️ [VPN Local] Đã bật cầu nối 127.0.0.1:%d -> %s (ifIndex=%d, IP=%s, isolated=%s)",
             actual_port, ad.get("name"), if_idx, local_ip, isolated)
    return {
        "ok": True,
        "running": True,
        "port": actual_port,
        "proxy": f"127.0.0.1:{actual_port}",
        "adapter": ad,
        "isolated": isolated,
        "is_admin": hma_proxy.is_admin(),
        "is_hma_desktop_app": bool(det.get("is_hma_desktop_app")),
        "message": isolate_msg or f"Đã bật cầu nối VPN tại 127.0.0.1:{actual_port}",
    }


_OVPN_COUNTRY_MAP = {
    "au": ("🇦🇺", "Australia (Úc)"),
    "br": ("🇧🇷", "Brazil"),
    "ca": ("🇨🇦", "Canada"),
    "jp": ("🇯🇵", "Japan (Nhật)"),
    "mx": ("🇲🇽", "Mexico"),
    "sg": ("🇸🇬", "Singapore"),
    "us": ("🇺🇸", "United States (Mỹ)"),
    "uk": ("🇬🇧", "United Kingdom (Anh)"),
    "gb": ("🇬🇧", "United Kingdom (Anh)"),
    "de": ("🇩🇪", "Germany (Đức)"),
    "nl": ("🇳🇱", "Netherlands (Hà Lan)"),
    "fr": ("🇫🇷", "France (Pháp)"),
    "es": ("🇪🇸", "Spain (Tây Ban Nha)"),
    "it": ("🇮🇹", "Italy (Ý)"),
    "se": ("🇸🇪", "Sweden (Thụy Điển)"),
    "pl": ("🇵🇱", "Poland (Ba Lan)"),
    "fi": ("🇫🇮", "Finland (Phần Lan)"),
    "at": ("🇦🇹", "Austria (Áo)"),
    "be": ("🇧🇪", "Belgium (Bỉ)"),
    "cz": ("🇨🇿", "Czechia (Séc)"),
    "dk": ("🇩🇰", "Denmark (Đan Mạch)"),
    "ie": ("🇮🇪", "Ireland"),
    "pt": ("🇵🇹", "Portugal (Bồ Đào Nha)"),
    "ro": ("🇷🇴", "Romania"),
    "bg": ("🇧🇬", "Bulgaria"),
    "hr": ("🇭🇷", "Croatia"),
    "cy": ("🇨🇾", "Cyprus (Síp)"),
    "ee": ("🇪🇪", "Estonia"),
    "gr": ("🇬🇷", "Greece (Hy Lạp)"),
    "hu": ("🇭🇺", "Hungary"),
    "lv": ("🇱🇻", "Latvia"),
    "lt": ("🇱🇹", "Lithuania"),
    "lu": ("🇱🇺", "Luxembourg"),
    "mt": ("🇲🇹", "Malta"),
    "sk": ("🇸🇰", "Slovakia"),
    "si": ("🇸🇮", "Slovenia"),
    "ch": ("🇨🇭", "Switzerland (Thụy Sĩ)"),
    "no": ("🇳🇴", "Norway (Na Uy)"),
    "is": ("🇮🇸", "Iceland"),
    "li": ("🇱🇮", "Liechtenstein"),
    "kr": ("🇰🇷", "South Korea (Hàn Quốc)"),
    "hk": ("🇭🇰", "Hong Kong"),
    "tw": ("🇹🇼", "Taiwan (Đài Loan)"),
    "nz": ("🇳🇿", "New Zealand"),
    "ae": ("🇦🇪", "UAE"),
    "sa": ("🇸🇦", "Saudi Arabia"),
    "qa": ("🇶🇦", "Qatar"),
    "kw": ("🇰🇼", "Kuwait"),
    "om": ("🇴🇲", "Oman"),
    "bh": ("🇧🇭", "Bahrain"),
    "th": ("🇹🇭", "Thailand (Thái Lan)"),
    "id": ("🇮🇩", "Indonesia"),
    "my": ("🇲🇾", "Malaysia"),
    "in": ("🇮🇳", "India (Ấn Độ)"),
    "vn": ("🇻🇳", "Vietnam"),
}


def get_ovpn_search_dirs() -> list[str]:
    root_dir = os.path.dirname(os.path.abspath(__file__))
    parent_dir = os.path.dirname(root_dir)
    return [
        os.path.join(parent_dir, "OpenVPN"),
        os.path.join(root_dir, "OpenVPN"),
        VPN_DATA_DIR,
    ]


def list_ovpn_profiles() -> list[dict]:
    """Quét toàn bộ file .ovpn trong thư mục OpenVPN (ví dụ E:\\0 - MuseAI\\OpenVPN) để chọn nhanh 1 nước/máy."""
    found: list[dict] = []
    seen: set[str] = set()
    skip_names = {"active.ovpn", "run.ovpn"}
    for folder in get_ovpn_search_dirs():
        if not os.path.isdir(folder):
            continue
        try:
            names = sorted(os.listdir(folder), key=lambda x: x.lower())
        except OSError:
            continue
        for fname in names:
            low = fname.lower()
            if not low.endswith(".ovpn") or low in skip_names or re.match(r"^run_\d+\.ovpn$", low) or low in seen:
                continue
            full = os.path.join(folder, fname)
            if not os.path.isfile(full):
                continue
            seen.add(low)
            prefix = re.split(r"[._\- ]+", low)[0]
            flag, cname = _OVPN_COUNTRY_MAP.get(prefix, ("🌐", prefix.upper() or fname))
            label = f"{flag} {cname} ({fname})"
            found.append({"name": fname, "label": label, "code": prefix.upper(), "path": full})
    return found


def find_shared_ovpn_auth_file() -> str | None:
    """Tìm file auth.txt (2 dòng user/pass OpenVPN): ưu tiên data/vpn/auth.txt, fallback sang OpenVPN/auth.txt."""
    if os.path.isfile(OVPN_AUTH_FILE):
        return OVPN_AUTH_FILE
    for folder in get_ovpn_search_dirs():
        cand = os.path.join(folder, "auth.txt")
        if os.path.isfile(cand):
            return cand
    return None


def start_managed_openvpn(
    ovpn_content: str = "",
    filename: str = "",
    username: str = "",
    password: str = "",
    port: int | None = None,
    timeout: float = 30.0,
    profile_name: str = "",
    auto_connect: bool | None = None,
    profile_names: list[str] | None = None,
) -> dict:
    """Khởi chạy 1 hoặc nhiều tunnel openvpn.exe (tối đa MAX_VPN_TUNNELS=4 nước song song) ở chế độ cô lập hoàn toàn,
    gắn mỗi tunnel vào 1 cầu nối hma_proxy.py riêng (127.0.0.1:18888, 18889, 18890...) để tự chia đều TK qua nhiều IP."""
    global _ovpn_proc, _hma_proc, _hma_port, _hma_meta, _ovpn_starting
    import hma_proxy

    ovpn_exe = hma_proxy.find_openvpn_exe()
    if not ovpn_exe:
        raise RuntimeError(
            "Chưa cài OpenVPN chuẩn trên máy này. Chạy lệnh PowerShell (Admin): "
            "winget install --id OpenVPNTechnologies.OpenVPN -e --silent --accept-package-agreements --accept-source-agreements"
        )
    if not hma_proxy.is_admin():
        raise RuntimeError(
            "Cần chạy MuseAI bằng quyền Administrator để khởi chạy openvpn.exe trực tiếp "
            "(hoặc tự kết nối bằng OpenVPN GUI rồi bấm nút 'Nối card VPN đang bật')."
        )

    eth_ok, eth_err = hma_proxy.probe_ethernet_unblocked(0)
    if not eth_ok:
        raise RuntimeError(
            f"Card mạng gốc đang bị tường lửa WFP chặn ({eth_err}) — thường do app HMA Desktop vẫn đang bật. "
            "Hãy TẮT hẳn app HMA Desktop trước khi bật OpenVPN riêng cho MuseAI."
        )

    os.makedirs(VPN_DATA_DIR, exist_ok=True)
    meta = _read_vpn_meta()
    avail_profiles = list_ovpn_profiles()

    # Chuẩn bị danh sách (saved_name, raw_text) cần khởi chạy (1..MAX_VPN_TUNNELS)
    specs: list[tuple[str, str]] = []
    req_multi = [str(x).strip() for x in (profile_names or []) if str(x).strip()]
    req_multi = list(dict.fromkeys(req_multi))[:MAX_VPN_TUNNELS]

    raw_text_in = (ovpn_content or "").strip()
    saved_name_in = (filename or "").strip()
    prof_req = (profile_name or "").strip()

    if req_multi and not raw_text_in:
        for pn in req_multi:
            pm = next((p for p in avail_profiles if p["name"].lower() == pn.lower()), None)
            if not pm:
                raise RuntimeError(f"Không tìm thấy profile OpenVPN '{pn}' trong thư mục OpenVPN.")
            with open(pm["path"], "r", encoding="utf-8", errors="replace") as f:
                specs.append((pm["name"], f.read()))
    elif raw_text_in:
        specs.append((saved_name_in or "active.ovpn", raw_text_in))
    elif prof_req:
        pm = next((p for p in avail_profiles if p["name"].lower() == prof_req.lower()), None)
        if not pm:
            raise RuntimeError(f"Không tìm thấy profile OpenVPN '{prof_req}' trong thư mục OpenVPN.")
        with open(pm["path"], "r", encoding="utf-8", errors="replace") as f:
            specs.append((pm["name"], f.read()))
    else:
        saved_multi = [str(x).strip() for x in (meta.get("ovpn_profiles_selected") or []) if str(x).strip()]
        for pn in saved_multi[:MAX_VPN_TUNNELS]:
            pm = next((p for p in avail_profiles if p["name"].lower() == pn.lower()), None)
            if pm:
                with open(pm["path"], "r", encoding="utf-8", errors="replace") as f:
                    specs.append((pm["name"], f.read()))
        if not specs and os.path.isfile(OVPN_RAW_FILE):
            with open(OVPN_RAW_FILE, "r", encoding="utf-8", errors="replace") as f:
                specs.append((saved_name_in or meta.get("ovpn_filename") or "active.ovpn", f.read()))

    if not specs:
        raise RuntimeError(f"Chưa chọn file .ovpn (chọn 1–{MAX_VPN_TUNNELS} nước trong danh sách hoặc bấm Chọn file .ovpn)")

    # Lưu cấu hình nước đã chọn cho lần mở app sau
    with open(OVPN_RAW_FILE, "w", encoding="utf-8", newline="\n") as f:
        f.write(specs[0][1].strip() + "\n")
    selected_names = [s[0] for s in specs]
    _write_vpn_meta(
        ovpn_filename=selected_names[0],
        ovpn_profiles_selected=selected_names if (req_multi or not raw_text_in) else [],
    )

    user_clean = (username or "").replace("\r", "").replace("\n", "").strip()
    pass_clean = (password or "").replace("\r", "").replace("\n", "")
    auth_path: str | None = None
    if user_clean and pass_clean:
        with open(OVPN_AUTH_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(f"{user_clean}\n{pass_clean}\n")
        auth_path = OVPN_AUTH_FILE
    else:
        auth_path = find_shared_ovpn_auth_file()

    if auto_connect is not None:
        _update_settings(ovpn_auto_connect=bool(auto_connect))

    # Kiểm tra & chuẩn hoá toàn bộ file .ovpn trước khi tắt VPN cũ
    prepared: list[tuple[str, str, dict]] = []
    for pname, raw_text in specs:
        clean_ovpn, ovpn_info = hma_proxy.sanitize_ovpn_config(raw_text, strip_auth_user_pass=bool(auth_path))
        if ovpn_info.get("needs_auth") and not auth_path:
            raise RuntimeError(
                f"File '{pname}' yêu cầu Username & Password OpenVPN — nhập tài khoản VPN vào 2 ô bên cạnh rồi bấm Kết nối lại."
            )
        prepared.append((pname, clean_ovpn, ovpn_info))

    # Khóa _ovpn_starting để các luồng nền (health sweep / load_proxies) không chen vào gọi start_hma_bridge giữa chừng
    with _hma_lock:
        _ovpn_starting = True
    try:
        # Dừng cầu nối / VPN cũ của RIÊNG bản này trước, rồi mới quét card ovpn-dco còn trống
        # (tuyệt đối không tranh card đang được bản MuseAI khác sử dụng!)
        stop_hma_bridge(restore_routes=False, stop_managed=True)
        time.sleep(0.45)

        busy_ads = [
            a for a in hma_proxy.list_ipv4_adapters()
            if a.get("ip") and "openvpn" in f"{a.get('name', '')} {a.get('description', '')}".lower()
        ]
        busy_dco = {str(a.get("name") or "").strip().lower() for a in busy_ads}
        busy_if_indices = {int(a["if_index"]) for a in busy_ads if a.get("if_index")}
        all_dco = hma_proxy.ensure_ovpn_dco_adapters(len(busy_dco) + len(prepared), openvpn_exe=ovpn_exe)
        dco_nodes = [n for n in all_dco if n.strip().lower() not in busy_dco][:len(prepared)]
        if len(prepared) > 1 or busy_dco:
            log.info("🛡️ [OpenVPN Multi-Tunnel] Đã chọn %d/%d card ovpn-dco trống (bỏ qua %d card bận): %s",
                     len(dco_nodes), len(prepared), len(busy_dco), ", ".join(dco_nodes) or "(trống)")

        base_port = int(port or get_hma_port_pref() or DEFAULT_HMA_PORT)
        flags = 0x08000000 if os.name == "nt" else 0
        started_tunnels: list[dict] = []
        failed_tunnels: list[dict] = []
        used_if_indices: set[int] = set(busy_if_indices)
        used_ports: set[int] = set()

        before_if_indices = {
            int(a["if_index"])
            for a in hma_proxy.list_ipv4_adapters()
            if a.get("ip") and a.get("if_index")
        }
        before_pairs = {
            (int(a["if_index"]), str(a.get("ip") or ""))
            for a in hma_proxy.list_ipv4_adapters()
            if a.get("ip") and a.get("if_index")
        }

        # Pha 1: Khởi chạy SONG SONG toàn bộ tiến trình openvpn.exe (mỗi nước gắn 1 card ovpn-dco riêng qua --dev-node)
        # -> mở 8 tunnel chỉ mất ~18-25s thay vì nối tuần tự 8 × 20s = ~160s!
        launched: list[dict] = []
        for idx, (pname, clean_ovpn, ovpn_info) in enumerate(prepared):
            run_file = OVPN_RUN_FILE if idx == 0 else os.path.join(VPN_DATA_DIR, f"run_{idx}.ovpn")
            log_file = OVPN_LOG_FILE if idx == 0 else os.path.join(VPN_DATA_DIR, f"openvpn_{idx}.log")
            with open(run_file, "w", encoding="utf-8", newline="\n") as f:
                f.write(clean_ovpn)
            try:
                with open(log_file, "w", encoding="utf-8") as f:
                    f.write("")
            except OSError:
                log_file = os.path.join(VPN_DATA_DIR, f"openvpn_{idx}_{int(time.time())}.log")

            dev_node = dco_nodes[idx] if idx < len(dco_nodes) else ""
            cmd = hma_proxy.build_openvpn_command(ovpn_exe, run_file, log_file, auth_path, dev_node=dev_node)
            proc = subprocess.Popen(
                cmd,
                cwd=VPN_DATA_DIR,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            launched.append({
                "idx": idx,
                "pname": pname,
                "ovpn_info": ovpn_info,
                "dev_node": dev_node,
                "log_file": log_file,
                "proc": proc,
                "connected": False,
                "err": "",
            })
            if idx + 1 < len(prepared):
                time.sleep(0.25)

        # Pha 2: Chờ song song toàn bộ tunnel hoàn tất bắt tay TLS/DCO
        deadline = time.time() + max(12.0, float(timeout))
        while time.time() < deadline:
            pending = 0
            for item in launched:
                if item["connected"] or item["err"]:
                    continue
                log_txt = _tail_text_file(item["log_file"], max_lines=60)
                if item["proc"].poll() is not None:
                    item["err"] = f"OpenVPN dừng sớm (mã {item['proc'].returncode}): {_summarize_ovpn_error(log_txt)}"
                    continue
                if "Initialization Sequence Completed" in log_txt:
                    item["connected"] = True
                    continue
                pending += 1
            if pending == 0:
                break
            time.sleep(0.4)

        for item in launched:
            if not item["connected"] and not item["err"]:
                log_txt = _tail_text_file(item["log_file"], max_lines=60)
                item["err"] = f"Quá thời gian kết nối OpenVPN ({int(timeout)}s): {_summarize_ovpn_error(log_txt)}"

        # Pha 3: Ghép card IPv4, cô lập route & mở cầu nối hma_proxy.py cho các tunnel đã kết nối thành công
        for item in launched:
            idx = item["idx"]
            pname = item["pname"]
            ovpn_info = item["ovpn_info"]
            dev_node = item["dev_node"]
            proc = item["proc"]

            if item["err"]:
                _terminate_proc_safe(proc)
                failed_tunnels.append({"profile": pname, "error": item["err"]})
                log.warning("🛡️ [OpenVPN Tunnel #%d] %s thất bại: %s", idx + 1, pname, item["err"])
                continue

            # Chờ Windows cấp IPv4 cho đúng card dev_node (hoặc card OpenVPN mới mở, tuyệt đối không đụng used_if_indices)
            chosen_ad = None
            ad_deadline = time.time() + 8.0
            want_node_low = dev_node.strip().lower()
            while time.time() < ad_deadline:
                cur_ads = hma_proxy.list_ipv4_adapters()
                # Ưu tiên khớp chính xác tên card --dev-node vừa gán
                if want_node_low:
                    for a in cur_ads:
                        if not a.get("ip") or not a.get("if_index"):
                            continue
                        a_idx = int(a["if_index"])
                        if a_idx in used_if_indices:
                            continue
                        if str(a.get("name") or "").strip().lower() == want_node_low:
                            chosen_ad = a
                            break
                if chosen_ad is not None:
                    break
                for a in cur_ads:
                    if not a.get("ip") or not a.get("if_index"):
                        continue
                    a_idx = int(a["if_index"])
                    if a_idx in used_if_indices:
                        continue
                    blob = f"{a.get('name', '')} {a.get('description', '')}"
                    if hma_proxy._HMA_DESKTOP_RE.search(blob) or hma_proxy._NON_VPN_EXCLUDE_RE.search(blob):
                        continue
                    if a_idx not in before_if_indices and hma_proxy._STANDARD_VPN_RE.search(blob):
                        chosen_ad = a
                        break
                if chosen_ad is not None:
                    break
                # Trường hợp card cũ đã tồn tại nhưng vừa nhận IP mới
                for a in cur_ads:
                    if not a.get("ip") or not a.get("if_index"):
                        continue
                    a_idx = int(a["if_index"])
                    if a_idx in used_if_indices:
                        continue
                    blob = f"{a.get('name', '')} {a.get('description', '')}"
                    if hma_proxy._HMA_DESKTOP_RE.search(blob) or hma_proxy._NON_VPN_EXCLUDE_RE.search(blob):
                        continue
                    if (a_idx, str(a["ip"])) not in before_pairs and hma_proxy._STANDARD_VPN_RE.search(blob):
                        chosen_ad = a
                        break
                if chosen_ad is not None:
                    break
                # Fallback cho tunnel đầu tiên nếu card đã có sẵn IP trước đó (nhưng không thuộc bản MuseAI khác)
                if idx == 0 and not (used_if_indices - busy_if_indices):
                    det_std = hma_proxy.detect_hma_adapter(dev_node)
                    if (
                        det_std.get("found")
                        and det_std.get("match_kind") in ("preferred", "standard_vpn")
                        and int((det_std.get("adapter") or {}).get("if_index") or 0) not in used_if_indices
                    ):
                        chosen_ad = det_std["adapter"]
                        break
                time.sleep(0.4)

            if chosen_ad is None:
                _terminate_proc_safe(proc)
                err_msg = f"OpenVPN đã kết nối nhưng không thấy card mạng ảo IPv4 mới ({dev_node or 'OpenVPN DCO'})"
                failed_tunnels.append({"profile": pname, "error": err_msg})
                log.warning("🛡️ [OpenVPN Tunnel #%d] %s: %s", idx + 1, pname, err_msg)
                continue

            if_idx = int(chosen_ad["if_index"])
            local_ip = str(chosen_ad["ip"])
            det_ad = hma_proxy.detect_hma_adapter(str(chosen_ad.get("name") or ""), preferred_if_index=if_idx)
            isolated = not bool(det_ad.get("hijacking_system"))
            if det_ad.get("hijacking_system") or not det_ad.get("has_default_route"):
                ok_iso, iso_err = hma_proxy.isolate_hma_routes(if_idx, allow_uac=True)
                if not ok_iso:
                    _terminate_proc_safe(proc)
                    failed_tunnels.append({"profile": pname, "error": f"Không tách được route VPN: {iso_err}"})
                    continue
                time.sleep(0.35)
                det_ad2 = hma_proxy.detect_hma_adapter(str(chosen_ad.get("name") or ""), preferred_if_index=if_idx)
                if det_ad2.get("found") and det_ad2.get("adapter"):
                    chosen_ad = det_ad2["adapter"]
                    local_ip = str(chosen_ad["ip"])
                    isolated = not bool(det_ad2.get("hijacking_system"))
                else:
                    isolated = True

            req_port = base_port + idx
            while req_port in used_ports:
                req_port += 1
            try:
                bproc, actual_port = _spawn_hma_bridge_proc(
                    if_idx=if_idx,
                    local_ip=local_ip,
                    adapter_name=str(chosen_ad.get("name") or ""),
                    req_port=req_port,
                    isolate=True,
                )
            except Exception as be:
                _terminate_proc_safe(proc)
                failed_tunnels.append({"profile": pname, "error": str(be)})
                continue

            used_if_indices.add(if_idx)
            used_ports.add(actual_port)
            code = re.split(r"[._\- ]+", pname.lower())[0].upper()
            t_rec = {
                "profile": pname,
                "code": code,
                "ovpn_proc": proc,
                "bridge_proc": bproc,
                "port": actual_port,
                "proxy": f"127.0.0.1:{actual_port}",
                "if_index": if_idx,
                "local_ip": local_ip,
                "adapter": chosen_ad,
                "isolated": isolated,
                "remotes": ovpn_info.get("remotes") or [],
                "started_at": int(time.time()),
            }
            started_tunnels.append(t_rec)
            log.info(
                "🛡️ [OpenVPN Tunnel #%d] %s -> 127.0.0.1:%d (%s, ifIndex=%d, IP ảo=%s, isolated=%s)",
                len(started_tunnels), pname, actual_port, chosen_ad.get("name"), if_idx, local_ip, isolated,
            )

        if not started_tunnels:
            err_summary = "; ".join(f"{x['profile']}: {x['error']}" for x in failed_tunnels) or "Không mở được tunnel OpenVPN nào"
            raise RuntimeError(err_summary)

        first = started_tunnels[0]
        with _hma_lock:
            _vpn_tunnels.clear()
            _vpn_tunnels.extend(started_tunnels)
            _ovpn_proc = first["ovpn_proc"]
            _hma_proc = first["bridge_proc"]
            _hma_port = first["port"]
            _hma_meta = {
                "if_index": first["if_index"],
                "local_ip": first["local_ip"],
                "adapter": first["adapter"],
                "isolated": first["isolated"],
                "started_at": first["started_at"],
                "updated_at": int(time.time()),
            }
        clear_unhealthy_proxies()
    finally:
        with _hma_lock:
            _ovpn_starting = False

    _update_settings(hma_port=first["port"])
    _ensure_ovpn_watchdog_started()
    public_tunnels = [
        {
            "profile": t["profile"],
            "code": t["code"],
            "port": t["port"],
            "proxy": t["proxy"],
            "if_index": t["if_index"],
            "local_ip": t["local_ip"],
            "adapter": t["adapter"],
            "isolated": t["isolated"],
        }
        for t in started_tunnels
    ]
    return {
        "ok": True,
        "running": True,
        "port": first["port"],
        "ports": [t["port"] for t in started_tunnels],
        "proxy": first["proxy"],
        "proxies": [t["proxy"] for t in started_tunnels],
        "adapter": first["adapter"],
        "isolated": all(t["isolated"] for t in started_tunnels),
        "is_admin": hma_proxy.is_admin(),
        "vpn_mode": "managed_openvpn_multi" if len(started_tunnels) > 1 else "managed_openvpn",
        "ovpn_filename": first["profile"],
        "ovpn_profiles_selected": [t["profile"] for t in started_tunnels],
        "tunnels": public_tunnels,
        "failed_tunnels": failed_tunnels,
        "remotes": first["remotes"],
        "message": (
            f"Đã mở {len(started_tunnels)} tunnel OpenVPN song song ("
            + ", ".join(f"{t['code']}:{t['port']}" for t in started_tunnels) + ")"
            if len(started_tunnels) > 1
            else f"Đã bật OpenVPN ({first['profile']}) tại {first['proxy']}"
        ),
    }


def start_managed_wireguard(
    wg_content: str = "",
    filename: str = "",
    port: int | None = None,
    timeout: float = 20.0,
) -> dict:
    """Chuẩn hoá file WireGuard (.conf) (đổi 0.0.0.0/0 -> 0.0.0.0/1, 128.0.0.0/1, bỏ DNS để tắt WFP Kill-Switch),
    bật tunnel service museai_wg, cô lập route và gắn cầu nối 127.0.0.1:18888 chỉ riêng cho MuseAI."""
    global _wg_service_installed
    import hma_proxy

    wg_exe = hma_proxy.find_wireguard_exe()
    if not wg_exe:
        raise RuntimeError(
            "Chưa cài WireGuard chuẩn trên máy này. Chạy lệnh PowerShell (Admin): "
            "winget install --id WireGuard.WireGuard -e --silent --accept-package-agreements --accept-source-agreements"
        )
    if not hma_proxy.is_admin():
        raise RuntimeError(
            "Cần chạy MuseAI bằng quyền Administrator để bật dịch vụ WireGuard trực tiếp "
            "(hoặc dùng nút chuẩn hoá .conf rồi nhập vào app WireGuard GUI và bấm 'Nối card VPN đang bật')."
        )

    eth_ok, eth_err = hma_proxy.probe_ethernet_unblocked(0)
    if not eth_ok:
        raise RuntimeError(
            f"Card mạng gốc đang bị tường lửa WFP chặn ({eth_err}) — thường do app HMA Desktop vẫn đang bật. "
            "Hãy TẮT hẳn app HMA Desktop trước khi bật WireGuard riêng cho MuseAI."
        )

    os.makedirs(VPN_DATA_DIR, exist_ok=True)
    meta = _read_vpn_meta()
    raw_text = (wg_content or "").strip()
    saved_name = (filename or "").strip()
    if raw_text:
        clean_conf, wg_info = hma_proxy.sanitize_wireguard_conf(raw_text)
        with open(WG_CONF_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(clean_conf)
        saved_name = saved_name or "museai_wg.conf"
        _write_vpn_meta(wg_filename=saved_name)
    elif os.path.isfile(WG_CONF_FILE):
        with open(WG_CONF_FILE, "r", encoding="utf-8", errors="replace") as f:
            clean_conf, wg_info = hma_proxy.sanitize_wireguard_conf(f.read())
        with open(WG_CONF_FILE, "w", encoding="utf-8", newline="\n") as f:
            f.write(clean_conf)
        saved_name = saved_name or meta.get("wg_filename") or "museai_wg.conf"
    else:
        raise RuntimeError("Chưa chọn file WireGuard .conf")

    stop_hma_bridge(restore_routes=False, stop_managed=True)
    time.sleep(0.4)

    flags = 0x08000000 if os.name == "nt" else 0
    r = subprocess.run(
        [wg_exe, "/installtunnelservice", WG_CONF_FILE],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=flags,
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip() or f"mã {r.returncode}"
        raise RuntimeError(f"Không khởi động được WireGuard tunnel service ({err})")

    with _hma_lock:
        _wg_service_installed = True

    chosen_ad = None
    deadline = time.time() + max(8.0, float(timeout))
    while time.time() < deadline:
        det = hma_proxy.detect_hma_adapter(WG_TUNNEL_NAME)
        if det.get("found") and det.get("adapter") and WG_TUNNEL_NAME in str(det["adapter"].get("name") or "").lower():
            chosen_ad = det["adapter"]
            break
        time.sleep(0.4)

    if chosen_ad is None:
        stop_managed_vpn()
        raise RuntimeError(f"Đã cài dịch vụ WireGuard '{WG_TUNNEL_NAME}' nhưng card mạng ảo không lên IP trong {int(timeout)}s.")

    try:
        br = start_hma_bridge(
            adapter_name=str(chosen_ad.get("name") or WG_TUNNEL_NAME),
            port=port,
            isolate=True,
            allow_uac=True,
            persist_adapter=False,
        )
    except Exception:
        stop_managed_vpn()
        raise

    br["vpn_mode"] = "managed_wireguard"
    br["wg_filename"] = saved_name
    br["wg_info"] = wg_info
    log.info("🛡️ [WireGuard] Kết nối cô lập thành công (%s) -> bridge %s", saved_name, br.get("proxy"))
    return br


def stop_hma_bridge(restore_routes: bool = False, stop_managed: bool = True, kill_orphans: bool = True) -> dict:
    """Dừng toàn bộ cầu nối VPN cục bộ (đơn lẻ & Multi-Tunnel) và dừng openvpn.exe / WireGuard tunnel do MuseAI bật."""
    global _hma_proc, _hma_port, _hma_meta
    if_idx = None
    bridge_procs: list[subprocess.Popen] = []
    with _hma_lock:
        if_idx = _hma_meta.get("if_index")
        if _hma_proc is not None:
            bridge_procs.append(_hma_proc)
        for t in _vpn_tunnels:
            bp = t.get("bridge_proc")
            if bp is not None:
                bridge_procs.append(bp)
                t["bridge_proc"] = None
        _hma_proc = None
        _hma_port = None
        _hma_meta = {}

    seen_bp: set[int] = set()
    for bp in bridge_procs:
        pid = getattr(bp, "pid", 0) or 0
        if pid and pid in seen_bp:
            continue
        if pid:
            seen_bp.add(pid)
        _terminate_proc_safe(bp)

    managed_res = stop_managed_vpn(kill_orphans=kill_orphans) if stop_managed else {"stopped_ovpn": False, "stopped_wg": False}
    with _hma_lock:
        _vpn_tunnels.clear()

    restored = False
    if restore_routes and if_idx and not (managed_res["stopped_ovpn"] or managed_res["stopped_wg"]):
        try:
            import hma_proxy
            restored, _ = hma_proxy.restore_hma_routes(int(if_idx), allow_uac=False)
        except Exception:
            pass
    log.info(
        "🛡️ [VPN Local] Đã dừng %d cầu nối cục bộ (restore_routes=%s, stopped_ovpn=%s, stopped_wg=%s)",
        len(seen_bp),
        restored,
        managed_res["stopped_ovpn"],
        managed_res["stopped_wg"],
    )
    return {
        "ok": True,
        "running": False,
        "restored_routes": restored,
        "stopped_ovpn": managed_res["stopped_ovpn"],
        "stopped_wg": managed_res["stopped_wg"],
    }


def get_hma_status(check_ip: bool = False) -> dict:
    """Trạng thái cầu nối VPN cục bộ (đơn lẻ & Multi-Tunnel) + kiểm tra OpenVPN/WireGuard, card mạng ảo và IP."""
    import concurrent.futures
    import hma_proxy

    det = hma_proxy.detect_hma_adapter(get_hma_adapter_pref())
    ovpn_exe = hma_proxy.find_openvpn_exe()
    wg_exe = hma_proxy.find_wireguard_exe()
    meta_file = _read_vpn_meta()
    with _hma_lock:
        live_tunnels = list(_live_vpn_tunnels_unlocked())
        proxies = _active_vpn_proxies_unlocked()
        ports = _active_vpn_ports_unlocked()
        running = bool(ports)
        port = ports[0] if ports else None
        meta = dict(_hma_meta)
        ovpn_running = _ovpn_is_running_unlocked()
        wg_running = bool(_wg_service_installed)
    proxy_str = proxies[0] if proxies else ""
    profiles = list_ovpn_profiles()
    saved_multi = [str(x).strip() for x in (meta_file.get("ovpn_profiles_selected") or []) if str(x).strip()]
    tunnels_out: list[dict] = [
        {
            "profile": t.get("profile") or "",
            "code": t.get("code") or "",
            "port": t.get("port"),
            "proxy": t.get("proxy") or f"127.0.0.1:{t.get('port')}",
            "if_index": t.get("if_index"),
            "local_ip": t.get("local_ip") or "",
            "adapter": t.get("adapter"),
            "isolated": bool(t.get("isolated", True)),
            "public_ip": t.get("public_ip"),
            "error": None,
        }
        for t in live_tunnels
    ]
    out = {
        "ok": True,
        "running": running,
        "port": port,
        "ports": ports,
        "proxy": proxy_str,
        "proxies": proxies,
        "tunnels": tunnels_out,
        "tunnel_count": len(tunnels_out) if tunnels_out else (1 if running else 0),
        "max_tunnels": MAX_VPN_TUNNELS,
        "provider_active": get_provider() == PROVIDER_HMA and is_proxy_enabled(),
        "is_admin": hma_proxy.is_admin(),
        "openvpn_installed": bool(ovpn_exe),
        "openvpn_path": ovpn_exe or "",
        "wireguard_installed": bool(wg_exe),
        "wireguard_path": wg_exe or "",
        "managed_ovpn_running": ovpn_running,
        "managed_wg_running": wg_running,
        "ovpn_saved_name": (meta_file.get("ovpn_filename") or "active.ovpn") if os.path.isfile(OVPN_RAW_FILE) else "",
        "ovpn_saved_profiles": saved_multi,
        "ovpn_has_auth": bool(find_shared_ovpn_auth_file()),
        "ovpn_auto_connect": bool(_read_settings().get("ovpn_auto_connect", False)),
        "ovpn_profiles": [{"name": p["name"], "label": p["label"], "code": p["code"]} for p in profiles],
        "wg_saved_name": (meta_file.get("wg_filename") or "museai_wg.conf") if os.path.isfile(WG_CONF_FILE) else "",
        "adapter_found": bool(det.get("found") or live_tunnels),
        "adapter": det.get("adapter") or meta.get("adapter"),
        "match_kind": det.get("match_kind") or ("multi_tunnel" if live_tunnels else ""),
        "is_hma_desktop_app": bool(det.get("is_hma_desktop_app")),
        "hijacking_system": bool(det.get("hijacking_system")),
        "isolated": bool((det.get("found") and not det.get("hijacking_system")) or (live_tunnels and all(t.get("isolated") for t in live_tunnels))),
        "all_adapters": det.get("all_adapters") or [],
        "reason": det.get("reason") or "",
        "hma_ip": None,
        "host_ip": None,
        "hma_error": None,
    }
    if check_ip:
        try:
            r_host = requests.get("https://api.ipify.org?format=json", timeout=5)
            if r_host.status_code == 200:
                out["host_ip"] = r_host.json().get("ip")
        except Exception:
            pass
        if tunnels_out:
            def _check_one(item: dict) -> None:
                ok_p, ip_or_err = test_proxy(item["proxy"], timeout=7.0)
                if ok_p:
                    item["public_ip"] = ip_or_err
                else:
                    item["error"] = ip_or_err
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(tunnels_out))) as ex:
                list(ex.map(_check_one, tunnels_out))
            # Lưu lại public_ip vào RAM để trạng thái lần sau có sẵn
            with _hma_lock:
                by_port = {int(x["port"]): x.get("public_ip") for x in tunnels_out if x.get("port")}
                for t in _vpn_tunnels:
                    if int(t.get("port") or 0) in by_port and by_port[int(t["port"])]:
                        t["public_ip"] = by_port[int(t["port"])]
            ips_ok = [x["public_ip"] for x in tunnels_out if x.get("public_ip")]
            if ips_ok:
                out["hma_ip"] = " | ".join(ips_ok) if len(ips_ok) > 1 else ips_ok[0]
            else:
                out["hma_error"] = tunnels_out[0].get("error") or "Không kiểm tra được IP qua tunnel"
        elif proxy_str:
            ok_p, ip_or_err = test_proxy(proxy_str, timeout=7.0)
            if ok_p:
                out["hma_ip"] = ip_or_err
            else:
                out["hma_error"] = ip_or_err
    return out


_ovpn_watchdog_started = False
_ovpn_watchdog_lock = threading.Lock()
_vpn_reconnect_callbacks: list = []


def register_vpn_reconnect_callback(fn) -> None:
    """Đăng ký hàm dọn phiên trình duyệt (vd: engine.close_all_sessions) khi watchdog tự nối lại OpenVPN."""
    if callable(fn) and fn not in _vpn_reconnect_callbacks:
        _vpn_reconnect_callbacks.append(fn)


_BAD_PROXIES_LOCK = threading.Lock()
_BAD_PROXIES_UNTIL: dict[str, float] = {}
_REGION_UNAVAIL_STREAK: dict[str, int] = {}


def _norm_proxy_quarantine_key(proxy_str: str | None) -> str:
    s = (proxy_str or "").strip()
    if not s:
        return ""
    for pref in ("http://", "https://", "socks5://", "socks5h://"):
        if s.lower().startswith(pref):
            s = s[len(pref):]
            break
    return s.rstrip("/").lower()


def mark_proxy_unhealthy(proxy_str: str | None, seconds: float = 90.0) -> None:
    """Cách ly tạm cổng/proxy lỗi SSL hoặc đứt tunnel để _resolve_noise_proxy né ngay sang tunnel sống."""
    key = _norm_proxy_quarantine_key(proxy_str)
    if not key:
        return
    until = time.monotonic() + max(10.0, float(seconds or 90.0))
    with _BAD_PROXIES_LOCK:
        prev = _BAD_PROXIES_UNTIL.get(key, 0.0)
        if until > prev:
            _BAD_PROXIES_UNTIL[key] = until


def mark_proxy_healthy(proxy_str: str | None) -> None:
    key = _norm_proxy_quarantine_key(proxy_str)
    if not key:
        return
    with _BAD_PROXIES_LOCK:
        _BAD_PROXIES_UNTIL.pop(key, None)
        _REGION_UNAVAIL_STREAK.pop(key, None)


def record_proxy_region_unavail(
    proxy_str: str | None,
    threshold: int = 4,
    quarantine_s: float = 1800.0,
) -> bool:
    """Ghi nhận proxy/tunnel VPN trả `status=unavailable` từ muse.ai/api/session (VD: IP vùng EU/DE bị Muse chặn).
    1 lần lỗi chỉ xoay luồng sang tunnel khác; chạm `threshold` lần liên tiếp không thành công -> cách ly `quarantine_s` giây."""
    key = _norm_proxy_quarantine_key(proxy_str)
    if not key:
        return False
    lim = max(2, int(threshold or 4))
    dur = max(120.0, float(quarantine_s or 1800.0))
    quarantined = False
    with _BAD_PROXIES_LOCK:
        cnt = _REGION_UNAVAIL_STREAK.get(key, 0) + 1
        _REGION_UNAVAIL_STREAK[key] = cnt
        if cnt >= lim:
            until = time.monotonic() + dur
            prev = _BAD_PROXIES_UNTIL.get(key, 0.0)
            if until > prev:
                _BAD_PROXIES_UNTIL[key] = until
            _REGION_UNAVAIL_STREAK[key] = 0
            quarantined = True
    if quarantined:
        logger.warning(
            "🚫 [VPN Region Guard] Proxy/Tunnel %s liên tiếp trả status=unavailable (%d lần) -> tự cách ly %.0f phút!",
            key,
            lim,
            dur / 60.0,
        )
    return quarantined


def record_proxy_region_ok(proxy_str: str | None) -> None:
    """Reset bộ đếm status=unavailable khi proxy/tunnel gọi muse.ai/api/session nhận vm_id thành công."""
    key = _norm_proxy_quarantine_key(proxy_str)
    if not key:
        return
    with _BAD_PROXIES_LOCK:
        _REGION_UNAVAIL_STREAK.pop(key, None)


def clear_unhealthy_proxies() -> None:
    with _BAD_PROXIES_LOCK:
        _BAD_PROXIES_UNTIL.clear()
        _REGION_UNAVAIL_STREAK.clear()


def filter_healthy_proxies(proxies: list[str], exclude: str | None = None) -> list[str]:
    """Lọc bỏ các proxy/tunnel đang bị cách ly lỗi TLS; chỉ fallback về đủ danh sách nếu tất cả đều đang bị đánh dấu."""
    if not proxies:
        return []
    now_m = time.monotonic()
    ex_key = _norm_proxy_quarantine_key(exclude)
    with _BAD_PROXIES_LOCK:
        expired = [k for k, u in _BAD_PROXIES_UNTIL.items() if u <= now_m]
        for k in expired:
            _BAD_PROXIES_UNTIL.pop(k, None)
        bad_keys = set(_BAD_PROXIES_UNTIL.keys())
    healthy = [
        p for p in proxies
        if _norm_proxy_quarantine_key(p) not in bad_keys
        and (not ex_key or _norm_proxy_quarantine_key(p) != ex_key)
    ]
    if healthy:
        return healthy
    if ex_key:
        non_ex = [p for p in proxies if _norm_proxy_quarantine_key(p) != ex_key]
        if non_ex:
            return non_ex
    return list(proxies)


def _probe_local_proxy_tunnel(port: int, timeout: float = 5.0) -> bool:
    """Thử mở TCP CONNECT + bắt tay TLS thật qua cầu nối 127.0.0.1:<port> tới 1.1.1.1:443 / 8.8.8.8:443
    để phát hiện cả tunnel ovpn-dco kẹt TCP lẫn chết TLS ngầm (SSL_ERROR_SYSCALL)."""
    import socket
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for host in ("1.1.1.1", "8.8.8.8"):
        target = f"{host}:443"
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        tls_sock = None
        try:
            s.connect(("127.0.0.1", int(port)))
            req = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii")
            s.sendall(req)
            resp = s.recv(128)
            if not resp.startswith((b"HTTP/1.1 200", b"HTTP/1.0 200")):
                continue
            tls_sock = ctx.wrap_socket(s, server_hostname=host)
            tls_sock.do_handshake()
            return True
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                if tls_sock is not None:
                    tls_sock.close()
                else:
                    s.close()
            except OSError:
                pass
    return False


def _host_internet_alive(timeout: float = 3.5) -> bool:
    """Kiểm tra nhanh mạng gốc Ethernet còn thông không (tránh bật/tắt VPN vô ích khi mất mạng nhà)."""
    import socket
    for ip in ("1.1.1.1", "8.8.8.8"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect((ip, 443))
            return True
        except OSError:
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
    return False


def _ovpn_liveness_watchdog() -> None:
    """Watchdog nền kiểm tra lưu thông thật của các tunnel OpenVPN quản lý mỗi 20s.

    Trên Windows, driver ovpn-dco đôi khi treo data channel ngầm (không in lỗi vào openvpn.log,
    IP ảo vẫn còn nhưng toàn bộ gói tin timeout). Nếu 1 tunnel mất lưu thông 3 lần liên tiếp (~60s)
    trong khi mạng gốc vẫn thông -> tự kết nối lại OpenVPN, chia lại tài khoản và đóng phiên Chrome cũ.
    """
    fail_streak = 0
    last_reconnect_at = 0.0
    while True:
        time.sleep(20.0)
        try:
            if not is_proxy_enabled() or get_provider() != PROVIDER_HMA:
                fail_streak = 0
                continue
            with _hma_lock:
                if _ovpn_starting or not _vpn_tunnels:
                    fail_streak = 0
                    continue
                snapshot = [
                    {
                        "profile": t.get("profile") or "",
                        "code": t.get("code") or "?",
                        "port": int(t.get("port") or 0),
                        "ovpn_proc": t.get("ovpn_proc"),
                        "bridge_proc": t.get("bridge_proc"),
                    }
                    for t in _vpn_tunnels
                ]
            dead: list[str] = []
            for t in snapshot:
                op = t["ovpn_proc"]
                bp = t["bridge_proc"]
                port = t["port"]
                px_local = f"127.0.0.1:{port}" if port > 0 else ""
                if op is None or op.poll() is not None or bp is None or bp.poll() is not None or port <= 0:
                    if px_local:
                        mark_proxy_unhealthy(px_local, seconds=120.0)
                    dead.append(f"{t['code']}:{port}(proc-dead)")
                elif not _probe_local_proxy_tunnel(port, timeout=5.0):
                    mark_proxy_unhealthy(px_local, seconds=90.0)
                    dead.append(f"{t['code']}:{port}(tls-fail)")
                else:
                    mark_proxy_healthy(px_local)
            if not dead:
                fail_streak = 0
                continue
            fail_streak += 1
            log.warning(
                "🛡️ [OpenVPN Watchdog] Tunnel mất lưu thông (%d/3): %s",
                fail_streak, ", ".join(dead),
            )
            if fail_streak < 3:
                continue
            now_m = time.monotonic()
            if (now_m - last_reconnect_at) < 90.0:
                continue
            if not _host_internet_alive(timeout=3.5):
                log.warning("🛡️ [OpenVPN Watchdog] Mạng gốc Ethernet cũng đang mất kết nối -> tạm chờ, chưa khởi động lại VPN")
                fail_streak = 1
                continue
            profiles = [t["profile"] for t in snapshot if t["profile"]]
            last_reconnect_at = now_m
            fail_streak = 0
            log.warning(
                "🛡️ [OpenVPN Watchdog] Tunnel kẹt ngầm 3 lần liên tiếp (%s) -> tự động kết nối lại OpenVPN (%s)...",
                ", ".join(dead), ", ".join(profiles) or "saved",
            )
            br = start_managed_openvpn(profile_names=profiles or None, timeout=30.0)
            proxies = br.get("proxies") or ([br["proxy"]] if br.get("proxy") else [])
            ok_ips = []
            for px in proxies:
                ok_p, ip_or_err = test_proxy(px, timeout=10.0)
                if ok_p:
                    ok_ips.append(f"{px}->{ip_or_err}")
            sync_all_accounts_with_homeproxy(rebalance=True)
            for cb in list(_vpn_reconnect_callbacks):
                try:
                    cb()
                except Exception as cb_exc:  # noqa: BLE001
                    log.debug("OpenVPN watchdog callback error: %s", cb_exc)
            log.info(
                "🛡️ [OpenVPN Watchdog] Đã tự hồi phục %d tunnel thành công: %s",
                len(ok_ips), ", ".join(ok_ips) or ", ".join(proxies),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("🛡️ [OpenVPN Watchdog] Lỗi trong vòng kiểm tra/tự nối lại: %s", exc)


def _ensure_ovpn_watchdog_started() -> None:
    global _ovpn_watchdog_started
    with _ovpn_watchdog_lock:
        if _ovpn_watchdog_started:
            return
        _ovpn_watchdog_started = True
        threading.Thread(
            target=_ovpn_liveness_watchdog,
            daemon=True,
            name="ovpn-liveness-watchdog",
        ).start()


def auto_connect_saved_ovpn_if_enabled() -> None:
    """Tự động bật lại OpenVPN riêng (1 nước hoặc nhiều nước Multi-Tunnel) đã chọn trên máy này khi mở MuseAI."""
    try:
        import hma_proxy
        st = _read_settings()
        if not st.get("ovpn_auto_connect"):
            return
        if get_provider() != PROVIDER_HMA or not is_proxy_enabled():
            return
        if not hma_proxy.find_openvpn_exe() or not hma_proxy.is_admin():
            return
        meta_file = _read_vpn_meta()
        saved_multi = [str(x).strip() for x in (meta_file.get("ovpn_profiles_selected") or []) if str(x).strip()]
        if not saved_multi and not os.path.isfile(OVPN_RAW_FILE):
            return
        with _hma_lock:
            if _hma_is_running_unlocked() and _ovpn_is_running_unlocked():
                return
        br = start_managed_openvpn(profile_names=saved_multi or None, timeout=30.0)
        proxies = br.get("proxies") or ([br["proxy"]] if br.get("proxy") else [])
        ok_ips = []
        for px in proxies:
            ok_p, ip_or_err = test_proxy(px, timeout=10.0)
            if ok_p:
                ok_ips.append(f"{px}->{ip_or_err}")
        if ok_ips:
            sync_all_accounts_with_homeproxy(rebalance=True)
            log.info("🛡️ [OpenVPN AutoStart] Đã tự nối %d tunnel: %s", len(ok_ips), ", ".join(ok_ips))
        else:
            log.warning("🛡️ [OpenVPN AutoStart] Bridge %s mở nhưng chưa ra mạng", proxies)
    except Exception as exc:  # noqa: BLE001
        log.warning("🛡️ [OpenVPN AutoStart] Không tự bật được OpenVPN khi khởi động: %s", exc)


POOL_SOURCE_HOMEPROXY = "homeproxy_api"
POOL_SOURCE_WEBSHARE = "webshare_api"
POOL_SOURCE_MANUAL = "manual"
POOL_SOURCE_HMA = "hma_local"


def _pool_source() -> str:
    prov = get_provider()
    if prov == PROVIDER_WEBSHARE:
        return POOL_SOURCE_WEBSHARE
    if prov == PROVIDER_HMA:
        return POOL_SOURCE_HMA
    return POOL_SOURCE_MANUAL if prov == PROVIDER_MANUAL else POOL_SOURCE_HOMEPROXY


def fetch_proxies_from_webshare(api_key: str, timeout: float = 20.0) -> list[str]:
    """Lấy danh sách proxy đang dùng được từ Webshare (GET /proxy/list/?mode=direct), mỗi dòng host:port:user:pass.

    Header: Authorization: Token <API key>. Chỉ lấy proxy valid=true. Giới hạn của Webshare: 60 lần gọi/phút (429 -> chờ)."""
    api_key = (api_key or "").strip()
    if not api_key:
        return []
    headers = {"Authorization": f"Token {api_key}"}
    lines: list[str] = []
    url = f"{WEBSHARE_API}/proxy/list/?mode=direct&page=1&page_size=100"
    for _ in range(50):  # tối đa 5.000 proxy
        try:
            r = requests.get(url, headers=headers, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            log.warning("[Webshare] Lỗi gọi API: %s", exc)
            break
        if r.status_code == 429:
            time.sleep(min(60, int(r.headers.get("Retry-After", "5") or 5)))
            continue
        if r.status_code != 200:
            log.warning("[Webshare] API trả HTTP %s: %s", r.status_code, r.text[:120])
            break
        data = r.json()
        for it in data.get("results", []):
            if it.get("valid") is False:
                continue
            host, port = it.get("proxy_address"), it.get("port")
            user, pwd = it.get("username"), it.get("password")
            if host and port:
                line = f"{host}:{int(port)}:{user}:{pwd}" if user else f"{host}:{int(port)}"
                if line not in lines:
                    lines.append(line)
        url = data.get("next")
        if not url:
            break
    return lines


_ws_refresh_lock = threading.Lock()
_ws_last_refresh = 0.0
WEBSHARE_REFRESH_SECONDS = 600       # làm mới định kỳ danh sách proxy Webshare
WEBSHARE_FORCE_MIN_GAP = 90          # sau lỗi proxy: làm mới ngay nhưng cách nhau tối thiểu chừng này giây


def refresh_webshare_pool(force: bool = False) -> dict:
    """Nạp lại danh sách proxy Webshare và đổi proxy cho các TK đang giữ proxy đã bị Webshare thay / thu hồi (lỗi 407).

    Webshare tự thay proxy "invalid" (auto replace) nên danh sách nạp lúc khởi động nhanh chóng lỗi thời. Trả về
    {"refreshed": bool, "pool": n, "stale_accounts": n, "reassigned": [acc_id, ...]}; các TK trong "reassigned" cần được
    đóng phiên trình duyệt cũ (nơi gọi làm). Không chạy nếu nguồn không phải Webshare hoặc Proxy đang TẮT."""
    global _ws_last_refresh
    out = {"refreshed": False, "pool": 0, "stale_accounts": 0, "reassigned": []}
    if get_provider() != PROVIDER_WEBSHARE or not is_proxy_enabled():
        return out
    gap = WEBSHARE_FORCE_MIN_GAP if force else WEBSHARE_REFRESH_SECONDS - 30
    if not _ws_refresh_lock.acquire(blocking=False):
        return out
    try:
        if time.time() - _ws_last_refresh < gap:
            return out
        _ws_last_refresh = time.time()
        key = get_webshare_key()
        pool = fetch_proxies_from_webshare(key) if key else []
        if not pool:
            log.warning("[Webshare] Làm mới danh sách proxy: không lấy được proxy nào -> giữ danh sách cũ")
            return out
        old_pool = set(get_cached_proxy_pool())
        save_proxy_pool(pool, source=POOL_SOURCE_WEBSHARE)
        pool_set = set(pool)
        out.update(refreshed=True, pool=len(pool))
        stale = [a for a in store.list_accounts()
                 if a.get("proxy") and a["proxy"] not in pool_set and not a.get("muse_locked")]
        out["stale_accounts"] = len(stale)
        for a in stale:
            old_p = a["proxy"]
            try:
                new_p = ensure_alive_proxy_for_account(a["id"])
                if new_p and new_p != old_p:
                    out["reassigned"].append(a["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("[Webshare] Không đổi được proxy cho TK %s: %s", a.get("label", a["id"]), exc)
        removed = len(old_pool - pool_set) if old_pool else 0
        if stale or removed:
            log.info("🔄 [Webshare] Làm mới danh sách: %d proxy (Webshare đã thay %d proxy so với lần trước) -> %d TK dùng proxy cũ, đã đổi %d TK",
                     len(pool), removed, len(stale), len(out["reassigned"]))
        return out
    finally:
        _ws_refresh_lock.release()


def load_proxies_from_webshare() -> list[str]:
    """Danh sách proxy của hệ thống khi chọn nguồn Webshare. API lỗi -> dùng danh sách Webshare lấy được lần trước."""
    key = get_webshare_key()
    if not key:
        log.warning("Chưa nhập API key Webshare -> không có proxy")
        return []
    lst = fetch_proxies_from_webshare(key)
    if lst:
        log.info("🌐 Webshare API: %d proxy -> dùng làm danh sách proxy chung", len(lst))
        save_proxy_pool(lst, source=POOL_SOURCE_WEBSHARE)
        return lst
    cached = get_cached_proxy_pool()
    if cached:
        log.warning("Webshare API không trả về proxy -> dùng lại %d proxy Webshare lấy được lần trước", len(cached))
    return cached


def load_proxies_from_thinaptm() -> list[str]:
    prov = get_provider()
    if prov == PROVIDER_HMA:
        with _hma_lock:
            active_list = _active_vpn_proxies_unlocked()
            if active_list:
                return active_list
            if _ovpn_starting:
                return []
        try:
            res = start_hma_bridge(isolate=True, allow_uac=False)
            if res.get("proxies"):
                return list(res["proxies"])
            if res.get("proxy"):
                return [res["proxy"]]
        except Exception as exc:  # noqa: BLE001
            log.warning("🐴 [HMA Local] Chưa khởi động được cầu nối HMA: %s", exc)
        return []
    if prov == PROVIDER_MANUAL:
        return get_manual_proxies()
    if prov == PROVIDER_WEBSHARE:
        return load_proxies_from_webshare()
    return _load_proxies_homeproxy()


def _load_proxies_homeproxy() -> list[str]:
    """Danh sách proxy của hệ thống = đúng các proxy HomeProxy đang thuê (lấy qua HomeProxy API).

    Mọi máy đều nạp cùng danh sách này rồi tự chia đều cho tài khoản của mình. KHÔNG trộn thêm các file proxy khác
    trong ThinAptm (vd proxy_us_tot_8.txt là IP Mỹ của công cụ khác). API lỗi -> dùng danh sách HomeProxy lấy được
    lần trước; chưa từng lấy được -> proxy_list trong settings.json của ThinAptm / file proxy.txt trong thư mục MuseAI."""
    proxies: list[str] = []
    token = ""
    candidate_dirs = [THINAPTM_DIR]
    for d in ["E", "D", "C", "F"]:
        d_path = f"{d}:\\ThinAptm0707"
        if d_path not in candidate_dirs:
            candidate_dirs.append(d_path)
    for c_dir in candidate_dirs:
        settings_file = os.path.join(c_dir, "settings.json")
        if not token and os.path.isfile(settings_file):
            try:
                with open(settings_file, "r", encoding="utf-8") as f:
                    token = (json.load(f).get("homeproxy_token") or "").strip()
            except Exception as e:
                log.warning("Lỗi đọc settings.json từ %s: %s", c_dir, e)
    token = token or HOMEPROXY_TOKEN or DEFAULT_HOMEPROXY_TOKEN

    if token:
        hp_list = list(dict.fromkeys(str(p).strip() for p in fetch_proxies_from_homeproxy_api(token) if p and str(p).strip()))
        if hp_list:
            log.info("🌐 HomeProxy API: %d proxy -> dùng làm danh sách proxy chung", len(hp_list))
            save_proxy_pool(hp_list, source=POOL_SOURCE_HOMEPROXY)
            return hp_list
        cached = get_cached_proxy_pool()
        if cached:
            log.warning("HomeProxy API không trả về proxy -> dùng lại %d proxy HomeProxy lấy được lần trước", len(cached))
            return cached

    log.warning("Không lấy được danh sách HomeProxy -> dùng proxy_list trong settings.json (ThinAptm) / proxy.txt cục bộ")
    return _load_proxies_from_files(candidate_dirs)


def _load_proxies_from_files(candidate_dirs: list[str]) -> list[str]:
    """Dự phòng khi chưa từng lấy được danh sách từ HomeProxy API."""
    proxies: list[str] = []

    for c_dir in candidate_dirs:
        settings_file = os.path.join(c_dir, "settings.json")
        if os.path.isfile(settings_file):
            try:
                with open(settings_file, "r", encoding="utf-8") as f:
                    s = json.load(f)
                for p in s.get("proxy_list", []):
                    p_clean = str(p).strip()
                    if p_clean and p_clean not in proxies and not p_clean.startswith("#"):
                        proxies.append(p_clean)
            except Exception as e:
                log.warning("Lỗi đọc settings.json từ %s: %s", c_dir, e)

    # Đọc thêm từ file proxy.txt hoặc proxies.txt ngay trong thư mục MuseAI (cực kỳ tiện khi mang sang máy khác)
    local_proxy_files = [
        os.path.join(CFG.base_dir, "proxy.txt"),
        os.path.join(CFG.base_dir, "proxies.txt"),
        os.path.join(CFG.base_dir, "proxy_pool.txt"),
        os.path.join(CFG.data_dir, "proxy.txt"),
        os.path.join(CFG.data_dir, "proxies.txt"),
    ]
    for lpf in local_proxy_files:
        if os.path.isfile(lpf):
            try:
                with open(lpf, "r", encoding="utf-8") as f:
                    for line in f:
                        p = line.strip()
                        if p and not p.startswith("#") and p not in proxies:
                            proxies.append(p)
                log.info("📄 Đã nạp proxy từ file cục bộ: %s (Hiện có %d proxy)", lpf, len(proxies))
            except Exception as e:
                log.warning("Lỗi đọc file proxy cục bộ %s: %s", lpf, e)
    return proxies


def fetch_proxies_from_homeproxy_api(token: str) -> list[str]:
    """Gọi HomeProxy.vn API chuẩn theo thuật toán của ThinAptm (hỗ trợ x-merchant-id và fallback orders)."""
    token = token or DEFAULT_HOMEPROXY_TOKEN
    if not token:
        return []
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    proxy_lines: list[str] = []

    # Bước 1: Lấy x-merchant-id từ /orders (HomeProxy yêu cầu header này để trả về danh sách proxy chính xác)
    merchant_id = ""
    for base in ["https://api.homeproxy.vn/api/v1", "https://app.homeproxy.vn/api/v2"]:
        try:
            r0 = requests.get(f"{base}/orders?page=1&limit=1", headers=headers, timeout=8)
            if r0.status_code == 200:
                orders_data = r0.json().get("data", [])
                if orders_data:
                    merchant_id = str(orders_data[0].get("user", {}).get("merchant", {}).get("id", ""))
                    if merchant_id:
                        break
        except Exception:
            pass

    if merchant_id:
        headers["x-merchant-id"] = merchant_id
        log.info("🌐 [HomeProxy] Đã xác thực merchant_id: %s", merchant_id)

    # Bước 2: Lấy danh sách proxy thực sự từ /users/proxies
    now_ms = int(time.time() * 1000)
    for base in ["https://api.homeproxy.vn/api/v1", "https://app.homeproxy.vn/api/v2"]:
        try:
            r = requests.get(f"{base}/users/proxies?page=1&limit=500", headers=headers, timeout=10)
            if r.status_code == 200:
                data = r.json()
                items = data.get("data", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
                for item in items:
                    status_name = item.get("status", {}).get("name", "")
                    expired_at = item.get("expiredAt", 0)
                    if status_name != "Completed":
                        continue
                    if expired_at and expired_at < now_ms:
                        continue
                    px = item.get("proxy", {})
                    ip_data = px.get("ipaddress", {}) if isinstance(px.get("ipaddress"), dict) else {}
                    host = ip_data.get("domain") or ip_data.get("ip") or px.get("domain") or px.get("ip") or px.get("host")
                    port = px.get("port")
                    user = px.get("username")
                    pwd = str(px.get("password") or "").strip()
                    if host and port:
                        try:
                            port_int = int(str(port).strip())
                            if 1 <= port_int <= 65535:
                                line = f"{str(host).strip()}:{port_int}"
                                if user:
                                    line += f":{str(user).strip()}:{pwd}"
                                if line not in proxy_lines:
                                    proxy_lines.append(line)
                        except Exception:
                            pass
                if proxy_lines:
                    log.info("🌐 [HomeProxy] Lấy thành công từ %s/users/proxies: %d proxy", base, len(proxy_lines))
                    break
        except Exception as e:
            log.warning("[HomeProxy] Lỗi gọi %s/users/proxies: %s", base, e)

    # Bước 3: Fallback lấy từ orders nếu users/proxies bị lỗi hoặc rỗng
    if not proxy_lines:
        for base in ["https://api.homeproxy.vn/api/v1", "https://app.homeproxy.vn/api/v2"]:
            try:
                r2 = requests.get(f"{base}/orders?page=1&limit=100", headers=headers, timeout=10)
                if r2.status_code == 200:
                    orders = r2.json().get("data", [])
                    for order in orders:
                        if order.get("status", {}).get("name") != "Completed":
                            continue
                        for prod in order.get("products", []):
                            host = prod.get("domain") or prod.get("ip") or ""
                            port = prod.get("port")
                            user = prod.get("user", "")
                            pwd = str(prod.get("password") or "").strip()
                            if host and port:
                                line = f"{host}:{port}:{user}:{pwd}" if user else f"{host}:{port}"
                                if line not in proxy_lines:
                                    proxy_lines.append(line)
                    if proxy_lines:
                        log.info("🌐 [HomeProxy] Fallback lấy thành công từ %s/orders: %d proxy", base, len(proxy_lines))
                        break
            except Exception as e:
                log.warning("[HomeProxy] Lỗi gọi %s/orders: %s", base, e)

    return proxy_lines


def get_cached_proxy_pool() -> list[str]:
    """Danh sách proxy lấy được lần gần nhất của NGUỒN ĐANG CHỌN (HomeProxy, Webshare, Manual hoặc HMA Local)."""
    prov = get_provider()
    if prov == PROVIDER_HMA:
        with _hma_lock:
            return _active_vpn_proxies_unlocked()
    if prov == PROVIDER_MANUAL:
        return get_manual_proxies()
    if os.path.isfile(PROXY_CACHE_FILE):
        try:
            with open(PROXY_CACHE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("source") == _pool_source():
                return d.get("proxies", [])
        except Exception:
            pass
    return []


def save_proxy_pool(proxies: list[str], source: str = POOL_SOURCE_HOMEPROXY):
    """Lưu danh sách proxy vào cache file."""
    os.makedirs(os.path.dirname(PROXY_CACHE_FILE), exist_ok=True)
    try:
        with open(PROXY_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"proxies": proxies, "source": source, "updated_at": int(time.time())},
                      f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _proxy_loads(
    proxies: list[str],
    exclude_acc: str | None = None,
    summary: list[tuple[str, str, str, str]] | None = None,
) -> dict[str, int]:
    """Số tài khoản đang gắn vào từng proxy (để luôn chọn proxy ít tài khoản nhất).
    Dùng store.proxy_summary() siêu nhẹ (<0.3ms) thay vì store.list_accounts() để không làm nghẽn POST /admin/accounts."""
    loads = {p: 0 for p in proxies}
    rows = summary if summary is not None else store.proxy_summary()
    for aid, p, _ip, _st in rows:
        if aid == exclude_acc:
            continue
        if p in loads:
            loads[p] += 1
    return loads


def _least_loaded_first(proxies: list[str], loads: dict[str, int]) -> list[str]:
    """Proxy ít tài khoản nhất lên trước; các proxy bằng tải thì xáo ngẫu nhiên."""
    shuffled = list(proxies)
    random.shuffle(shuffled)
    return sorted(shuffled, key=lambda p: loads.get(p, 0))


def get_account_proxy(acc_id: str) -> str | None:
    """Lấy proxy hiện tại của tài khoản."""
    acc = store.get_account(acc_id)
    if not acc:
        return None
    return acc.get("proxy")


def assign_sticky_proxy(acc_id: str, proxy_str: str, ip: str = ""):
    """Gán proxy cố định cho tài khoản."""
    store.update_account(
        acc_id,
        proxy=proxy_str,
        proxy_ip=ip,
        proxy_status="alive",
        proxy_assigned_at=int(time.time())
    )
    log.info("📌 Đã gán proxy cố định cho TK %s: %s (IP: %s)", acc_id, proxy_str, ip or "Chưa kiểm tra")


def _available_proxy_pool(fallback_pool: list[str] | None = None) -> list[str]:
    """Lấy danh sách proxy khả dụng từ MuseAI Studio; chỉ dùng fallback_pool khi Studio chưa có proxy nào."""
    pool = get_cached_proxy_pool()
    if not pool:
        try:
            pool = load_proxies_from_thinaptm()
        except Exception:  # noqa: BLE001
            pool = []
    if not pool and fallback_pool:
        pool = normalize_proxy_lines(fallback_pool)[0]
    return list(dict.fromkeys(str(p).strip() for p in (pool or []) if str(p).strip()))


def assign_random_proxy_for_account(
    acc_id: str,
    fallback_pool: list[str] | None = None,
    verify_async: bool = False,
    overwrite: bool = False,
) -> str | None:
    """Gắn ngẫu nhiên 1 proxy từ Pool (ưu tiên proxy ít TK nhất) cho tài khoản mới/được gửi sang Muse AI.

    Không thay đổi trạng thái `enabled` của tài khoản. Nếu `verify_async=True`, sẽ kiểm tra IP proxy
    chạy nền để cập nhật `proxy_status`/`proxy_ip` hoặc tự xoay nếu proxy chết.
    """
    acc = store.get_account(acc_id)
    if not acc:
        return None

    pool = _available_proxy_pool(fallback_pool=fallback_pool)
    if not pool:
        return acc.get("proxy")

    cur_proxy = acc.get("proxy")
    cur_dead = (acc.get("proxy_status") == "dead")
    if not overwrite and cur_proxy and not cur_dead and cur_proxy in pool:
        return cur_proxy

    # Chỉ đọc 1 bản tóm tắt siêu nhẹ duy nhất (<0.3ms) cho cả đếm tải lẫn tra IP đã biết (nhanh hơn ~60x)
    summary = store.proxy_summary()
    loads = _proxy_loads(pool, exclude_acc=acc_id, summary=summary)
    candidates = [p for p in pool if p != cur_proxy] or pool
    chosen = _least_loaded_first(candidates, loads)[0]

    known_ip = ""
    for _oid, op, oip, ost in summary:
        if op == chosen and oip and ost == "alive":
            known_ip = oip
            break

    store.update_account(
        acc_id,
        proxy=chosen,
        proxy_ip=known_ip,
        proxy_status="alive" if known_ip else "unknown",
        proxy_error="",
        proxy_assigned_at=int(time.time()),
    )
    log.info("🎲 Đã gắn proxy ngẫu nhiên cho TK %s: %s%s",
             acc.get("label", acc_id), chosen, f" (IP: {known_ip})" if known_ip else "")

    if verify_async:
        def _bg_verify():
            try:
                ok, ip_or_err = test_proxy(chosen)
                latest = store.get_account(acc_id)
                if not latest or latest.get("proxy") != chosen:
                    return
                if ok:
                    store.update_account(acc_id, proxy_status="alive", proxy_ip=ip_or_err, proxy_error="")
                else:
                    store.update_account(acc_id, proxy_status="dead", proxy_error=ip_or_err)
                    if is_proxy_enabled():
                        ensure_alive_proxy_for_account(acc_id, force_check=True, force_rotate=True)
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_bg_verify, daemon=True, name=f"proxy-verify-{acc_id}").start()

    return chosen


def ensure_alive_proxy_for_account(acc_id: str, force_check: bool = False, force_rotate: bool = False) -> str | None:
    """Kiểm tra proxy của tài khoản. Nếu proxy còn sống, giữ nguyên (trừ khi force_rotate=True).
    Nếu chưa có proxy, proxy cũ đã chết (die), hoặc force_rotate=True, tự động chọn proxy mới còn sống từ Pool.
    Nếu người dùng tắt Fake Proxy (is_proxy_enabled=False), trả về None để chạy trực tiếp."""
    if not is_proxy_enabled():
        return None

    acc = store.get_account(acc_id)
    if not acc:
        return None

    cur_proxy = acc.get("proxy")
    if acc.get("_from_hub") and cur_proxy and not force_check and not force_rotate:
        return cur_proxy
    # Chỉ đọc cache (không gọi mạng): hàm này chạy mỗi lần mượn/trả phiên trình duyệt
    cached_pool = get_cached_proxy_pool()
    stale = bool(cur_proxy and cached_pool and cur_proxy not in cached_pool)
    if stale:
        log.info("🔀 TK %s đang dùng proxy không còn trong danh sách HomeProxy -> chuyển sang proxy ít TK nhất",
                 acc.get("label", acc_id))
    if cur_proxy and not force_check and not force_rotate and not stale:
        return cur_proxy

    if cur_proxy and not stale and not force_rotate:
        ok, ip_or_err = test_proxy(cur_proxy)
        if ok:
            store.update_account(acc_id, proxy_status="alive", proxy_ip=ip_or_err)
            return cur_proxy
        else:
            log.warning("❌ Proxy của TK %s đã DIE (%s) -> Tiến hành đổi sang proxy mới!", acc.get("label", acc_id), ip_or_err)
            store.update_account(acc_id, proxy_status="dead", proxy_error=ip_or_err)

    # Cần cấp proxy mới từ danh sách HomeProxy
    pool = cached_pool or load_proxies_from_thinaptm()

    if not pool:
        log.warning("Không có proxy nào khả dụng trong HomeProxy Pool!")
        return None

    # Ưu tiên proxy đang ít tài khoản nhất (trước đây chọn ngẫu nhiên -> có proxy gánh 20+ TK cùng 1 IP)
    loads = _proxy_loads(pool, exclude_acc=acc_id)
    candidates = [p for p in pool if p != cur_proxy] or pool
    available = _least_loaded_first(candidates, loads)
    for candidate in available:
        ok, ip_or_err = test_proxy(candidate)
        if ok:
            assign_sticky_proxy(acc_id, candidate, ip=ip_or_err)
            return candidate

    log.error("Tất cả proxy trong Pool đều không phản hồi khi cấp cho TK %s!", acc_id)
    return None


def rotate_proxy_for_account(acc_id: str) -> str | None:
    """Buộc đổi sang proxy khác còn sống trong Pool cho tài khoản (dùng khi proxy hiện tại bị chặn vùng 403 hoặc người dùng bấm Đổi)."""
    return ensure_alive_proxy_for_account(acc_id, force_check=True, force_rotate=True)


def sync_all_accounts_with_homeproxy(rebalance: bool = False) -> dict:
    """Nạp lại danh sách HomeProxy và gán proxy CỐ ĐỊNH cho tài khoản của máy này.

    Mặc định chỉ gán cho TK chưa có proxy hoặc proxy đã chết / không còn trong danh sách HomeProxy (chọn proxy
    ít TK nhất) — TK đang có proxy sống giữ nguyên IP. rebalance=True (người dùng xác nhận) mới chuyển bớt TK
    khỏi proxy đang gánh quá ceil(số TK / số proxy)."""
    import concurrent.futures
    proxies = load_proxies_from_thinaptm()
    accounts = store.list_accounts()
    assigned_count = 0

    if not proxies:
        return {
            "success": False,
            "pool_size": 0,
            "total_proxies": 0,
            "alive_proxies": 0,
            "total_accounts": len(accounts),
            "assigned_count": 0,
            "newly_assigned": 0,
            "accounts": accounts,
            "message": "Không tìm thấy proxy nào trong ThinAptm0707 hoặc file proxy.txt trong thư mục MuseAI!"
        }

    # 1. Kiểm tra nhanh các proxy khả dụng bằng đa luồng (3.5s timeout)
    alive_proxies: list[tuple[str, str]] = []
    if proxies:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            future_to_p = {executor.submit(test_proxy, p, 3.5): p for p in proxies}
            for future in concurrent.futures.as_completed(future_to_p):
                p = future_to_p[future]
                try:
                    ok, ip = future.result()
                    if ok:
                        alive_proxies.append((p, ip))
                except Exception:
                    pass

    # Proxy đang có TK dùng mà test nhanh bị trượt: test lại kỹ trước khi coi là chết (tránh đổi IP oan)
    alive_set = {p for p, _ in alive_proxies}
    in_use = {a.get("proxy") for a in accounts if a.get("proxy")}
    for p in [p for p in proxies if p in in_use and p not in alive_set]:
        ok, ip = test_proxy(p, 10.0)
        if ok:
            alive_proxies.append((p, ip))

    # Nếu không test được mạng ngoài, dùng toàn bộ danh sách proxy làm fallback
    if not alive_proxies and proxies:
        alive_proxies = [(p, "") for p in proxies]

    alive_ip = dict(alive_proxies)
    cap = -(-len(accounts) // len(alive_ip)) if alive_ip else 0
    base_cap = (len(accounts) // len(alive_ip)) if alive_ip else 0
    extra_slots = (len(accounts) % len(alive_ip)) if alive_ip else 0
    extra_used = 0
    loads = {p: 0 for p in alive_ip}
    keep, to_assign = [], []
    for a in accounts:
        p = a.get("proxy")
        if p in loads:
            if not rebalance:
                loads[p] += 1
                keep.append(a)
                continue
            if loads[p] < base_cap:
                loads[p] += 1
                keep.append(a)
                continue
            if loads[p] == base_cap and extra_used < extra_slots:
                loads[p] += 1
                extra_used += 1
                keep.append(a)
                continue
        to_assign.append(a)
    # Số TK đang vượt mức chia đều (chỉ báo, không tự chuyển nếu người dùng chưa xác nhận)
    overloaded = sum(max(0, n - cap) for n in loads.values()) if not rebalance else 0
    rebalanced = 0
    bulk_updates: dict[str, dict] = {}
    for a in to_assign:
        if not loads:
            break
        chosen = _least_loaded_first(list(loads), loads)[0]
        loads[chosen] += 1
        if a.get("proxy"):
            rebalanced += 1
        bulk_updates[a["id"]] = {
            "proxy": chosen,
            "proxy_ip": alive_ip.get(chosen, ""),
            "proxy_status": "alive",
            "proxy_error": "",
        }
        assigned_count += 1
    if bulk_updates:
        if hasattr(store, "bulk_update_accounts"):
            store.bulk_update_accounts(bulk_updates)
        else:
            for aid, kw in bulk_updates.items():
                assign_sticky_proxy(aid, kw["proxy"], kw["proxy_ip"])
    if alive_ip:
        log.info("📌 [Proxy Manager] %d TK / %d proxy sống (của %d HomeProxy): gán mới %d, đổi proxy %d TK "
                 "(proxy chết/không còn trong danh sách%s), mức chia đều %d TK/proxy, đang vượt mức %d TK",
                 len(accounts), len(alive_ip), len(proxies), assigned_count - rebalanced, rebalanced,
                 " + chia lại theo yêu cầu" if rebalance else "", cap, overloaded)

    return {
        "success": True,
        "pool_size": len(proxies),
        "total_proxies": len(proxies),
        "alive_proxies": len(alive_proxies),
        "total_accounts": len(accounts),
        "assigned_count": assigned_count,
        "newly_assigned": assigned_count - rebalanced,
        "rebalanced": rebalanced,
        "max_accounts_per_proxy": cap,
        "overloaded": overloaded,
        "accounts": store.list_accounts()
    }


def get_forwarder_url_for_account(acc_id: str) -> str | None:
    """Trả về URL http://127.0.0.1:<port> của local forwarder cho tài khoản, hoặc None."""
    if not is_proxy_enabled():
        return None
    try:
        p_str = ensure_alive_proxy_for_account(acc_id)
        if p_str:
            port = start_local_forwarder(p_str)
            return f"http://127.0.0.1:{port}"
    except Exception as e:
        log.warning("Không thể lấy forwarder url cho TK %s: %s", acc_id, e)
    return None


def import_proxies_from_txt(raw_text: str, filename: str = "") -> dict:
    """Nhập danh sách proxy từ nội dung file .txt, lưu vào cấu hình Manual Proxy và chia đều cho toàn bộ tài khoản đang có."""
    good, invalid = normalize_proxy_lines(raw_text)
    if not good:
        raise ValueError(
            "Không tìm thấy dòng proxy hợp lệ nào trong file .txt! "
            "Hỗ trợ định dạng: host:port:user:pass, user:pass@host:port hoặc host:port (mỗi dòng 1 proxy)."
        )
    set_manual_proxies(good)
    set_provider(PROVIDER_MANUAL)
    set_proxy_enabled(True)
    save_proxy_pool(good, source=POOL_SOURCE_MANUAL)
    res = sync_all_accounts_with_homeproxy(rebalance=True)
    res["provider"] = PROVIDER_MANUAL
    res["invalid_lines"] = invalid[:20]
    res["filename"] = filename
    log.info("📂 [Proxy TXT] Đã nhập %d proxy từ '%s' (%d sống) và chia đều cho %d tài khoản (tối đa %d TK/proxy)",
             len(good), filename or "file .txt", res.get("alive_proxies", 0),
             res.get("total_accounts", 0), res.get("max_accounts_per_proxy", 0))
    return res


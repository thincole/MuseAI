#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
==============================================================================
               MUSE.AI COOKIE HARVESTER PRO - GIAO DIỆN ĐỒ HỌA (GUI)
==============================================================================
Phần mềm Desktop Đa Luồng (Multi-threading) tự động hóa:
1. Đọc danh sách tài khoản Hotmail/Outlook từ file .txt.
2. Quản lý số luồng song song (1 - 10 luồng) độc lập, tối ưu tốc độ thu hoạch cookie.
3. Tự động gửi OTP từ Muse.ai -> Đọc hòm thư DongVanFB -> Lấy mã -> Xác thực.
4. Bóc tách toàn bộ Cookie phiên (hatch_sess, hatch_gw, hatch_vml, hatch_native_auth_device...).
5. Đồng bộ trực tiếp vào MuseAI Studio (data/accounts.json) và xuất file text dự phòng.
==============================================================================
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta

# Đảm bảo UTF-8 cho Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Lấy mã OTP trên DongVanFB: số lần đọc hòm thư và số giây chờ giữa 2 lần (trang đôi khi phải đọc lại mới có thư)
DEAD_STATUS = "ACC CHẾT (Muse is disconnected)"
CAPTCHA_STATUS = "Bị Captcha tay (Bỏ qua)"
CHECKPOINT_STATUS = "TK LỖI (Muse chuyển sang Instagram)"
OTP_READ_ATTEMPTS = 10
OTP_READ_INTERVAL = 5
MANUAL_CAPTCHA_WAIT_SEC = 600  # Dừng tối đa 10 phút (600 giây) chờ người dùng nhập Captcha / xác minh bằng tay

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

try:
    from config import CFG
    from store import Store
except ImportError:
    CFG = None
    Store = None

from mail_otp_api import (
    extract_mail_otp,
    fetch_otp_dongvan_or_smail1s,
    is_recent_mail_time,
    is_tempmailplus_account,
    parse_mail_time,
    snapshot_mailbox,
)

from DrissionPage import ChromiumPage, ChromiumOptions

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QColor, QFont, QIcon
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)


def find_chrome_path() -> str:
    cands = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in cands:
        if os.path.isfile(p):
            return p
    w = shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("msedge")
    if w:
        return w
    return r"C:\Program Files\Google\Chrome\Application\chrome.exe"


def format_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join([f"{k}={v}" for k, v in cookies.items()])


# ============================================================================
# KÍCH HOẠT SESSION HẬU-OTP BẰNG HTTP THUẦN (curl_cffi · 0 CHROME)
# Vừa nhận được `hatch_sess` sau OTP -> đóng/nhả Chrome ngay cho TK kế tiếp,
# dùng `curl_cffi` (impersonate="chrome") gọi /api/session -> /api/auth/check
# -> /api/hatch/token -> /api/hatch/vm/wake để lấy đủ `hatch_vml` + `hatch_gw`.
# ============================================================================
_CHROME_FALLBACK_SEM = threading.Semaphore(12)

_LEAN_BLOCKED_URLS = [
    "*.mp4*", "*.webm*", "*.mov*", "*.m4v*", "*.m3u8*",
    "*.mp3*", "*.wav*", "*.ogg*",
    "*.woff*", "*.ttf*", "*.otf*",
    "*://muse.ai/_next/image*",
    "*://*.muse.ai/_next/image*",
    "*://muse.ai/media/*",
    "*://*.metaaivm.com/media/*",
    "*google-analytics.com/*",
    "*googletagmanager.com/*",
    "*doubleclick.net/*",
    "*sentry.io/*",
]


def _format_proxy_for_curl(proxy_str: str | None) -> str | None:
    """Chuyển chuỗi proxy (`host:port:user:pass` / `host:port` / URL) sang URL dùng trực tiếp cho curl_cffi."""
    s = (proxy_str or "").strip()
    if not s:
        return None
    if "://" in s:
        return s
    import urllib.parse
    parts = s.split(":")
    if len(parts) == 4:
        host, port, user, pwd = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        return f"http://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@{host}:{port}"
    if len(parts) == 2:
        return f"http://{parts[0].strip()}:{parts[1].strip()}"
    try:
        import proxy_manager as pm
        parsed = pm.parse_proxy_str(s)
        if parsed:
            host, port = parsed["host"], int(parsed["port"])
            user, pwd = parsed.get("user") or "", parsed.get("pass") or ""
            if user:
                return f"http://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(pwd, safe='')}@{host}:{port}"
            return f"http://{host}:{port}"
    except Exception:
        pass
    return f"http://{s}"


def _hatch_http_headers(cookie_header: str, access_token: str | None = None) -> dict[str, str]:
    h = {
        "Origin": "https://muse.ai",
        "Referer": "https://muse.ai/",
        "Accept": "application/json, text/plain, */*",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Cookie": cookie_header,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def _merge_set_cookie_headers(resp, cookies_out: dict[str, str], exp_out: dict[str, int]) -> None:
    """Gộp toàn bộ Set-Cookie (kể cả Max-Age / Expires) từ phản hồi HTTP vào dict cookie."""
    from email.utils import parsedate_to_datetime
    raw_list: list[str] = []
    try:
        if hasattr(resp.headers, "get_list"):
            raw_list = list(resp.headers.get_list("set-cookie") or [])
        elif hasattr(resp.headers, "getlist"):
            raw_list = list(resp.headers.getlist("set-cookie") or [])
    except Exception:
        raw_list = []
    if not raw_list:
        val = resp.headers.get("set-cookie")
        if val:
            raw_list = [val]
    now_ts = int(time.time())
    for line in raw_list:
        parts = [p.strip() for p in str(line).split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        name, val = parts[0].split("=", 1)
        name, val = name.strip(), val.strip()
        if not name or not val:
            continue
        cookies_out[name] = val
        for attr in parts[1:]:
            al = attr.lower()
            if al.startswith("max-age="):
                try:
                    ma = int(attr.split("=", 1)[1].strip())
                    if ma > 0:
                        exp_out[name] = now_ts + ma
                except Exception:
                    pass
            elif al.startswith("expires=") and name not in exp_out:
                try:
                    dt = parsedate_to_datetime(attr.split("=", 1)[1].strip())
                    if dt:
                        exp_out[name] = int(dt.timestamp())
                except Exception:
                    pass
    try:
        for k, v in resp.cookies.items():
            if k and v:
                cookies_out[str(k)] = str(v)
    except Exception:
        pass


def _extract_muse_cookies_from_session(sess) -> tuple[dict[str, str], dict[str, int]]:
    """Trích cookie domain `muse.ai` từ phiên curl_cffi (loại bỏ cookie tạm `hatch_native_auth_*`)."""
    ck: dict[str, str] = {}
    exp: dict[str, int] = {}
    try:
        jar = getattr(sess.cookies, "jar", sess.cookies)
        for c in jar:
            dom = str(getattr(c, "domain", "") or "").lower()
            name = str(getattr(c, "name", "") or "").strip()
            val = str(getattr(c, "value", "") or "")
            if not name or not val or "muse.ai" not in dom or name.startswith("hatch_native_auth_"):
                continue
            ck[name] = val
            ex = getattr(c, "expires", None)
            if ex is not None:
                try:
                    ex_i = int(float(ex))
                    if ex_i > 0:
                        exp[name] = ex_i
                except Exception:
                    pass
    except Exception:
        pass
    return ck, exp


def _activate_session_curl_cffi(
    cookies: dict[str, str],
    cookies_exp: dict[str, int] | None = None,
    proxy_str: str | None = None,
    wake_vm: bool = True,
) -> tuple[str, dict[str, str], dict[str, int], str]:
    """Lấy đủ `hatch_vml` + `hatch_gw` và đánh thức VM bằng HTTP thuần (curl_cffi impersonate Chrome, 0 Chrome).
    Trả về `(state, cookies, cookies_exp, detail)` với state ∈ {'ok', 'dead', 'retry'}."""
    cur_ck = {str(k): str(v) for k, v in (cookies or {}).items() if k and v}
    cur_exp = {str(k): int(v) for k, v in (cookies_exp or {}).items() if k and v and int(v) > 0}
    if not cur_ck.get("hatch_sess"):
        return "retry", cur_ck, cur_exp, "thiếu hatch_sess"

    px = _format_proxy_for_curl(proxy_str)
    try:
        from curl_cffi import requests as rq
        use_curl = True
    except Exception:
        import requests as rq  # type: ignore[no-redef]
        use_curl = False

    def _call(method: str, url: str, access_token: str | None = None, json_body: dict | None = None, timeout: float = 15.0):
        hdr = _hatch_http_headers(format_cookie_header(cur_ck), access_token=access_token)
        kw: dict = {"headers": hdr, "timeout": timeout}
        if use_curl:
            kw["impersonate"] = "chrome"
            if px:
                kw["proxy"] = px
        else:
            hdr["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            if px:
                kw["proxies"] = {"http": px, "https": px}
        if method == "GET":
            return rq.get(url, **kw)
        if json_body is not None:
            return rq.post(url, json=json_body, **kw)
        return rq.post(url, data=b"", **kw)

    last_err = ""
    vm_id = ""
    vm_state = ""
    for attempt in range(3):
        try:
            r1 = _call("GET", "https://muse.ai/api/session", timeout=15.0)
            _merge_set_cookie_headers(r1, cur_ck, cur_exp)
            if r1.status_code == 401:
                last_err = "/api/session HTTP 401"
                return "retry", cur_ck, cur_exp, last_err
            if r1.status_code != 200:
                last_err = f"/api/session HTTP {r1.status_code}"
                time.sleep(1.0 + attempt)
                continue
            txt_l = (r1.text or "").lower()
            try:
                sj = r1.json()
            except Exception:
                sj = {}
            status_val = str((sj or {}).get("status") or "").lower()
            vm_state = str((sj or {}).get("vm_state") or "")
            vm_id = str((sj or {}).get("vm_id") or "")
            if (
                vm_state.upper() == "DISABLED"
                or status_val in ("disabled", "disconnected", "suspended", "banned")
                or "muse is disconnected" in txt_l
            ):
                return "dead", cur_ck, cur_exp, f"Muse is disconnected (status={status_val or vm_state})"
            if cur_ck.get("hatch_vml"):
                break
            last_err = f"chưa có hatch_vml (status={status_val or '?'})"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {str(exc)[:100]}"
        if attempt < 2:
            time.sleep(1.2 + attempt * 0.8)

    if not cur_ck.get("hatch_vml"):
        return "retry", cur_ck, cur_exp, last_err or "không lấy được hatch_vml"

    # Lấy thêm access_token + hatch_gw (Gateway cookie) và đánh thức VM — lỗi bước phụ không huỷ hatch_vml đã có
    access_token = None
    try:
        r2 = _call("POST", "https://muse.ai/api/auth/check", timeout=12.0)
        _merge_set_cookie_headers(r2, cur_ck, cur_exp)
        if r2.status_code == 200:
            access_token = (r2.json() or {}).get("access_token")
    except Exception:
        pass

    if vm_id and access_token:
        if not cur_ck.get("hatch_gw"):
            try:
                r3 = _call(
                    "POST",
                    "https://muse.ai/api/hatch/token",
                    access_token=access_token,
                    json_body={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
                    timeout=12.0,
                )
                _merge_set_cookie_headers(r3, cur_ck, cur_exp)
            except Exception:
                pass
        if wake_vm and vm_state.upper() != "DISABLED":
            try:
                _call(
                    "POST",
                    "https://muse.ai/api/hatch/vm/wake",
                    access_token=access_token,
                    json_body={"vm_id": vm_id, "retry_count": 0, "connect_attempt_id": str(uuid.uuid4())},
                    timeout=10.0,
                )
            except Exception:
                pass

    gw_tag = "+gw" if cur_ck.get("hatch_gw") else ""
    return "ok", cur_ck, cur_exp, f"vml{gw_tag} · VM={vm_state or 'OK'}"


# ============================================================================
# PROXY CỐ ĐỊNH CHO TỪNG LUỒNG: Import từ file TXT hoặc theo MuseAI Studio
# ============================================================================
PROXY_SRC_FILE = "file"          # Import danh sách từ file TXT
PROXY_SRC_APP = "app"            # Theo "Nguồn Proxy" trong cài đặt MuseAI Studio

SYNC_TARGET_MASTER = "master"    # Nạp thẳng lên Điện thoại Master (https://hub.aptm.io.vn)
SYNC_TARGET_LOCAL = "local"      # Nạp vào Server MuseAI cục bộ của máy này (127.0.0.1 / data/accounts.json)
SYNC_TARGET_CUSTOM = "custom"    # Nạp vào địa chỉ Server / Hub tùy chỉnh


def _proxy_pool_for(pm, source: str, proxy_file_path: str = "", log=None) -> list[str]:
    """Danh sách proxy theo nguồn đã chọn trong công cụ (file TXT hoặc theo MuseAI Studio)."""
    if source == PROXY_SRC_FILE:
        path = (proxy_file_path or "").strip()
        if not path:
            path = os.path.join(BASE_DIR, "proxy.txt")
        if not os.path.isfile(path):
            if log:
                log(f"[!] Không tìm thấy file proxy: {path}")
            return []
        proxies = []
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    s = line.strip()
                    if s and not s.startswith("#"):
                        proxies.append(s)
        except Exception as exc:
            if log:
                log(f"[!] Lỗi đọc file proxy ({exc})")
            return []
        if log:
            log(f"Đã đọc {len(proxies)} proxy từ file: {os.path.basename(path)}")
        return proxies

    # Theo MuseAI Studio
    return pm.get_cached_proxy_pool() or pm.load_proxies_from_thinaptm()


def pick_worker_proxies(n: int, log=None, source: str = PROXY_SRC_FILE, proxy_file_path: str = "") -> list[str | None]:
    """Chọn n proxy KHÁC NHAU còn sống từ nguồn proxy đã chọn (File TXT hoặc MuseAI Studio).
    Trả về list độ dài n; luồng nào không kiếm được proxy thì None (chạy IP thật)."""
    out: list[str | None] = [None] * n
    try:
        import proxy_manager as pm
        if not pm.is_proxy_enabled() and source == PROXY_SRC_APP:
            if log:
                log("Proxy đang TẮT trong cài đặt phần mềm (Không fake IP) -> các luồng chạy IP thật.")
            return out
        pool = _proxy_pool_for(pm, source, proxy_file_path, log)
        if not pool:
            if log:
                log("Không có proxy nào trong danh sách proxy đã chọn -> các luồng chạy IP thật.")
            return out
        try:
            order = pm._least_loaded_first(pool, pm._proxy_loads(pool))
        except Exception:  # noqa: BLE001
            order = list(pool)
        k = 0
        for cand in order:
            if k >= n:
                break
            ok, ip = pm.test_proxy(cand)
            if ok:
                out[k] = cand
                if log:
                    log(f"[Luồng {k + 1}] dùng proxy cố định IP {ip}")
                k += 1
            else:
                if log:
                    log(f"[!] Proxy {cand} không phản hồi/lỗi, thử proxy khác...")
        if k < n and log:
            log(f"Chỉ có {k}/{n} proxy còn sống: các luồng còn lại chạy IP thật.")
    except Exception as exc:  # noqa: BLE001
        if log:
            log(f"Không chọn được proxy ({type(exc).__name__}: {exc}) -> chạy IP thật.")
    return out


# ============================================================================
# NGUỒN ĐỌC OTP THỨ 2: hòm thư https://mail.nguyenmaucole.io.vn/
# Hỗ trợ mọi email đuôi @nguyenmaucole.io.vn, @*.nguyenmaucole.io.vn, @aptm.io.vn, @*.aptm.io.vn
# Đọc gom qua hòm chung admin@nguyenmaucole.io.vn (tag [email] ở đầu subject, cache 1.5s dùng chung cho đa luồng)
# kèm dự phòng hòm trực tiếp ?address=<email> khi admin@ bị trôi thư.
#   GET https://tempmail-backend.thincole.workers.dev/api/emails?address=<email>  ->  [{id, recipient, sender, subject, body_html, received_at}, ...]
# ============================================================================
MAILAPI_DOMAIN = "@nguyenmaucole.io.vn"
MAILAPI_ROOT_DOMAINS = ("nguyenmaucole.io.vn", "aptm.io.vn")
MAILAPI_ADMIN_INBOX = "admin@nguyenmaucole.io.vn"
MAILAPI_URL = "https://tempmail-backend.thincole.workers.dev/api/emails?address="
MAILAPI_ATTEMPTS = 15      # số lần hỏi API
MAILAPI_INTERVAL = 3       # giây giữa 2 lần hỏi
_MAILAPI_ADMIN_LOCK = threading.Lock()
_MAILAPI_ADMIN_CACHE: tuple[float, list[dict] | None] = (0.0, None)


def is_mailapi_email(email: str) -> bool:
    em = str(email or "").strip().lower()
    if "@" not in em:
        return False
    dom = em.rsplit("@", 1)[1].strip()
    return any(dom == root or dom.endswith("." + root) for root in MAILAPI_ROOT_DOMAINS)


def _mailapi_fetch_raw(address: str, timeout: float = 15.0) -> list[dict] | None:
    import urllib.parse
    import urllib.request
    addr = str(address or "").strip().lower()
    if not addr:
        return None
    url = MAILAPI_URL + urllib.parse.quote(addr)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        return None


def _mailapi_fetch_admin_cached(timeout: float = 15.0, ttl: float = 1.5, force: bool = False) -> list[dict] | None:
    """Đọc hòm chung admin@nguyenmaucole.io.vn có cache ngắn 1.5s để 30 luồng không spam trùng cùng 1 giây."""
    global _MAILAPI_ADMIN_CACHE
    now = time.monotonic()
    with _MAILAPI_ADMIN_LOCK:
        ts, cached = _MAILAPI_ADMIN_CACHE
        if not force and cached is not None and (now - ts) < ttl:
            return list(cached)
    fresh = _mailapi_fetch_raw(MAILAPI_ADMIN_INBOX, timeout=timeout)
    with _MAILAPI_ADMIN_LOCK:
        if fresh is not None:
            _MAILAPI_ADMIN_CACHE = (time.monotonic(), fresh)
            return list(fresh)
        ts, cached = _MAILAPI_ADMIN_CACHE
        if cached is not None and (time.monotonic() - ts) < 15.0:
            return list(cached)
    return None


def _mailapi_received_ts(mail: dict) -> float | None:
    """Chuyển received_at (UTC: 'YYYY-MM-DD HH:MM:SS' hoặc ISO-8601) sang Unix epoch."""
    from datetime import timezone
    raw = str(mail.get("received_at") or mail.get("created_at") or "").strip()
    if not raw:
        return None
    try:
        s = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(s.replace(" ", "T") if "T" not in s and len(s) >= 19 else s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return None


def _mailapi_belongs_to_email(mail: dict, target_email: str, from_admin: bool) -> bool:
    """Lọc đúng thư Meta/Muse gửi tới `target_email` trong hòm chung admin@nguyenmaucole.io.vn (an toàn đa luồng)."""
    if not isinstance(mail, dict):
        return False
    target = str(target_email or "").strip().lower()
    if not target:
        return False
    subj = str(mail.get("subject") or "").strip()
    subj_low = subj.lower()
    snd_low = str(mail.get("sender") or "").strip().lower()
    rec_low = str(mail.get("recipient") or "").strip().lower()

    # Bỏ qua thư Shopee / báo lỗi gửi mail lẫn trong hòm admin@
    if "shopee" in snd_low or "shopee" in subj_low or "delivery status notification" in subj_low:
        return False

    # Kiểm tra tag [email@domain] ở đầu subject (do tempmail-backend gắn khi gom về admin@)
    m_tag = re.match(r"^\[([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+)\]", subj)
    if m_tag:
        return m_tag.group(1).strip().lower() == target

    if not from_admin:
        return True

    if rec_low == target:
        return True
    body_low = str(mail.get("body_html") or mail.get("body") or "").lower()
    return target in subj_low or target in body_low


def mailapi_fetch(email: str, timeout: float = 15.0, force_admin: bool = False) -> list[dict] | None:
    """Lấy danh sách thư mới nhất của `email` từ hòm chung admin@nguyenmaucole.io.vn + dự phòng hòm trực tiếp."""
    target = str(email or "").strip().lower()
    if not target:
        return None
    admin_raw = _mailapi_fetch_admin_cached(timeout=timeout, force=force_admin)
    direct_raw = None if target == MAILAPI_ADMIN_INBOX else _mailapi_fetch_raw(target, timeout=timeout)
    if admin_raw is None and direct_raw is None:
        return None

    merged: list[dict] = []
    seen_ids: set[str] = set()
    for src_list, is_admin in ((admin_raw or [], True), (direct_raw or [], False)):
        for m in src_list:
            if not _mailapi_belongs_to_email(m, target, from_admin=is_admin):
                continue
            mid = str(m.get("id") or "")
            if mid and mid in seen_ids:
                continue
            if mid:
                seen_ids.add(mid)
            merged.append(m)

    def _sort_key(item: dict) -> tuple[float, int]:
        ts = _mailapi_received_ts(item) or 0.0
        try:
            iid = int(item.get("id") or 0)
        except Exception:  # noqa: BLE001
            iid = 0
        return (ts, iid)

    merged.sort(key=_sort_key, reverse=True)
    return merged


def mailapi_extract_otp(mail: dict) -> str | None:
    """Bóc mã 6 số từ 1 thư (tiêu đề + nội dung), bỏ qua tag [email], mã màu CSS (#123456) và phần <style>."""
    subject = str(mail.get("subject") or "")
    # Bỏ tiền tố [email@domain] trước khi tìm 6 số để tránh nhận nhầm số trong tên email
    subject = re.sub(r"^\s*\[[^\]]+\]\s*", "", subject)
    body = str(mail.get("body_html") or mail.get("body") or "")
    body = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = re.sub(r"&nbsp;|&#160;", " ", body)
    text = re.sub(r"#[0-9a-fA-F]{3,8}\b", " ", subject + " " + body)
    m = re.search(
        r"(?:use\s+code|login\s+code|security\s+code|dùng\s+mã|mã\s+xác\s+nhận|mã|code)\D{0,40}?(\d{6})\b",
        text,
        re.IGNORECASE,
    )
    if not m:
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return m.group(1) if m else None


# ============================================================================
# NGUỒN ĐỌC OTP THỨ 3: hòm thư tạm https://lay2fa.xyz/ (Lay2FA / Tinyhost)
# Hỗ trợ định dạng:
#   email|https://lay2fa.xyz/email
#   email|https://lay2fa.xyz/tao-email
#   email|lay2fa...
# ============================================================================
LAY2FA_API_BASE = "https://lay2fa.xyz/api/tempmail/inbox"
TINYHOST_API_BASE = "https://tinyhost.shop/api/email"
LAY2FA_ATTEMPTS = 16      # số lần hỏi API
LAY2FA_INTERVAL = 3       # giây giữa 2 lần hỏi


def is_lay2fa_account(acc_line: str, email: str) -> bool:
    """Kiểm tra xem dòng tài khoản có sử dụng dịch vụ lấy OTP từ Lay2FA hay không."""
    line_lower = str(acc_line or "").lower()
    if "lay2fa" in line_lower:
        return True
    parts = [p.strip() for p in (acc_line or "").split("|")]
    if len(parts) > 1 and any("lay2fa" in p.lower() for p in parts[1:]):
        return True
    return False


def parse_lay2fa_user_domain(acc_line: str, email: str) -> tuple[str, str]:
    """Tách username và domain từ email hoặc link lay2fa."""
    email_clean = str(email or "").strip()
    if "@" in email_clean:
        u, d = email_clean.split("@", 1)
        if u.strip() and d.strip():
            return u.strip(), d.strip()
    parts = [p.strip() for p in (acc_line or "").split("|")]
    for p in parts[1:]:
        m = re.search(r"lay2fa\.xyz/([a-zA-Z0-9_\-\.]+)@([a-zA-Z0-9_\-\.]+)", p)
        if m:
            return m.group(1), m.group(2)
    if "@" in email_clean:
        u, d = email_clean.split("@", 1)
        return u.strip(), d.strip()
    return email_clean, ""


def lay2fa_fetch(domain: str, user: str, timeout: float = 10.0) -> list[dict] | None:
    """Gọi API lay2fa.xyz hoặc fallback tinyhost.shop để lấy danh sách thư."""
    import urllib.parse
    import urllib.request
    clean_dom = urllib.parse.quote(domain.strip().lower())
    clean_usr = urllib.parse.quote(user.strip())

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*"
    }

    # 1. Gọi API lay2fa.xyz
    try:
        url1 = f"{LAY2FA_API_BASE}/{clean_dom}/{clean_usr}?page=1&limit=20"
        req = urllib.request.Request(url1, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("emails"), list):
                return data["emails"]
    except Exception:  # noqa: BLE001
        pass

    # 2. Fallback tinyhost.shop
    try:
        url2 = f"{TINYHOST_API_BASE}/{clean_dom}/{clean_usr}/?page=1&limit=20"
        req = urllib.request.Request(url2, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("emails"), list):
                return data["emails"]
    except Exception:  # noqa: BLE001
        pass

    return None


def lay2fa_extract_otp(mail: dict) -> str | None:
    """Bóc mã 6 số từ thư của Lay2FA (tiêu đề + nội dung text/html)."""
    subject = str(mail.get("subject") or "")
    body = str(mail.get("html_body") or mail.get("body") or "")
    body = re.sub(r"(?is)<(style|script)\b.*?</\1>", " ", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = re.sub(r"&nbsp;|&#160;", " ", body)
    text = re.sub(r"#[0-9a-fA-F]{3,8}\b", " ", subject + " " + body)
    m = re.search(r"(?:dùng\s+mã|mã\s+đăng\s+nhập|use\s+code|login\s+code|security\s+code|mã\s+xác\s+nhận|mã|code)\D{0,30}?(\d{6})\b", text, re.IGNORECASE)
    if not m:
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return m.group(1) if m else None


# ============================================================================
# ============================================================================
# NGUỒN ĐỌC OTP THỨ 4: hòm thư tạm https://tuan89.site/ (Tuan89 Temp Mail)
# Hỗ trợ định dạng:
#   email@tuan89.site | https://tuan89.site/?email=email%40tuan89.site
#   email@tuan89.site
#   https://tuan89.site/?email=email%40tuan89.site
# ============================================================================
TUAN89_API_BASE = "https://tuan89.site/api/temp-mail/inbox"
TUAN89_ATTEMPTS = 18      # số lần hỏi API (18 x 3s ~ 54s)
TUAN89_INTERVAL = 3       # giây giữa 2 lần hỏi


def is_tuan89_account(acc_line: str, email: str) -> bool:
    """Kiểm tra xem dòng tài khoản có sử dụng dịch vụ lấy OTP từ tuan89.site hay không."""
    target = f"{acc_line} {email}".lower()
    return "tuan89.site" in target or "@tuan89" in target


def parse_tuan89_email(acc_line: str, email: str) -> str:
    """Tách địa chỉ email tuan89 sạch từ dòng tài khoản hoặc query param URL."""
    target = (email or "").strip().strip('"\'')
    if "@" in target and not target.startswith("http"):
        return target
    m_url = re.search(r'email=([^&|\s]+)', acc_line)
    if m_url:
        import urllib.parse
        decoded = urllib.parse.unquote(m_url.group(1)).strip().strip('"\'')
        if "@" in decoded:
            return decoded
    m = re.search(r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', acc_line)
    if m:
        return m.group(1).strip()
    return target


def extract_account_email(acc_line: str) -> str:
    """Tách địa chỉ email từ dòng tài khoản (hỗ trợ email, email|link, link url, v.v.)."""
    raw = acc_line.split("|")[0].strip().strip('"\'')
    if "@" in raw and not raw.startswith("http"):
        return raw
    m_url = re.search(r'email=([^&|\s]+)', acc_line)
    if m_url:
        import urllib.parse
        decoded = urllib.parse.unquote(m_url.group(1)).strip().strip('"\'')
        if "@" in decoded:
            return decoded
    m = re.search(r'([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', acc_line)
    if m:
        return m.group(1).strip()
    return raw


def tuan89_fetch(email: str, timeout: float = 10.0) -> list[dict] | None:
    """Gọi API tuan89.site lấy danh sách thư trong hòm thư tạm."""
    clean_email = email.strip().lower()
    try:
        import urllib.parse
        url = f"{TUAN89_API_BASE}?email={urllib.parse.quote(clean_email)}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("success"):
                msgs = data.get("messages")
                if isinstance(msgs, list):
                    return msgs
                return []
    except Exception:
        pass
    return None


def tuan89_extract_otp(mail: dict) -> str | None:
    """Bóc mã OTP 6 số từ thư của Tuan89."""
    if not isinstance(mail, dict):
        return None
    # 1. Server bóc sẵn mã otp_code
    otp = str(mail.get("otp_code") or "").strip()
    if otp and re.fullmatch(r"\d{6}", otp):
        return otp
    # 2. Bóc từ subject, snippet, body
    subject = str(mail.get("subject") or "")
    snippet = str(mail.get("snippet") or "")
    body = str(mail.get("body") or mail.get("html") or mail.get("text") or "")
    text = f"{subject} {snippet} {body}"
    m = re.search(r"(?:dùng\s+mã|mã\s+đăng\s+nhập|use\s+code|login\s+code|security\s+code|mã\s+xác\s+nhận|mã|code|verification)\D{0,30}?(\d{6})\b", text, re.IGNORECASE)
    if not m:
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
    return m.group(1) if m else None


# ============================================================================
# NGUỒN ĐỌC OTP THỨ 5: hòm thư http://mail.monteam.net:8025/ (Monteam OTP Viewer)
# Hỗ trợ định dạng:
#   user@monteam.net
#   user@monteam.net|password|...
#   user@domain.com|http://mail.monteam.net:8025/ (hoặc ?email=...)
#   http://mail.monteam.net:8025/?email=user%40monteam.net
# ============================================================================
MONTEAM_API_BASES = (
    "http://mail.monteam.net:8025",
    "http://23.172.120.194:8025",
)
MONTEAM_ATTEMPTS = 18     # số lần hỏi API (18 x 3s ~ 54s)
MONTEAM_INTERVAL = 3      # giây giữa 2 lần hỏi


def is_monteam_account(acc_line: str, email: str = "") -> bool:
    """Kiểm tra xem dòng tài khoản có dùng dịch vụ OTP Monteam (:8025) hay không."""
    target = f"{acc_line} {email}".lower()
    return (
        "monteam.net" in target
        or "23.172.120.194:8025" in target
        or bool(re.search(r"https?://[^|\s]+:8025", target))
    )


def parse_monteam_email(acc_line: str, email: str = "") -> str:
    """Tách địa chỉ email sạch cho Monteam (hỗ trợ cả dòng chỉ có username khi kèm link monteam)."""
    clean = parse_tuan89_email(acc_line, email).strip().lower()
    if "@" in clean and not clean.startswith("http"):
        return clean
    first = (acc_line or "").split("|")[0].strip().strip('"\'').lower()
    if first and not first.startswith("http"):
        return first if "@" in first else f"{first}@monteam.net"
    return clean


def _monteam_mail_key(mail: dict) -> str:
    """Tạo khóa định danh thư ổn định cho snapshot seen (phòng trường hợp JSON không có trường id)."""
    mid = mail.get("id") or mail.get("_id")
    if mid:
        return str(mid)
    return f"{mail.get('created_at', '')}|{mail.get('subject', '')}|{mail.get('from', '')}|{str(mail.get('body', ''))[:80]}"


def monteam_fetch(email: str, acc_line: str = "", timeout: float = 10.0) -> list[dict] | None:
    """Gọi API http://mail.monteam.net:8025/api/email/{domain}/{user}/?page=1&limit=20."""
    import urllib.parse
    import urllib.request

    clean_email = parse_monteam_email(acc_line, email)
    if "@" not in clean_email:
        return None
    user, dom = clean_email.split("@", 1)
    if not user or not dom:
        return None

    bases: list[str] = []
    for part in str(acc_line or "").split("|"):
        m_orig = re.search(r"(https?://[^/\s]+:8025)", part.strip(), re.IGNORECASE)
        if m_orig:
            b = m_orig.group(1).rstrip("/")
            if b not in bases:
                bases.append(b)
    for b in MONTEAM_API_BASES:
        if b not in bases:
            bases.append(b)

    path = f"/api/email/{urllib.parse.quote(dom)}/{urllib.parse.quote(user)}/?page=1&limit=20"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }
    for base in bases:
        try:
            req = urllib.request.Request(f"{base}{path}", headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("emails"), list):
                matched = []
                for m in data["emails"]:
                    if not isinstance(m, dict):
                        continue
                    to_addr = str(m.get("to") or "").strip().lower()
                    if to_addr and to_addr != clean_email:
                        continue
                    matched.append(m)
                return matched
        except Exception:  # noqa: BLE001
            continue
    return None


def monteam_extract_otp(mail: dict) -> str | None:
    """Bóc mã OTP từ thư Monteam (ưu tiên trường `otp` từ server rồi fallback sang nội dung/tiêu đề)."""
    if not isinstance(mail, dict):
        return None
    for k in ("otp", "otp_code", "code"):
        val = str(mail.get(k) or "").strip()
        if val and re.fullmatch(r"\d{5,8}", val):
            return val
    corpus = f"{mail.get('subject') or ''}\n{mail.get('body') or mail.get('html') or mail.get('text') or ''}"
    m_ls = re.search(r"letter-spacing[^>]*>\s*(\d{5,8})\s*<", corpus, re.IGNORECASE)
    if m_ls:
        return m_ls.group(1)
    m_phr = re.search(r"\b(\d{5,8})\b\s+(?:is\s+your|là\s+mã)", corpus, re.IGNORECASE)
    if m_phr:
        return m_phr.group(1)
    return extract_mail_otp(mail)


_COOKIE_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _extract_line_cookies(acc_line: str) -> dict[str, str]:
    """Tách dict cookie sẵn có từ một dòng tài khoản (ví dụ: email|NO_PASS|CODE|datr=...; hatch_sess=...)."""
    for part in str(acc_line or "").split("|"):
        seg = part.strip()
        if not seg or "=" not in seg or seg.lower().startswith(("http://", "https://")):
            continue
        parsed: dict[str, str] = {}
        for kv in seg.split(";"):
            kv_s = kv.strip()
            if "=" not in kv_s:
                continue
            k, v = kv_s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k and _COOKIE_KEY_RE.fullmatch(k) and v != "":
                parsed[k] = v
        if parsed.get("hatch_sess"):
            return parsed
    return {}


# ============================================================================
# NGUỒN ĐỌC OTP CHÍNH (DONGVANFB OAUTH2 API - https://docs.dongvanfb.net/)
# & NGUỒN DỰ PHÒNG (SMAIL1S API - https://smail1s.com/api-docs)
# Toàn bộ logic API dùng chung nằm tại mail_otp_api.py
# ============================================================================


def safe_activate_tab(page, tab_or_idx=0):
    """Kích hoạt tab an toàn, tương thích DrissionPage, không bao giờ gây lỗi 'list index out of range'."""
    try:
        if page is None:
            return
        tabs = getattr(page, "tab_ids", None)
        if not tabs:
            return
        if isinstance(tab_or_idx, int):
            # Nếu chỉ có 1 tab thì nó đã là tab hiện tại
            if len(tabs) <= 1:
                return
            # DrissionPage 1-based index (0 bị chuyển thành 1). Do đó truyền trực tiếp tab_id:
            idx = 0 if tab_or_idx == 0 else (tab_or_idx - 1)
            if 0 <= idx < len(tabs):
                page.activate_tab(tabs[idx])
        else:
            page.activate_tab(tab_or_idx)
    except Exception:
        pass


# LỚP WORKER THREAD CHẠY TỪNG TÀI KHOẢN TRONG POOL
# ============================================================================
def _pick_free_local_port(preferred: int = 0) -> int:
    """Chọn cổng loopback còn trống cho Chrome (tránh dùng co.auto_port() của DrissionPage vì
    DrissionPage ghi đè user_data_path sang %TEMP%\\DrissionPage\\autoPortData\\<port> rồi quên xóa)."""
    if preferred and 1024 <= int(preferred) <= 65535:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", int(preferred)))
                return int(preferred)
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


_GUI_PROFILE_ROOT = os.path.join(tempfile.gettempdir(), "muse_gui_profiles")


def _cleanup_stale_drission_temp(max_age_sec: int = 1800) -> int:
    """Dọn các thư mục profile tạm cũ (DrissionPage autoPortData + muse_gui_profiles + muse_gui_worker_*)
    bị sót từ phiên trước (bỏ qua thư mục đang bị tiến trình sống khóa)."""
    removed = 0
    cutoff = time.time() - max(60, int(max_age_sec))
    tmp_root = tempfile.gettempdir()

    # 1. Thư mục autoPortData cũ do DrissionPage rò rỉ trước đây
    auto_dir = os.path.join(tmp_root, "DrissionPage", "autoPortData")
    if os.path.isdir(auto_dir):
        try:
            for entry in os.scandir(auto_dir):
                if not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                        if not os.path.exists(entry.path):
                            removed += 1
                except OSError:
                    pass
        except OSError:
            pass

    # 2. Thư mục con cũ trong %TEMP%\muse_gui_profiles (chỉ xóa của PID cũ đã thoát hoặc quá cũ)
    my_pid_tag = f"_{os.getpid()}_"
    if os.path.isdir(_GUI_PROFILE_ROOT):
        try:
            for entry in os.scandir(_GUI_PROFILE_ROOT):
                if not entry.is_dir(follow_symlinks=False) or my_pid_tag in entry.name:
                    continue
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                        if not os.path.exists(entry.path):
                            removed += 1
                except OSError:
                    pass
        except OSError:
            pass

    # 3. Thư mục muse_gui_worker_* cũ còn sót lại
    try:
        for entry in os.scandir(tmp_root):
            if entry.is_dir(follow_symlinks=False) and entry.name.startswith("muse_gui_worker_"):
                try:
                    if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        shutil.rmtree(entry.path, ignore_errors=True)
                        if not os.path.exists(entry.path):
                            removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


class LoginWorker(threading.Thread):
    def __init__(
        self,
        worker_id: int,
        task_queue: queue.Queue,
        controller: WorkerController,
        headless: bool,
        chrome_path: str,
        delay_between: int,
        proxy_str: str | None = None,
        use_fingerprint: bool = True,
        manual_captcha: bool = False,
    ):
        super().__init__()
        self.use_fingerprint = use_fingerprint
        self.manual_captcha = manual_captcha
        self.worker_id = worker_id
        self.task_queue = task_queue
        self.controller = controller
        self.headless = headless
        self.chrome_path = chrome_path
        self.delay_between = delay_between
        self.proxy_str = proxy_str
        self.profile_dir = self._fresh_profile_dir()
        self.port = 9310 + worker_id * 5
        self.daemon = True

    def _fresh_profile_dir(self) -> str:
        """Tạo thư mục profile riêng cho mỗi lần mở Chrome (không bao giờ đụng khóa với Chrome cũ còn sót)."""
        os.makedirs(_GUI_PROFILE_ROOT, exist_ok=True)
        return os.path.join(_GUI_PROFILE_ROOT, f"w{self.worker_id}_{os.getpid()}_{uuid.uuid4().hex[:6]}")

    def _build_options(self, prof: dict | None = None) -> "ChromiumOptions":
        self.port = _pick_free_local_port(0)
        self.profile_dir = self._fresh_profile_dir()
        co = ChromiumOptions()
        co.set_browser_path(self.chrome_path)
        co.set_local_port(self.port)
        co.set_user_data_path(self.profile_dir)
        co.remove_extensions()
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        # Chặn tuyệt đối mọi extension (kể cả extension cài ép qua Chrome Policy như ProtonVPN)
        co.set_argument("--disable-extensions")
        co.set_argument("--disable-component-extensions-with-background-pages")
        co.set_argument("--disable-default-apps")
        co.set_argument("--disable-sync")
        co.set_argument("--mute-audio")
        co.set_argument("--disable-background-networking")
        co.set_argument("--disable-background-timer-throttling")
        co.set_argument("--disable-renderer-backgrounding")
        co.set_argument("--disable-client-side-phishing-detection")
        co.set_argument("--disable-component-update")
        co.set_argument("--disable-domain-reliability")
        co.set_argument("--metrics-recording-only")
        co.set_argument("--no-pings")
        co.set_argument("--disable-features=Translate,MediaRouter,OptimizationHints,InterestFeedContentSuggestions,AutofillServerCommunication")
        co.set_argument("--js-flags=--max-old-space-size=256")
        co.set_argument("--disk-cache-size=16777216")
        co.set_argument("--media-cache-size=16777216")
        co.set_argument("--disable-gpu-shader-disk-cache")
        co.set_argument("--disable-blink-features=AutomationControlled")
        if self.proxy_str:
            try:
                import proxy_manager as pm
                fport = pm.start_local_forwarder(self.proxy_str)
                co.set_argument(f"--proxy-server=http://127.0.0.1:{fport}")
                # Trang đọc hòm thư đi thẳng, không qua proxy: nhanh và tránh proxy chặn làm không đọc được OTP
                co.set_argument("--proxy-bypass-list=dongvanfb.net;*.dongvanfb.net;smail1s.com;*.smail1s.com;tempmail.plus;*.tempmail.plus;tuan89.site;*.tuan89.site;lay2fa.xyz;*.lay2fa.xyz;nguyenmaucole.io.vn;*.nguyenmaucole.io.vn;aptm.io.vn;*.aptm.io.vn;tempmail-backend.thincole.workers.dev;monteam.net;*.monteam.net;23.172.120.194;localhost;127.0.0.1")
            except Exception as exc:  # noqa: BLE001
                self.controller.log(f"[Luồng {self.worker_id}] Không bật được proxy ({exc}) -> chạy IP thật")
        if prof:
            import fingerprint as fpm
            for a in fpm.chrome_args(prof):          # cửa sổ / tỉ lệ hiển thị / ngôn ngữ theo hồ sơ ngẫu nhiên
                co.set_argument(a)
        elif not self.headless:
            co.set_argument("--window-size=1200,800")
        if self.headless:
            co.headless(True)
        return co

    def _wipe_profile(self):
        """Xoá sạch hồ sơ Chrome của luồng (cookie, cache, localStorage, lịch sử...) để tài khoản kế tiếp bắt đầu từ trắng."""
        for _ in range(5):
            try:
                shutil.rmtree(self.profile_dir, ignore_errors=True)
                if not os.path.exists(self.profile_dir):
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)

    def _launch_browser(self, acc_line: str = "", email: str = ""):
        """Mở Chrome MỚI với hồ sơ trắng (cùng proxy cố định của luồng) + tab Muse (+ tab DongVanFB nếu là acc DongVan)."""
        self._wipe_profile()
        prof = None
        if self.use_fingerprint:
            try:
                import fingerprint as fpm
                prof = fpm.make_profile()
            except Exception as exc:  # noqa: BLE001
                self.controller.log(f"[Luồng {self.worker_id}] Không tạo được hồ sơ trình duyệt ({exc}) -> dùng mặc định")

        page = None
        for attempt in range(1, 4):
            try:
                co = self._build_options(prof)
                page = ChromiumPage(co)
                break
            except Exception as exc:
                self._wipe_profile()
                if attempt >= 3:
                    raise
                self.controller.log(f"[Luồng {self.worker_id}] Khởi động Chrome lần {attempt} chưa thành công ({exc}), thử lại...")
                time.sleep(1.5)

        dongvan_tab = None
        try:
            if prof:
                import fingerprint as fpm
                fpm.apply_profile(page, prof)
                self.controller.log(
                    f"[Luồng {self.worker_id}] Hồ sơ trình duyệt mới: màn hình {prof['screen'][0]}x{prof['screen'][1]}, "
                    f"cửa sổ {prof['window'][0]}x{prof['window'][1]}, DPR {prof['dpr']}, {prof['cores']} nhân/{prof['memory']}GB, "
                    f"GPU {prof['gpu_renderer'][7:45]}, ngôn ngữ {prof['lang']}")
            # Chặn video/ảnh nền/font/analytics nặng trên muse.ai (giữ nguyên toàn bộ auth.meta.com & ảnh Captcha)
            try:
                page.run_cdp("Network.enable")
                page.run_cdp("Network.setBlockedURLs", urls=_LEAN_BLOCKED_URLS)
            except Exception:
                pass
            page.get("https://muse.ai")
            time.sleep(0.6)
        except Exception:
            try:
                page.quit(timeout=2, force=True, del_data=True)
            except Exception:  # noqa: BLE001
                pass
            self._wipe_profile()
            raise
        return page, dongvan_tab

    def _close_browser(self, page):
        """Tắt hẳn Chrome của luồng rồi xoá sạch hồ sơ tạm ngoài nền để nhận TK mới ngay."""
        old_dir = self.profile_dir
        try:
            page.quit(timeout=2, force=True, del_data=True)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.25)

        def _bg_wipe(d=old_dir):
            for _ in range(5):
                try:
                    shutil.rmtree(d, ignore_errors=True)
                    if not os.path.exists(d):
                        return
                except Exception:
                    pass
                time.sleep(0.5)

        threading.Thread(target=_bg_wipe, daemon=True).start()

    def run(self):
        proxy_note = " qua proxy cố định" if self.proxy_str else " (IP thật)"
        try:
            while self.controller.is_running:
                try:
                    item = self.task_queue.get(timeout=1.0)
                except queue.Empty:
                    break

                row_idx, acc_line = item
                email = extract_account_email(acc_line)
                if is_tuan89_account(acc_line, email):
                    email = parse_tuan89_email(acc_line, email)
                elif is_monteam_account(acc_line, email):
                    email = parse_monteam_email(acc_line, email)

                try:
                    # BỎ QUA NGAY nếu tài khoản đã xác nhận là ACC CHẾT (Muse is disconnected) từ trước
                    if self.controller.is_dead(email):
                        self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ Đã xác định là ACC CHẾT (Muse is disconnected) từ trước -> BỎ QUA LUÔN.")
                        self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
                        self.controller.record_result(False)
                    else:
                        handled = False
                        # 1. ƯU TIÊN 0-CHROME (cookie sẵn): nếu dòng có hatch_sess=..., kích hoạt thẳng qua HTTP
                        pre_ck = _extract_line_cookies(acc_line)
                        if pre_ck.get("hatch_sess") and self.controller.is_running:
                            handled = self._try_http_existing_cookies(row_idx, email, pre_ck)

                        # 2. ƯU TIÊN 0-CHROME (đăng nhập OTP): gửi/nhận OTP bằng curl_cffi, chỉ mở Chrome khi bị chặn/checkpoint
                        if not handled and self.controller.is_running:
                            handled = self._try_http_otp_login(row_idx, acc_line, email)

                        # 3. FALLBACK CHROME: chỉ mở khi 0-Chrome không tự xử lý được (checkpoint / 2FA / consent / anti-bot)
                        if not handled and self.controller.is_running:
                            with _CHROME_FALLBACK_SEM:
                                if self.controller.is_running:
                                    page = None
                                    try:
                                        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Mở Chrome dự phòng (hồ sơ trắng, Port {self.port}){proxy_note}...")
                                        page, dongvan_tab = self._launch_browser(acc_line, email)
                                        self.process_single_account(page, dongvan_tab, row_idx, acc_line, email)
                                    except Exception as e:
                                        self.controller.log(f"[Luồng {self.worker_id}] Lỗi xử lý {email}: {e}")
                                        self.controller.update_status(row_idx, f"Lỗi: {e}", "#ef4444")
                                        self.controller.record_result(False)
                                    finally:
                                        if page is not None:
                                            self._close_browser(page)
                                            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đã tắt Chrome và xoá toàn bộ cookie/hồ sơ.")
                finally:
                    self.task_queue.task_done()

                self.controller.log(f"[Luồng {self.worker_id}] Đã hoàn thành tác vụ cho {email}, sẵn sàng nhận tài khoản mới...")
                if self.delay_between > 0 and self.controller.is_running:
                    time.sleep(self.delay_between)
        finally:
            self._wipe_profile()
            self.controller.log(f"[Luồng {self.worker_id}] Kết thúc luồng.")

    def _try_http_existing_cookies(self, row_idx: int, email: str, pre_ck: dict[str, str]) -> bool:
        """Kích hoạt & làm mới `hatch_vml` từ cookie có sẵn qua HTTP thuần (0 Chrome). Trả True nếu đã xử lý xong."""
        try:
            px_note = f" qua {self.proxy_str.split(':')[0]}" if self.proxy_str else ""
            self.controller.log(
                f"[Luồng {self.worker_id}] [{email}] Phát hiện cookie sẵn trong file ({len(pre_ck)} cookies) -> kiểm tra & làm mới qua HTTP (0 Chrome){px_note}..."
            )
            self.controller.update_status(row_idx, "Đang kích hoạt HTTP (cookie sẵn)...", "#38bdf8")
            self.controller.set_otp(row_idx, "Cookie sẵn")
            st_fast, ck_out, exp_out, detail_fast = _activate_session_curl_cffi(
                pre_ck, {}, proxy_str=self.proxy_str, wake_vm=True
            )
            if st_fast == "dead":
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ Cookie sẵn báo ACC CHẾT ({detail_fast}) -> bỏ qua Chrome.")
                self.controller.mark_dead(email, detail_fast or DEAD_STATUS)
                self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
                self.controller.record_result(False)
                return True
            if st_fast == "ok" and ck_out.get("hatch_vml"):
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] ✓ Kích hoạt HTTP thành công (0 Chrome · {detail_fast}) -> lưu cookie mới!")
                self.controller.save_account_success(row_idx, email, ck_out, exp_out)
                return True
            self.controller.log(
                f"[Luồng {self.worker_id}] [{email}] Cookie sẵn chưa kích hoạt được ({detail_fast or st_fast}) -> chuyển sang luồng OTP..."
            )
        except Exception as exc:
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Lỗi kiểm tra cookie sẵn ({exc}) -> chuyển sang luồng OTP...")
        return False

    def _snapshot_otp_state(self, acc_line: str, email: str) -> dict[str, set[str] | None]:
        """Chụp danh sách thư đang có trước khi gửi yêu cầu OTP để chỉ nhận thư mới."""
        snap: dict[str, set[str] | None] = {
            "tuan89": None,
            "mailapi": None,
            "lay2fa": None,
            "monteam": None,
            "dongvan": None,
        }
        if is_tuan89_account(acc_line, email):
            clean_em = parse_tuan89_email(acc_line, email)
            before_t89 = tuan89_fetch(clean_em)
            snap["tuan89"] = {str(m.get("id")) for m in before_t89 if m.get("id")} if before_t89 is not None else None
        elif is_monteam_account(acc_line, email):
            clean_mt = parse_monteam_email(acc_line, email)
            before_mt = monteam_fetch(clean_mt, acc_line)
            snap["monteam"] = {_monteam_mail_key(m) for m in before_mt} if before_mt is not None else None
        elif is_lay2fa_account(acc_line, email):
            u, d = parse_lay2fa_user_domain(acc_line, email)
            before_l2f = lay2fa_fetch(d, u)
            snap["lay2fa"] = {str(m.get("id")) for m in before_l2f} if before_l2f is not None else None
        elif is_mailapi_email(email):
            before = mailapi_fetch(email)
            snap["mailapi"] = {str(m.get("id")) for m in before} if before is not None else None
        else:
            snap["dongvan"] = snapshot_mailbox(
                acc_line,
                email,
                remember_otp_fn=lambda c: self.controller.remember_otp(email, c),
            )
        return snap

    def _poll_otp_code(self, row_idx: int, acc_line: str, email: str, snapshots: dict[str, set[str] | None]) -> tuple[str | None, int]:
        """Đọc OTP từ đúng nguồn API của dòng tài khoản, trả về `(otp_code, max_attempts)`."""
        if is_tuan89_account(acc_line, email):
            return self._otp_from_tuan89(row_idx, email, snapshots.get("tuan89")), TUAN89_ATTEMPTS
        if is_monteam_account(acc_line, email):
            return self._otp_from_monteam(row_idx, acc_line, email, snapshots.get("monteam")), MONTEAM_ATTEMPTS
        if is_lay2fa_account(acc_line, email):
            return self._otp_from_lay2fa(None, row_idx, acc_line, email, snapshots.get("lay2fa")), LAY2FA_ATTEMPTS
        if is_mailapi_email(email):
            return self._otp_from_mailapi(row_idx, email, snapshots.get("mailapi")), MAILAPI_ATTEMPTS
        return self._otp_from_dongvan(None, None, row_idx, acc_line, email, snapshots.get("dongvan")), OTP_READ_ATTEMPTS

    def _try_http_otp_login(self, row_idx: int, acc_line: str, email: str) -> bool:
        """Đăng nhập Muse.ai bằng OTP thuần HTTP (`curl_cffi`, 0 Chrome).
        Trả True nếu đã chốt kết quả (thành công, hết OTP, hoặc TK chết); False nếu cần fallback mở Chrome."""
        if "@" not in (email or ""):
            return False
        try:
            from curl_cffi import requests as rq
        except Exception:
            return False

        px = _format_proxy_for_curl(self.proxy_str)
        px_note = f" qua {self.proxy_str.split(':')[0]}" if self.proxy_str else ""
        wf_id = str(uuid.uuid4())
        base_hdr = {
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/",
            "Accept": "*/*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "X-Hatch-Waterfall-Id": wf_id,
        }

        try:
            sess_kw = {"impersonate": "chrome"}
            if px:
                sess_kw["proxy"] = px
            with rq.Session(**sess_kw) as sess:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] ⚡ Đăng nhập OTP qua HTTP (0 Chrome){px_note}...")
                self.controller.update_status(row_idx, "⚡ Kết nối Muse (0 Chrome)...", "#38bdf8")

                r0 = sess.get("https://muse.ai/", timeout=15.0)
                if r0.status_code >= 400 or "/blocked" in str(getattr(r0, "url", "")).lower():
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] Muse trả HTTP {r0.status_code} khi tải trang -> fallback Chrome...")
                    return False

                rb = sess.get("https://muse.ai/api/auth/native/bootstrap", headers=base_hdr, timeout=15.0)
                if rb.status_code != 200:
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] Bootstrap HTTP {rb.status_code} -> fallback Chrome...")
                    return False
                try:
                    jb = rb.json() or {}
                except Exception:
                    jb = {}
                csrf = str(jb.get("csrf_token") or "").strip()
                flow_st = str(jb.get("flow_state") or "")
                if not csrf or ("started" not in flow_st and flow_st):
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] Bootstrap state={flow_st or '?'} -> fallback Chrome...")
                    return False

                auth_hdr = {
                    **base_hdr,
                    "Content-Type": "application/json",
                    "X-Hatch-CSRF-Token": csrf,
                    "X-Hatch-Caa-Reg-Entry-Point": "login_home",
                }

                # Chụp mailbox + đặt mốc thời gian TRƯỚC khi gọi send-otp
                snapshots = self._snapshot_otp_state(acc_line, email)
                self._otp_not_before = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=2)

                rs = sess.post(
                    "https://muse.ai/api/auth/native/send-otp",
                    headers=auth_hdr,
                    json={"contact_point": email},
                    timeout=18.0,
                )
                try:
                    js = rs.json() or {}
                except Exception:
                    js = {}
                if rs.status_code not in (200, 201):
                    err_type = js.get("type") or f"HTTP {rs.status_code}"
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] send-otp ({err_type}) -> fallback Chrome...")
                    return False

                reg_state = str(js.get("registration_state") or "")
                if reg_state != "otp_sent":
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] send-otp trả state={reg_state} -> fallback Chrome...")
                    return False

                self.controller.update_status(row_idx, "⚡ Đã gửi OTP (0 Chrome)...", "#f59e0b")

                otp_code, otp_attempts = self._poll_otp_code(row_idx, acc_line, email, snapshots)
                if not self.controller.is_running:
                    return True
                if not otp_code:
                    self.controller.update_status(row_idx, f"Không lấy được OTP sau {otp_attempts} lần", "#ef4444")
                    self.controller.record_result(False)
                    return True

                self.controller.remember_otp(email, otp_code)
                self.controller.set_otp(row_idx, otp_code)
                self.controller.update_status(row_idx, f"⚡ Xác nhận OTP {otp_code} (0 Chrome)...", "#818cf8")
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đã nhận OTP {otp_code} -> gửi confirm-otp (0 Chrome)...")

                rc = sess.post(
                    "https://muse.ai/api/auth/native/confirm-otp",
                    headers=auth_hdr,
                    json={
                        "otp_code": otp_code,
                        "remember_device": True,
                        "security_key_related_origins": False,
                    },
                    timeout=20.0,
                )
                try:
                    jc = rc.json() or {}
                except Exception:
                    jc = {}

                if rc.status_code >= 400:
                    err_type = jc.get("type") or f"HTTP {rc.status_code}"
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] confirm-otp ({err_type}) -> fallback Chrome...")
                    return False

                post_state = str(jc.get("registration_state") or "")
                if jc.get("checkpoint_url") or post_state in (
                    "two_factor_required",
                    "account_selection_required",
                    "completion_required",
                ):
                    self.controller.log(
                        f"[Luồng {self.worker_id}] [{email}] Cần xử lý thêm trên trình duyệt ({post_state or 'checkpoint'}) -> fallback Chrome..."
                    )
                    return False

                frl_token = ""
                ams = jc.get("auth_meta_session") if isinstance(jc, dict) else None
                if isinstance(ams, dict):
                    frl_token = str(ams.get("frl_access_token") or "").strip()
                if frl_token:
                    try:
                        r_meta = sess.post(
                            "https://auth.meta.com/hatch/session/bootstrap/",
                            data={"frl_access_token": frl_token},
                            headers={
                                "Origin": "https://muse.ai",
                                "Referer": "https://muse.ai/",
                                "Content-Type": "application/x-www-form-urlencoded",
                            },
                            allow_redirects=True,
                            timeout=15.0,
                        )
                        meta_url = str(getattr(r_meta, "url", "") or "").lower()
                        if any(k in meta_url for k in ("checkpoint", "instagram.com", "/blocked")):
                            self.controller.log(f"[Luồng {self.worker_id}] [{email}] auth.meta chuyển hướng checkpoint -> fallback Chrome...")
                            return False
                    except Exception:
                        pass

                muse_ck, muse_exp = _extract_muse_cookies_from_session(sess)
                if not muse_ck.get("hatch_sess"):
                    redir = str(jc.get("redirect_to") or "/")
                    if redir.startswith("/"):
                        try:
                            sess.get(f"https://muse.ai{redir}", allow_redirects=True, timeout=15.0)
                            muse_ck, muse_exp = _extract_muse_cookies_from_session(sess)
                        except Exception:
                            pass

                if not muse_ck.get("hatch_sess") or "hatch_checkpoint_oidc_return" in muse_ck:
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] Chưa có hatch_sess sau confirm-otp -> fallback Chrome...")
                    return False

                st_act, ck_out, exp_out, detail_act = _activate_session_curl_cffi(
                    muse_ck, muse_exp, proxy_str=self.proxy_str, wake_vm=True
                )
                if st_act == "dead":
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ {detail_act} -> TK CHẾT, loại ra (0 Chrome).")
                    self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
                    self.controller.mark_dead(email, detail_act or DEAD_STATUS)
                    self.controller.record_result(False)
                    return True
                if st_act == "ok" and ck_out.get("hatch_vml"):
                    self.controller.log(
                        f"[Luồng {self.worker_id}] [{email}] ✓ Đăng nhập OTP + kích hoạt HTTP thành công (0 Chrome · {detail_act})!"
                    )
                    self.controller.save_account_success(row_idx, email, ck_out, exp_out)
                    return True

                self.controller.log(
                    f"[Luồng {self.worker_id}] [{email}] Chưa lấy được hatch_vml qua HTTP ({detail_act or st_act}) -> fallback Chrome..."
                )
                return False
        except Exception as exc:
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Lỗi luồng HTTP 0-Chrome ({exc}) -> fallback Chrome...")
            return False

    @staticmethod
    def _find_dongvan_otp(dongvan_tab, email: str, not_before=None, exclude=None) -> str | None:
        """Dò bảng hòm thư DongVanFB: trả về mã OTP 6 số của thư MỚI NHẤT gửi cho đúng email.
        - not_before: chỉ nhận thư có giờ >= mốc này (giờ bấm 'Continue' trên Muse trừ ~2 phút dung sai). Trước đây chỉ lọc
          'trong 1 giờ gần đây' nên lấy nhầm mã của lần đăng nhập trước (còn nằm trong bảng) khi thư mới chưa về.
        - exclude: tập mã đã dùng/đã thấy ở lần trước của email này -> không nhận lại."""
        exclude = exclude or set()
        rows = dongvan_tab.run_js("""
            let trs = Array.from(document.querySelectorAll('table tr'));
            return trs.map(r => Array.from(r.querySelectorAll('th, td')).map(c => c.innerText.trim()));
        """)
        if not rows or len(rows) <= 1:
            return None
        best = None   # (thời gian, mã)
        for row in rows[1:]:
            # Bỏ qua dòng đang tải dữ liệu
            if len(row) > 2 and row[2] == '...':
                continue
            # Bỏ qua nếu dòng này không thuộc về tài khoản hiện tại
            if len(row) > 0 and email.lower() not in row[0].lower():
                continue

            row_text = " ".join(row)
            time_col = row[3] if len(row) > 3 else ""
            # Kiểm tra xem thư này có phải thư mới nhận hôm nay hay không
            if not is_recent_mail_time(time_col):
                continue
            mail_dt = parse_mail_time(time_col)
            if not_before is not None and mail_dt is not None and mail_dt < not_before:
                continue   # thư cũ (trước lần yêu cầu mã này)

            m = re.search(r'(?:use\s+code|login\s+code|mã\s+xác\s+nhận|code)\s*[:\-]?\s*(\d{6})', row_text, re.IGNORECASE)
            if not m:
                if len(row) >= 6 and re.search(r'^\d{6}', row[5]):
                    m = re.search(r'(\d{6})', row[5])
                elif re.search(r'\b\d{6}\b', row_text):
                    m = re.search(r'\b\d{6}\b', row_text)
            if not m:
                continue
            code = m.group(1)
            if code in exclude:
                continue   # mã đã dùng ở lần trước
            key = mail_dt or datetime.min
            if best is None or key > best[0]:
                best = (key, code)
        return best[1] if best else None

    @staticmethod
    def _meta_checkpoint(page) -> bool:
        """Trang bị Meta chuyển sang đăng nhập Instagram / vòng chuyển hướng xác minh (redirect-cycle) -> True."""
        try:
            url = str(page.url or "").lower()
        except Exception:  # noqa: BLE001
            return False
        return ("instagram.com" in url) or ("redirect-cycle" in url)

    def _fail_checkpoint(self, row_idx: int, email: str):
        """Muse/Meta chuyển sang instagram.com: báo TK LỖI ngay, ghi email vào file riêng, KHÔNG coi là TK chết; luồng tắt Chrome và sang TK kế."""
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Muse chuyển sang instagram.com -> báo TK LỖI, bỏ qua TK này (sang tài khoản kế tiếp).")
        self.controller.update_status(row_idx, CHECKPOINT_STATUS, "#ef4444")
        self.controller.mark_checkpoint(email)
        self.controller.record_result(False)

    @staticmethod
    def _meta_manual_checkpoint(page) -> bool:
        """Meta/Muse đòi xác minh 'Confirm you're human' hoặc hiện Captcha (auth.meta.com/checkpoints/..., recaptcha/hcaptcha/arkose...)."""
        try:
            url = str(page.url or "").lower()
        except Exception:  # noqa: BLE001
            return False
        if any(k in url for k in ("auth.meta.com/checkpoints", "/checkpoints/", "checkpoint", "challenge", "captcha")):
            return True
        try:
            has_captcha = page.run_js("""
                var t = (document.body && document.body.innerText) || '';
                if (/confirm you(?:'|\\u2019)?re human|confirm you are human|verify you(?:'|\\u2019)?re human|verify you are human|security check|kiểm tra bảo mật|xác minh bạn là con người|xác nhận bạn là người thật|xác minh bạn là người thật/i.test(t)) return true;
                if (document.querySelector('iframe[src*="captcha" i], iframe[src*="recaptcha" i], iframe[src*="arkose" i], iframe[src*="hcaptcha" i], iframe[src*="funcaptcha" i], [id*="captcha" i], [class*="captcha" i]')) return true;
                return false;
            """)
            return bool(has_captcha)
        except Exception:  # noqa: BLE001
            return False

    def _fail_verify(self, row_idx: int, email: str):
        """Meta/Muse bắt xác minh Captcha tay (Confirm you're human...): BỎ QUA NGAY LẬP TỨC, tắt Chrome và sang TK kế."""
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] 🖐 Yêu cầu Captcha tay / xác minh con người -> BỎ QUA LUÔN (không chờ).")
        self.controller.update_status(row_idx, CAPTCHA_STATUS, "#ef4444")
        self.controller.mark_captcha(email)
        self.controller.record_result(False)

    def _wait_manual_captcha(
        self,
        page,
        row_idx: int,
        email: str,
        wait_sec: int = MANUAL_CAPTCHA_WAIT_SEC,
        wait_for_otp_box: bool = False,
    ) -> tuple[bool, dict, dict]:
        """Tạm dừng tối đa wait_sec giây (mặc định 10 phút = 600s) để người dùng nhập Captcha / xác minh bằng tay trên trình duyệt."""
        try:
            safe_activate_tab(page, 0)
            page.run_cdp("Page.bringToFront")
        except Exception:  # noqa: BLE001
            pass

        mins = wait_sec // 60
        self.controller.log(
            f"[Luồng {self.worker_id}] [{email}] 🖐 Cần xác minh Captcha bằng tay! "
            f"Tạm dừng tối đa {mins} phút ({wait_sec}s) để bạn thao tác trên cửa sổ Chrome (Luồng {self.worker_id})..."
        )

        deadline = time.time() + wait_sec
        while time.time() < deadline:
            if not self.controller.is_running:
                return False, {}, {}

            rem = max(0, int(deadline - time.time()))
            self.controller.update_status(
                row_idx,
                f"🖐 Chờ nhập Captcha tay ({rem // 60:02d}:{rem % 60:02d})...",
                "#f59e0b",
            )

            if self._meta_checkpoint(page):
                self._fail_checkpoint(row_idx, email)
                return False, {}, {}

            if wait_for_otp_box:
                try:
                    is_otp = page.run_js("""
                        return !!(document.querySelector('input[autocomplete="one-time-code"]') || 
                                  document.querySelector('input[aria-label="6-digit security code"]') ||
                                  document.querySelector('input.sr-only'));
                    """)
                    if is_otp and not self._meta_manual_checkpoint(page):
                        self.controller.log(f"[Luồng {self.worker_id}] [{email}] ✓ Đã qua bước xác minh tay! Tiếp tục lấy mã OTP...")
                        return True, {}, {}
                except Exception:  # noqa: BLE001
                    pass

            try:
                cdp = page.run_cdp("Storage.getCookies")
                clist = cdp.get("cookies", [])
                m_cookies = {c["name"]: c["value"] for c in clist if "muse.ai" in c.get("domain", "")}
                if "hatch_sess" in m_cookies and not self._meta_manual_checkpoint(page):
                    cookies_exp = {
                        c["name"]: int(float(c.get("expires", -1)))
                        for c in clist
                        if "muse.ai" in c.get("domain", "") and c.get("expires", 0) > 0
                    }
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] ✓ Người dùng đã xác minh Captcha thành công! Tiếp tục nạp cookie...")
                    return True, m_cookies, cookies_exp
            except Exception:  # noqa: BLE001
                pass

            time.sleep(1)

        self.controller.log(
            f"[Luồng {self.worker_id}] [{email}] ⏰ Quá {mins} phút chờ nhập Captcha bằng tay -> tạm bỏ qua tài khoản này (có thể bấm Retry Lỗi để chạy lại)."
        )
        self.controller.update_status(row_idx, "Quá 10p chờ Captcha tay", "#ef4444")
        self.controller.record_result(False)
        return False, {}, {}

    @staticmethod
    def _muse_disconnected(page, wait_sec: float = 6.0) -> bool:
        """Đợi tối đa wait_sec giây: trang hiện chữ 'Muse is disconnected' -> True; thấy ô soạn tin (TK bình thường) -> False."""
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            try:
                state = page.run_js(
                    "var t=(document.body&&document.body.innerText)||'';"
                    "if(/Muse is disconnected|disconnected Muse to protect/i.test(t))return 'dead';"
                    "if(document.querySelector('textarea'))return 'ok';return '';")
            except Exception:  # noqa: BLE001
                state = ""
            if state == "dead":
                return True
            if state == "ok":
                return False
            time.sleep(0.5)
        return False

    def _otp_from_tuan89(self, row_idx: int, email: str, seen: set[str] | None) -> str | None:
        """Hỏi API tuan89.site mỗi TUAN89_INTERVAL giây (tối đa TUAN89_ATTEMPTS lần), chỉ nhận thư MỚI có mã 6 số."""
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP qua Tuan89 Temp Mail API...")
        for attempt in range(1, TUAN89_ATTEMPTS + 1):
            if not self.controller.is_running:
                return None
            self.controller.update_status(row_idx, f"Đang lấy OTP Tuan89 (lần {attempt}/{TUAN89_ATTEMPTS})...", "#fbbf24")
            mails = tuan89_fetch(email)
            if mails is None:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đang kết nối Tuan89 API (lần {attempt})...")
            else:
                for mail in mails:
                    mail_id = str(mail.get("id") or "")
                    if seen is not None and mail_id and mail_id in seen:
                        continue
                    code = tuan89_extract_otp(mail)
                    if code:
                        return code
            time.sleep(TUAN89_INTERVAL)
        return None

    def _otp_from_monteam(self, row_idx: int, acc_line: str, email: str, seen: set[str] | None) -> str | None:
        """Hỏi API mail.monteam.net:8025 mỗi MONTEAM_INTERVAL giây, chỉ nhận thư mới (trong 6 phút) chưa từng dùng."""
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP qua Monteam API...")
        used = self.controller.used_otps(email)
        for attempt in range(1, MONTEAM_ATTEMPTS + 1):
            if not self.controller.is_running:
                return None
            self.controller.update_status(row_idx, f"Đang lấy OTP Monteam (lần {attempt}/{MONTEAM_ATTEMPTS})...", "#fbbf24")
            mails = monteam_fetch(email, acc_line)
            if mails is None:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đang kết nối Monteam API (lần {attempt})...")
            else:
                for mail in mails:
                    mkey = _monteam_mail_key(mail)
                    if seen is not None and mkey in seen:
                        continue
                    created_at = str(mail.get("created_at") or "").strip()
                    if created_at and not is_recent_mail_time(created_at, max_age_seconds=360):
                        continue
                    code = monteam_extract_otp(mail)
                    if code and code not in used:
                        return code
            time.sleep(MONTEAM_INTERVAL)
        return None

    def _otp_from_lay2fa(self, page, row_idx: int, acc_line: str, email: str, seen: set[str] | None) -> str | None:
        """Hỏi API lay2fa.xyz mỗi LAY2FA_INTERVAL giây (tối đa LAY2FA_ATTEMPTS lần), chỉ nhận thư MỚI có mã 6 số."""
        u, d = parse_lay2fa_user_domain(acc_line, email)
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP qua Lay2FA API ({u}@{d})...")
        for attempt in range(1, LAY2FA_ATTEMPTS + 1):
            if not self.controller.is_running:
                return None
            self.controller.update_status(row_idx, f"Đang lấy OTP Lay2FA (lần {attempt}/{LAY2FA_ATTEMPTS})...", "#fbbf24")
            mails = lay2fa_fetch(d, u)
            if mails is None:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đang kết nối Lay2FA API (lần {attempt})...")
            else:
                for mail in mails:
                    mail_id = str(mail.get("id"))
                    if seen is not None and mail_id in seen:
                        continue
                    code = lay2fa_extract_otp(mail)
                    if code:
                        return code
            time.sleep(LAY2FA_INTERVAL)
        return None

    def _otp_from_mailapi(self, row_idx: int, email: str, seen: set[str] | None) -> str | None:
        """Hỏi API mail.nguyenmaucole.io.vn (hòm chung admin@nguyenmaucole.io.vn + dự phòng hòm trực tiếp), chỉ nhận thư MỚI của đúng email."""
        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP từ admin@nguyenmaucole.io.vn (mail.nguyenmaucole.io.vn)...")
        used = self.controller.used_otps(email)
        not_before_dt = getattr(self, "_otp_not_before", None)
        min_ts = (not_before_dt.timestamp() - 30.0) if not_before_dt is not None else (time.time() - 360.0)
        for attempt in range(1, MAILAPI_ATTEMPTS + 1):
            if not self.controller.is_running:
                return None
            self.controller.update_status(row_idx, f"Đang lấy OTP mail.nguyenmaucole (lần {attempt}/{MAILAPI_ATTEMPTS})...", "#fbbf24")
            mails = mailapi_fetch(email)
            if mails is None:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Không gọi được API mail.nguyenmaucole (lần {attempt}), thử lại...")
            else:
                for mail in mails:               # mới nhất trước
                    mid = str(mail.get("id") or "")
                    if seen is not None and mid and mid in seen:
                        continue
                    mts = _mailapi_received_ts(mail)
                    if mts is not None and mts < min_ts:
                        continue
                    code = mailapi_extract_otp(mail)
                    if not code:
                        continue
                    # Meta thường gửi lại ĐÚNG mã 6 số cũ trong cửa sổ 10-15 phút:
                    # nếu đã có snapshot ID (`seen is not None`) và thư có ID mới thì nhận ngay;
                    # chỉ lọc theo `used` khi không chụp được snapshot ID ban đầu.
                    if seen is None and code in used:
                        continue
                    return code
            time.sleep(MAILAPI_INTERVAL)
        return None

    def _otp_from_dongvan(self, page, dongvan_tab, row_idx: int, acc_line: str, email: str, seen: set[str] | None = None) -> str | None:
        """Đọc OTP qua TempMail.Plus API (nếu @merepost.com/tempmail.plus) hoặc DongVanFB OAuth2 + dự phòng Smail1s."""
        if is_tempmailplus_account(acc_line, email):
            self.controller.update_status(row_idx, "Đang lấy OTP qua TempMail.Plus API...", "#fbbf24")
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP qua API TempMail.Plus (tempmail.plus)...")
        else:
            self.controller.update_status(row_idx, "Đang lấy OTP qua API DongVanFB...", "#fbbf24")
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đọc OTP qua API DongVanFB (dự phòng Smail1s.com)...")

        not_before = getattr(self, "_otp_not_before", None)
        used = self.controller.used_otps(email)

        code, src = fetch_otp_dongvan_or_smail1s(
            acc_line=acc_line,
            email=email,
            attempts=OTP_READ_ATTEMPTS,
            interval_sec=4.0,
            seen=seen,
            used_otps=used,
            not_before=not_before,
            is_running_fn=lambda: self.controller.is_running,
            on_status=lambda msg: self.controller.update_status(row_idx, msg, "#fbbf24"),
            on_log=lambda msg: self.controller.log(f"[Luồng {self.worker_id}] [{email}] {msg}"),
        )
        if code and src.startswith("smail1s"):
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Lấy OTP thành công qua nguồn dự phòng {src}.")
        elif code and src == "tempmailplus":
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Lấy OTP thành công qua TempMail.Plus.")
        return code

    def process_single_account(self, page: ChromiumPage, dongvan_tab, row_idx: int, acc_line: str, email: str):
        if not self.controller.is_running:
            return

        self.controller.update_status(row_idx, "Đang vào Muse.ai...", "#38bdf8")
        safe_activate_tab(page, 0)

        cur_url = ""
        try:
            cur_url = str(page.url or "").lower()
        except Exception:
            cur_url = ""
        if "muse.ai" not in cur_url and "meta.com" not in cur_url:
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Mở trang Muse.ai...")
            page.get("https://muse.ai")
            time.sleep(0.6)
        else:
            time.sleep(0.2)

        if self._meta_checkpoint(page):
            self._fail_checkpoint(row_idx, email)
            return

        def _locate_email_input():
            return (
                page.ele("@placeholder:Mobile number or email", timeout=0.4)
                or page.ele("@placeholder:Số di động hoặc email", timeout=0.2)
                or page.ele("css:input[inputmode='email']", timeout=0.2)
                or page.ele("css:input[autocomplete*='username']", timeout=0.2)
                or page.ele("css:input[type='email']", timeout=0.2)
                or page.ele("css:input[data-slot='input']", timeout=0.2)
            )

        email_inp = None
        for _ in range(10):
            email_inp = _locate_email_input()
            if email_inp:
                break
            use_another = (
                page.ele("text:Use another account", timeout=0.3)
                or page.ele("tag:button@text():Use another account", timeout=0.2)
                or page.ele("text:Dùng tài khoản khác", timeout=0.2)
            )
            if use_another:
                try:
                    use_another.click()
                    time.sleep(1)
                except Exception:
                    pass
                email_inp = _locate_email_input()
                if email_inp:
                    break
            login_link = (
                page.ele("text:Log in", timeout=0.3)
                or page.ele("text:Sign in", timeout=0.2)
                or page.ele("tag:a@text():Log in", timeout=0.2)
                or page.ele("text:Đăng nhập", timeout=0.2)
            )
            if login_link:
                try:
                    login_link.click()
                    time.sleep(1)
                except Exception:
                    pass
                email_inp = _locate_email_input()
                if email_inp:
                    break
            time.sleep(1)

        if not email_inp:
            self.controller.update_status(row_idx, "Không thấy ô Email", "#ef4444")
            self.controller.record_result(False)
            return

        self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đang điền email vào Muse.ai...")
        try:
            email_inp.clear()
            email_inp.input(email)
        except Exception:
            pass
        # Đảm bảo React state nhận đủ giá trị email
        try:
            page.run_js("""
                let inp = document.querySelector('input[inputmode="email"]')
                       || document.querySelector('input[autocomplete*="username"]')
                       || document.querySelector('input[placeholder*="email" i]')
                       || document.querySelector('input[data-slot="input"]');
                if (inp && (!inp.value || inp.value.trim().toLowerCase() !== arguments[0].trim().toLowerCase())) {
                    inp.focus();
                    let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                    let tracker = inp._valueTracker;
                    if (tracker) tracker.setValue('');
                    setter.call(inp, arguments[0]);
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                    inp.dispatchEvent(new Event('change', { bubbles: true }));
                }
            """, email)
        except Exception:
            pass
        time.sleep(0.8)

        btn_continue = (
            page.ele("text:Continue", timeout=1)
            or page.ele("tag:button@text():Continue", timeout=0.5)
            or page.ele("text:Tiếp tục", timeout=0.5)
            or page.ele("tag:button@text():Tiếp tục", timeout=0.5)
            or page.ele("css:button[type='submit']", timeout=0.5)
        )
        if not btn_continue:
            self.controller.update_status(row_idx, "Không thấy nút Continue", "#ef4444")
            self.controller.record_result(False)
            return

        # Chụp danh sách thư ĐANG CÓ trước khi bấm Continue để chỉ nhận thư MỚI
        otp_snapshots = self._snapshot_otp_state(acc_line, email)

        # Mốc thời gian yêu cầu mã (dung sai 2 phút): chỉ nhận thư gửi SAU mốc này
        self._otp_not_before = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=2)
        try:
            btn_continue.click()
        except Exception:
            try:
                btn_continue.click(by_js=True)
            except Exception:
                pass
        self.controller.update_status(row_idx, "Đã gửi yêu cầu OTP...", "#f59e0b")

        # Chờ tối đa 12 giây cho trang chuyển sang ô nhập OTP (hoặc checkpoint/captcha)
        is_otp = False
        for _ in range(12):
            time.sleep(1)
            if self._meta_checkpoint(page):
                self._fail_checkpoint(row_idx, email)
                return
            if self._meta_manual_checkpoint(page):
                break
            try:
                is_otp = bool(page.run_js("""
                    return !!(document.querySelector('input[autocomplete="one-time-code"]') || 
                              document.querySelector('input[aria-label*="6" i]') ||
                              document.querySelector('input[aria-label*="code" i]') ||
                              document.querySelector('input[aria-label*="mã" i]') ||
                              document.querySelector('input.sr-only'));
                """))
            except Exception:
                is_otp = False
            if is_otp:
                break

        login_ok = False
        all_cookies = {}
        cookies_exp = {}

        if self._meta_manual_checkpoint(page):
            if self.manual_captcha:
                ok_manual, m_cookies, c_exp = self._wait_manual_captcha(
                    page, row_idx, email, MANUAL_CAPTCHA_WAIT_SEC, wait_for_otp_box=True
                )
                if not ok_manual:
                    return
                if "hatch_sess" in m_cookies:
                    login_ok = True
                    all_cookies = m_cookies
                    cookies_exp = c_exp
                else:
                    self._otp_not_before = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=2)
                    is_otp = True
            else:
                self._fail_verify(row_idx, email)
                return

        if not login_ok:
            if not is_otp:
                try:
                    is_otp = bool(page.run_js("""
                        return !!(document.querySelector('input[autocomplete="one-time-code"]') || 
                                  document.querySelector('input[aria-label*="6" i]') ||
                                  document.querySelector('input[aria-label*="code" i]') ||
                                  document.querySelector('input[aria-label*="mã" i]') ||
                                  document.querySelector('input.sr-only'));
                    """))
                except Exception:
                    is_otp = False
            if not is_otp:
                self.controller.update_status(row_idx, "Không hiện ô OTP", "#ef4444")
                self.controller.record_result(False)
                return

            # 2. Lấy OTP: Tuan89 / Monteam / Lay2FA / MailAPI / DongVanFB API
            otp_code, otp_attempts = self._poll_otp_code(row_idx, acc_line, email, otp_snapshots)

            if not otp_code:
                self.controller.update_status(row_idx, f"Không lấy được OTP sau {otp_attempts} lần", "#ef4444")
                self.controller.record_result(False)
                return

            self.controller.remember_otp(email, otp_code)
            self.controller.set_otp(row_idx, otp_code)
            self.controller.update_status(row_idx, f"Đang điền mã {otp_code}...", "#818cf8")
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đã nhận mã OTP mới: {otp_code}. Điền vào Muse.ai...")

            # 3. Điền OTP vào Muse
            safe_activate_tab(page, 0)
            time.sleep(0.5)

            page.run_js("""
                let input = document.querySelector('input[autocomplete="one-time-code"]') || 
                            document.querySelector('input[aria-label*="6" i]') ||
                            document.querySelector('input[aria-label*="code" i]') ||
                            document.querySelector('input[aria-label*="mã" i]') ||
                            document.querySelector('input.sr-only');
                if (input) {
                    input.focus();
                    let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
                    let tracker = input._valueTracker;
                    if (tracker) tracker.setValue('');
                    setter.call(input, arguments[0]);
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                }
            """, otp_code)

            # Chờ ngắn (tối đa 2s, kiểm tra mỗi 0.3s) cho nút Next/Continue mở khoá thay vì ngủ cứng 2s
            for _ in range(6):
                time.sleep(0.35)
                next_btn = page.ele("text:Next", timeout=0.25) or page.ele("tag:button@text():Tiếp tục", timeout=0.2) or page.ele("tag:button@text():Continue", timeout=0.2)
                if next_btn and "disabled" not in str(next_btn.attr("class")).lower() and next_btn.attr("disabled") is None:
                    try:
                        next_btn.click(by_js=True)
                    except Exception:
                        pass
                    break

            # 4. Chờ đăng nhập và lấy cookie (quét mỗi 0.6s để bắt ngay hatch_sess và nhả Chrome sớm nhất)
            self.controller.update_status(row_idx, "Chờ xác nhận Muse...", "#a78bfa")
            need_manual_captcha = False

            cookie_deadline = time.time() + 34
            while time.time() < cookie_deadline:
                if not self.controller.is_running:
                    return
                time.sleep(0.65)
                if self._meta_checkpoint(page):
                    self._fail_checkpoint(row_idx, email)
                    return
                if self._meta_manual_checkpoint(page):
                    need_manual_captcha = True
                    break
                try:
                    cdp = page.run_cdp("Storage.getCookies")
                    clist = cdp.get("cookies", [])
                    m_cookies = {c["name"]: c["value"] for c in clist if "muse.ai" in c.get("domain", "")}
                    has_auth_done = ("__Host-hatch_one_tap" in m_cookies or "hatch_vml" in m_cookies or "hatch_gw" in m_cookies)
                    if "hatch_sess" in m_cookies and has_auth_done and "hatch_checkpoint_oidc_return" not in m_cookies:
                        login_ok = True
                        all_cookies = m_cookies
                        cookies_exp = {
                            c["name"]: int(float(c.get("expires", -1)))
                            for c in clist
                            if "muse.ai" in c.get("domain", "") and c.get("expires", 0) > 0
                        }
                        break
                except Exception:
                    pass

            if not login_ok:
                if self.manual_captcha:
                    ok_manual, m_cookies, c_exp = self._wait_manual_captcha(
                        page, row_idx, email, MANUAL_CAPTCHA_WAIT_SEC
                    )
                    if not ok_manual:
                        return
                    login_ok = True
                    all_cookies = m_cookies
                    cookies_exp = c_exp
                else:
                    if need_manual_captcha:
                        self._fail_verify(row_idx, email)
                    else:
                        self.controller.update_status(row_idx, "Xác nhận thất bại", "#ef4444")
                        self.controller.record_result(False)
                    return

        # 5. Đã có `hatch_sess`: KÍCH HOẠT `hatch_vml` + `hatch_gw` + `vm/wake` BẰNG HTTP THUẦN (`curl_cffi`, 0 CHROME)!
        # Không bắt Chrome tải nặng `https://muse.ai/thread/new` nữa.
        if self._meta_checkpoint(page):
            self._fail_checkpoint(row_idx, email)
            return
        if self._muse_disconnected(page, wait_sec=0.15):
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ Muse báo 'Muse is disconnected' -> TK CHẾT, BỎ QUA LUÔN.")
            self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
            self.controller.mark_dead(email)
            self.controller.record_result(False)
            return

        if not self.manual_captcha:
            # Chế độ tự động: bàn giao toàn bộ bước kích hatch_vml + hatch_gw + lưu sang luồng nền `curl_cffi`,
            # đóng/nhả Chrome NGAY LẬP TỨC để nhận tài khoản tiếp theo (tiết kiệm 15-25s Chrome/TK).
            self.controller.log(
                f"[Luồng {self.worker_id}] [{email}] ⚡ Đã có hatch_sess -> nhả Chrome ngay, đẩy kích hatch_vml/hatch_gw sang HTTP nền (0 Chrome)."
            )
            self.controller.submit_fast_activate(
                self.worker_id, row_idx, email, dict(all_cookies), dict(cookies_exp), self.proxy_str
            )
            return

        # Chế độ chờ Captcha tay: ưu tiên kích nhanh bằng `curl_cffi` trước (~3-5s);
        # CHỈ khi `curl_cffi` chưa lấy được `hatch_vml` (có thể còn checkpoint sau OTP) mới mở `/thread/new` trong Chrome.
        self.controller.update_status(row_idx, "⚡ Kích hatch_vml (HTTP)...", "#a78bfa")
        state, ck_fast, exp_fast, detail = _activate_session_curl_cffi(
            all_cookies, cookies_exp, proxy_str=self.proxy_str, wake_vm=True
        )
        all_cookies.update(ck_fast)
        cookies_exp.update(exp_fast)
        if state == "dead":
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ {detail} -> TK CHẾT, loại ra.")
            self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
            self.controller.mark_dead(email)
            self.controller.record_result(False)
            return
        if state == "ok" and "hatch_vml" in all_cookies:
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] ⚡ Kích hoạt HTTP thành công (0 load /thread/new): {detail}.")
            self.controller.save_account_success(row_idx, email, all_cookies, cookies_exp)
            return

        # Fallback Chrome `/thread/new` khi bật Captcha tay và HTTP chưa nhận đủ `hatch_vml`
        self.controller.update_status(row_idx, "Đang nạp hatch_gw...", "#a78bfa")
        try:
            page.get("https://muse.ai/thread/new")
            for _ in range(10):
                time.sleep(1)
                if self._muse_disconnected(page, wait_sec=0.2):
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] ☠ Muse báo 'Muse is disconnected' -> TK CHẾT, BỎ QUA LUÔN.")
                    self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
                    self.controller.mark_dead(email)
                    self.controller.record_result(False)
                    return
                if self._meta_manual_checkpoint(page):
                    break
                cdp = page.run_cdp("Storage.getCookies")
                for c in cdp.get("cookies", []):
                    if "muse.ai" in c.get("domain", ""):
                        all_cookies[c["name"]] = c["value"]
                        if c.get("expires", 0) > 0:
                            cookies_exp[c["name"]] = int(float(c.get("expires")))
                if "hatch_gw" in all_cookies and "hatch_vml" in all_cookies:
                    self.controller.log(f"[Luồng {self.worker_id}] [{email}] Đã nhận đầy đủ 4 cookie cốt lõi (kể cả hatch_gw & hatch_vml).")
                    break
        except Exception:
            pass

        if self._meta_manual_checkpoint(page):
            if self.manual_captcha:
                ok_manual, m_cookies, c_exp = self._wait_manual_captcha(
                    page, row_idx, email, MANUAL_CAPTCHA_WAIT_SEC
                )
                if not ok_manual:
                    return
                all_cookies.update(m_cookies)
                cookies_exp.update(c_exp)
                state2, ck_fast2, exp_fast2, _ = _activate_session_curl_cffi(
                    all_cookies, cookies_exp, proxy_str=self.proxy_str, wake_vm=True
                )
                all_cookies.update(ck_fast2)
                cookies_exp.update(exp_fast2)
                if state2 == "dead":
                    self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
                    self.controller.mark_dead(email)
                    self.controller.record_result(False)
                    return
            else:
                self._fail_verify(row_idx, email)
                return

        if self._meta_checkpoint(page):
            self._fail_checkpoint(row_idx, email)
            return

        # 5b. Muse khoá TK ("Muse is disconnected"): TK chết -> đánh dấu, KHÔNG nạp cookie vào Studio, loại khỏi danh sách chạy lại
        if self._muse_disconnected(page):
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] Muse báo 'Muse is disconnected' -> TK CHẾT, loại ra (không lưu cookie).")
            self.controller.update_status(row_idx, DEAD_STATUS, "#ef4444")
            self.controller.mark_dead(email)
            self.controller.record_result(False)
            return

        # 5c. Nếu fallback Chrome vẫn chưa đủ `hatch_vml`, kích nốt bằng `curl_cffi` qua đúng proxy của luồng
        if "hatch_vml" not in all_cookies:
            state3, ck_fast3, exp_fast3, detail3 = _activate_session_curl_cffi(
                all_cookies, cookies_exp, proxy_str=self.proxy_str, wake_vm=True
            )
            all_cookies.update(ck_fast3)
            cookies_exp.update(exp_fast3)
            if state3 == "ok" and "hatch_vml" in all_cookies:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Kích hoạt session cốt lõi hatch_vml thành công ({detail3}).")
            elif detail3:
                self.controller.log(f"[Luồng {self.worker_id}] [{email}] Ghi chú kích hoạt: {detail3}")

        if "hatch_vml" not in all_cookies:
            self.controller.log(f"[Luồng {self.worker_id}] [{email}] ✗ Chưa lấy được cookie máy ảo (hatch_vml) -> đánh dấu lỗi để chạy lại (Retry Lỗi).")
            self.controller.update_status(row_idx, "Thiếu hatch_vml (Retry)", "#ef4444")
            self.controller.record_result(False)
            return

        # 6. Lưu kết quả
        self.controller.save_account_success(row_idx, email, all_cookies, cookies_exp)


# ============================================================================
# BỘ ĐIỀU KHIỂN QUẢN LÝ TIẾN TRÌNH & THREAD-SAFE GIAO DIỆN
# ============================================================================
class WorkerController(QThread):
    log_signal = pyqtSignal(str)
    status_signal = pyqtSignal(int, str, str)  # row, text, color
    otp_signal = pyqtSignal(int, str)          # row, otp
    cookie_signal = pyqtSignal(int, str)       # row, cookie info
    progress_signal = pyqtSignal(int, int, int, int)  # completed, total, success, failed
    finished_signal = pyqtSignal()

    def __init__(
        self,
        accounts: list[str],
        num_threads: int,
        headless: bool,
        save_to_store: bool,
        delay_between: int,
        tasks: list[tuple[int, str]] | None = None,
        use_proxy: bool = True,
        use_fingerprint: bool = True,
        proxy_source: str = PROXY_SRC_FILE,
        proxy_file_path: str = "",
        manual_captcha: bool = False,
        auto_enable: bool = True,
        sync_target: str = SYNC_TARGET_MASTER,
        sync_custom_url: str = "",
    ):
        super().__init__()
        self.proxy_source = proxy_source
        self.proxy_file_path = proxy_file_path
        self.use_proxy = use_proxy
        self.use_fingerprint = use_fingerprint
        self.manual_captcha = manual_captcha
        self.auto_enable = bool(auto_enable)
        self.sync_target = (sync_target or SYNC_TARGET_MASTER).strip().lower()
        self.sync_custom_url = (sync_custom_url or "").strip().rstrip("/")
        self._used_otps: dict[str, set[str]] = {}
        self.accounts = accounts
        self.tasks = tasks if tasks is not None else [(idx, acc) for idx, acc in enumerate(accounts)]
        self.num_threads = num_threads
        self.headless = headless
        self.save_to_store = save_to_store
        self.delay_between = delay_between
        self.chrome_path = find_chrome_path()
        self.is_running = True
        self.lock = threading.RLock()

        self.total = len(self.tasks)
        self.completed = 0
        self.success = 0
        self.failed = 0

        self.store = Store(CFG) if (Store and CFG) else None
        self.out_dir = os.path.join(BASE_DIR, "data")
        os.makedirs(self.out_dir, exist_ok=True)
        self.export_txt_path = os.path.join(self.out_dir, "auto_login_success_cookies.txt")
        self._fast_pool = None
        self._fast_futures: list = []
        self._dead_emails: set[str] = set()
        dead_path = os.path.join(self.out_dir, "auto_login_dead.txt")
        if os.path.isfile(dead_path):
            try:
                with open(dead_path, "r", encoding="utf-8", errors="ignore") as f:
                    self._dead_emails = {ln.split("|")[0].strip().lower() for ln in f if ln.strip()}
            except Exception:
                pass

    def _resolve_sync_destination(self) -> tuple[str, str, str, bool]:
        """Trả về `(post_url, display_label, api_key, allow_local_file_fallback)` theo nơi nạp người dùng đã chọn."""
        default_key = (CFG.api_key if CFG else "") or "m2a_museai_video_studio_2026"
        hub_url = "https://hub.aptm.io.vn"
        hub_key = default_key
        try:
            import hub_manager
            hcfg = hub_manager.get_hub_node_config()
            if hcfg.get("hub_server"):
                hub_url = str(hcfg["hub_server"]).strip().rstrip("/")
            if hcfg.get("api_key"):
                hub_key = str(hcfg["api_key"]).strip()
        except Exception:
            pass

        if self.sync_target == SYNC_TARGET_LOCAL:
            port = CFG.port if CFG else 18610
            return f"http://127.0.0.1:{port}/admin/accounts", "Server cục bộ (127.0.0.1)", default_key, True

        if self.sync_target == SYNC_TARGET_CUSTOM:
            raw = self.sync_custom_url or hub_url
            if raw and not raw.startswith(("http://", "https://")):
                raw = "https://" + raw
            base = raw.rstrip("/")
            url = base if base.endswith("/admin/accounts") else f"{base}/admin/accounts"
            return url, f"Server tùy chỉnh ({base})", hub_key, False

        # Mặc định: SYNC_TARGET_MASTER (Điện thoại Master)
        return f"{hub_url}/admin/accounts", f"Điện thoại Master ({hub_url})", hub_key, False

    def run(self):
        if self.save_to_store:
            _u, dest_lbl, _k, _fb = self._resolve_sync_destination()
            self.log(f"[*] Nơi nạp cookie: {dest_lbl}")
        else:
            self.log("[*] Chế độ: Chỉ lưu file data/auto_login_success_cookies.txt (không tự nạp server)")
        self.log(f"Bắt đầu xử lý {self.total} tài khoản với {self.num_threads} luồng song song...")
        q = queue.Queue()
        for idx, acc in self.tasks:
            q.put((idx, acc))

        workers = []
        actual_threads = min(self.num_threads, self.total)
        if self.use_proxy:
            self.log(f"Đang kiểm tra và chọn {actual_threads} proxy cố định (mỗi luồng 1 IP riêng)...")
            worker_proxies = pick_worker_proxies(actual_threads, self.log, self.proxy_source, self.proxy_file_path)
        else:
            self.log("Không dùng proxy: các luồng chạy bằng IP thật của máy.")
            worker_proxies = [None] * actual_threads
        from concurrent.futures import ThreadPoolExecutor
        self._fast_futures = []
        self._fast_pool = ThreadPoolExecutor(
            max_workers=max(8, actual_threads * 2),
            thread_name_prefix="fast-vml",
        )
        for i in range(actual_threads):
            w = LoginWorker(
                worker_id=i + 1,
                task_queue=q,
                controller=self,
                headless=self.headless,
                chrome_path=self.chrome_path,
                delay_between=self.delay_between,
                proxy_str=worker_proxies[i],
                use_fingerprint=self.use_fingerprint,
                manual_captcha=self.manual_captcha,
            )
            workers.append(w)
            w.start()

        # Đợi các luồng Chrome hoàn thành
        for w in workers:
            w.join()

        # Đợi nốt các tác vụ kích hatch_vml/hatch_gw nền (curl_cffi) hoàn tất trước khi kết thúc
        with self.lock:
            pending_futs = list(self._fast_futures)
        if pending_futs:
            self.log(f"Đang chờ hoàn tất {len(pending_futs)} tác vụ kích hatch_vml nền (0 Chrome)...")
            for fut in pending_futs:
                try:
                    fut.result(timeout=60)
                except Exception:
                    pass
        try:
            self._fast_pool.shutdown(wait=True)
        except Exception:
            pass
        self._fast_pool = None

        if self.use_proxy:
            try:
                import proxy_manager as pm
                pm.stop_all_forwarders()      # chỉ đóng forwarder do công cụ này mở
            except Exception:  # noqa: BLE001
                pass
        self.log("Hoàn thành toàn bộ danh sách tài khoản!")
        self.finished_signal.emit()

    def submit_fast_activate(
        self,
        worker_id: int,
        row_idx: int,
        email: str,
        cookies: dict,
        cookies_exp: dict,
        proxy_str: str | None = None,
    ):
        """Đẩy bước kích `hatch_vml` + `hatch_gw` + `vm/wake` + lưu vào luồng nền `curl_cffi` để giải phóng Chrome ngay."""
        self.update_status(row_idx, "⚡ Kích hatch_vml (0 Chrome)...", "#a78bfa")

        def _job():
            try:
                t0 = time.monotonic()
                state, ck_out, exp_out, detail = _activate_session_curl_cffi(
                    cookies, cookies_exp, proxy_str=proxy_str, wake_vm=True
                )
                dt = time.monotonic() - t0
                if state == "dead":
                    self.log(f"[Luồng {worker_id}] [{email}] ☠ {detail} -> TK CHẾT, loại ra (không lưu cookie).")
                    self.update_status(row_idx, DEAD_STATUS, "#ef4444")
                    self.mark_dead(email)
                    self.record_result(False)
                    return
                if state == "ok" and "hatch_vml" in ck_out:
                    self.log(f"[Luồng {worker_id}] [{email}] ⚡ Kích HTTP xong trong {dt:.1f}s (0 Chrome · {detail}).")
                    self.save_account_success(row_idx, email, ck_out, exp_out)
                    return
                self.log(f"[Luồng {worker_id}] [{email}] ✗ Kích HTTP chưa lấy được hatch_vml ({detail}) -> Retry Lỗi.")
                self.update_status(row_idx, "Thiếu hatch_vml (Retry)", "#ef4444")
                self.record_result(False)
            except Exception as exc:
                self.log(f"[Luồng {worker_id}] [{email}] ✗ Lỗi kích HTTP nền: {exc}")
                self.update_status(row_idx, f"Lỗi kích HTTP: {str(exc)[:40]}", "#ef4444")
                self.record_result(False)

        pool = self._fast_pool
        if pool is not None:
            fut = pool.submit(_job)
            with self.lock:
                self._fast_futures.append(fut)
        else:
            _job()

    def stop(self):
        self.is_running = False
        self.log("Đã gửi tín hiệu dừng tới tất cả các luồng...")

    def log(self, msg: str):
        now = datetime.now().strftime("%H:%M:%S")
        self.log_signal.emit(f"[{now}] {msg}")

    def update_status(self, row_idx: int, text: str, color: str):
        self.status_signal.emit(row_idx, text, color)

    def set_otp(self, row_idx: int, otp: str):
        self.otp_signal.emit(row_idx, otp)

    def mark_checkpoint(self, email: str):
        """Ghi email cần xác minh tay (Meta chuyển sang Instagram) vào data/auto_login_checkpoint.txt (không ghi trùng)."""
        try:
            path = os.path.join(self.out_dir, "auto_login_checkpoint.txt")
            existing = set()
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    existing = {ln.split("|")[0].strip().lower() for ln in f if ln.strip()}
            if email.strip().lower() not in existing:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"{email}|Meta chuyen sang Instagram|{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}" + chr(10))
        except Exception:  # noqa: BLE001
            pass

    def used_otps(self, email: str) -> set[str]:
        """Các mã OTP đã dùng/đã thấy cho email này trong phiên chạy (để không lấy lại mã cũ)."""
        with self.lock:
            return set(self._used_otps.get(email.strip().lower(), set()))

    def remember_otp(self, email: str, code: str):
        with self.lock:
            self._used_otps.setdefault(email.strip().lower(), set()).add(code)

    def is_dead(self, email: str) -> bool:
        return email.strip().lower() in getattr(self, "_dead_emails", set())

    def mark_captcha(self, email: str, reason: str = "Yeu cau Captcha tay"):
        """Ghi email bị Captcha vào data/auto_login_captcha.txt."""
        try:
            path = os.path.join(self.out_dir, "auto_login_captcha.txt")
            existing = set()
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    existing = {ln.split("|")[0].strip().lower() for ln in f if ln.strip()}
            if email.strip().lower() not in existing:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"{email}|{reason}|{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        except Exception:  # noqa: BLE001
            pass

    def mark_dead(self, email: str, reason: str = "Muse is disconnected"):
        """Ghi TK chết vào data/auto_login_dead.txt và, nếu TK đã có trong Studio, khoá TK đó (không giao việc nữa)."""
        if hasattr(self, "_dead_emails"):
            self._dead_emails.add(email.strip().lower())
        try:
            path = os.path.join(self.out_dir, "auto_login_dead.txt")
            existing = set()
            if os.path.isfile(path):
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    existing = {ln.split("|")[0].strip().lower() for ln in f if ln.strip()}
            if email.strip().lower() not in existing:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"{email}|{reason}|{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.store:
                for a in self.store.list_accounts():
                    if str(a.get("label", "")).strip().lower() == email.strip().lower():
                        self.store.set_locked(a["id"], True, f"TK chết khi lấy cookie: {reason}")
        except Exception:  # noqa: BLE001
            pass

    def record_result(self, is_success: bool):
        with self.lock:
            self.completed += 1
            if is_success:
                self.success += 1
            else:
                self.failed += 1
            self.progress_signal.emit(self.completed, self.total, self.success, self.failed)

    def _update_export_txt(self, email: str, cstr: str):
        """Cập nhật cookie vào file txt, nếu đã có email thì ghi đè chứ không thêm dòng mới."""
        lines = []
        found = False
        if os.path.isfile(self.export_txt_path):
            with open(self.export_txt_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    line_s = line.strip()
                    if not line_s:
                        continue
                    if line_s.startswith(f"{email}|") or line_s.split("|")[0].strip().lower() == email.lower():
                        lines.append(f"{email}|{cstr}")
                        found = True
                    else:
                        lines.append(line_s)
        if not found:
            lines.append(f"{email}|{cstr}")
        with open(self.export_txt_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def _fallback_proxy_pool(self) -> list[str]:
        if self.proxy_source != PROXY_SRC_FILE:
            return []
        try:
            import proxy_manager as pm
            return _proxy_pool_for(pm, PROXY_SRC_FILE, self.proxy_file_path)
        except Exception:  # noqa: BLE001
            return []

    def save_account_success(self, row_idx: int, email: str, cookies: dict, cookies_exp: dict):
        cstr = format_cookie_header(cookies)
        synced_studio = False
        fallback_pool = self._fallback_proxy_pool()

        # 1. Đồng bộ trực tiếp vào nơi nạp người dùng đã chọn (Điện thoại Master / Server cục bộ / Server tùy chỉnh)
        allow_local_fallback = False
        target_label = "MuseAI Studio"
        if self.save_to_store and CFG:
            try:
                import requests
                target_url, target_label, api_key_use, allow_local_fallback = self._resolve_sync_destination()
                headers = {}
                if api_key_use:
                    headers["Authorization"] = f"Bearer {api_key_use}"
                    headers["X-Hub-Key"] = api_key_use

                payload = {
                    "label": email,
                    "cookies": cookies,
                    "cookie_header": cstr,
                    "expires": {k: int(v) for k, v in cookies_exp.items() if v > 0},
                    "enabled": self.auto_enable,
                    "random_proxy": True,
                }
                if fallback_pool and allow_local_fallback:
                    payload["proxy_pool"] = fallback_pool
                last_sync_err = ""
                for _sync_try in range(3):
                    try:
                        r = requests.post(target_url, json=payload, headers=headers, timeout=15)
                        if r.status_code == 200:
                            synced_studio = True
                            assigned_px = None
                            try:
                                added_list = r.json().get("added") or []
                                for item in added_list:
                                    if item.get("proxy") and not assigned_px:
                                        assigned_px = item.get("proxy")
                            except Exception:
                                pass
                            px_note = f", Proxy: {assigned_px}" if assigned_px else ""
                            st_lbl = "BẬT" if self.auto_enable else "TẮT"
                            self.log(f"[✓] [{email}] Đã đồng bộ vào {target_label} (trạng thái {st_lbl}{px_note})!")
                            break
                        last_sync_err = f"HTTP {r.status_code}: {r.text[:120]}"
                    except Exception as exc:
                        last_sync_err = str(exc)[:120]
                        if _sync_try < 2:
                            time.sleep(1.0 + _sync_try * 1.5)
                if not synced_studio and not allow_local_fallback:
                    self.log(f"[!] [{email}] Không đẩy được lên {target_label} ({last_sync_err}) — đã lưu dự phòng vào auto_login_success_cookies.txt")
            except Exception as exc:
                if not allow_local_fallback:
                    self.log(f"[!] [{email}] Lỗi đẩy lên {target_label}: {exc}")

        with self.lock:
            # 2. Chỉ ghi dự phòng vào data/accounts.json cục bộ khi người dùng chọn 'Server cục bộ'
            if self.save_to_store and allow_local_fallback and not synced_studio and self.store:
                acc = self.store.add_account(cookies, label=email, cookies_exp=cookies_exp, enabled=self.auto_enable)
                assigned_px = acc.get("proxy")
                try:
                    import proxy_manager as pm
                    assigned_px = pm.assign_random_proxy_for_account(
                        acc["id"],
                        fallback_pool=fallback_pool,
                        verify_async=False,
                        overwrite=True,
                    )
                except Exception:  # noqa: BLE001
                    pass
                px_note = f", Proxy: {assigned_px}" if assigned_px else ""
                st_lbl = "BẬT" if self.auto_enable else "TẮT"
                self.log(f"[✓] [{email}] Đã ghi đè trực tiếp vào data/accounts.json cục bộ (ID: {acc['id']}, trạng thái {st_lbl}{px_note}).")

            # 3. Ghi đè vào file text dự phòng
            try:
                self._update_export_txt(email, cstr)
            except Exception:
                pass

            self.cookie_signal.emit(row_idx, f"{len(cookies)} cookies")
            if self.save_to_store and not synced_studio and not allow_local_fallback:
                self.update_status(row_idx, "✓ Lấy OK (Lỗi đẩy Server)", "#f59e0b")
            else:
                self.update_status(row_idx, "✓ Thành công (Ghi đè)", "#10b981")

        # 4. Ghi nhận kết quả ra ngoài lock
        self.record_result(True)


# ============================================================================
# GIAO DIỆN CHÍNH (PYQT6 WINDOW)
# ============================================================================
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("MuseAI Cookie Harvester Pro - Tự Động Đăng Nhập Đa Luồng")
        self.resize(1150, 780)
        self.setMinimumSize(950, 650)
        self.controller: WorkerController | None = None
        self.accounts: list[str] = []

        self.apply_dark_theme()
        self.init_ui()
        self.load_default_file()

    def apply_dark_theme(self):
        self.setStyleSheet("""
            QMainWindow {
                background-color: #0f172a;
            }
            QWidget {
                color: #e2e8f0;
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
                font-size: 13px;
            }
            QGroupBox {
                border: 1px solid #334155;
                border-radius: 8px;
                margin-top: 10px;
                padding-top: 15px;
                font-weight: bold;
                color: #38bdf8;
                background-color: #1e293b;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 5px;
            }
            QLineEdit, QSpinBox {
                background-color: #0f172a;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 6px 10px;
                color: #f8fafc;
            }
            QLineEdit:focus, QSpinBox:focus {
                border: 1px solid #38bdf8;
            }
            QDialog, QMessageBox {
                background-color: #1e293b;
            }
            QMessageBox QLabel, QDialog QLabel {
                color: #f8fafc;
                background-color: transparent;
            }
            QComboBox {
                background-color: #0f172a;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 6px 10px;
                color: #f8fafc;
            }
            QComboBox:focus {
                border: 1px solid #38bdf8;
            }
            QComboBox QAbstractItemView {
                background-color: #0f172a;
                color: #f8fafc;
                border: 1px solid #475569;
                selection-background-color: #0284c7;
                selection-color: #ffffff;
                outline: 0;
            }
            QPushButton {
                background-color: #334155;
                border: none;
                border-radius: 6px;
                padding: 7px 15px;
                font-weight: bold;
                color: #f8fafc;
            }
            QPushButton:hover {
                background-color: #475569;
            }
            QPushButton#btnStart {
                background-color: #10b981;
                color: #ffffff;
                font-size: 14px;
                padding: 8px 20px;
            }
            QPushButton#btnStart:hover {
                background-color: #059669;
            }
            QPushButton#btnStart:disabled {
                background-color: #064e3b;
                color: #64748b;
            }
            QPushButton#btnStop {
                background-color: #ef4444;
                color: #ffffff;
                font-size: 14px;
                padding: 8px 20px;
            }
            QPushButton#btnStop:hover {
                background-color: #dc2626;
            }
            QPushButton#btnStop:disabled {
                background-color: #450a0a;
                color: #64748b;
            }
            QPushButton#btnRetry {
                background-color: #f59e0b;
                color: #ffffff;
                font-size: 14px;
                padding: 8px 20px;
            }
            QPushButton#btnRetry:hover {
                background-color: #d97706;
            }
            QPushButton#btnRetry:disabled {
                background-color: #78350f;
                color: #64748b;
            }
            QTableWidget {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 8px;
                gridline-color: #334155;
                selection-background-color: #0284c7;
            }
            QHeaderView::section {
                background-color: #0f172a;
                color: #94a3b8;
                padding: 8px;
                font-weight: bold;
                border: none;
                border-right: 1px solid #334155;
                border-bottom: 1px solid #334155;
            }
            QProgressBar {
                border: 1px solid #334155;
                border-radius: 6px;
                text-align: center;
                background-color: #0f172a;
                color: #f8fafc;
                font-weight: bold;
                height: 22px;
            }
            QProgressBar::chunk {
                background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0284c7, stop:1 #10b981);
                border-radius: 5px;
            }
            QTextEdit {
                background-color: #020617;
                border: 1px solid #334155;
                border-radius: 8px;
                font-family: 'Consolas', 'Courier New', monospace;
                font-size: 12px;
                color: #38bdf8;
            }
            QCheckBox {
                spacing: 8px;
            }
            QCheckBox::indicator {
                width: 18px;
                height: 18px;
                border-radius: 4px;
                border: 1px solid #475569;
                background-color: #0f172a;
            }
            QCheckBox::indicator:checked {
                background-color: #10b981;
                border-color: #10b981;
            }
        """)

    def init_ui(self):
        main_widget = QWidget()
        layout = QVBoxLayout(main_widget)
        layout.setContentsMargins(15, 15, 15, 15)
        layout.setSpacing(12)

        # 1. BẢNG ĐIỀU KHIỂN CẤU HÌNH (CONTROL PANEL)
        ctrl_box = QGroupBox("⚙️ Cấu Hình Thu Hoạch Cookie Đa Luồng")
        ctrl_layout = QVBoxLayout(ctrl_box)

        # Hàng 1: Chọn file
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("File danh sách tài khoản:"))
        self.txt_file = QLineEdit()
        self.txt_file.setPlaceholderText("Chọn file .txt (mỗi tài khoản 1 dòng: email|pass|token...)")
        row1.addWidget(self.txt_file)

        btn_browse = QPushButton("📁 Chọn File...")
        btn_browse.clicked.connect(self.browse_file)
        row1.addWidget(btn_browse)
        ctrl_layout.addLayout(row1)

        # Hàng 2: Cài đặt Proxy & Luồng chạy
        row2 = QHBoxLayout()

        self.chk_proxy = QCheckBox("Proxy cố định (mỗi luồng 1 IP):")
        self.chk_proxy.setChecked(True)
        self.chk_proxy.setToolTip("Mỗi luồng đăng nhập qua 1 proxy riêng thay vì IP thật của máy (giảm bị Muse chặn)")
        self.chk_proxy.toggled.connect(self._on_proxy_toggled)
        row2.addWidget(self.chk_proxy)

        self.cmb_proxy_src = QComboBox()
        self.cmb_proxy_src.addItem("Nguồn: Import từ file TXT", PROXY_SRC_FILE)
        self.cmb_proxy_src.addItem("Nguồn: theo MuseAI Studio", PROXY_SRC_APP)
        self.cmb_proxy_src.setToolTip("Chọn nguồn proxy cho các luồng lấy cookie. 'Import từ file TXT' sẽ dùng file proxy tùy chọn; 'theo MuseAI Studio' sẽ dùng proxy từ cài đặt hệ thống.")
        self.cmb_proxy_src.currentIndexChanged.connect(self._on_proxy_src_changed)
        row2.addWidget(self.cmb_proxy_src)

        default_proxy_txt = os.path.join(BASE_DIR, "proxy.txt")
        self.txt_proxy_path = QLineEdit()
        self.txt_proxy_path.setPlaceholderText("Đường dẫn file proxy (.txt)...")
        if os.path.isfile(default_proxy_txt):
            self.txt_proxy_path.setText(default_proxy_txt)
        self.txt_proxy_path.setMinimumWidth(200)
        self.txt_proxy_path.setToolTip("File chứa danh sách Proxy (mỗi dòng 1 proxy: IP:PORT hoặc IP:PORT:USER:PASS)")
        row2.addWidget(self.txt_proxy_path)

        self.btn_browse_proxy = QPushButton("📂 Chọn File Proxy...")
        self.btn_browse_proxy.setToolTip("Chọn file txt chứa danh sách proxy")
        self.btn_browse_proxy.clicked.connect(self.browse_proxy_file)
        row2.addWidget(self.btn_browse_proxy)
        self._on_proxy_src_changed()

        row2.addSpacing(20)
        row2.addWidget(QLabel("Số luồng:"))
        self.spin_threads = QSpinBox()
        self.spin_threads.setRange(1, 100)
        self.spin_threads.setValue(3)
        self.spin_threads.setToolTip("Số luồng chạy song song (tối đa 100 luồng · 0-Chrome HTTP ưu tiên, Chrome dự phòng tối đa 12 cùng lúc)")
        row2.addWidget(self.spin_threads)

        row2.addSpacing(15)
        row2.addWidget(QLabel("Nghỉ (s):"))
        self.spin_delay = QSpinBox()
        self.spin_delay.setRange(0, 30)
        self.spin_delay.setValue(2)
        self.spin_delay.setToolTip("Thời gian nghỉ giữa các tài khoản (giây)")
        row2.addWidget(self.spin_delay)

        row2.addStretch()
        ctrl_layout.addLayout(row2)

        # Hàng 3: Tùy chọn Chrome & Chống chặn
        row3_opt = QHBoxLayout()

        self.chk_headless = QCheckBox("Chạy ngầm (Ẩn Chrome)")
        self.chk_headless.setChecked(False)
        self.chk_headless.setToolTip("Tích vào để không làm phiền màn hình làm việc")
        row3_opt.addWidget(self.chk_headless)

        self.chk_fp = QCheckBox("Mỗi trình duyệt 1 cấu hình khác nhau")
        self.chk_fp.setChecked(True)
        self.chk_fp.setToolTip("Mỗi lần mở Chrome dùng 1 hồ sơ riêng: màn hình, cửa sổ, số nhân CPU, RAM, card đồ hoạ, nhiễu Canvas/Audio, múi giờ, ngôn ngữ")
        row3_opt.addWidget(self.chk_fp)

        self.chk_manual_captcha = QCheckBox("Chờ xác minh Captcha tay (10p) - [Mặc định: TẮT]")
        self.chk_manual_captcha.setChecked(False)
        self.chk_manual_captcha.setToolTip(
            "Mặc định TẮT: Nếu tài khoản bị yêu cầu Captcha tay / xác minh con người thì BỎ QUA LUÔN lập tức, không chờ 10 phút.\n"
            "Chỉ tích bật nếu bạn muốn tự tay giải Captcha cho từng tài khoản trên trình duyệt Chrome."
        )
        row3_opt.addWidget(self.chk_manual_captcha)

        row3_opt.addStretch()
        ctrl_layout.addLayout(row3_opt)

        # Hàng 3b: Chọn nơi nạp cookie (Điện thoại Master / Server cục bộ máy này / Server khác)
        row3_sync = QHBoxLayout()

        self.chk_save_store = QCheckBox("Tự động nạp cookie vào:")
        self.chk_save_store.setChecked(True)
        self.chk_save_store.setToolTip("Chọn bật/tắt tự động nạp cookie lấy được vào Điện thoại Master hoặc Server cục bộ")
        self.chk_save_store.toggled.connect(self._on_sync_target_toggled)
        row3_sync.addWidget(self.chk_save_store)

        self.cmb_sync_target = QComboBox()
        self.cmb_sync_target.addItem("📱 Điện thoại Master (hub.aptm.io.vn)", SYNC_TARGET_MASTER)
        self.cmb_sync_target.addItem("🖥️ Server cục bộ máy này (accounts.json)", SYNC_TARGET_LOCAL)
        self.cmb_sync_target.addItem("🌐 Server khác (Nhập URL...)", SYNC_TARGET_CUSTOM)
        # Tự chọn mặc định theo chế độ Hub hiện tại của máy (máy lẻ -> Server cục bộ, máy trạm -> Điện thoại Master)
        try:
            import hub_manager
            default_idx = 0 if hub_manager.get_hub_node_config().get("is_client") else 1
        except Exception:
            default_idx = 0
        self.cmb_sync_target.setCurrentIndex(default_idx)
        self.cmb_sync_target.setMinimumWidth(285)
        self.cmb_sync_target.setToolTip(
            "Chọn nơi nạp cookie sau khi lấy thành công:\n"
            "- Điện thoại Master: đẩy thẳng lên kho chung 24/7 (https://hub.aptm.io.vn)\n"
            "- Server cục bộ máy này: chỉ nạp vào MuseAI Studio / data/accounts.json của máy đang chạy\n"
            "- Server khác: nhập URL của máy chủ MuseAI khác"
        )
        self.cmb_sync_target.currentIndexChanged.connect(self._on_sync_target_changed)
        row3_sync.addWidget(self.cmb_sync_target)

        self.txt_sync_url = QLineEdit()
        self.txt_sync_url.setPlaceholderText("VD: https://hub.aptm.io.vn hoặc http://192.168.1.x:18610")
        self.txt_sync_url.setMinimumWidth(240)
        self.txt_sync_url.setVisible(False)
        row3_sync.addWidget(self.txt_sync_url)

        self.chk_auto_enable = QCheckBox("Tự động BẬT TK ngay")
        self.chk_auto_enable.setChecked(True)
        self.chk_auto_enable.setToolTip("Mặc định BẬT: tài khoản lấy xong tự vào chạy ngay trên kho đã chọn")
        row3_sync.addWidget(self.chk_auto_enable)

        row3_sync.addStretch()
        ctrl_layout.addLayout(row3_sync)

        # Hàng 3: Các nút hành động
        row3 = QHBoxLayout()
        self.btn_start = QPushButton("▶ BẮT ĐẦU CHẠY")
        self.btn_start.setObjectName("btnStart")
        self.btn_start.clicked.connect(self.start_process)
        row3.addWidget(self.btn_start)

        self.btn_stop = QPushButton("⏹ DỪNG LẠI")
        self.btn_stop.setObjectName("btnStop")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_process)
        row3.addWidget(self.btn_stop)

        self.btn_retry = QPushButton("🔁 RETRY LỖI")
        self.btn_retry.setObjectName("btnRetry")
        self.btn_retry.setToolTip("Quét và chạy lại các tài khoản bị lỗi hoặc chưa thành công")
        self.btn_retry.clicked.connect(self.retry_failed)
        row3.addWidget(self.btn_retry)

        row3.addSpacing(15)
        btn_open_folder = QPushButton("📂 Mở Thư Mục Cookie")
        btn_open_folder.clicked.connect(self.open_cookie_folder)
        row3.addWidget(btn_open_folder)

        btn_reload = QPushButton("🔄 Tải Lại File")
        btn_reload.clicked.connect(self.reload_accounts)
        row3.addWidget(btn_reload)

        row3.addStretch()
        ctrl_layout.addLayout(row3)

        row4 = QHBoxLayout()
        self.btn_save_ok = QPushButton("💾 Lưu TK thành công")
        self.btn_save_ok.setToolTip("Lưu danh sách các tài khoản ĐÃ THÀNH CÔNG (dòng gốc email|mật khẩu|...) ra 1 file .txt")
        self.btn_save_ok.clicked.connect(self.save_success_accounts)
        row4.addWidget(self.btn_save_ok)

        self.btn_del_ok = QPushButton("🗑 Xoá TK thành công")
        self.btn_del_ok.setToolTip("Xoá các tài khoản đã thành công khỏi bảng (KHÔNG sửa file gốc). Nên lưu trước bằng nút bên cạnh.")
        self.btn_del_ok.clicked.connect(self.delete_success_accounts)
        row4.addWidget(self.btn_del_ok)

        self.btn_save_all = QPushButton("💾 Lưu danh sách TK")
        self.btn_save_all.setToolTip("Lưu toàn bộ danh sách tài khoản hiện có trong bảng ra file .txt (ví dụ sau khi đã xoá TK thành công)")
        self.btn_save_all.clicked.connect(self.save_all_accounts)
        row4.addWidget(self.btn_save_all)
        row4.addStretch()
        ctrl_layout.addLayout(row4)
        layout.addWidget(ctrl_box)

        # 2. KHU VỰC THỐNG KÊ (STATS & PROGRESS)
        stats_box = QHBoxLayout()
        self.lbl_stats = QLabel("Tổng: 0 | Hoàn thành: 0 | Thành công: 0 | Thất bại: 0")
        self.lbl_stats.setStyleSheet("font-weight: bold; color: #f8fafc; font-size: 13.5px;")
        stats_box.addWidget(self.lbl_stats)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        stats_box.addWidget(self.progress_bar)
        layout.addLayout(stats_box)

        # 3. BẢNG TRẠNG THÁI TÀI KHOẢN (TABLE)
        self.table = QTableWidget()
        self.table.setColumnCount(6)
        self.table.setHorizontalHeaderLabels([
            "STT", "Email Tài Khoản", "Trạng Thái Xử Lý", "Mã OTP", "Cookies", "Thời Gian"
        ])
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setAlternatingRowColors(True)
        self.table.setStyleSheet("alternate-background-color: #162032;")
        layout.addWidget(self.table, stretch=3)

        # 4. NHẬT KÝ CHI TIẾT (LIVE LOG)
        log_box = QGroupBox("📋 Nhật Ký Hoạt Động Thời Gian Thực")
        log_layout = QVBoxLayout(log_box)
        self.txt_log = QTextEdit()
        self.txt_log.setReadOnly(True)
        log_layout.addWidget(self.txt_log)
        layout.addWidget(log_box, stretch=2)

        self.setCentralWidget(main_widget)

    def load_default_file(self):
        default_p = os.path.join(BASE_DIR, "24-MUSE.txt")
        if os.path.isfile(default_p):
            self.txt_file.setText(default_p)
            self.reload_accounts()

    def browse_file(self):
        path, _ = QFileDialog.getOpenFileName(self, "Chọn file danh sách tài khoản", BASE_DIR, "Text files (*.txt);;All files (*.*)")
        if path:
            self.txt_file.setText(path)
            self.reload_accounts()

    def reload_accounts(self):
        file_path = self.txt_file.text().strip()
        if not file_path or not os.path.isfile(file_path):
            return

        self.accounts.clear()
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    self.accounts.append(line)

        self.table.setRowCount(len(self.accounts))
        for row, acc in enumerate(self.accounts):
            email = extract_account_email(acc)
            if is_tuan89_account(acc, email):
                email = parse_tuan89_email(acc, email)
            elif is_monteam_account(acc, email):
                email = parse_monteam_email(acc, email)
            item_stt = QTableWidgetItem(str(row + 1))
            item_stt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_email = QTableWidgetItem(email)
            item_status = QTableWidgetItem("Sẵn sàng")
            item_status.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_status.setForeground(QColor("#94a3b8"))
            item_otp = QTableWidgetItem("—")
            item_otp.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_cookies = QTableWidgetItem("—")
            item_cookies.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_time = QTableWidgetItem("—")
            item_time.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            self.table.setItem(row, 0, item_stt)
            self.table.setItem(row, 1, item_email)
            self.table.setItem(row, 2, item_status)
            self.table.setItem(row, 3, item_otp)
            self.table.setItem(row, 4, item_cookies)
            self.table.setItem(row, 5, item_time)

        self.lbl_stats.setText(f"Tổng: {len(self.accounts)} | Hoàn thành: 0 | Thành công: 0 | Thất bại: 0")
        self.progress_bar.setValue(0)
        self.log(f"Đã tải {len(self.accounts)} tài khoản từ: {os.path.basename(file_path)}")

    # ------------------------------------------------------------------
    # LƯU / XOÁ TÀI KHOẢN THÀNH CÔNG, LƯU DANH SÁCH
    # ------------------------------------------------------------------
    @staticmethod
    def _status_is_success(st: str) -> bool:
        st = (st or "").strip()
        return st.startswith("✓") or "thành công" in st.lower()

    def _is_running(self) -> bool:
        ctrl = getattr(self, "controller", None)
        try:
            return bool(ctrl and ctrl.isRunning())
        except Exception:  # noqa: BLE001
            return False

    def success_rows(self) -> list[int]:
        rows = []
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 2)
            if item and self._status_is_success(item.text()):
                rows.append(r)
        return rows

    def _default_save_dir(self) -> str:
        src = self.txt_file.text().strip()
        return os.path.dirname(src) if src and os.path.isdir(os.path.dirname(src)) else BASE_DIR

    @staticmethod
    def _write_lines(path: str, lines: list[str]):
        """Ghi file; nếu file đã có thì chép bản dự phòng .bak_<giờ> trước khi ghi đè."""
        if os.path.isfile(path):
            try:
                shutil.copy2(path, f"{path}.bak_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
            except Exception:  # noqa: BLE001
                pass
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))

    def save_success_accounts(self):
        rows = self.success_rows()
        if not rows:
            QMessageBox.information(self, "Lưu TK thành công", "Chưa có tài khoản nào thành công để lưu.")
            return
        default = os.path.join(self._default_save_dir(), f"Acc_thanh_cong_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Lưu các tài khoản đã thành công", default, "Text files (*.txt);;All files (*.*)")
        if not path:
            return
        self._write_lines(path, [self.accounts[r] for r in rows])
        self.log(f"[*] Đã lưu {len(rows)} tài khoản thành công vào: {path}")
        QMessageBox.information(self, "Lưu TK thành công", f"Đã lưu {len(rows)} tài khoản thành công vào:\n{path}")

    def delete_success_accounts(self):
        if self._is_running():
            QMessageBox.warning(self, "Đang chạy", "Hãy bấm DỪNG LẠI (hoặc chờ chạy xong) rồi mới xoá tài khoản thành công.")
            return
        rows = set(self.success_rows())
        if not rows:
            QMessageBox.information(self, "Xoá TK thành công", "Chưa có tài khoản nào thành công để xoá.")
            return
        ans = QMessageBox.question(
            self, "Xoá TK thành công",
            f"Xoá {len(rows)} tài khoản thành công khỏi bảng?\n\n"
            "Chỉ xoá trong bảng đang hiển thị, KHÔNG sửa file gốc.\n"
            "Nên bấm 'Lưu TK thành công' trước để giữ lại danh sách.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        keep = [r for r in range(self.table.rowCount()) if r not in rows]
        snap = []
        for r in keep:
            cells = []
            for c in range(1, 6):
                it = self.table.item(r, c)
                cells.append((it.text() if it else "", it.foreground() if it else None))
            snap.append(cells)
        self.accounts[:] = [self.accounts[r] for r in keep]
        self.table.setRowCount(len(keep))
        for new_r, cells in enumerate(snap):
            stt = QTableWidgetItem(str(new_r + 1))
            stt.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(new_r, 0, stt)
            for c, (text, brush) in zip(range(1, 6), cells):
                it = QTableWidgetItem(text)
                if c != 1:
                    it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if brush is not None:
                    it.setForeground(brush)
                self.table.setItem(new_r, c, it)
        total = len(self.accounts)
        failed = sum(1 for r in range(total) if (self.table.item(r, 2).text().strip() not in ("", "Sẵn sàng")))
        self.lbl_stats.setText(f"Tổng: {total} | Hoàn thành: {failed} | Thành công: 0 | Thất bại: {failed}")
        self.progress_bar.setValue(int(failed * 100 / total) if total else 0)
        self.log(f"[*] Đã xoá {len(rows)} tài khoản thành công khỏi bảng, còn {total} tài khoản.")

    def save_all_accounts(self):
        if not self.accounts:
            QMessageBox.information(self, "Lưu danh sách", "Danh sách tài khoản đang trống.")
            return
        src = self.txt_file.text().strip()
        default = src if src else os.path.join(BASE_DIR, f"Danh_sach_TK_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Lưu danh sách tài khoản", default, "Text files (*.txt);;All files (*.*)")
        if not path:
            return
        self._write_lines(path, list(self.accounts))
        self.log(f"[*] Đã lưu {len(self.accounts)} tài khoản vào: {path}")
        QMessageBox.information(self, "Lưu danh sách", f"Đã lưu {len(self.accounts)} tài khoản vào:\n{path}")

    def browse_proxy_file(self):
        curr = self.txt_proxy_path.text().strip()
        start_dir = os.path.dirname(curr) if (curr and os.path.isfile(curr)) else BASE_DIR
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Chọn file danh sách Proxy TXT",
            start_dir,
            "Text Files (*.txt);;All Files (*)",
        )
        if path:
            self.txt_proxy_path.setText(path)
            self.log(f"[*] Đã chọn file Proxy TXT: {path}")

    def _on_proxy_toggled(self, checked: bool):
        self.cmb_proxy_src.setEnabled(checked)
        self.txt_proxy_path.setEnabled(checked)
        self.btn_browse_proxy.setEnabled(checked)

    def _on_proxy_src_changed(self, _idx: int = 0):
        is_file = (self.cmb_proxy_src.currentData() == PROXY_SRC_FILE)
        self.txt_proxy_path.setVisible(is_file)
        self.btn_browse_proxy.setVisible(is_file)

    def _on_sync_target_toggled(self, checked: bool):
        self.cmb_sync_target.setEnabled(checked)
        self.txt_sync_url.setEnabled(checked)
        self.chk_auto_enable.setEnabled(checked)

    def _on_sync_target_changed(self, _idx: int = 0):
        is_custom = (self.cmb_sync_target.currentData() == SYNC_TARGET_CUSTOM)
        self.txt_sync_url.setVisible(is_custom)

    def _sync_target_args(self) -> dict:
        return {
            "sync_target": self.cmb_sync_target.currentData() or SYNC_TARGET_MASTER,
            "sync_custom_url": self.txt_sync_url.text().strip(),
        }

    def _proxy_source_args(self) -> dict:
        """(nguồn proxy, file proxy) cho WorkerController."""
        src = self.cmb_proxy_src.currentData() or PROXY_SRC_FILE
        proxy_path = self.txt_proxy_path.text().strip()
        return {"proxy_source": src, "proxy_file_path": proxy_path}

    def log(self, msg: str):
        self.txt_log.append(msg)
        self.txt_log.moveCursor(self.txt_log.textCursor().MoveOperation.End)

    def start_process(self):
        if not self.accounts:
            QMessageBox.warning(self, "Cảnh báo", "Vui lòng chọn file chứa danh sách tài khoản hợp lệ!")
            return

        self.btn_start.setEnabled(False)
        self.btn_retry.setEnabled(False)
        self.btn_stop.setEnabled(True)
        num_threads = self.spin_threads.value()
        delay = self.spin_delay.value()
        manual_captcha = self.chk_manual_captcha.isChecked()
        if manual_captcha and self.chk_headless.isChecked():
            self.chk_headless.setChecked(False)
            self.log("[!] Đã tự động bỏ tích 'Chạy ngầm (Ẩn cửa sổ Chrome)' để bạn có thể nhập Captcha bằng tay trên trình duyệt.")
        headless = self.chk_headless.isChecked()
        save_store = self.chk_save_store.isChecked()

        self.controller = WorkerController(
            accounts=self.accounts,
            num_threads=num_threads,
            headless=headless,
            save_to_store=save_store,
            delay_between=delay,
            use_proxy=self.chk_proxy.isChecked(),
            use_fingerprint=self.chk_fp.isChecked(),
            manual_captcha=manual_captcha,
            auto_enable=self.chk_auto_enable.isChecked(),
            **self._sync_target_args(),
            **self._proxy_source_args(),
        )
        self.controller.log_signal.connect(self.log)
        self.controller.status_signal.connect(self.on_status_updated)
        self.controller.otp_signal.connect(self.on_otp_received)
        self.controller.cookie_signal.connect(self.on_cookies_saved)
        self.controller.progress_signal.connect(self.on_progress_updated)
        self.controller.finished_signal.connect(self.on_finished)
        self.controller.start()

    def get_failed_rows(self) -> list[int]:
        """Tìm các dòng bị lỗi hoặc chưa thành công để chạy lại (BỎ QUA LUÔN TK CHẾT và TK bị Captcha tay)."""
        failed = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 2)
            st = item.text().strip() if item else ""
            st_low = st.lower()
            # Dòng đã thành công thì bỏ qua
            if "thành công" in st_low or st.startswith("✓"):
                continue
            # TK đã bị Muse khoá vĩnh viễn (Muse is disconnected): BỎ QUA LUÔN, không chạy lại
            if st == DEAD_STATUS or "disconnected" in st_low or "chết" in st_low:
                continue
            # TK bị yêu cầu Captcha tay / xác minh con người: BỎ QUA LUÔN, không chạy lại
            if "captcha" in st_low or "xác minh" in st_low:
                continue
            # Dòng chưa chạy bao giờ thì bỏ qua (nếu đang tìm lỗi cụ thể)
            if st == "Sẵn sàng":
                continue
            failed.append(row)
        return failed

    def retry_failed(self):
        """Chạy lại các dòng bị lỗi hoặc chưa thành công."""
        if not self.accounts:
            QMessageBox.warning(self, "Cảnh báo", "Vui lòng chọn file chứa danh sách tài khoản hợp lệ!")
            return

        failed_rows = self.get_failed_rows()
        if not failed_rows:
            # Kiểm tra xem có dòng nào đang ở trạng thái 'Sẵn sàng' (chưa chạy) hay không
            ready_rows = [
                r for r in range(self.table.rowCount())
                if self.table.item(r, 2) and self.table.item(r, 2).text().strip() == "Sẵn sàng"
            ]
            if ready_rows:
                reply = QMessageBox.question(
                    self,
                    "Thông báo",
                    f"Hiện không có dòng nào báo lỗi, nhưng còn {len(ready_rows)} tài khoản đang ở trạng thái 'Sẵn sàng'.\n"
                    "Bạn có muốn tiếp tục chạy các tài khoản này không?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes,
                )
                if reply == QMessageBox.StandardButton.Yes:
                    failed_rows = ready_rows
                else:
                    return
            else:
                QMessageBox.information(
                    self,
                    "Thông báo",
                    "Tuyệt vời! Tất cả tài khoản trong danh sách đều đã lấy cookie thành công, không có dòng lỗi nào!",
                )
                return

        reply = QMessageBox.question(
            self,
            "Xác nhận Retry Lỗi",
            f"Tìm thấy {len(failed_rows)} tài khoản báo lỗi / cần chạy lại.\n"
            "Bạn có muốn bắt đầu chạy lại các tài khoản này ngay bây giờ?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        self.btn_start.setEnabled(False)
        self.btn_retry.setEnabled(False)
        self.btn_stop.setEnabled(True)

        num_threads = self.spin_threads.value()
        delay = self.spin_delay.value()
        manual_captcha = self.chk_manual_captcha.isChecked()
        if manual_captcha and self.chk_headless.isChecked():
            self.chk_headless.setChecked(False)
            self.log("[!] Đã tự động bỏ tích 'Chạy ngầm (Ẩn cửa sổ Chrome)' để bạn có thể nhập Captcha bằng tay trên trình duyệt.")
        headless = self.chk_headless.isChecked()
        save_store = self.chk_save_store.isChecked()

        # Đặt lại trạng thái hiển thị cho các dòng được chọn chạy lại
        for r in failed_rows:
            item_st = self.table.item(r, 2)
            if item_st:
                item_st.setText("Chờ thử lại...")
                item_st.setForeground(QColor("#fbbf24"))

        tasks = [(r, self.accounts[r]) for r in failed_rows]
        self.lbl_stats.setText(f"Retry: {len(tasks)} lỗi | Hoàn thành: 0 | Thành công: 0 | Thất bại: 0")
        self.progress_bar.setValue(0)
        self.log(f"[*] Bắt đầu Retry lại {len(tasks)} tài khoản bị lỗi với {num_threads} luồng song song...")

        self.controller = WorkerController(
            accounts=self.accounts,
            num_threads=num_threads,
            headless=headless,
            save_to_store=save_store,
            delay_between=delay,
            use_proxy=self.chk_proxy.isChecked(),
            use_fingerprint=self.chk_fp.isChecked(),
            manual_captcha=manual_captcha,
            auto_enable=self.chk_auto_enable.isChecked(),
            tasks=tasks,
            **self._sync_target_args(),
            **self._proxy_source_args(),
        )
        self.controller.log_signal.connect(self.log)
        self.controller.status_signal.connect(self.on_status_updated)
        self.controller.otp_signal.connect(self.on_otp_received)
        self.controller.cookie_signal.connect(self.on_cookies_saved)
        self.controller.progress_signal.connect(self.on_progress_updated)
        self.controller.finished_signal.connect(self.on_finished)
        self.controller.start()

    def stop_process(self):
        if self.controller and self.controller.isRunning():
            self.controller.stop()
            self.btn_stop.setEnabled(False)
            self.log("[!] Đang dừng các luồng... vui lòng đợi trong giây lát.")

    def on_status_updated(self, row: int, text: str, color_hex: str):
        item = self.table.item(row, 2)
        if item:
            item.setText(text)
            item.setForeground(QColor(color_hex))
            self.table.scrollToItem(item)

    def on_otp_received(self, row: int, otp: str):
        item = self.table.item(row, 3)
        if item:
            item.setText(otp)
            item.setForeground(QColor("#38bdf8"))
            font = item.font()
            font.setBold(True)
            item.setFont(font)

    def on_cookies_saved(self, row: int, info: str):
        item_c = self.table.item(row, 4)
        if item_c:
            item_c.setText(info)
            item_c.setForeground(QColor("#10b981"))

        item_t = self.table.item(row, 5)
        if item_t:
            item_t.setText(datetime.now().strftime("%H:%M:%S"))

    def on_progress_updated(self, completed: int, total: int, success: int, failed: int):
        pct = int((completed / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(pct)
        self.lbl_stats.setText(f"Tổng: {total} | Hoàn thành: {completed} | Thành công: {success} | Thất bại: {failed}")

    def on_finished(self):
        self.btn_start.setEnabled(True)
        self.btn_retry.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.log(">>> TIẾN TRÌNH ĐÃ HOÀN TẤT <<<")
        dest_note = "file data/auto_login_success_cookies.txt"
        if self.controller and self.controller.save_to_store:
            _u, dest_lbl, _k, _fb = self.controller._resolve_sync_destination()
            dest_note = f"{dest_lbl} và file data/auto_login_success_cookies.txt"
        QMessageBox.information(
            self,
            "Hoàn tất",
            f"Đã xử lý xong toàn bộ danh sách!\nThành công: {self.controller.success}/{self.controller.total}\n"
            f"Cookies đã được nạp vào: {dest_note}",
        )

    def open_cookie_folder(self):
        folder = os.path.join(BASE_DIR, "data")
        os.makedirs(folder, exist_ok=True)
        os.startfile(folder)


def main():
    threading.Thread(target=_cleanup_stale_drission_temp, args=(1800,), daemon=True).start()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()

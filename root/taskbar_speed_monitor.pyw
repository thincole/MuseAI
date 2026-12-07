#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MuseAI Taskbar Speed Monitor
----------------------------
Hiển thị tốc độ tạo video trực tiếp (video/phút) của nhiều máy (tuỳ chọn 1, 2, 3, 4... N máy)
ngay trên thanh Taskbar Windows (góc phải, ngay sát bên trái widget Thời tiết / System Tray).

- Đọc trực tiếp từ PostgreSQL `shopee_db` (cùng cửa sổ trượt 3 phút như nút vàng trên Studio UI).
- Không chiếm nút trên Taskbar, không cướp focus bàn phím, tự ẩn khi mở video/ứng dụng toàn màn hình.
- Chuột phải để đổi cửa sổ (3p/5p/10p), đổi danh sách máy theo dõi, bật tự hiện máy đang chạy,
  mở khoá kéo chỉnh vị trí, hoặc bật tự chạy cùng Windows.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import sys
import threading
import time
import urllib.parse

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QObject
from PyQt6.QtGui import QAction, QActionGroup, QColor, QCursor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QWidget,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "taskbar_speed_monitor.json")
PID_PATH = os.path.join(DATA_DIR, "taskbar_speed_monitor.pid")
SHOPEE_SETTINGS_PATH = os.path.join(DATA_DIR, "shopee_settings.json")

DEFAULT_MACHINES = ["XEON-CT2A", "XEON-APTM"]
DEFAULT_WINDOW_MIN = 3
DEFAULT_POLL_MIN = 1
VALID_POLL_MINS = (1, 5, 10, 30, 60)
AUTORUN_REG_NAME = "MuseAITaskbarSpeedMonitor"


def _load_dotenv_minimal() -> None:
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_dotenv_minimal()


def _resolve_http_api() -> tuple[str, str]:
    srv_url = os.environ.get("SHOPEE_SERVER_URL", "").strip()
    api_key = os.environ.get("SHOPEE_API_KEY", "").strip()
    if (not srv_url or not api_key) and os.path.isfile(SHOPEE_SETTINGS_PATH):
        try:
            with open(SHOPEE_SETTINGS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not srv_url:
                srv_url = str(data.get("sv_server_url") or "").strip()
            if not api_key:
                api_key = str(data.get("sv_api_key") or "").strip()
        except Exception:
            pass
    if not srv_url or "100.79.170.67" in srv_url:
        srv_url = "https://db.aptm.io.vn"
    if not srv_url.startswith(("http://", "https://")):
        srv_url = "https://" + srv_url
    return srv_url.rstrip("/"), (api_key or "shopee_secret_2026")


def _resolve_db_params() -> dict:
    host = os.environ.get("SHOPEE_DB_HOST", "").strip()
    if not host:
        srv_url, _ = _resolve_http_api()
        try:
            parsed_host = (urllib.parse.urlparse(srv_url).hostname or "").strip().lower()
            if parsed_host and not parsed_host.endswith(".aptm.io.vn") and parsed_host != "100.79.170.67":
                host = parsed_host
        except Exception:
            host = ""
    return {
        "host": host or "127.0.0.1",
        "port": int(os.environ.get("SHOPEE_DB_PORT", "5432") or 5432),
        "dbname": os.environ.get("SHOPEE_DB_NAME", "shopee_db").strip() or "shopee_db",
        "user": os.environ.get("SHOPEE_DB_USER", "postgres").strip() or "postgres",
        "password": os.environ.get("SHOPEE_DB_PASSWORD", "postgres123"),
        "connect_timeout": 2,
    }


def _short_machine_name(name: str) -> str:
    s = str(name or "").strip()
    for prefix in ("XEON-", "DESKTOP-", "PC-"):
        if s.upper().startswith(prefix) and len(s) > len(prefix):
            return s[len(prefix):]
    return s[:10] if len(s) > 10 else s


def _normalize_machines(items) -> list[str]:
    """Chuẩn hoá danh sách tên máy (không giới hạn số lượng, giữ thứ tự, bỏ trùng không phân biệt hoa thường)."""
    if isinstance(items, str):
        raw = [p.strip() for p in items.replace(";", ",").replace("\n", ",").split(",")]
    else:
        raw = [str(m).strip() for m in (items or [])]
    out: list[str] = []
    seen: set[str] = set()
    for m in raw:
        if not m:
            continue
        k = m.lower()
        if k not in seen:
            seen.add(k)
            out.append(m)
    return out


def _load_widget_config() -> dict:
    cfg = {
        "machines": list(DEFAULT_MACHINES),
        "auto_all_machines": False,
        "show_today_count": True,
        "window_minutes": DEFAULT_WINDOW_MIN,
        "poll_minutes": DEFAULT_POLL_MIN,
        "custom_offset_x": None,
        "custom_offset_y": None,
        "drag_unlocked": False,
    }
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                cfg.update(saved)
        except Exception:
            pass
    machines = _normalize_machines(cfg.get("machines"))
    cfg["machines"] = machines if machines else list(DEFAULT_MACHINES)
    cfg["auto_all_machines"] = bool(cfg.get("auto_all_machines", False))
    cfg["show_today_count"] = bool(cfg.get("show_today_count", True))
    wmin = int(cfg.get("window_minutes") or DEFAULT_WINDOW_MIN)
    cfg["window_minutes"] = wmin if wmin in (3, 5, 10) else DEFAULT_WINDOW_MIN
    pmin = int(cfg.get("poll_minutes") or DEFAULT_POLL_MIN)
    cfg["poll_minutes"] = pmin if pmin in VALID_POLL_MINS else DEFAULT_POLL_MIN
    return cfg


def _save_widget_config(cfg: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


# ==================== WIN32 TASKBAR & FULLSCREEN HELPERS ====================

class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t

    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumChildWindows.argtypes = [wintypes.HWND, _ENUM_PROC, wintypes.LPARAM]
    _user32.EnumChildWindows.restype = wintypes.BOOL
    _user32.EnumWindows.argtypes = [_ENUM_PROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    HWND_TOPMOST = ctypes.c_void_p(-1)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_TOPMOST = 0x00000008
    WS_EX_NOACTIVATE = 0x08000000
    MONITOR_DEFAULTTOPRIMARY = 1
    ERROR_ALREADY_EXISTS = 183
else:
    _user32 = None
    _kernel32 = None


def _acquire_single_instance_mutex():
    """Đảm bảo chỉ chạy đúng 1 thanh tốc độ cùng lúc."""
    if not _kernel32:
        return True
    handle = _kernel32.CreateMutexW(None, False, "Local\\MuseAI_TaskbarSpeedMonitor_v1")
    err = ctypes.get_last_error()
    if err == ERROR_ALREADY_EXISTS:
        return None
    return handle


_SIBLING_TASKBAR_EXES = {"displaytogglewidget.exe"}


def _get_process_basename_lower(pid: int) -> str:
    if not _kernel32 or not pid:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        sz = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
            return os.path.basename(buf.value).lower()
    finally:
        _kernel32.CloseHandle(h)
    return ""


def _get_taskbar_anchor(own_hwnd: int | None = None) -> dict | None:
    """Tìm hình chữ nhật Taskbar chính (Shell_TrayWnd) và mép trái của cụm widget bên phải
    (Weather / News & Interests / TrayNotifyWnd / DisplayToggleWidget) bằng pixel vật lý."""
    if not _user32:
        return None
    tray = _user32.FindWindowW("Shell_TrayWnd", None)
    if not tray or not _user32.IsWindowVisible(tray):
        return None
    rc_tray = _RECT()
    if not _user32.GetWindowRect(tray, ctypes.byref(rc_tray)):
        return None
    tray_w = rc_tray.right - rc_tray.left
    tray_h = rc_tray.bottom - rc_tray.top
    if tray_w < 200 or tray_h < 20:
        return None

    mid_x = rc_tray.left + (tray_w // 2)
    skip_classes = {
        "ReBarWindow32",
        "MSTaskSwWClass",
        "MSTaskListWClass",
        "Start",
        "TrayDummySearchControl",
        "Button",
    }
    right_edges: list[int] = []
    rebar_right: int | None = None

    def _cb(hwnd, _lp):
        nonlocal rebar_right
        if _user32.GetParent(hwnd) != tray:
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(128)
        _user32.GetClassNameW(hwnd, buf, 128)
        cls = buf.value
        rc = _RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return True
        if cls == "ReBarWindow32" and (rc.right - rc.left) > 100:
            rebar_right = rc.right
            return True
        if cls in skip_classes:
            return True
        w = rc.right - rc.left
        if w > 8 and rc.left >= mid_x and rc.right <= rc_tray.right + 4:
            right_edges.append(rc.left)
        return True

    _user32.EnumChildWindows(tray, _ENUM_PROC(_cb), 0)
    if rebar_right is not None and rebar_right >= mid_x:
        right_edges.append(rebar_right)

    # Tránh đè lên các widget nổi cùng ghim bên phải thanh Taskbar (vd: DisplayToggleWidget)
    own_pid = os.getpid()
    pid_cache: dict[int, str] = {}

    def _cb_top(hwnd, _lp):
        if own_hwnd and int(hwnd) == int(own_hwnd):
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        rc = _RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            return True
        w = rc.right - rc.left
        h = rc.bottom - rc.top
        if w <= 8 or w > 240 or h <= 8 or h > tray_h + 12:
            return True
        if rc.bottom <= rc_tray.top or rc.top >= rc_tray.bottom:
            return True
        if rc.left < mid_x or rc.right > rc_tray.right + 4:
            return True
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pid_val = int(pid.value)
        if not pid_val or pid_val == own_pid:
            return True
        exe_name = pid_cache.get(pid_val)
        if exe_name is None:
            exe_name = _get_process_basename_lower(pid_val)
            pid_cache[pid_val] = exe_name
        if exe_name in _SIBLING_TASKBAR_EXES:
            right_edges.append(rc.left)
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb_top), 0)

    right_anchor = min(right_edges) if right_edges else (rc_tray.right - 220)
    return {
        "tray_hwnd": tray,
        "left": rc_tray.left,
        "top": rc_tray.top,
        "right": rc_tray.right,
        "bottom": rc_tray.bottom,
        "width": tray_w,
        "height": tray_h,
        "right_anchor": right_anchor,
    }


def _is_fullscreen_covering_taskbar(tray_hwnd, own_hwnd) -> bool:
    """Kiểm tra có cửa sổ toàn màn hình (YouTube/game/UltraViewer fullscreen) đang phủ kín màn hình Taskbar không."""
    if not _user32 or not tray_hwnd:
        return False
    fg = _user32.GetForegroundWindow()
    if not fg or fg == tray_hwnd or fg == own_hwnd:
        return False
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(fg, buf, 128)
    if buf.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        return False
    mon_tray = _user32.MonitorFromWindow(tray_hwnd, MONITOR_DEFAULTTOPRIMARY)
    mon_fg = _user32.MonitorFromWindow(fg, MONITOR_DEFAULTTOPRIMARY)
    if mon_tray != mon_fg:
        return False
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    if not _user32.GetMonitorInfoW(mon_tray, ctypes.byref(mi)):
        return False
    rc_fg = _RECT()
    if not _user32.GetWindowRect(fg, ctypes.byref(rc_fg)):
        return False
    m = mi.rcMonitor
    return (
        rc_fg.left <= m.left + 2
        and rc_fg.top <= m.top + 2
        and rc_fg.right >= m.right - 2
        and rc_fg.bottom >= m.bottom - 2
    )


def _is_autostart_enabled() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, AUTORUN_REG_NAME)
            return bool(val)
    except OSError:
        return False


def _set_autostart(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
                exe = pyw if os.path.isfile(pyw) else sys.executable
                cmd = f'"{exe}" "{os.path.abspath(__file__)}"'
                winreg.SetValueEx(key, AUTORUN_REG_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, AUTORUN_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


# ==================== BACKGROUND POSTGRESQL POLLER ====================

def _fetch_rows_via_http() -> list[tuple]:
    import urllib.request
    api_base, api_key = _resolve_http_api()
    req = urllib.request.Request(
        f"{api_base}/api/machine-speeds",
        headers={"X-API-Key": api_key, "User-Agent": "MuseAI-SpeedMonitor/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not data.get("success"):
        raise RuntimeError(data.get("error") or "API /api/machine-speeds thất bại")
    out = []
    for r in (data.get("rows") or []):
        c_today = r.get("c_today")
        if c_today is None:
            c_today = r.get("today")
        out.append((
            r.get("claimed_by"),
            r.get("c3"),
            r.get("c5"),
            r.get("c10"),
            r.get("c60"),
            c_today,
            r.get("sec_ago"),
        ))
    return out


def fetch_machine_speeds(machines: list[str], conn=None, auto_all: bool = False) -> tuple[dict, object]:
    """Truy vấn tốc độ 3p / 5p / 10p / 60p và tổng video hôm nay từ PostgreSQL hoặc fallback qua HTTPS Cloudflare."""
    rows = None
    pg_err = None
    try:
        import psycopg2
        if conn is None or getattr(conn, "closed", 1):
            params = _resolve_db_params()
            try:
                conn = psycopg2.connect(**params)
            except Exception:
                if params.get("host") not in ("127.0.0.1", "localhost"):
                    local_params = dict(params, host="127.0.0.1")
                    conn = psycopg2.connect(**local_params)
                else:
                    raise
            conn.autocommit = True

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT claimed_by,
                       COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '3 minutes')  AS c3,
                       COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '5 minutes')  AS c5,
                       COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '10 minutes') AS c10,
                       COUNT(*) FILTER (WHERE video_updated_at >= NOW() - INTERVAL '60 minutes') AS c60,
                       COUNT(*) FILTER (WHERE video_updated_at >= DATE_TRUNC('day', NOW()))      AS c_today,
                       ROUND(EXTRACT(EPOCH FROM (NOW() - MAX(video_updated_at)))::numeric, 0)    AS sec_ago
                FROM shopee_products
                WHERE video_status = 'completed'
                  AND video_updated_at >= LEAST(NOW() - INTERVAL '60 minutes', DATE_TRUNC('day', NOW()))
                  AND claimed_by IS NOT NULL
                GROUP BY claimed_by
                """
            )
            rows = cur.fetchall()
    except Exception as exc:
        pg_err = exc
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None

    if rows is None:
        try:
            rows = _fetch_rows_via_http()
        except Exception as http_exc:
            raise RuntimeError(f"HTTP API lỗi: {http_exc} (PG: {pg_err})") from http_exc

    by_name: dict[str, dict] = {}
    for row in rows:
        if len(row) >= 7:
            name, c3, c5, c10, c60, c_today, sec_ago = row[:7]
        else:
            name, c3, c5, c10, c60, sec_ago = row[:6]
            c_today = None
        key = str(name)
        by_name[key] = {
            "name": key,
            "c3": int(c3 or 0),
            "c5": int(c5 or 0),
            "c10": int(c10 or 0),
            "c60": int(c60 or 0),
            "c_today": int(c_today) if c_today is not None else None,
            "r3": round(int(c3 or 0) / 3.0, 1),
            "r5": round(int(c5 or 0) / 5.0, 1),
            "r10": round(int(c10 or 0) / 10.0, 1),
            "sec_ago": int(sec_ago) if sec_ago is not None else None,
        }

    # Đảm bảo toàn bộ các máy đã chọn luôn có mặt (0.0 nếu nghỉ > 60p)
    has_today_any = any(v.get("c_today") is not None for v in by_name.values())
    primary = []
    seen_low: set[str] = set()
    for m in machines:
        low = m.lower()
        if low in seen_low:
            continue
        seen_low.add(low)
        info = by_name.get(m)
        if info is None:
            info = next((v for k, v in by_name.items() if k.lower() == low), None)
        if info is None:
            info = {
                "name": m, "c3": 0, "c5": 0, "c10": 0, "c60": 0,
                "c_today": 0 if has_today_any else None,
                "r3": 0.0, "r5": 0.0, "r10": 0.0, "sec_ago": None,
            }
        primary.append(info)

    others = [
        v for k, v in sorted(by_name.items(), key=lambda kv: (kv[1]["c10"], kv[1]["c_today"] or 0), reverse=True)
        if k.lower() not in seen_low and (v["c10"] > 0 or (v["c_today"] or 0) > 0)
    ]
    if auto_all and others:
        primary.extend(others)
        others = []

    return {"ok": True, "ts": time.time(), "primary": primary, "others": others}, conn


class _PollerSignals(QObject):
    data_ready = pyqtSignal(dict)


class _DbPoller(threading.Thread):
    def __init__(self, get_machines_fn, get_poll_min_fn, get_auto_all_fn, signals: _PollerSignals):
        super().__init__(daemon=True)
        self._get_machines = get_machines_fn
        self._get_poll_min = get_poll_min_fn
        self._get_auto_all = get_auto_all_fn
        self._signals = signals
        self._stop = threading.Event()
        self._wake = threading.Event()

    def trigger_now(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            machines = self._get_machines()
            auto_all = bool(self._get_auto_all())
            conn = None
            try:
                res, conn = fetch_machine_speeds(machines, conn=None, auto_all=auto_all)
                self._signals.data_ready.emit(res)
            except Exception as exc:
                self._signals.data_ready.emit({"ok": False, "error": str(exc)[:140], "ts": time.time()})
            finally:
                try:
                    if conn:
                        conn.close()
                except Exception:
                    pass
            wait_min = max(1, int(self._get_poll_min() or DEFAULT_POLL_MIN))
            self._wake.wait(wait_min * 60)
            self._wake.clear()


# ==================== TASKBAR SPEED PILL WIDGET ====================

_PILL_STYLE_GOLD = (
    "QLabel {"
    "  background-color: rgba(34, 31, 22, 242);"
    "  color: #fbbf24;"
    "  border: 1px solid rgba(251, 191, 36, 95);"
    "  border-radius: 6px;"
    "  padding: 2px 8px;"
    "  font-family: 'Segoe UI';"
    "  font-size: 12px;"
    "  font-weight: 700;"
    "}"
)
_PILL_STYLE_GOLD_DRAG = (
    "QLabel {"
    "  background-color: rgba(34, 31, 22, 242);"
    "  color: #fbbf24;"
    "  border: 1px solid rgba(96, 165, 250, 190);"
    "  border-radius: 6px;"
    "  padding: 2px 8px;"
    "  font-family: 'Segoe UI';"
    "  font-size: 12px;"
    "  font-weight: 700;"
    "}"
)
_PILL_STYLE_ALERT = (
    "QLabel {"
    "  background-color: rgba(42, 20, 22, 242);"
    "  color: #f87171;"
    "  border: 1px solid rgba(248, 113, 113, 115);"
    "  border-radius: 6px;"
    "  padding: 2px 8px;"
    "  font-family: 'Segoe UI';"
    "  font-size: 12px;"
    "  font-weight: 700;"
    "}"
)


def _fmt_ago(sec_ago: int | None) -> str:
    if sec_ago is None:
        return ">60p"
    if sec_ago < 60:
        return f"{sec_ago}s trước"
    return f"{sec_ago // 60}p{sec_ago % 60:02d}s trước"


class TaskbarSpeedWidget(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.cfg = _load_widget_config()
        self._last_data: dict | None = None
        self._dragging = False
        self._drag_start_global = None
        self._drag_start_pos = None
        self._exstyle_applied = False

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)

        self._pills: list[QLabel] = []
        self._ensure_pill_count(max(1, len(self.cfg["machines"])))

        self.setFixedHeight(28)
        self.adjustSize()

        self._signals = _PollerSignals()
        self._signals.data_ready.connect(self._on_data)
        self._poller = _DbPoller(
            lambda: list(self.cfg["machines"]),
            lambda: int(self.cfg.get("poll_minutes") or DEFAULT_POLL_MIN),
            lambda: bool(self.cfg.get("auto_all_machines", False)),
            self._signals,
        )
        self._poller.start()

        # Timer giữ vị trí bám sát cụm Thời tiết & luôn nổi trên thanh Taskbar (tự ẩn khi fullscreen)
        self._dock_timer = QTimer(self)
        self._dock_timer.setInterval(800)
        self._dock_timer.timeout.connect(self._sync_taskbar_position)
        self._dock_timer.start()

        QTimer.singleShot(50, self._initial_show)

    def _ensure_pill_count(self, count: int) -> None:
        need = max(1, int(count))
        while len(self._pills) < need:
            pill = QLabel("⚡ -- vid/p")
            pill.setTextFormat(Qt.TextFormat.RichText)
            pill.setStyleSheet(_PILL_STYLE_GOLD)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._layout.addWidget(pill)
            self._pills.append(pill)

    def _apply_win32_exstyle(self) -> None:
        if not _user32 or self._exstyle_applied:
            return
        hwnd = int(self.winId())
        if not hwnd:
            return
        ex = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        ex |= WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_NOACTIVATE
        _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex)
        self._exstyle_applied = True

    def _initial_show(self) -> None:
        self._apply_win32_exstyle()
        self.show()
        self._sync_taskbar_position()

    def paintEvent(self, event):
        # Nền container trong suốt hoàn toàn để các thẻ vàng nằm tách rời tự nhiên trên Taskbar
        return

    def _on_data(self, data: dict) -> None:
        self._last_data = data
        self._render_label()
        self._sync_taskbar_position()

    def _render_label(self) -> None:
        data = self._last_data
        drag_on = bool(self.cfg.get("drag_unlocked"))
        if not data:
            n_cfg = max(1, len(self.cfg.get("machines") or []))
            self._ensure_pill_count(n_cfg)
            for idx, p in enumerate(self._pills):
                if idx < n_cfg:
                    p.setStyleSheet(_PILL_STYLE_GOLD_DRAG if drag_on else _PILL_STYLE_GOLD)
                    p.show()
                else:
                    p.hide()
            self._layout.activate()
            self.adjustSize()
            return
        if not data.get("ok"):
            self._ensure_pill_count(1)
            self._pills[0].setStyleSheet(_PILL_STYLE_ALERT)
            self._pills[0].setText("<span style='color:#f87171;'>⚡ DB lỗi kết nối</span>")
            self._pills[0].show()
            for p in self._pills[1:]:
                p.hide()
            self.setToolTip(f"Không kết nối được PostgreSQL shopee_db:\n{data.get('error', '')}\n\n(Chuột phải để thử lại / thoát)")
            self._layout.activate()
            self.adjustSize()
            return

        wmin = int(self.cfg.get("window_minutes") or 3)
        pmin = int(self.cfg.get("poll_minutes") or DEFAULT_POLL_MIN)
        show_today = bool(self.cfg.get("show_today_count", True))
        ts_str = time.strftime("%H:%M:%S", time.localtime(data.get("ts") or time.time()))
        rate_key = {3: "r3", 5: "r5", 10: "r10"}.get(wmin, "r3")
        primary = data.get("primary") or []
        self._ensure_pill_count(max(1, len(primary)))
        tip_lines = [f"⚡ MuseAI — Tốc độ Video (cửa sổ {wmin}p · cập nhật mỗi {pmin} phút · lúc {ts_str})"]
        total_rate = 0.0
        total_today = 0
        has_any_today = False

        for idx, pill in enumerate(self._pills):
            if idx >= len(primary):
                pill.hide()
                continue
            item = primary[idx]
            short = _short_machine_name(item["name"])
            rate = float(item.get(rate_key, 0.0))
            c_today = item.get("c_today")
            total_rate += rate
            if c_today is not None:
                has_any_today = True
                total_today += int(c_today)
            pill.show()
            is_dead = rate <= 0.0
            if drag_on:
                pill.setStyleSheet(_PILL_STYLE_GOLD_DRAG)
            elif is_dead:
                pill.setStyleSheet(_PILL_STYLE_ALERT)
            else:
                pill.setStyleSheet(_PILL_STYLE_GOLD)
            num_col = "#f87171" if is_dead else "#fbbf24"
            today_html = ""
            if show_today and c_today is not None:
                today_html = (
                    f"<span style='color:#6b7280;'> · </span>"
                    f"<span style='color:#34d399;font-weight:700;'>{int(c_today):,}</span>"
                )
            pill.setText(
                f"<span style='color:#f97316;'>⚡</span> "
                f"<span style='color:#d1d5db;font-weight:600;'>{short}</span> "
                f"<span style='color:{num_col};font-weight:700;'>{rate:.1f} vid/p</span>"
                f"{today_html}"
            )
            today_tip = f"Hôm nay: {int(c_today):,} · " if c_today is not None else ""
            tip_lines.append(
                f"• {item['name']}: {rate:.1f} video/phút  "
                f"({today_tip}3p: {item['r3']:.1f} · 5p: {item['r5']:.1f} · 1h: {item['c60']:,} · {_fmt_ago(item['sec_ago'])})"
            )

        tot_today_tip = f" · Hôm nay: {total_today:,} video" if has_any_today else ""
        tip_lines.append(f"Tổng {len(primary)} máy: {total_rate:.1f} video/phút{tot_today_tip}")
        others = data.get("others") or []
        if others:
            tip_lines.append("──────────────────────────")
            tip_lines.append("Các máy khác (hôm nay / đang chạy):")
            for o in others[:12]:
                ot = f"Hôm nay: {int(o['c_today']):,} · " if o.get("c_today") is not None else ""
                tip_lines.append(f"  {o['name']}: {float(o.get(rate_key, 0.0)):.1f} video/phút ({ot}1h: {o['c60']:,})")
        tip_lines.append("──────────────────────────")
        tip_lines.append("Chuột phải: đổi chu kỳ / đổi máy / hiện số hôm nay / kéo vị trí")
        self.setToolTip("\n".join(tip_lines))
        self._layout.activate()
        self.adjustSize()

    def _sync_taskbar_position(self) -> None:
        if self._dragging or not _user32:
            return
        self._apply_win32_exstyle()
        hwnd = int(self.winId())
        anchor = _get_taskbar_anchor(own_hwnd=hwnd)
        if not anchor:
            return
        if _is_fullscreen_covering_taskbar(anchor["tray_hwnd"], hwnd):
            if self.isVisible():
                self.hide()
            return
        if not self.isVisible():
            self.show()

        dpr = float(self.devicePixelRatioF() or 1.0)
        target_h_logical = min(30, max(22, int(round(anchor["height"] / dpr)) - 8))
        if self.height() != target_h_logical:
            self.setFixedHeight(target_h_logical)
            self.adjustSize()

        phys_w = int(round(self.width() * dpr))
        phys_h = int(round(self.height() * dpr))
        if self.cfg.get("custom_offset_x") is not None and self.cfg.get("custom_offset_y") is not None:
            px = anchor["right"] - int(self.cfg["custom_offset_x"])
            py = anchor["top"] + int(self.cfg["custom_offset_y"])
        else:
            px = anchor["right_anchor"] - phys_w - int(round(8 * dpr))
            py = anchor["top"] + (anchor["height"] - phys_h) // 2

        px = max(anchor["left"] + 4, min(px, anchor["right"] - phys_w - 4))
        _user32.SetWindowPos(hwnd, HWND_TOPMOST, px, py, 0, 0, SWP_NOSIZE | SWP_NOACTIVATE)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.cfg.get("drag_unlocked"):
            self._dragging = True
            self._drag_start_global = event.globalPosition().toPoint()
            self._drag_start_pos = self.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._dragging and self._drag_start_global is not None and self._drag_start_pos is not None:
            delta = event.globalPosition().toPoint() - self._drag_start_global
            self.move(self._drag_start_pos + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._dragging and event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            anchor = _get_taskbar_anchor()
            if anchor and _user32:
                rc = _RECT()
                if _user32.GetWindowRect(int(self.winId()), ctypes.byref(rc)):
                    self.cfg["custom_offset_x"] = int(anchor["right"] - rc.left)
                    self.cfg["custom_offset_y"] = int(rc.top - anchor["top"])
                    _save_widget_config(self.cfg)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        if _user32:
            _user32.SetForegroundWindow(int(self.winId()))

        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#181b22; color:#e5e7eb; border:1px solid #374151; padding:4px; }"
            "QMenu::item { padding:5px 18px; border-radius:4px; }"
            "QMenu::item:selected { background:#2563eb; color:#fff; }"
            "QMenu::separator { height:1px; background:#374151; margin:4px 8px; }"
        )

        act_refresh = menu.addAction("🔄 Cập nhật ngay")
        act_refresh.triggered.connect(self._poller.trigger_now)

        win_menu = menu.addMenu("⏱ Cửa sổ tính tốc độ")
        grp = QActionGroup(win_menu)
        grp.setExclusive(True)
        for mval, label in ((3, "3 phút (khớp UI Studio)"), (5, "5 phút"), (10, "10 phút")):
            a = QAction(label, win_menu, checkable=True)
            a.setChecked(int(self.cfg.get("window_minutes", 3)) == mval)
            a.triggered.connect(lambda checked, v=mval: self._set_window_minutes(v))
            grp.addAction(a)
            win_menu.addAction(a)

        poll_menu = menu.addMenu("🔁 Chu kỳ cập nhật")
        pgrp = QActionGroup(poll_menu)
        pgrp.setExclusive(True)
        for mval, label in ((1, "Mỗi 1 phút (mặc định)"), (5, "Mỗi 5 phút"), (10, "Mỗi 10 phút"), (30, "Mỗi 30 phút")):
            pa = QAction(label, poll_menu, checkable=True)
            pa.setChecked(int(self.cfg.get("poll_minutes", DEFAULT_POLL_MIN)) == mval)
            pa.triggered.connect(lambda checked, v=mval: self._set_poll_minutes(v))
            pgrp.addAction(pa)
            poll_menu.addAction(pa)

        act_machines = menu.addAction("🖥️ Đổi danh sách máy hiển thị...")
        act_machines.triggered.connect(self._pick_machines)

        act_auto_all = QAction("⚡ Tự hiện thêm máy đang chạy", menu, checkable=True)
        act_auto_all.setChecked(bool(self.cfg.get("auto_all_machines")))
        act_auto_all.triggered.connect(self._toggle_auto_all)
        menu.addAction(act_auto_all)

        act_today = QAction("📊 Hiện số video hôm nay", menu, checkable=True)
        act_today.setChecked(bool(self.cfg.get("show_today_count", True)))
        act_today.triggered.connect(self._toggle_show_today)
        menu.addAction(act_today)

        menu.addSeparator()

        act_drag = QAction("🔓 Mở khoá kéo chỉnh vị trí", menu, checkable=True)
        act_drag.setChecked(bool(self.cfg.get("drag_unlocked")))
        act_drag.triggered.connect(self._toggle_drag)
        menu.addAction(act_drag)

        act_reset = menu.addAction("📍 Đặt lại cạnh Thời tiết")
        act_reset.triggered.connect(self._reset_position)

        act_auto = QAction("🚀 Tự chạy cùng Windows", menu, checkable=True)
        act_auto.setChecked(_is_autostart_enabled())
        act_auto.triggered.connect(lambda checked: _set_autostart(bool(checked)))
        menu.addAction(act_auto)

        menu.addSeparator()
        act_quit = menu.addAction("✖ Thoát thanh tốc độ")
        act_quit.triggered.connect(self._quit_app)

        menu.exec(QCursor.pos())

    def _set_window_minutes(self, mins: int) -> None:
        self.cfg["window_minutes"] = int(mins)
        _save_widget_config(self.cfg)
        self._render_label()
        self._sync_taskbar_position()

    def _set_poll_minutes(self, mins: int) -> None:
        self.cfg["poll_minutes"] = int(mins)
        _save_widget_config(self.cfg)
        self._render_label()
        self._poller.trigger_now()

    def _pick_machines(self) -> None:
        cur = ", ".join(self.cfg["machines"])
        txt, ok = QInputDialog.getText(
            self,
            "Chọn các máy hiển thị",
            "Nhập danh sách Client ID (cách nhau bằng dấu phẩy, không giới hạn số máy):",
            text=cur,
        )
        if ok and txt.strip():
            parts = _normalize_machines(txt)
            if parts:
                self.cfg["machines"] = parts
                _save_widget_config(self.cfg)
                self._ensure_pill_count(len(parts))
                self._poller.trigger_now()

    def _toggle_auto_all(self, checked: bool) -> None:
        self.cfg["auto_all_machines"] = bool(checked)
        _save_widget_config(self.cfg)
        self._poller.trigger_now()

    def _toggle_show_today(self, checked: bool) -> None:
        self.cfg["show_today_count"] = bool(checked)
        _save_widget_config(self.cfg)
        self._render_label()
        self._sync_taskbar_position()

    def _toggle_drag(self, checked: bool) -> None:
        self.cfg["drag_unlocked"] = bool(checked)
        _save_widget_config(self.cfg)
        self.setCursor(Qt.CursorShape.SizeAllCursor if checked else Qt.CursorShape.ArrowCursor)
        self._render_label()

    def _reset_position(self) -> None:
        self.cfg["custom_offset_x"] = None
        self.cfg["custom_offset_y"] = None
        self.cfg["drag_unlocked"] = False
        _save_widget_config(self.cfg)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._render_label()
        self._sync_taskbar_position()

    def _quit_app(self) -> None:
        self._poller.stop()
        QApplication.quit()


def _kill_previous_instance() -> None:
    """Khi bấm mở lại qua Mo_Thanh_Toc_Do.bat (--restart), tự tắt bản cũ (đúng tiến trình python/pythonw) để nạp giao diện mới ngay."""
    if not os.path.isfile(PID_PATH) or sys.platform != "win32" or not _kernel32:
        return
    try:
        old_pid = int(open(PID_PATH, "r", encoding="utf-8").read().strip())
        if old_pid > 0 and old_pid != os.getpid():
            PROCESS_TERMINATE = 0x0001
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            h = _kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, False, old_pid)
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(512)
                    sz = wintypes.DWORD(len(buf))
                    if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                        exe_name = os.path.basename(buf.value).lower()
                        if exe_name in ("python.exe", "pythonw.exe"):
                            _kernel32.TerminateProcess(h, 0)
                            time.sleep(0.25)
                finally:
                    _kernel32.CloseHandle(h)
    except Exception:
        pass


def main() -> int:
    if "--restart" in sys.argv:
        _kill_previous_instance()
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        return 0
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PID_PATH, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pass
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    w = TaskbarSpeedWidget()
    rc = app.exec()
    w._poller.stop()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

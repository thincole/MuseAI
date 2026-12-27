#!/usr/bin/env python3
"""Muse VPS Management Dashboard (muse.aptm.io.vn) — chạy cục bộ trên VPS (127.0.0.1:18660).

Tính năng:
- Thống kê real-time tài khoản Muse đã reg (tổng, hôm nay, hôm qua, theo giờ, theo ngày, tốc độ acc/h).
- Thống kê tài chính ShopMailMMO (số dư live từ API /me, tồn kho live /services, tiền đã tiêu hôm nay/tổng,
  giá trung bình mỗi TK Muse, ước tính số TK reg thêm được với số dư hiện có, nhật ký biến động số dư).
- Theo dõi cổng Video/Ảnh/LLM Noise, phân vai kho TK (video/du_tru/llm), sản lượng video theo ngày.
- Quản trị nhanh: điều chỉnh giới hạn dưỡng TK (tran_24h, moi_tk, ngan_sach, QLTK_VIDEO_MIN),
  bật/tắt Auto-Reg, tạm dừng/bật cổng video, chạy 1 vòng quan-ly-tk, đổi ShopMailMMO API key.
- Bảo mật: HttpOnly + Secure + SameSite=Strict signed session cookie, brute-force rate limit,
  chỉ nghe 127.0.0.1 (Caddy bọc HTTPS bên ngoài), không bao giờ lộ raw key/cookie/password.
"""
from __future__ import annotations

import collections
import csv
import glob
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import fcntl  # type: ignore
except ImportError:
    fcntl = None  # type: ignore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] muse-dash: %(message)s",
)
log = logging.getLogger("muse-dash")

TZ_VN = timezone(timedelta(hours=7))

# Đường dẫn mặc định trên VPS kt18.shop (có thể ghi đè qua biến môi trường để chạy nhiều cụm độc lập)
TENANT_MODE = os.environ.get("MUSE_TENANT_MODE", "primary").strip().lower()
IS_ISOLATED = TENANT_MODE == "isolated"
DASH_TITLE = os.environ.get("MUSE_DASH_TITLE", "Muse VPS Console").strip() or "Muse VPS Console"
DASH_BADGE = os.environ.get("MUSE_DASH_BADGE", "muse.aptm.io.vn · kt18.shop").strip()

HOST = os.environ.get("MUSE_DASH_HOST", "127.0.0.1")
PORT = int(os.environ.get("MUSE_DASH_PORT", "18660"))
PUBLIC_DIR = Path(os.environ.get("MUSE_DASH_PUBLIC", str(Path(__file__).resolve().parent / "public")))
DASH_KEY_FILE = Path(os.environ.get("MUSE_DASH_KEY_FILE", "/etc/shopapi/dash-key"))
SHOPMAIL_KEY_FILE = Path(os.environ.get("MUSE_SHOPMAIL_KEY_FILE", "/etc/shopapi/shopmailmmo.key"))
SHOPMAIL_BASE = os.environ.get("MUSE_SHOPMAIL_BASE", "https://api.shopmailmmo.com/api/v2/public").rstrip("/")
SHOPMAIL_SERVICE = os.environ.get("MUSE_SHOPMAIL_SERVICE", "otp_gmail_museai").strip()

REG_DIR = Path(os.environ.get("MUSE_REG_DIR", "/opt/muse-reg/lane-mxfree"))
MUSE_STATE_DIR = Path(os.environ.get("MUSE_STATE_DIR", "/var/lib/shopapi/muse"))
M2A_ACCOUNTS_FILE = Path(os.environ.get("MUSE_M2A_ACCOUNTS", "/opt/muse2api/app/data/accounts.json"))
QLTK_ENV_FILE = Path(os.environ.get("MUSE_QLTK_ENV", "/etc/shopapi/quan-ly-tk.env"))

VNOISE_PORT = int(os.environ.get("MUSE_VNOISE_PORT", "18652"))
VNOISE_UNIT = os.environ.get("MUSE_VNOISE_UNIT", "shopapi-muse-video-noise").strip()
REG_UNIT = os.environ.get("MUSE_REG_UNIT", "shopapi-muse-reg-mxfree").strip()
RENDER_UNIT = os.environ.get("MUSE_RENDER_UNIT", "shopapi-muse-render").strip()
SYNC_UNIT = os.environ.get("MUSE_SYNC_UNIT", "shopapi-muse-quan-ly-tk.service").strip()
VNOISE_DROPIN = Path(
    os.environ.get(
        "MUSE_VNOISE_DROPIN",
        f"/etc/systemd/system/{VNOISE_UNIT}.service.d/duong-tk.conf",
    )
)
VNOISE_SERVICE_FILE = Path(os.environ.get("MUSE_VNOISE_SERVICE_FILE", f"/etc/systemd/system/{VNOISE_UNIT}.service"))
PROTON_DIR = Path(os.environ.get("MUSE_PROTON_DIR", "/etc/shopapi/proton-kho"))
PROTON_AUTH_FILE = Path(os.environ.get("MUSE_PROTON_AUTH_FILE", "")) if os.environ.get("MUSE_PROTON_AUTH_FILE") else None
LOCKED_DB_ENV_FILE = Path(os.environ.get("VPS_LOCKED_DB_ENV", "")) if os.environ.get("VPS_LOCKED_DB_ENV") else None
LEDGER_FILE = MUSE_STATE_DIR / "dash-balance-history.jsonl"

RENDER_ROOT = Path(os.environ.get("VPS_RENDER_HOME", "/var/lib/shopapi/muse/vps-render"))
VIDEOS_ROOT = Path(os.environ.get("VPS_VIDEOS_DIR", "/var/lib/shopapi/muse/videos"))
RENDER_CFG_FILE = RENDER_ROOT / "config.json"
RENDER_STATUS_FILE = RENDER_ROOT / "status.json"
HUB_IMPORT_CFG_FILE = RENDER_ROOT / "hub_import_config.json"
HUB_IMPORT_STATE_FILE = RENDER_ROOT / "hub_import_state.json"
M2A_ENV_FILE = Path(os.environ.get("MUSE_M2A_ENV", "/opt/muse2api/.env"))
SHA_INDEX_FILE = VIDEOS_ROOT / ".sha256_index.json"

MAX_THREADS_CAP = max(1, min(120, int(os.environ.get("VPS_MAX_THREADS", "120") or 120)))
MAX_FFMPEG_CAP = max(1, min(6, int(os.environ.get("VPS_MAX_FFMPEG", "6") or 6)))
MAX_WAREHOUSE_GB = max(0.0, float(os.environ.get("VPS_MAX_WAREHOUSE_GB", "0") or 0.0))
MAX_REG_LANES = max(1, min(8, int(os.environ.get("MUSE_MAX_REG_LANES", "8") or 8)))
DEFAULT_CLIENT_ID = os.environ.get("VPS_DEFAULT_CLIENT_ID", "VPS-KT18").strip() or "VPS-KT18"

SESSION_COOKIE_NAME = os.environ.get("MUSE_SESSION_COOKIE", "muse2_dash_sess" if IS_ISOLATED else "muse_dash_sess")
SESSION_TTL_S = 7 * 86400
ALLOWED_RESTART_UNITS = (
    {VNOISE_UNIT, REG_UNIT, RENDER_UNIT}
    if IS_ISOLATED
    else {
        "shopapi-muse-video-noise",
        "shopapi-muse-anh-noise",
        "shopapi-muse-llm2",
        "shopapi-muse-reg-mxfree",
        "shopapi-muse-render",
    }
)

_RENDER_CFG_LOCK = threading.Lock()
_HUB_CFG_LOCK = threading.Lock()
_HUB_STATE_LOCK = threading.Lock()
_SHA_LOCK = threading.Lock()

HUB_IMPORT_DEFAULTS: dict[str, Any] = {
    "hub_url": "" if IS_ISOLATED else "https://hub.aptm.io.vn",
    "hub_api_key": "",
    "client_id": DEFAULT_CLIENT_ID,
    "limit": 300,
    "alive_only": True,
    "require_vml": True,
    "enable_video": True,
    "auto_bump_qltk_min": not IS_ISOLATED,
}

_HUB_PULL_STATE: dict[str, Any] = {
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "hub_total": 0,
    "hub_alive": 0,
    "hub_cooldown": 0,
    "candidate_new": 0,
    "imported_hot": 0,
    "imported_cold": 0,
    "skipped_dup": 0,
    "skipped_cookie": 0,
    "failed": 0,
    "total_imported_lifetime": 0,
    "last_error": "",
    "last_summary": "",
    "recent_logs": [],
}
_HUB_LOGS: collections.deque[str] = collections.deque(maxlen=40)

RENDER_CFG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "db_server_url": "https://db.aptm.io.vn",
    "db_api_key": "",
    "client_id": DEFAULT_CLIENT_ID,
    "round_mode": "v2",
    "market": "PH",
    "sort_by": "commission",
    "min_item_id": 1,
    "min_commission": 1.0,
    "min_sold": 0,
    "min_monthly_sold": 0,
    "min_price": 0.0,
    "max_price": None,
    "threads": min(20, MAX_THREADS_CAP),
    "auto_threads": True,
    "ffmpeg_concurrency": min(2, MAX_FFMPEG_CAP),
    "aspect_ratio": "9:16",
    "duration": 8,
    "lang": "ph",
    "review_style": "🎲 Random V2 (Không mặt)",
    "scene_choice": "🎲 Random",
    "outro_variant": "blur_card_pan_rl",
    "output_folder": "",
    "group_by_date": True,
    "min_disk_free_gb": 15.0,
    "claim_batch_size": 30,
}


def _sanitize_output_folder(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    root_prefix = str(VIDEOS_ROOT).replace("\\", "/").rstrip("/")
    if s.startswith(root_prefix + "/"):
        s = s[len(root_prefix) + 1 :]
    elif s == root_prefix:
        s = ""
    parts: list[str] = []
    for seg in s.strip("/").split("/"):
        seg = re.sub(r"[^A-Za-z0-9._\-]+", "_", seg.strip()).strip("._-")
        if seg and seg not in (".", ".."):
            parts.append(seg[:40])
    return "/".join(parts)[:80]

# Cache nhẹ để auto-refresh 15s không tốn CPU/API
_SHOPMAIL_CACHE_LOCK = threading.Lock()
_SHOPMAIL_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_SHOPMAIL_TTL_S = 30.0

_OTPCODESMS_CACHE_LOCK = threading.Lock()
_OTPCODESMS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_OTPCODESMS_TTL_S = 30.0
_OTPCODESMS_VERSION_ACTIONS: dict[str, str] = {
    "v1": "get_mail_services",
    "v2": "get_mail_services_2",
    "v3": "get_mail_services_3",
    "v4": "get_mail_services_4",
    "v5": "get_mail_services_5",
}

_LOGIN_FAIL_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}  # ip -> [ts, ...]
_LEDGER_LOCK = threading.Lock()
_LAST_LEDGER_BAL: int | None = None
_LAST_LEDGER_TS: float = 0.0


def _now_vn() -> datetime:
    return datetime.now(TZ_VN)


def _ensure_dash_key() -> str:
    if DASH_KEY_FILE.is_file():
        k = DASH_KEY_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        if len(k) >= 6:
            return k
    DASH_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    new_k = "md_" + secrets.token_urlsafe(24)
    fd = os.open(str(DASH_KEY_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new_k + "\n")
    log.info("Đã tạo khoá quản trị dashboard mới tại %s", DASH_KEY_FILE)
    return new_k


def _read_dash_key() -> str:
    if DASH_KEY_FILE.is_file():
        k = DASH_KEY_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        if k:
            return k
    return _ensure_dash_key()


def _signing_secret() -> bytes:
    return hashlib.sha256(("muse-dash-session-v1:" + _read_dash_key()).encode("utf-8")).digest()


def _make_session_token() -> str:
    exp = int(time.time()) + SESSION_TTL_S
    nonce = secrets.token_hex(12)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def _verify_session_token(tok: str | None) -> bool:
    if not tok or tok.count(".") != 2:
        return False
    exp_s, nonce, sig = tok.split(".", 2)
    try:
        exp = int(exp_s)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{exp_s}.{nonce}"
    expected = hmac.new(_signing_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected)


def _mask_key(k: str) -> str:
    s = (k or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "***"
    return f"{s[:4]}...{s[-4:]}"


def _read_shopmail_key() -> str:
    if SHOPMAIL_KEY_FILE.is_file():
        return SHOPMAIL_KEY_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    cfg_p = REG_DIR / "config.json"
    if cfg_p.is_file():
        try:
            d = json.loads(cfg_p.read_text(encoding="utf-8"))
            for k in ("shopmailmmo_api_key", "shopmailmmo_key"):
                v = str(d.get(k) or "").strip()
                if v:
                    return v
        except Exception:
            pass
    return ""


def _http_get_json(url: str, timeout: float = 8.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 MuseDash/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        d = json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {}


def _record_balance_ledger(balance: int, email: str = "", reg_total: int | None = None) -> None:
    global _LAST_LEDGER_BAL, _LAST_LEDGER_TS
    now = time.time()
    with _LEDGER_LOCK:
        if _LAST_LEDGER_BAL is None and LEDGER_FILE.is_file():
            try:
                last_line = ""
                with open(LEDGER_FILE, encoding="utf-8", errors="ignore") as f:
                    for ln in f:
                        if ln.strip():
                            last_line = ln
                if last_line:
                    o = json.loads(last_line)
                    _LAST_LEDGER_BAL = int(o.get("balance"))
                    _LAST_LEDGER_TS = float(o.get("ts") or 0)
            except Exception:
                pass
        changed = _LAST_LEDGER_BAL is None or balance != _LAST_LEDGER_BAL
        if not changed and (now - _LAST_LEDGER_TS) < 600:
            return
        entry = {
            "ts": int(now),
            "dt": _now_vn().strftime("%Y-%m-%d %H:%M:%S"),
            "balance": int(balance),
            "delta": (int(balance) - int(_LAST_LEDGER_BAL)) if _LAST_LEDGER_BAL is not None else 0,
            "email": email,
        }
        if reg_total is not None:
            entry["reg_total"] = int(reg_total)
        try:
            LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(LEDGER_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _LAST_LEDGER_BAL = int(balance)
            _LAST_LEDGER_TS = now
        except Exception as exc:
            log.warning("Không ghi được balance ledger: %s", exc)


def _fetch_shopmailmmo_live(force: bool = False, reg_total: int | None = None) -> dict[str, Any]:
    now = time.monotonic()
    with _SHOPMAIL_CACHE_LOCK:
        if not force and _SHOPMAIL_CACHE["data"] is not None and (now - _SHOPMAIL_CACHE["ts"]) < _SHOPMAIL_TTL_S:
            return dict(_SHOPMAIL_CACHE["data"])

    api_key = _read_shopmail_key()
    out: dict[str, Any] = {
        "configured": bool(api_key),
        "api_key_masked": _mask_key(api_key),
        "online": False,
        "email": "",
        "account_id": "",
        "balance": None,
        "service": SHOPMAIL_SERVICE,
        "unit_price": 500,
        "stock": None,
        "error": "",
        "checked_at": _now_vn().strftime("%H:%M:%S"),
    }

    if api_key:
        try:
            q = urllib.parse.urlencode({"api_key": api_key})
            me_body = _http_get_json(f"{SHOPMAIL_BASE}/me?{q}", timeout=8.0)
            if me_body.get("status") == "success" and isinstance(me_body.get("data"), dict):
                d = me_body["data"]
                bal = int(float(d.get("balance") or 0))
                out.update(
                    {
                        "online": True,
                        "email": str(d.get("email") or ""),
                        "account_id": str(d.get("id") or ""),
                        "balance": bal,
                    }
                )
                _record_balance_ledger(bal, out["email"], reg_total=reg_total)
            else:
                out["error"] = str(me_body.get("message") or "ShopMailMMO /me lỗi")
        except Exception as exc:
            out["error"] = f"Lỗi gọi /me: {exc}"
    else:
        out["error"] = "Chưa có khoá API ShopMailMMO"

    try:
        qs = urllib.parse.urlencode({"service": SHOPMAIL_SERVICE})
        st_body = _http_get_json(f"{SHOPMAIL_BASE}/services?{qs}", timeout=8.0)
        if st_body.get("status") == "success" and isinstance(st_body.get("data"), dict):
            sd = st_body["data"]
            price = int(float(sd.get("price") or 500))
            stock = int(float(sd.get("stock") or 0))
            out["unit_price"] = price if price > 0 else 500
            out["stock"] = stock
    except Exception as exc:
        if not out["error"]:
            out["error"] = f"Lỗi kiểm tra kho mail: {exc}"

    with _SHOPMAIL_CACHE_LOCK:
        _SHOPMAIL_CACHE["ts"] = time.monotonic()
        _SHOPMAIL_CACHE["data"] = dict(out)
    return out


def _collect_reg_and_billing(unit_price: int = 500) -> dict[str, Any]:
    now_dt = _now_vn()
    today_str = now_dt.strftime("%Y-%m-%d")
    yest_str = (now_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    one_hour_ago = now_dt - timedelta(hours=1)

    # 1) Parse acc_da_tao.txt: gmail|muse_email|invite|YYYY-MM-DD HH:MM:SS
    reg_by_day: dict[str, int] = collections.Counter()
    reg_gmails_by_day: dict[str, set[str]] = collections.defaultdict(set)
    reg_today_by_hour = [0] * 24
    reg_last_1h = 0
    recent_accounts: list[dict[str, str]] = []
    all_ok_gmails: set[str] = set()
    reg_total = 0

    acc_file = REG_DIR / "acc_da_tao.txt"
    if acc_file.is_file():
        try:
            lines = [ln.strip() for ln in acc_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            reg_total = len(lines)
            for ln in lines:
                parts = ln.split("|")
                gmail = parts[0].strip() if len(parts) > 0 else ""
                muse_mail = parts[1].strip() if len(parts) > 1 else ""
                invite = parts[2].strip() if len(parts) > 2 else ""
                ts_s = parts[3].strip() if len(parts) > 3 else ""
                if gmail:
                    all_ok_gmails.add(gmail.lower())
                day_key = ts_s[:10] if len(ts_s) >= 10 else "unknown"
                reg_by_day[day_key] += 1
                if gmail:
                    reg_gmails_by_day[day_key].add(gmail.lower())
                if day_key == today_str and len(ts_s) >= 13:
                    try:
                        hr = int(ts_s[11:13])
                        if 0 <= hr <= 23:
                            reg_today_by_hour[hr] += 1
                    except ValueError:
                        pass
                if len(ts_s) >= 19:
                    try:
                        dt_item = datetime.strptime(ts_s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_VN)
                        if dt_item >= one_hour_ago:
                            reg_last_1h += 1
                    except ValueError:
                        pass
            for ln in reversed(lines[-40:]):
                parts = ln.split("|")
                recent_accounts.append(
                    {
                        "gmail": parts[0].strip() if len(parts) > 0 else "",
                        "muse": parts[1].strip() if len(parts) > 1 else "",
                        "invite": parts[2].strip() if len(parts) > 2 else "",
                        "time": parts[3].strip() if len(parts) > 3 else "",
                    }
                )
        except Exception as exc:
            log.warning("Lỗi đọc acc_da_tao.txt: %s", exc)

    # 2) Parse gmail_shopmailmmo.txt + shopmailmmo_expired.txt (dedup by ORDER_ID)
    orders: dict[str, dict[str, Any]] = {}
    active_pool_count = 0
    expired_count = 0

    def _parse_order_file(path: Path, is_expired: bool) -> int:
        cnt = 0
        if not path.is_file():
            return 0
        for raw_ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            main_part, _, comment = ln.partition("#")
            parts = [p.strip() for p in main_part.strip().split("|")]
            if len(parts) < 5:
                continue
            cnt += 1
            email = parts[0].lower()
            provider = parts[1].lower()
            order_id = parts[2]
            service = parts[3]
            try:
                created_ts = int(float(parts[4]))
            except ValueError:
                created_ts = 0
            day_key = (
                datetime.fromtimestamp(created_ts, tz=TZ_VN).strftime("%Y-%m-%d")
                if created_ts > 1_000_000_000
                else "unknown"
            )
            low_c = comment.lower()
            is_refunded = is_expired and ("maildisabled" in low_c or "ordertimout" in low_c or "ordertimeout" in low_c)
            existing = orders.get(order_id)
            if existing is None:
                orders[order_id] = {
                    "order_id": order_id,
                    "email": email,
                    "provider": provider,
                    "service": service,
                    "created_ts": created_ts,
                    "day": day_key,
                    "expired": is_expired,
                    "refunded": is_refunded,
                    "reason": comment.strip()[:120],
                }
            else:
                if is_expired:
                    existing["expired"] = True
                    existing["refunded"] = existing["refunded"] or is_refunded
                    if comment.strip():
                        existing["reason"] = comment.strip()[:120]
        return cnt

    active_pool_count = _parse_order_file(REG_DIR / "gmail_shopmailmmo.txt", False)
    expired_count = _parse_order_file(REG_DIR / "shopmailmmo_expired.txt", True)

    # Cũng đếm đơn thuê Gmail từ otpcodesms.com (gmail_otpcodesms.txt + otpcodesms_expired.txt)
    ocs_orders: dict[str, dict[str, Any]] = {}

    def _parse_ocs_file(path: Path, is_expired: bool) -> int:
        cnt = 0
        if not path.is_file():
            return 0
        for raw_ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            main_part, _, comment = ln.partition("#")
            parts = [p.strip() for p in main_part.strip().split("|")]
            if len(parts) < 3 or parts[1].lower() != "otpcodesms":
                continue
            cnt += 1
            order_id = "ocs:" + parts[2]
            try:
                created_ts = int(float(parts[5])) if len(parts) >= 6 and parts[5] else 0
            except ValueError:
                created_ts = 0
            try:
                price_v = int(float(parts[6])) if len(parts) >= 7 and parts[6] else 0
            except ValueError:
                price_v = 0
            day_key = (
                datetime.fromtimestamp(created_ts, tz=TZ_VN).strftime("%Y-%m-%d")
                if created_ts > 1_000_000_000
                else "unknown"
            )
            low_c = comment.lower()
            is_refunded = is_expired and ("refund" in low_c or "hoàn" in low_c or "cancel" in low_c)
            ex = ocs_orders.get(order_id)
            if ex is None:
                ocs_orders[order_id] = {
                    "day": day_key,
                    "expired": is_expired,
                    "refunded": is_refunded,
                    "price": price_v,
                }
            else:
                if is_expired:
                    ex["expired"] = True
                    ex["refunded"] = ex["refunded"] or is_refunded
                if price_v > 0 and not ex.get("price"):
                    ex["price"] = price_v
        return cnt

    _parse_ocs_file(REG_DIR / "gmail_otpcodesms.txt", False)
    _parse_ocs_file(REG_DIR / "otpcodesms_expired.txt", True)

    mails_by_day: dict[str, int] = collections.Counter()
    refunds_by_day: dict[str, int] = collections.Counter()
    for o in orders.values():
        d = o["day"]
        mails_by_day[d] += 1
        if o["refunded"]:
            refunds_by_day[d] += 1
    for o in ocs_orders.values():
        d = o["day"]
        mails_by_day[d] += 1
        if o["refunded"]:
            refunds_by_day[d] += 1

    mails_total = len(orders) + len(ocs_orders)
    mails_today = mails_by_day.get(today_str, 0)
    mails_yest = mails_by_day.get(yest_str, 0)
    refunds_total = sum(refunds_by_day.values())
    refunds_today = refunds_by_day.get(today_str, 0)

    # 3) Đối chiếu thêm từ log mxf*.log để lấy số dư đầu tiên / gần nhất từng thấy trong log
    first_log_bal = None
    last_log_bal = None
    recent_logs: list[str] = []
    try:
        log_files = sorted(
            glob.glob(str(REG_DIR / "logs" / "mxf*.log"))
            + glob.glob(str(REG_DIR / "logs" / "m2f*.log"))
            + glob.glob(str(REG_DIR / "logs" / "mgr-m2f*.log"))
        )
        bal_re = re.compile(r"còn dư\s*([\d,]+)\s*đ", re.I)
        for lf in log_files:
            with open(lf, encoding="utf-8", errors="replace") as f:
                lines_l = f.readlines()
            for ln in lines_l:
                if "còn dư" in ln:
                    m = bal_re.search(ln)
                    if m:
                        val = int(m.group(1).replace(",", ""))
                        if first_log_bal is None:
                            first_log_bal = val + unit_price
                        last_log_bal = val
            lname = os.path.basename(lf).replace(".log", "")
            for ln in lines_l[-60:]:
                s = ln.strip()
                if any(k in s for k in ("Đã thuê", "CANH KHO", "Thành công", "OK-", "VẮT KIỆT", "thức dậy", "Lỗi", "OtpCodeSms", "otpcodesms", "tunnel", "Proton", "Chưa cài", "exit=")):
                    recent_logs.append(f"[{lname}] {s[:200]}")
        recent_logs = recent_logs[-35:]
    except Exception as exc:
        log.warning("Lỗi đọc mxf logs: %s", exc)

    # 4) Parse ket_qua.csv cho tỷ lệ thành công & top nguyên nhân lỗi
    attempts_total = 0
    ok_total_csv = 0
    fail_total_csv = 0
    fail_reasons: collections.Counter[str] = collections.Counter()
    csv_path = REG_DIR / "ket_qua.csv"
    if csv_path.is_file():
        try:
            with open(csv_path, encoding="utf-8", errors="replace") as f:
                rdr = csv.reader(f)
                next(rdr, None)
                for row in rdr:
                    if not row:
                        continue
                    attempts_total += 1
                    tg = (row[5] if len(row) > 5 else "").strip()
                    st = (row[3] if len(row) > 3 else "").strip()
                    if tg.startswith("OK-"):
                        ok_total_csv += 1
                    else:
                        fail_total_csv += 1
                        low = st.lower()
                        if "captcha" in low:
                            fail_reasons["Captcha Meta (đổi IP/proxy)"] += 1
                        elif "160s" in low or "otp" in low:
                            fail_reasons["Hết 160s chưa về OTP ShopMailMMO"] += 1
                        elif "maildisabled" in low or "hết hạn/hủy" in low:
                            fail_reasons["Đơn mail ShopMailMMO hết hạn/hủy"] += 1
                        elif "checkpoint" in low or "login_flow" in low:
                            fail_reasons["Gmail dính checkpoint cũ"] += 1
                        elif "timed_out" in low or "timeout" in low or "dnserror" in low or "mạng" in low:
                            fail_reasons["Lỗi mạng / DNS / Timeout"] += 1
                        else:
                            fail_reasons[re.sub(r"\S+@\S+", "<mail>", st)[:55] or "Lỗi khác"] += 1
        except Exception as exc:
            log.warning("Lỗi đọc ket_qua.csv: %s", exc)

    # 5) Số video tạo theo ngày từ /var/lib/shopapi/muse/video-noise-so.json
    videos_by_day: dict[str, int] = collections.Counter()
    vso_path = MUSE_STATE_DIR / "video-noise-so.json"
    if vso_path.is_file():
        try:
            vso = json.loads(vso_path.read_text(encoding="utf-8"))
            ok_map = vso.get("ok") if isinstance(vso, dict) else {}
            if isinstance(ok_map, dict):
                for ts_list in ok_map.values():
                    if not isinstance(ts_list, list):
                        continue
                    for ts in ts_list:
                        try:
                            d = datetime.fromtimestamp(float(ts), tz=TZ_VN).strftime("%Y-%m-%d")
                            videos_by_day[d] += 1
                        except Exception:
                            pass
        except Exception as exc:
            log.warning("Lỗi đọc video-noise-so.json: %s", exc)

    # 6) Bảng tổng hợp theo từng ngày (mới nhất trước)
    all_days = sorted(
        {d for d in (set(reg_by_day) | set(mails_by_day) | set(videos_by_day)) if d != "unknown"},
        reverse=True,
    )
    daily_rows = []
    for d in all_days[:30]:
        r_cnt = reg_by_day.get(d, 0)
        m_cnt = mails_by_day.get(d, 0)
        rf_cnt = refunds_by_day.get(d, 0)
        gross = m_cnt * unit_price
        refund_vnd = rf_cnt * unit_price
        net = max(0, gross - refund_vnd)
        daily_rows.append(
            {
                "date": d,
                "reg_ok": r_cnt,
                "gmails_rented": m_cnt,
                "gmails_produced": len(reg_gmails_by_day.get(d, set())),
                "refund_orders": rf_cnt,
                "spend_gross_vnd": gross,
                "spend_net_vnd": net,
                "cost_per_acc_vnd": round(net / r_cnt) if r_cnt > 0 else 0,
                "acc_per_gmail": round(r_cnt / m_cnt, 2) if m_cnt > 0 else 0.0,
                "videos_ok": videos_by_day.get(d, 0),
            }
        )

    reg_today = reg_by_day.get(today_str, 0)
    reg_yest = reg_by_day.get(yest_str, 0)
    spend_gross_total = mails_total * unit_price
    spend_net_total = max(0, (mails_total - refunds_total) * unit_price)
    spend_gross_today = mails_today * unit_price
    spend_net_today = max(0, (mails_today - refunds_today) * unit_price)
    spend_net_yest = max(0, (mails_yest - refunds_by_day.get(yest_str, 0)) * unit_price)

    return {
        "today": today_str,
        "yesterday": yest_str,
        "reg_total": reg_total,
        "reg_today": reg_today,
        "reg_yesterday": reg_yest,
        "reg_last_1h": reg_last_1h,
        "reg_today_by_hour": reg_today_by_hour,
        "mails_rented_total": mails_total,
        "mails_rented_today": mails_today,
        "mails_rented_yesterday": mails_yest,
        "mails_active_pool": active_pool_count,
        "mails_expired": expired_count,
        "gmails_with_acc_total": len(all_ok_gmails),
        "refund_orders_total": refunds_total,
        "refund_orders_today": refunds_today,
        "spend_gross_total_vnd": spend_gross_total,
        "spend_net_total_vnd": spend_net_total,
        "spend_gross_today_vnd": spend_gross_today,
        "spend_net_today_vnd": spend_net_today,
        "spend_net_yesterday_vnd": spend_net_yest,
        "cost_per_acc_total_vnd": round(spend_net_total / reg_total) if reg_total > 0 else 0,
        "cost_per_acc_today_vnd": round(spend_net_today / reg_today) if reg_today > 0 else 0,
        "acc_per_gmail_total": round(reg_total / mails_total, 2) if mails_total > 0 else 0.0,
        "attempts_total": attempts_total,
        "ok_total_csv": ok_total_csv,
        "fail_total_csv": fail_total_csv,
        "success_rate_pct": round((ok_total_csv / attempts_total) * 100.0, 1) if attempts_total > 0 else 0.0,
        "top_fail_reasons": [{"reason": k, "count": v} for k, v in fail_reasons.most_common(6)],
        "videos_today": videos_by_day.get(today_str, 0),
        "videos_yesterday": videos_by_day.get(yest_str, 0),
        "videos_total_tracked": sum(videos_by_day.values()),
        "first_log_balance": first_log_bal,
        "last_log_balance": last_log_bal,
        "daily": daily_rows,
        "recent_accounts": recent_accounts,
        "recent_logs": recent_logs,
    }


def _local_healthz(port: int, path: str = "/healthz") -> dict[str, Any]:
    try:
        return _http_get_json(f"http://127.0.0.1:{port}{path}", timeout=2.5)
    except Exception as exc:
        return {"status": "offline", "error": str(exc)[:100]}


def _run_cmd(args: list[str], timeout: float = 5.0) -> str:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "").strip()
    except Exception:
        return ""


def _read_env_kv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("Environment="):
            s = s[len("Environment=") :].strip().strip('"').strip("'")
        if "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _read_locked_db_env() -> dict[str, str]:
    if not LOCKED_DB_ENV_FILE or not LOCKED_DB_ENV_FILE.is_file():
        return {}
    return _read_env_kv(LOCKED_DB_ENV_FILE)


def _read_proton_auth_info() -> tuple[bool, str]:
    if not PROTON_AUTH_FILE or not PROTON_AUTH_FILE.is_file():
        return False, ""
    lines = [ln.strip() for ln in PROTON_AUTH_FILE.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
    if len(lines) < 2:
        return False, ""
    return True, _mask_key(lines[0])


def _read_reg_lanes() -> int:
    p = REG_DIR / "so-lan"
    if p.is_file():
        try:
            val = int(re.sub(r"[^0-9]", "", p.read_text(encoding="utf-8", errors="ignore")) or "2")
            return max(1, min(MAX_REG_LANES, val))
        except ValueError:
            pass
    return min(2, MAX_REG_LANES)


def _collect_vps_and_gateways() -> dict[str, Any]:
    # Gateways
    video_h = _local_healthz(VNOISE_PORT, "/healthz")
    video_hm = _local_healthz(VNOISE_PORT, "/healthz/han-muc")
    img_h = {"status": "hidden"} if IS_ISOLATED else _local_healthz(18650, "/healthz")
    llm_h = {"status": "hidden"} if IS_ISOLATED else _local_healthz(18641, "/healthz")

    # Warehouse
    m2a_total = 0
    m2a_enabled = 0
    if M2A_ACCOUNTS_FILE.is_file():
        try:
            raw = json.loads(M2A_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            ds = raw.get("accounts", raw) if isinstance(raw, dict) else raw
            ds = list(ds.values()) if isinstance(ds, dict) else ds
            if isinstance(ds, list):
                m2a_total = len(ds)
                m2a_enabled = sum(1 for x in ds if isinstance(x, dict) and x.get("enabled", True))
        except Exception:
            pass

    roles: dict[str, int] = {}
    tn_path = MUSE_STATE_DIR / "tai-nguyen.json"
    if tn_path.is_file():
        try:
            tn = json.loads(tn_path.read_text(encoding="utf-8"))
            c = collections.Counter((v or {}).get("vai") or "khac" for v in (tn.get("tk") or {}).values())
            roles = dict(c)
        except Exception:
            pass

    target_kho = None
    if not IS_ISOLATED:
        nc_path = MUSE_STATE_DIR / "nhu-cau-tk.json"
        if nc_path.is_file():
            try:
                target_kho = json.loads(nc_path.read_text(encoding="utf-8")).get("muc_san_xuat")
            except Exception:
                pass

    # System resources
    loadavg = ""
    try:
        loadavg = " ".join(Path("/proc/loadavg").read_text().split()[:3])
    except Exception:
        pass
    cpu_cores = os.cpu_count() or 1
    mem_total_gb = 0.0
    mem_avail_gb = 0.0
    try:
        mi = {}
        for ln in Path("/proc/meminfo").read_text().splitlines():
            if ":" in ln:
                k, v = ln.split(":", 1)
                mi[k.strip()] = int(v.strip().split()[0])
        mem_total_gb = round(mi.get("MemTotal", 0) / 1048576.0, 2)
        mem_avail_gb = round(mi.get("MemAvailable", 0) / 1048576.0, 2)
    except Exception:
        pass
    disk_total_gb = 0.0
    disk_free_gb = 0.0
    try:
        du = shutil.disk_usage("/")
        disk_total_gb = round(du.total / (1024**3), 1)
        disk_free_gb = round(du.free / (1024**3), 1)
    except Exception:
        pass
    uptime_s = 0
    try:
        uptime_s = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        pass

    # Services (cách ly hoàn toàn giữa luồng chính & luồng riêng)
    services: list[dict[str, Any]] = []
    if IS_ISOLATED:
        sync_timer = SYNC_UNIT[:-8] + ".timer" if SYNC_UNIT.endswith(".service") else SYNC_UNIT
        units = [
            (VNOISE_UNIT, f"Cổng Video Noise Riêng (:{VNOISE_PORT})"),
            (REG_UNIT, "Auto-Reg Muse Riêng (ProtonVPN)"),
            (RENDER_UNIT, "Render Video 12s 24/7 Riêng"),
            (sync_timer, "Đồng bộ TK Reg -> Kho Video (timer)"),
        ]
    else:
        services.append(
            {
                "unit": "muse2api (docker)",
                "label": "Kho TK Muse2API (Docker)",
                "status": _run_cmd(["docker", "inspect", "-f", "{{.State.Status}}", "muse2api"]) or "unknown",
                "restartable": False,
            }
        )
        units = [
            ("shopapi-muse-video-noise", "Cổng Video Noise (:18652)"),
            ("shopapi-muse-anh-noise", "Cổng Ảnh Noise (:18650)"),
            ("shopapi-muse-llm2", "Cổng Chữ LLM (:18641)"),
            ("shopapi-muse-reg-mxfree", "Auto-Reg Muse (mxfree)"),
            ("shopapi-muse-render", "Render Video 12s 24/7"),
            ("shopapi-muse-quan-ly-tk.timer", "Quản lý TK (timer)"),
            ("shopapi-muse-tu-relogin.timer", "Tự Relogin (timer)"),
            ("caddy", "Caddy HTTPS Proxy"),
            ("postfix", "Postfix Mail OTP"),
        ]
    for u, label in units:
        st = _run_cmd(["systemctl", "is-active", u]) or "inactive"
        services.append(
            {
                "unit": u,
                "label": label,
                "status": st,
                "restartable": u in ALLOWED_RESTART_UNITS,
            }
        )

    # ProtonVPN
    proton_ok, proton_user_masked = _read_proton_auth_info()
    reg_lanes = _read_reg_lanes()
    if IS_ISOLATED:
        proton_accounts = 1 if proton_ok else 0
        proton_free = f"{reg_lanes} làn tối đa" if proton_ok else "chưa cài"
    else:
        proton_accounts = len(list(PROTON_DIR.glob("*.auth"))) if PROTON_DIR.is_dir() else 0
        proton_free = _run_cmd(["proton-kho", "con"]) or "?"

    # Current video & QLTK config
    base_v = _read_env_kv(VNOISE_SERVICE_FILE)
    over_v = _read_env_kv(VNOISE_DROPIN)
    merged_v = {**base_v, **over_v}
    qltk_env = {} if IS_ISOLATED else _read_env_kv(QLTK_ENV_FILE)

    return {
        "gateways": {
            "video": video_h,
            "video_han_muc": video_hm,
            "image": img_h,
            "llm": llm_h,
        },
        "warehouse": {
            "muse2api_total": m2a_total,
            "muse2api_enabled": m2a_enabled,
            "roles": roles,
            "target_kho": target_kho,
        },
        "system": {
            "hostname": os.uname().nodename if hasattr(os, "uname") else "vps",
            "server_time": _now_vn().strftime("%Y-%m-%d %H:%M:%S +07"),
            "loadavg": loadavg,
            "cpu_cores": cpu_cores,
            "ram_total_gb": mem_total_gb,
            "ram_avail_gb": mem_avail_gb,
            "ram_used_pct": round(((mem_total_gb - mem_avail_gb) / mem_total_gb) * 100.0, 1) if mem_total_gb > 0 else 0.0,
            "disk_total_gb": disk_total_gb,
            "disk_free_gb": disk_free_gb,
            "uptime_hours": round(uptime_s / 3600.0, 1),
            "proton_accounts": proton_accounts,
            "proton_free_slots": proton_free,
        },
        "controls": {
            "reg_paused": (REG_DIR / "logs" / "STOP-MXFREE").exists() or (_run_cmd(["systemctl", "is-active", REG_UNIT]) != "active" and IS_ISOLATED),
            "video_paused": (MUSE_STATE_DIR / "TAT_VIDEO_NOISE").exists(),
            "tran_24h": int(merged_v.get("VIDEO_NOISE_TRAN_24H", "2") or 2),
            "moi_tk": int(merged_v.get("VIDEO_NOISE_MOI_TK", "1") or 1),
            "ngan_sach": int(merged_v.get("VIDEO_NOISE_NGAN_SACH", "14") or 14),
            "qltk_video_min": int(qltk_env.get("QLTK_VIDEO_MIN", "90") or 90),
            "qltk_chuyen_moi_vong": int(qltk_env.get("QLTK_CHUYEN_MOI_VONG", "20") or 20),
            "qltk_chuyen_moi_gio": int(qltk_env.get("QLTK_CHUYEN_MOI_GIO", "160") or 160),
            "proton_configured": proton_ok,
            "proton_user_masked": proton_user_masked,
            "reg_lanes": reg_lanes,
        },
        "services": services,
    }


def _load_render_cfg(mask_secret: bool = False) -> dict[str, Any]:
    with _RENDER_CFG_LOCK:
        cfg = dict(RENDER_CFG_DEFAULTS)
        if RENDER_CFG_FILE.is_file():
            try:
                saved = json.loads(RENDER_CFG_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    cfg.update(saved)
            except Exception:
                pass
    locked = _read_locked_db_env()
    if locked:
        if locked.get("DB_SERVER_URL"):
            cfg["db_server_url"] = locked["DB_SERVER_URL"].rstrip("/")
        if locked.get("DB_API_KEY"):
            cfg["db_api_key"] = locked["DB_API_KEY"]
        if locked.get("CLIENT_ID"):
            cfg["client_id"] = locked["CLIENT_ID"]
    cfg["threads"] = max(1, min(MAX_THREADS_CAP, int(cfg.get("threads") or 20)))
    cfg["ffmpeg_concurrency"] = max(1, min(MAX_FFMPEG_CAP, int(cfg.get("ffmpeg_concurrency") or 2)))
    if mask_secret:
        out = dict(cfg)
        raw_k = str(out.pop("db_api_key", "") or "")
        out["db_api_key_set"] = bool(raw_k)
        out["db_api_key_masked"] = "đã khóa hệ thống" if locked else _mask_key(raw_k)
        out["db_locked"] = bool(locked)
        if locked:
            out["db_server_url"] = "(Dùng chung DB hệ thống)"
        return out
    return cfg


def _save_render_cfg(patch: dict[str, Any]) -> dict[str, Any]:
    locked = _read_locked_db_env()
    with _RENDER_CFG_LOCK:
        cfg = dict(RENDER_CFG_DEFAULTS)
        if RENDER_CFG_FILE.is_file():
            try:
                saved = json.loads(RENDER_CFG_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    cfg.update(saved)
            except Exception:
                pass
        if "enabled" in patch and patch["enabled"] is not None:
            cfg["enabled"] = bool(patch["enabled"])
        if not locked:
            if "db_server_url" in patch and str(patch["db_server_url"] or "").strip():
                cfg["db_server_url"] = str(patch["db_server_url"]).strip().rstrip("/")
            if "db_api_key" in patch and patch["db_api_key"] is not None:
                nk = str(patch["db_api_key"]).strip()
                if nk and "..." not in nk and nk != "***":
                    cfg["db_api_key"] = nk
            if "client_id" in patch and str(patch["client_id"] or "").strip():
                cfg["client_id"] = str(patch["client_id"]).strip()[:48]
        else:
            # Không bao giờ lưu raw DB key / URL hệ thống vào tệp config của tenant
            cfg["db_server_url"] = ""
            cfg["db_api_key"] = ""
            cfg["client_id"] = locked.get("CLIENT_ID") or DEFAULT_CLIENT_ID
        if "round_mode" in patch:
            rm = str(patch["round_mode"] or "v2").strip().lower()
            if rm in ("v1", "v2", "auto"):
                cfg["round_mode"] = rm
        if "market" in patch and str(patch["market"] or "").strip():
            cfg["market"] = str(patch["market"]).strip().upper()[:8]
        if "sort_by" in patch:
            sb = str(patch["sort_by"] or "commission").strip().lower()
            cfg["sort_by"] = "commission" if ("comm" in sb or "hoa" in sb) else "sold"
        for k_int, lo, hi in (
            ("min_item_id", 0, 999_999_999_999),
            ("min_sold", 0, 10_000_000),
            ("min_monthly_sold", 0, 10_000_000),
            ("threads", 1, MAX_THREADS_CAP),
            ("ffmpeg_concurrency", 1, MAX_FFMPEG_CAP),
            ("claim_batch_size", 4, 200),
            ("duration", 5, 15),
        ):
            if k_int in patch and patch[k_int] is not None and str(patch[k_int]).strip() != "":
                try:
                    cfg[k_int] = max(lo, min(hi, int(float(patch[k_int]))))
                except (TypeError, ValueError):
                    pass
        for k_flt, lo, hi in (
            ("min_commission", 0.0, 100000.0),
            ("min_price", 0.0, 1e9),
            ("min_disk_free_gb", 3.0, 500.0),
        ):
            if k_flt in patch and patch[k_flt] is not None and str(patch[k_flt]).strip() != "":
                try:
                    cfg[k_flt] = max(lo, min(hi, float(patch[k_flt])))
                except (TypeError, ValueError):
                    pass
        if "max_price" in patch:
            raw_mp = patch["max_price"]
            if raw_mp is None or str(raw_mp).strip() == "":
                cfg["max_price"] = None
            else:
                try:
                    v_mp = float(raw_mp)
                    cfg["max_price"] = v_mp if v_mp > 0 else None
                except (TypeError, ValueError):
                    pass
        if "auto_threads" in patch and patch["auto_threads"] is not None:
            cfg["auto_threads"] = bool(patch["auto_threads"])
        if "lang" in patch and str(patch["lang"] or "").strip():
            cfg["lang"] = str(patch["lang"]).strip().lower()[:8]
        if "review_style" in patch and str(patch["review_style"] or "").strip():
            cfg["review_style"] = str(patch["review_style"]).strip()[:80]
        if "scene_choice" in patch and str(patch["scene_choice"] or "").strip():
            cfg["scene_choice"] = str(patch["scene_choice"]).strip()[:80]
        if "outro_variant" in patch and str(patch["outro_variant"] or "").strip():
            ov = str(patch["outro_variant"]).strip().lower()
            if ov in ("blur_card_pan_rl", "blur_card_pan_lr", "blur_card_zoom_out", "diag_zoom_out", "v2_auto", "v1"):
                cfg["outro_variant"] = ov
        if "aspect_ratio" in patch and str(patch["aspect_ratio"] or "").strip() in ("9:16", "16:9"):
            cfg["aspect_ratio"] = str(patch["aspect_ratio"]).strip()
        if "output_folder" in patch and patch["output_folder"] is not None:
            cfg["output_folder"] = _sanitize_output_folder(str(patch["output_folder"]))
        if "group_by_date" in patch and patch["group_by_date"] is not None:
            cfg["group_by_date"] = bool(patch["group_by_date"])

        RENDER_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(RENDER_CFG_FILE) + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, RENDER_CFG_FILE)
    return _load_render_cfg(mask_secret=True)


def _sha256_file_fast(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _load_sha_index() -> dict[str, Any]:
    if SHA_INDEX_FILE.is_file():
        try:
            d = json.loads(SHA_INDEX_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_sha_index(idx: dict[str, Any]) -> None:
    try:
        VIDEOS_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(SHA_INDEX_FILE) + ".tmp")
        tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, SHA_INDEX_FILE)
    except Exception:
        pass


def _scan_video_warehouse(include_sha: bool = False) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    by_folder: dict[str, dict[str, Any]] = {}
    total_bytes = 0
    if not VIDEOS_ROOT.is_dir():
        return {
            "videos_root": str(VIDEOS_ROOT),
            "file_count": 0,
            "total_bytes": 0,
            "total_mb": 0.0,
            "total_gb": 0.0,
            "by_folder": [],
            "files": [],
        }

    sha_idx = _load_sha_index()
    sha_dirty = False
    root_res = VIDEOS_ROOT.resolve()

    for dirpath, _dirnames, filenames in os.walk(root_res):
        for fn in filenames:
            if not fn.lower().endswith(".mp4"):
                continue
            fp = Path(dirpath) / fn
            try:
                st = fp.stat()
            except OSError:
                continue
            rel = fp.relative_to(root_res).as_posix()
            parts = rel.split("/")
            folder = "/".join(parts[:-1]) if len(parts) > 1 else ""
            dir_parts = parts[:-1]
            if dir_parts and re.match(r"^\d{2}-\d{2}-\d{4}$", dir_parts[-1]):
                date_dir = dir_parts[-1]
                group_dir = "/".join(dir_parts[:-1])
            else:
                date_dir = ""
                group_dir = "/".join(dir_parts)
            top_grp = group_dir.split("/")[0] if group_dir else "PH_V2"
            meta = sha_idx.get(rel) if isinstance(sha_idx.get(rel), dict) else None
            m_rnd = re.match(r"^([A-Z0-9]+)_V(\d+)$", top_grp, re.I)
            market = (
                str(meta.get("market")).upper()
                if (meta and meta.get("market"))
                else (m_rnd.group(1).upper() if m_rnd else (top_grp[:8].upper() or "PH"))
            )
            v_round = (
                int(meta.get("video_round"))
                if (meta and meta.get("video_round"))
                else (int(m_rnd.group(2)) if m_rnd else 2)
            )

            total_bytes += st.st_size
            fb = by_folder.setdefault(
                folder or ".",
                {
                    "folder": folder or ".",
                    "group_dir": group_dir or top_grp,
                    "market": market,
                    "video_round": v_round,
                    "date_dir": date_dir,
                    "count": 0,
                    "bytes": 0,
                },
            )
            fb["count"] += 1
            fb["bytes"] += st.st_size

            if include_sha:
                if meta and int(meta.get("size") or 0) == st.st_size and meta.get("sha256"):
                    sha = str(meta["sha256"])
                else:
                    sha = _sha256_file_fast(fp)
                    sha_idx[rel] = {
                        "size": st.st_size,
                        "sha256": sha,
                        "created_at": int(st.st_mtime),
                        "group_dir": group_dir or top_grp,
                        "date_dir": date_dir,
                        "market": market,
                        "video_round": v_round,
                    }
                    sha_dirty = True
                files.append(
                    {
                        "path": rel,
                        "folder": folder,
                        "group_dir": group_dir or top_grp,
                        "market": market,
                        "video_round": v_round,
                        "date_dir": date_dir,
                        "filename": fn,
                        "size": st.st_size,
                        "sha256": sha,
                        "mtime": int(st.st_mtime),
                    }
                )

    if include_sha and sha_dirty:
        with _SHA_LOCK:
            _save_sha_index(sha_idx)

    folders_sorted = sorted(by_folder.values(), key=lambda x: x["folder"], reverse=True)
    for fb in folders_sorted:
        fb["mb"] = round(fb["bytes"] / (1024 * 1024), 1)
    files.sort(key=lambda x: x["mtime"])
    return {
        "videos_root": str(VIDEOS_ROOT),
        "file_count": sum(f["count"] for f in folders_sorted),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 1),
        "total_gb": round(total_bytes / (1024**3), 2),
        "by_folder": folders_sorted,
        "files": files if include_sha else [],
    }


def _collect_render_overview() -> dict[str, Any]:
    cfg = _load_render_cfg(mask_secret=True)
    st: dict[str, Any] = {
        "state": "stopped",
        "enabled": bool(cfg.get("enabled")),
        "active_workers": 0,
        "in_flight_muse": 0,
        "in_flight_ffmpeg": 0,
        "queue_size": 0,
        "completed_session": 0,
        "completed_today": 0,
        "completed_total": 0,
        "failed_session": 0,
        "requeued_session": 0,
        "vpm": 0.0,
        "last_error": "",
        "recent_logs": [],
    }
    if RENDER_STATUS_FILE.is_file():
        try:
            saved = json.loads(RENDER_STATUS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                st.update(saved)
        except Exception:
            pass
    svc_st = _run_cmd(["systemctl", "is-active", RENDER_UNIT]) or "inactive"
    st["service_status"] = svc_st
    if svc_st != "active":
        st["state"] = "service_stopped"
    if st.get("disk_free_gb") is None:
        try:
            du_target = VIDEOS_ROOT if VIDEOS_ROOT.exists() else Path("/")
            st["disk_free_gb"] = round(shutil.disk_usage(du_target).free / (1024**3), 1)
        except Exception:
            st["disk_free_gb"] = None
    storage = _scan_video_warehouse(include_sha=False)
    return {
        "config": cfg,
        "status": st,
        "storage": storage,
    }


def _safe_video_path(rel_path: str) -> Path | None:
    raw = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not raw or ".." in raw.split("/") or not raw.lower().endswith(".mp4"):
        return None
    root_res = VIDEOS_ROOT.resolve()
    cand = (root_res / raw).resolve()
    try:
        cand.relative_to(root_res)
    except ValueError:
        return None
    return cand


def _act_render_release_stuck() -> dict[str, Any]:
    cfg = _load_render_cfg(mask_secret=False)
    base = str(cfg.get("db_server_url") or "https://db.aptm.io.vn").rstrip("/")
    api_key = str(cfg.get("db_api_key") or "").strip()
    cid = str(cfg.get("client_id") or "VPS-KT18").strip() or "VPS-KT18"
    if not api_key:
        return {"ok": False, "error": "Chưa cấu hình DB API Key"}
    hdrs = {
        "Content-Type": "application/json",
        "X-API-Key": api_key,
        "Authorization": f"Bearer {api_key}",
    }
    rel_v1 = 0
    rel_v2 = 0
    for url, body, key_out in (
        (f"{base}/api/thinaptm/release-jobs", {"clientId": cid}, "released"),
        (f"{base}/api/thinaptm/v2/release", {"client_id": cid}, "released_v2"),
    ):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                d = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                if key_out == "released":
                    rel_v1 = int(d.get("released") or 0)
                else:
                    rel_v2 = int(d.get("released_v2") or 0)
        except Exception as exc:
            log.warning("Release stuck %s error: %s", url, exc)
    return {
        "ok": True,
        "released_v1": rel_v1,
        "released_v2": rel_v2,
        "message": f"Đã nhả SP kẹt của {cid} về DB (V1: {rel_v1}, V2: {rel_v2})",
    }


def _act_render_ack_delete(items: list[dict[str, Any]]) -> dict[str, Any]:
    deleted: list[str] = []
    skipped: list[dict[str, str]] = []
    sha_idx = _load_sha_index()
    idx_dirty = False
    root_res = VIDEOS_ROOT.resolve()

    for it in (items or [])[:500]:
        if not isinstance(it, dict):
            continue
        rel = str(it.get("path") or "").strip().replace("\\", "/").lstrip("/")
        exp_size = int(it.get("size") or 0)
        exp_sha = str(it.get("sha256") or "").strip().lower()
        p = _safe_video_path(rel)
        if not p or not p.is_file():
            skipped.append({"path": rel, "reason": "not_found"})
            if rel in sha_idx:
                sha_idx.pop(rel, None)
                idx_dirty = True
            continue
        actual_size = p.stat().st_size
        if exp_size <= 0 or actual_size != exp_size:
            skipped.append({"path": rel, "reason": f"size_mismatch({actual_size}!={exp_size})"})
            continue
        meta = sha_idx.get(rel) if isinstance(sha_idx.get(rel), dict) else None
        actual_sha = (
            str(meta["sha256"]).lower()
            if (meta and int(meta.get("size") or 0) == actual_size and meta.get("sha256"))
            else _sha256_file_fast(p)
        )
        if not exp_sha or not hmac.compare_digest(actual_sha, exp_sha):
            skipped.append({"path": rel, "reason": "sha256_mismatch"})
            continue
        try:
            p.unlink()
            deleted.append(rel)
            sha_idx.pop(rel, None)
            idx_dirty = True
            # Dọn thư mục ngày rỗng
            parent = p.parent
            while parent != root_res and str(parent).startswith(str(root_res)):
                try:
                    parent.rmdir()
                    parent = parent.parent
                except OSError:
                    break
        except OSError as exc:
            skipped.append({"path": rel, "reason": str(exc)[:60]})

    if idx_dirty:
        with _SHA_LOCK:
            _save_sha_index(sha_idx)
    return {"ok": True, "deleted_count": len(deleted), "deleted": deleted, "skipped": skipped}


def _otpcodesms_norm_version(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if s in ("1", "v1"):
        return "v1"
    if s in ("2", "v2"):
        return "v2"
    if s in ("3", "v3"):
        return "v3"
    if s in ("4", "v4"):
        return "v4"
    if s in ("5", "v5"):
        return "v5"
    return "v3"


def _otpcodesms_norm_base(raw: str) -> str:
    s = str(raw or "").strip().rstrip("/")
    if s.endswith("/api"):
        s = s[:-4]
    if not s or not (s.startswith("http://") or s.startswith("https://")):
        return "https://otpcodesms.com"
    return s


def _otpcodesms_api_get(base: str, action: str, api_key: str, extra: dict[str, Any] | None = None, timeout: float = 12.0) -> Any:
    b = _otpcodesms_norm_base(base)
    params: dict[str, Any] = {"action": action, "key": api_key.strip()}
    if extra:
        for k, v in extra.items():
            if v is not None and str(v) != "":
                params[k] = v
    url = f"{b}/api?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MuseVPS/1.0", "Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _parse_otpcodesms_services_list(data: Any, ver: str) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        for k in ("data", "services", "items", "result"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
        else:
            msg = str(data.get("message") or data.get("error") or data.get("detail") or "").strip()
            raise RuntimeError(msg or f"API trả về lỗi khi lấy dịch vụ {ver}")
    if not isinstance(data, list):
        return []
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        svc_id = str(item.get("service") or item.get("id") or item.get("code") or "").strip()
        if not svc_id:
            continue
        name = str(item.get("name") or svc_id).strip()
        dom = str(item.get("domain") or "gmail.com").strip()
        try:
            price = int(float(item.get("price") or 0))
        except (TypeError, ValueError):
            price = 0
        raw_stock = item.get("stock") if item.get("stock") is not None else item.get("count")
        try:
            stock = int(float(raw_stock)) if raw_stock is not None and str(raw_stock) != "" else None
        except (TypeError, ValueError):
            stock = None
        try:
            t_min = int(float(item.get("timeout_minutes") or 0))
        except (TypeError, ValueError):
            t_min = 0
        st = str(item.get("status") or "active").strip().lower()
        out.append(
            {
                "service": svc_id,
                "name": name,
                "domain": dom,
                "price": price,
                "stock": stock,
                "timeout_minutes": t_min,
                "status": st,
                "version": ver,
            }
        )
    return out


def _collect_otpcodesms_overview(force: bool = False) -> dict[str, Any]:
    """Đọc cấu hình & trạng thái live (số dư, kho dịch vụ Gmail V1-V5) từ otpcodesms.com."""
    out: dict[str, Any] = {
        "enabled": False,
        "shopmail_auto_refill": True,
        "otpcodesms_auto_refill": False,
        "gmail_otp_mode": "auto",
        "api_base": "https://otpcodesms.com",
        "version": "v4",
        "versions": ["v4"],
        "service": "museai",
        "domain": "gmail.com",
        "refill_qty": 3,
        "api_key_set": False,
        "api_key_masked": "",
        "online": False,
        "balance": None,
        "service_name": "",
        "unit_price": 0,
        "stock": None,
        "timeout_minutes": 0,
        "server_stats": {},
        "error": "",
        "pool_active": 0,
        "pool_expired": 0,
        "est_more_gmails": 0,
        "est_more_accs": 0,
    }
    raw_key = ""
    try:
        cfg_p = REG_DIR / "config.json"
        if cfg_p.is_file():
            rc = json.loads(cfg_p.read_text(encoding="utf-8"))
            raw_key = str(rc.get("otpcodesms_api_key") or "").strip()
            out["shopmail_auto_refill"] = bool(rc.get("shopmailmmo_auto_refill", True))
            out["otpcodesms_auto_refill"] = bool(rc.get("otpcodesms_auto_refill", False))
            mode = str(rc.get("gmail_otp_mode") or "auto").strip().lower()
            out["gmail_otp_mode"] = mode if mode in ("auto", "shopmailmmo", "otpcodesms") else "auto"
            out["api_base"] = _otpcodesms_norm_base(str(rc.get("otpcodesms_api_base") or "https://otpcodesms.com"))
            primary_v = _otpcodesms_norm_version(str(rc.get("otpcodesms_version") or "v4"))
            raw_vs = rc.get("otpcodesms_versions")
            vs_list: list[str] = []
            if isinstance(raw_vs, list):
                for item in raw_vs:
                    nv = _otpcodesms_norm_version(str(item))
                    if nv in ("v1", "v2", "v3", "v4") and nv not in vs_list:
                        vs_list.append(nv)
            if primary_v in ("v1", "v2", "v3", "v4"):
                if primary_v in vs_list:
                    vs_list.remove(primary_v)
                vs_list.insert(0, primary_v)
            if not vs_list:
                vs_list = ["v4"]
            out["version"] = vs_list[0]
            out["versions"] = vs_list
            out["service"] = str(rc.get("otpcodesms_service") or "museai").strip() or "museai"
            out["domain"] = str(rc.get("otpcodesms_domain") or "gmail.com").strip() or "gmail.com"
            out["refill_qty"] = int(rc.get("otpcodesms_refill_qty") or 3)
            out["api_key_set"] = bool(raw_key)
            out["api_key_masked"] = _mask_key(raw_key)
            out["enabled"] = out["otpcodesms_auto_refill"] and out["api_key_set"]
    except Exception:
        pass

    try:
        act_p = REG_DIR / "gmail_otpcodesms.txt"
        if act_p.is_file():
            out["pool_active"] = sum(
                1 for ln in act_p.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.strip() and not ln.strip().startswith("#") and "|otpcodesms|" in ln.lower()
            )
        exp_p = REG_DIR / "otpcodesms_expired.txt"
        if exp_p.is_file():
            out["pool_expired"] = sum(
                1 for ln in exp_p.read_text(encoding="utf-8", errors="ignore").splitlines()
                if ln.strip() and not ln.strip().startswith("#") and "|otpcodesms|" in ln.lower()
            )
    except Exception:
        pass

    if not raw_key:
        return out

    now = time.time()
    cache_sig = f"{out['api_base']}|{','.join(out['versions'])}|{out['service']}|{raw_key[:8]}"
    with _OTPCODESMS_CACHE_LOCK:
        cached = _OTPCODESMS_CACHE.get("data")
        if (
            not force
            and isinstance(cached, dict)
            and cached.get("_sig") == cache_sig
            and (now - float(_OTPCODESMS_CACHE.get("ts") or 0.0)) < _OTPCODESMS_TTL_S
        ):
            for k in ("online", "balance", "service_name", "unit_price", "stock", "timeout_minutes", "server_stats", "error"):
                out[k] = cached.get(k)
            return out

    live_res: dict[str, Any] = {
        "_sig": cache_sig,
        "online": False,
        "balance": None,
        "service_name": "",
        "unit_price": 0,
        "stock": None,
        "timeout_minutes": 0,
        "server_stats": {},
        "error": "",
    }
    try:
        bal_d = _otpcodesms_api_get(out["api_base"], "get_balance", raw_key, timeout=10.0)
        if isinstance(bal_d, dict) and "balance" in bal_d and bal_d.get("success") is not False:
            live_res["online"] = True
            live_res["balance"] = int(float(bal_d.get("balance") or 0))
        else:
            msg = str((bal_d or {}).get("message") or (bal_d or {}).get("error") or bal_d)[:160]
            live_res["error"] = msg or "Không lấy được số dư"
    except Exception as exc:
        live_res["error"] = str(exc)[:160]

    if live_res["online"]:
        want = out["service"].lower()
        srv_stats: dict[str, Any] = {}
        for ver in out["versions"][:4]:
            try:
                act = _OTPCODESMS_VERSION_ACTIONS.get(ver, "get_mail_services_4")
                svcs = _parse_otpcodesms_services_list(_otpcodesms_api_get(out["api_base"], act, raw_key, timeout=12.0), ver)
                hit = None
                for s in svcs:
                    if s["service"].lower() == want:
                        hit = s
                        break
                if hit is None:
                    for s in svcs:
                        if want in s["service"].lower() or want in s["name"].lower():
                            hit = s
                            break
                if hit is not None:
                    srv_stats[ver] = {
                        "name": hit["name"],
                        "price": int(hit["price"] or 0),
                        "stock": hit["stock"],
                        "timeout_minutes": int(hit["timeout_minutes"] or 0),
                    }
                    if ver == out["version"]:
                        live_res["service_name"] = hit["name"]
                        live_res["unit_price"] = int(hit["price"] or 0)
                        live_res["stock"] = hit["stock"]
                        live_res["timeout_minutes"] = int(hit["timeout_minutes"] or 0)
            except Exception as exc:
                log.debug("Lỗi đọc danh sách dịch vụ otpcodesms %s: %s", ver, exc)
        live_res["server_stats"] = srv_stats

    with _OTPCODESMS_CACHE_LOCK:
        _OTPCODESMS_CACHE["ts"] = now
        _OTPCODESMS_CACHE["data"] = live_res

    for k in ("online", "balance", "service_name", "unit_price", "stock", "timeout_minutes", "server_stats", "error"):
        out[k] = live_res.get(k)
    return out


def _hub_add_log(msg: str) -> None:
    line = f"[{_now_vn().strftime('%H:%M:%S')}] {msg}"
    with _HUB_STATE_LOCK:
        _HUB_LOGS.append(line)
        _HUB_PULL_STATE["recent_logs"] = list(_HUB_LOGS)[-25:]
    log.info("[hub-import] %s", msg)


def _load_hub_import_cfg(mask_secret: bool = False) -> dict[str, Any]:
    with _HUB_CFG_LOCK:
        cfg = dict(HUB_IMPORT_DEFAULTS)
        if HUB_IMPORT_CFG_FILE.is_file():
            try:
                saved = json.loads(HUB_IMPORT_CFG_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    cfg.update(saved)
            except Exception:
                pass
    cfg["hub_url"] = str(cfg.get("hub_url") or "https://hub.aptm.io.vn").strip().rstrip("/")
    cfg["client_id"] = str(cfg.get("client_id") or "").strip()[:64]
    cfg["limit"] = max(0, min(10000, int(cfg.get("limit") or 0)))
    cfg["alive_only"] = bool(cfg.get("alive_only", True))
    cfg["require_vml"] = bool(cfg.get("require_vml", True))
    cfg["enable_video"] = bool(cfg.get("enable_video", True))
    cfg["auto_bump_qltk_min"] = bool(cfg.get("auto_bump_qltk_min", True))
    if mask_secret:
        out = dict(cfg)
        raw_k = str(out.pop("hub_api_key", "") or "")
        out["hub_api_key_set"] = bool(raw_k)
        out["hub_api_key_masked"] = _mask_key(raw_k)
        return out
    return cfg


def _save_hub_import_cfg(patch: dict[str, Any]) -> dict[str, Any]:
    with _HUB_CFG_LOCK:
        cfg = dict(HUB_IMPORT_DEFAULTS)
        if HUB_IMPORT_CFG_FILE.is_file():
            try:
                saved = json.loads(HUB_IMPORT_CFG_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    cfg.update(saved)
            except Exception:
                pass
        if "hub_url" in patch and str(patch["hub_url"] or "").strip():
            u = str(patch["hub_url"]).strip().rstrip("/")
            if "://" not in u:
                u = "https://" + u
            cfg["hub_url"] = u
        if "hub_api_key" in patch and patch["hub_api_key"] is not None:
            nk = str(patch["hub_api_key"]).strip()
            if nk and "..." not in nk and "***" not in nk:
                cfg["hub_api_key"] = nk
        if "client_id" in patch and patch["client_id"] is not None:
            cfg["client_id"] = str(patch["client_id"]).strip()[:64]
        if "limit" in patch and patch["limit"] is not None and str(patch["limit"]).strip() != "":
            try:
                cfg["limit"] = max(0, min(10000, int(float(patch["limit"]))))
            except (TypeError, ValueError):
                pass
        for bk in ("alive_only", "require_vml", "enable_video", "auto_bump_qltk_min"):
            if bk in patch and patch[bk] is not None:
                cfg[bk] = bool(patch[bk])
        RENDER_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(HUB_IMPORT_CFG_FILE) + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, HUB_IMPORT_CFG_FILE)
    return _load_hub_import_cfg(mask_secret=True)


def _persist_hub_state_locked() -> None:
    try:
        RENDER_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(HUB_IMPORT_STATE_FILE) + ".tmp")
        snap = dict(_HUB_PULL_STATE)
        snap["running"] = False
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, HUB_IMPORT_STATE_FILE)
    except Exception:
        pass


def _collect_hub_import_overview() -> dict[str, Any]:
    with _HUB_STATE_LOCK:
        if _HUB_PULL_STATE.get("finished_at", 0) == 0 and not _HUB_PULL_STATE.get("running") and HUB_IMPORT_STATE_FILE.is_file():
            try:
                saved = json.loads(HUB_IMPORT_STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    saved["running"] = False
                    _HUB_PULL_STATE.update(saved)
            except Exception:
                pass
        st = dict(_HUB_PULL_STATE)
    return {
        "config": _load_hub_import_cfg(mask_secret=True),
        "status": st,
    }


def _read_m2a_api_key() -> str:
    kv = _read_env_kv(M2A_ENV_FILE)
    return str(kv.get("MUSE2API_KEY") or "").strip()


def _hub_http_get_json(url: str, headers: dict[str, str], timeout: float = 25.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            body = json.loads(raw) if raw else {"detail": f"HTTP {exc.code}"}
        except ValueError:
            body = {"detail": raw[:240] or f"HTTP {exc.code}"}
        return exc.code, body


def _hub_fetch_accounts_and_status(cfg: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    base = str(cfg.get("hub_url") or "https://hub.aptm.io.vn").strip().rstrip("/")
    key = str(cfg.get("hub_api_key") or "").strip()
    cid = str(cfg.get("client_id") or "").strip()
    alive_only = bool(cfg.get("alive_only", True))
    if not base or not key:
        raise RuntimeError("Chưa cấu hình URL hoặc API Key của hub.aptm.io.vn")

    hdrs = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MuseVPS/1.0",
        "Accept": "application/json",
        "Authorization": f"Bearer {key}",
        "X-API-Key": key,
    }
    if cid:
        hdrs["X-Client-Id"] = cid

    st_code, st_body = _hub_http_get_json(f"{base}/api/hub/status", hdrs, timeout=15.0)
    if st_code >= 400:
        detail = st_body.get("detail") if isinstance(st_body, dict) else str(st_body)
        hint = ""
        if st_code == 403 and "allowlist" in str(detail).lower():
            hint = f" (Vào https://hub.aptm.io.vn thêm '{cid or 'VPS-KT18'}' vào Allowlist hoặc nhập đúng Client ID đã cấp phép / Admin Key để trống Client ID)"
        raise RuntimeError(f"Hub từ chối (HTTP {st_code}): {detail}{hint}")

    alive_q = "true" if alive_only else "false"
    if cid:
        acc_url = f"{base}/api/hub/accounts?alive_only={alive_q}&include_cookies=true"
    else:
        acc_url = f"{base}/api/hub/export?format=json&alive_only={alive_q}"

    a_code, a_body = _hub_http_get_json(acc_url, hdrs, timeout=45.0)
    if a_code >= 400:
        detail = a_body.get("detail") if isinstance(a_body, dict) else str(a_body)
        hint = ""
        if a_code == 403 and "allowlist" in str(detail).lower():
            hint = f" (Cần cấp phép '{cid}' trong Allowlist của Hub hoặc dùng Admin Key)"
        raise RuntimeError(f"Không lấy được danh sách TK từ Hub (HTTP {a_code}): {detail}{hint}")

    if isinstance(a_body, list):
        accs = [x for x in a_body if isinstance(x, dict)]
    elif isinstance(a_body, dict) and isinstance(a_body.get("accounts"), list):
        accs = [x for x in a_body["accounts"] if isinstance(x, dict)]
    else:
        accs = []

    return (st_body if isinstance(st_body, dict) else {}), accs


def _existing_vps_labels() -> tuple[set[str], set[str], int]:
    hot_labels: set[str] = set()
    hot_count = 0
    if M2A_ACCOUNTS_FILE.is_file():
        try:
            d = json.loads(M2A_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            ds = d.get("accounts", d) if isinstance(d, dict) else d
            if isinstance(ds, dict):
                ds = list(ds.values())
            if isinstance(ds, list):
                hot_count = len(ds)
                for a in ds:
                    if isinstance(a, dict):
                        lbl = str(a.get("label") or "").strip().lower()
                        if lbl:
                            hot_labels.add(lbl)
        except Exception:
            pass
    cold_labels: set[str] = set()
    if not IS_ISOLATED:
        cold_db = MUSE_STATE_DIR / "kho-lanh.db"
        if cold_db.is_file():
            try:
                import sqlite3
                conn = sqlite3.connect(f"file:{cold_db}?mode=ro", uri=True, timeout=3.0)
                for (em,) in conn.execute("SELECT LOWER(email) FROM tk WHERE email IS NOT NULL").fetchall():
                    if em:
                        cold_labels.add(str(em).strip().lower())
                conn.close()
            except Exception:
                pass
    return hot_labels, cold_labels, hot_count


def _upsert_isolated_accounts(items: list[dict[str, Any]], note_tag: str = "import") -> tuple[int, int]:
    """Nạp trực tiếp TK vào kho JSON riêng của tenant độc lập (không chạm vào Muse2API của luồng 1)."""
    MUSE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    M2A_ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tn_path = MUSE_STATE_DIR / "tai-nguyen.json"
    lock_p = Path(os.environ.get("MUSE2_SYNC_LOCK", str(MUSE_STATE_DIR / ".accounts.lock")))
    lock_p.parent.mkdir(parents=True, exist_ok=True)
    added = 0
    updated = 0
    now_ts = int(time.time())
    with open(lock_p, "w", encoding="utf-8") as lf:
        if fcntl is not None:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        cur_raw: Any = {"accounts": []}
        if M2A_ACCOUNTS_FILE.is_file():
            try:
                cur_raw = json.loads(M2A_ACCOUNTS_FILE.read_text(encoding="utf-8"))
            except Exception:
                cur_raw = {"accounts": []}
        cur_list = cur_raw.get("accounts", cur_raw) if isinstance(cur_raw, dict) else cur_raw
        if not isinstance(cur_list, list):
            cur_list = []

        by_label: dict[str, dict[str, Any]] = {}
        for a in cur_list:
            if not isinstance(a, dict):
                continue
            lbl = str(a.get("label") or "").strip().lower()
            if not lbl:
                continue
            if not a.get("id"):
                a["id"] = hashlib.sha1(lbl.encode("utf-8")).hexdigest()[:12]
            by_label[lbl] = a

        tn_raw: Any = {"tk": {}}
        if tn_path.is_file():
            try:
                tn_raw = json.loads(tn_path.read_text(encoding="utf-8"))
            except Exception:
                tn_raw = {"tk": {}}
        tn_tk = tn_raw.get("tk") if isinstance(tn_raw, dict) and isinstance(tn_raw.get("tk"), dict) else {}

        for it in items:
            lbl = str(it.get("label") or "").strip().lower()
            ck = it.get("cookies") if isinstance(it.get("cookies"), dict) else {}
            if not lbl or not ck.get("hatch_sess"):
                continue
            exp = it.get("expires") if isinstance(it.get("expires"), dict) else {}
            old = by_label.get(lbl)
            if old is None:
                aid = hashlib.sha1(lbl.encode("utf-8")).hexdigest()[:12]
                by_label[lbl] = {
                    "id": aid,
                    "label": lbl,
                    "cookies": ck,
                    "cookies_exp": exp,
                    "enabled": True,
                    "created_at": now_ts,
                    "synced_at": now_ts,
                    "note": note_tag,
                }
                added += 1
            else:
                aid = str(old.get("id") or hashlib.sha1(lbl.encode("utf-8")).hexdigest()[:12])
                old["id"] = aid
                merged_ck = dict(old.get("cookies") or {})
                merged_ck.update(ck)
                old["cookies"] = merged_ck
                if exp:
                    merged_exp = dict(old.get("cookies_exp") or {})
                    merged_exp.update(exp)
                    old["cookies_exp"] = merged_exp
                old["enabled"] = True
                old["synced_at"] = now_ts
                updated += 1
            tn_tk[aid] = {
                "id": aid,
                "email": lbl,
                "vai": "video",
                "vai_tu": 0,
                "loai": "rieng",
                "dat": {"enabled": True, "ok": True, "locked": False},
            }

        tmp_a = Path(f"{M2A_ACCOUNTS_FILE}.{os.getpid()}.tmp")
        tmp_a.write_text(json.dumps({"accounts": list(by_label.values())}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp_a, 0o600)
        os.replace(tmp_a, M2A_ACCOUNTS_FILE)

        tmp_t = Path(f"{tn_path}.{os.getpid()}.tmp")
        tmp_t.write_text(json.dumps({"tk": tn_tk, "updated_at": now_ts}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp_t, 0o600)
        os.replace(tmp_t, tn_path)
    return added, updated


def _act_hub_import_check(patch: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(patch, dict) and patch:
        _save_hub_import_cfg(patch)
    cfg = _load_hub_import_cfg(mask_secret=False)
    try:
        st, accs = _hub_fetch_accounts_and_status(cfg)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    hot_labels, cold_labels, hot_count = _existing_vps_labels()
    all_existing = hot_labels | cold_labels
    req_vml = bool(cfg.get("require_vml", True))
    new_valid = 0
    dup_cnt = 0
    missing_ck = 0
    for a in accs:
        lbl = str(a.get("label") or a.get("id") or "").strip().lower()
        if not lbl:
            continue
        if lbl in all_existing:
            dup_cnt += 1
            continue
        ck = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
        if not ck.get("hatch_sess") or (req_vml and not ck.get("hatch_vml")):
            missing_ck += 1
            continue
        new_valid += 1

    return {
        "ok": True,
        "hub_total": int(st.get("total_accounts") or len(accs)),
        "hub_alive": int(st.get("alive_accounts") or 0),
        "hub_cooldown": int(st.get("cooldown_accounts") or 0),
        "hub_locked": int(st.get("locked_accounts") or 0),
        "fetched": len(accs),
        "new_valid": new_valid,
        "duplicates": dup_cnt,
        "missing_cookie": missing_ck,
        "vps_hot_count": hot_count,
        "message": (
            f"Kết nối Hub OK! Hub có {int(st.get('alive_accounts') or 0)} TK sống "
            f"(tổng {int(st.get('total_accounts') or len(accs))}) · Có thể kéo mới: {new_valid} TK "
            f"(trùng trên VPS: {dup_cnt}, thiếu cookie: {missing_ck})."
        ),
    }


def _hub_pull_worker(cfg: dict[str, Any]) -> None:
    try:
        _hub_add_log(f"☁️ Bắt đầu kết nối {cfg['hub_url']} (client={cfg['client_id'] or 'AdminExport'}, limit={cfg['limit'] or 'tất cả'})...")
        st, accs = _hub_fetch_accounts_and_status(cfg)
        m2a_key = "" if IS_ISOLATED else _read_m2a_api_key()
        if not IS_ISOLATED and not m2a_key:
            raise RuntimeError("Không tìm thấy MUSE2API_KEY trong /opt/muse2api/.env")

        hot_labels, cold_labels, hot_count = _existing_vps_labels()
        all_existing = hot_labels | cold_labels
        req_vml = bool(cfg.get("require_vml", True))
        enable_vid = bool(cfg.get("enable_video", True))
        limit = int(cfg.get("limit") or 0)
        hot_cap = int(os.environ.get("BOM_KHO_NONG_TRAN", "3000") or 3000)

        candidates: list[dict[str, Any]] = []
        skipped_dup = 0
        skipped_ck = 0
        for a in accs:
            lbl = str(a.get("label") or a.get("id") or "").strip().lower()
            if not lbl:
                continue
            if lbl in all_existing:
                skipped_dup += 1
                continue
            ck_raw = a.get("cookies") if isinstance(a.get("cookies"), dict) else {}
            ck = {str(k): str(v) for k, v in ck_raw.items() if v}
            if not ck.get("hatch_sess") or (req_vml and not ck.get("hatch_vml")):
                skipped_ck += 1
                continue
            exp_raw = a.get("cookies_exp") if isinstance(a.get("cookies_exp"), dict) else {}
            exp = {str(k): int(v) for k, v in exp_raw.items() if isinstance(v, (int, float)) and v > 0}
            candidates.append({"label": lbl, "cookies": ck, "expires": exp})
            all_existing.add(lbl)

        if limit > 0:
            candidates = candidates[:limit]

        with _HUB_STATE_LOCK:
            _HUB_PULL_STATE.update(
                {
                    "hub_total": int(st.get("total_accounts") or len(accs)),
                    "hub_alive": int(st.get("alive_accounts") or 0),
                    "hub_cooldown": int(st.get("cooldown_accounts") or 0),
                    "candidate_new": len(candidates),
                    "skipped_dup": skipped_dup,
                    "skipped_cookie": skipped_ck,
                }
            )

        if not candidates:
            msg = f"Không có TK mới nào để kéo (Hub trả {len(accs)} TK: {skipped_dup} đã có trên VPS, {skipped_ck} thiếu cookie)."
            _hub_add_log(f"ℹ️ {msg}")
            with _HUB_STATE_LOCK:
                _HUB_PULL_STATE["last_summary"] = msg
                _persist_hub_state_locked()
            return

        _hub_add_log(f"📥 Tìm thấy {len(candidates)} TK mới hợp lệ (bỏ qua {skipped_dup} trùng, {skipped_ck} thiếu cookie) -> đang nạp vào kho riêng...")

        imported_hot = 0
        imported_cold = 0
        failed = 0
        bumped_msg = ""
        reset_noise_msg = ""

        if IS_ISOLATED:
            added, updated = _upsert_isolated_accounts(candidates, note_tag="hub-import")
            imported_hot = added + updated
            with _HUB_STATE_LOCK:
                _HUB_PULL_STATE["imported_hot"] = imported_hot
            if imported_hot > 0:
                try:
                    vh = _local_healthz(VNOISE_PORT, "/healthz")
                    if isinstance(vh, dict) and int(vh.get("dang") or 0) == 0:
                        subprocess.run(["systemctl", "restart", VNOISE_UNIT], timeout=15)
                        reset_noise_msg = f" · Đã nạp nóng cổng Video riêng (:{VNOISE_PORT})!"
                except Exception as exc:
                    _hub_add_log(f"⚠️ Không làm mới được cổng Video riêng: {exc}")
        else:
            # Tải kho_lanh nếu cần nạp tràn (> 3000 kho nóng)
            kho_lanh_mod = None
            kho_lanh_db = None
            if hot_count + len(candidates) > hot_cap:
                try:
                    if "/opt/muse-llm" not in sys.path:
                        sys.path.insert(0, "/opt/muse-llm")
                    import kho_lanh as _kl  # type: ignore
                    kho_lanh_mod = _kl
                    kho_lanh_db = _kl.mo()
                except Exception as exc:
                    _hub_add_log(f"⚠️ Không mở được kho lạnh ({exc}) — nạp trực tiếp vào Muse2API")

            m2a_hdrs = {"Authorization": f"Bearer {m2a_key}", "Content-Type": "application/json"}

            for idx, item in enumerate(candidates, start=1):
                if hot_count >= hot_cap and kho_lanh_mod is not None and kho_lanh_db is not None:
                    try:
                        kho_lanh_mod.ghi(
                            kho_lanh_db,
                            item["label"],
                            "san",
                            cookies=item["cookies"],
                            cookies_exp=item["expires"],
                            ly_do="keo tu hub.aptm.io.vn (kho nong day)",
                            nguon="hub",
                        )
                        imported_cold += 1
                    except Exception:
                        failed += 1
                else:
                    try:
                        payload = json.dumps(
                            {
                                "label": item["label"],
                                "cookies": item["cookies"],
                                "expires": item["expires"],
                                "enabled": enable_vid,
                            },
                            ensure_ascii=False,
                        ).encode("utf-8")
                        req = urllib.request.Request(
                            "http://127.0.0.1:18610/admin/accounts",
                            data=payload,
                            headers=m2a_hdrs,
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=20.0) as resp:
                            if 200 <= resp.status < 300:
                                imported_hot += 1
                                hot_count += 1
                            else:
                                failed += 1
                    except Exception as exc:
                        failed += 1
                        if failed <= 3:
                            _hub_add_log(f"⚠️ Lỗi nạp {item['label']}: {str(exc)[:90]}")

                if idx % 20 == 0 or idx == len(candidates):
                    with _HUB_STATE_LOCK:
                        _HUB_PULL_STATE["imported_hot"] = imported_hot
                        _HUB_PULL_STATE["imported_cold"] = imported_cold
                        _HUB_PULL_STATE["failed"] = failed

            if imported_hot > 0 and cfg.get("auto_bump_qltk_min", True):
                try:
                    cur_q = _read_env_kv(QLTK_ENV_FILE)
                    old_min = int(cur_q.get("QLTK_VIDEO_MIN", "2000") or 2000)
                    if hot_count > old_min:
                        new_min = min(10000, hot_count + 50)
                        cur_q["QLTK_VIDEO_MIN"] = str(new_min)
                        cur_q.setdefault("QLTK_THI_HANH", "tat_ca,video_nghi")
                        cur_q.setdefault("QLTK_LLM_MIN", "5")
                        cur_q.setdefault("QLTK_LLM_MAX", "10")
                        cur_q.setdefault("QLTK_CHUYEN_MOI_VONG", "200")
                        cur_q.setdefault("QLTK_CHUYEN_MOI_GIO", "600")
                        tmp_q = Path(str(QLTK_ENV_FILE) + ".tmp")
                        tmp_q.write_text("\n".join(f"{k}={v}" for k, v in cur_q.items()) + "\n", encoding="utf-8")
                        os.replace(tmp_q, QLTK_ENV_FILE)
                        bumped_msg = f" · Đã nâng QLTK_VIDEO_MIN: {old_min} -> {new_min}"
                except Exception as exc:
                    _hub_add_log(f"⚠️ Không cập nhật được QLTK_VIDEO_MIN: {exc}")

            if imported_hot > 0:
                try:
                    subprocess.run(["systemctl", "start", SYNC_UNIT], timeout=45)
                except Exception:
                    subprocess.run(["systemctl", "start", SYNC_UNIT, "--no-block"], timeout=10)
                try:
                    vh = _local_healthz(VNOISE_PORT, "/healthz")
                    if isinstance(vh, dict) and vh.get("dan_can") and int(vh.get("dang") or 0) == 0:
                        subprocess.run(["systemctl", "restart", VNOISE_UNIT], timeout=15)
                        reset_noise_msg = " · Đã làm mới cổng Video Noise (gỡ trạng thái đàn cạn)!"
                except Exception as exc:
                    _hub_add_log(f"⚠️ Không kiểm tra/làm mới được cổng Video Noise: {exc}")

        summary = (
            f"Xong! Đã nạp {imported_hot} TK vào kho Video"
            + (f" + {imported_cold} TK vào kho lạnh" if imported_cold else "")
            + f" (trùng: {skipped_dup}, thiếu cookie: {skipped_ck}, lỗi: {failed}){bumped_msg}."
            + ("" if IS_ISOLATED else (" Đã kích hoạt QLTK đưa vào cổng Video!" if imported_hot > 0 else ""))
            + reset_noise_msg
        )
        _hub_add_log(f"✅ {summary}")
        with _HUB_STATE_LOCK:
            _HUB_PULL_STATE["imported_hot"] = imported_hot
            _HUB_PULL_STATE["imported_cold"] = imported_cold
            _HUB_PULL_STATE["failed"] = failed
            _HUB_PULL_STATE["total_imported_lifetime"] = int(_HUB_PULL_STATE.get("total_imported_lifetime") or 0) + imported_hot + imported_cold
            _HUB_PULL_STATE["last_summary"] = summary
            _HUB_PULL_STATE["last_error"] = ""
            _persist_hub_state_locked()
    except Exception as exc:
        err = str(exc)
        _hub_add_log(f"❌ Lỗi kéo TK từ Hub: {err}")
        with _HUB_STATE_LOCK:
            _HUB_PULL_STATE["last_error"] = err
            _HUB_PULL_STATE["last_summary"] = f"Lỗi: {err}"
            _persist_hub_state_locked()
    finally:
        with _HUB_STATE_LOCK:
            _HUB_PULL_STATE["running"] = False
            _HUB_PULL_STATE["finished_at"] = int(time.time())
            _persist_hub_state_locked()


def _act_hub_import_pull(patch: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(patch, dict) and patch:
        _save_hub_import_cfg(patch)
    cfg = _load_hub_import_cfg(mask_secret=False)
    if not cfg.get("hub_url") or not cfg.get("hub_api_key"):
        return {"ok": False, "error": "Chưa nhập URL hoặc API Key của hub.aptm.io.vn"}
    with _HUB_STATE_LOCK:
        if _HUB_PULL_STATE.get("running"):
            return {"ok": False, "error": "Đang có tiến trình kéo TK từ Hub chạy rồi, vui lòng chờ hoàn tất"}
        _HUB_PULL_STATE.update(
            {
                "running": True,
                "started_at": int(time.time()),
                "finished_at": 0,
                "candidate_new": 0,
                "imported_hot": 0,
                "imported_cold": 0,
                "skipped_dup": 0,
                "skipped_cookie": 0,
                "failed": 0,
                "last_error": "",
            }
        )
    threading.Thread(target=_hub_pull_worker, args=(cfg,), daemon=True, name="hub-import-pull").start()
    return {"ok": True, "message": "Đã bắt đầu kéo tài khoản từ hub.aptm.io.vn về VPS tạo video!"}


def _build_overview(force_shopmail: bool = False) -> dict[str, Any]:
    # Đọc nhanh acc count trước để ghi kèm ledger
    reg_preview = _collect_reg_and_billing(unit_price=500)
    shopmail = _fetch_shopmailmmo_live(force=force_shopmail, reg_total=reg_preview["reg_total"])
    unit_price = int(shopmail.get("unit_price") or 500)
    if unit_price != 500:
        reg_data = _collect_reg_and_billing(unit_price=unit_price)
    else:
        reg_data = reg_preview

    bal = shopmail.get("balance")
    est_more_gmails = (int(bal) // unit_price) if (isinstance(bal, int) and unit_price > 0) else 0
    ratio = reg_data.get("acc_per_gmail_total") or 0.0
    est_more_accs = int(round(est_more_gmails * ratio)) if ratio > 0 else est_more_gmails
    shopmail["est_more_gmails"] = est_more_gmails
    shopmail["est_more_accs"] = est_more_accs

    ocs = _collect_otpcodesms_overview(force=force_shopmail)
    ocs_bal = ocs.get("balance")
    ocs_price = int(ocs.get("unit_price") or 0)
    if isinstance(ocs_bal, int) and ocs_price > 0:
        ocs_more_gm = ocs_bal // ocs_price
        ocs["est_more_gmails"] = ocs_more_gm
        ocs["est_more_accs"] = int(round(ocs_more_gm * ratio)) if ratio > 0 else ocs_more_gm

    vps = _collect_vps_and_gateways()
    proton_ok, proton_user_masked = _read_proton_auth_info()
    return {
        "ok": True,
        "generated_at": _now_vn().strftime("%Y-%m-%d %H:%M:%S +07"),
        "tenant": {
            "mode": TENANT_MODE,
            "isolated": IS_ISOLATED,
            "title": DASH_TITLE,
            "badge": DASH_BADGE,
            "vnoise_port": VNOISE_PORT,
            "max_threads": MAX_THREADS_CAP,
            "max_ffmpeg": MAX_FFMPEG_CAP,
            "max_warehouse_gb": MAX_WAREHOUSE_GB,
            "max_reg_lanes": MAX_REG_LANES,
            "client_id": DEFAULT_CLIENT_ID,
            "db_locked": bool(_read_locked_db_env()),
            "proton_configured": proton_ok,
            "proton_user_masked": proton_user_masked,
            "reg_lanes": _read_reg_lanes(),
        },
        "shopmailmmo": shopmail,
        "otpcodesms": ocs,
        "hub_import": _collect_hub_import_overview(),
        "reg": reg_data,
        "render": _collect_render_overview(),
        **vps,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Actions (Quản trị cấu hình trên VPS)
# ─────────────────────────────────────────────────────────────────────────────
def _act_reg_toggle(paused: bool) -> dict[str, Any]:
    stop_flag = REG_DIR / "logs" / "STOP-MXFREE"
    stop_flag.parent.mkdir(parents=True, exist_ok=True)
    if paused:
        stop_flag.write_text(f"paused via muse-dash at {_now_vn().isoformat()}\n", encoding="utf-8")
        subprocess.run(["systemctl", "stop", REG_UNIT], timeout=15)
        return {"ok": True, "reg_paused": True, "message": "Đã tạm dừng Auto-Reg Muse"}
    if IS_ISOLATED:
        sm_key = _read_shopmail_key()
        ocs_key = ""
        cfg_p = REG_DIR / "config.json"
        if cfg_p.is_file():
            try:
                ocs_key = str(json.loads(cfg_p.read_text(encoding="utf-8")).get("otpcodesms_api_key") or "").strip()
            except Exception:
                pass
        pr_ok, _ = _read_proton_auth_info()
        missing = []
        if len(sm_key) < 10 and len(ocs_key) < 10:
            missing.append("API Key ShopMailMMO hoặc otpcodesms.com")
        if not pr_ok:
            missing.append("tài khoản ProtonVPN (OpenVPN username/password)")
        if missing:
            return {
                "ok": False,
                "reg_paused": True,
                "error": f"Chưa thể bật Auto-Reg vì thiếu: {' và '.join(missing)}. Hãy nhập bên dưới rồi lưu trước!",
            }
    if stop_flag.exists():
        stop_flag.unlink()
    subprocess.run(["systemctl", "start", REG_UNIT], timeout=15)
    return {"ok": True, "reg_paused": False, "message": "Đã bật lại Auto-Reg Muse"}


def _act_video_toggle(paused: bool) -> dict[str, Any]:
    flag = MUSE_STATE_DIR / "TAT_VIDEO_NOISE"
    if paused:
        flag.write_text(f"paused via muse-dash at {_now_vn().isoformat()}\n", encoding="utf-8")
        return {"ok": True, "video_paused": True, "message": "Đã tạm dừng nhận job video mới (video đang chạy vẫn chạy nốt)"}
    if flag.exists():
        flag.unlink()
    return {"ok": True, "video_paused": False, "message": "Đã mở lại cổng nhận video"}


def _act_run_qltk() -> dict[str, Any]:
    subprocess.run(["systemctl", "start", SYNC_UNIT, "--no-block"], timeout=10)
    if IS_ISOLATED:
        return {"ok": True, "message": "Đã kích hoạt đồng bộ tài khoản Reg -> Kho Video riêng!"}
    return {"ok": True, "message": "Đã kích hoạt 1 vòng quan-ly-tk ngoài nền (cập nhật vai TK sau ~20-40s)"}


def _act_update_video_config(body: dict[str, Any]) -> dict[str, Any]:
    try:
        tran_24h = max(1, min(50, int(body.get("tran_24h", 2))))
        moi_tk = max(1, min(4, int(body.get("moi_tk", 1))))
        ngan_sach = max(0, min(60, int(body.get("ngan_sach", 14))))
        qltk_video_min = max(10, min(10000, int(body.get("qltk_video_min", 2000))))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Thông số phải là số nguyên hợp lệ"}

    restart_now = bool(body.get("restart_now", False))
    force_restart = bool(body.get("force", False))

    # 1) Cập nhật QLTK env (chỉ dùng trên luồng chính)
    if not IS_ISOLATED:
        cur_q = _read_env_kv(QLTK_ENV_FILE)
        cur_q["QLTK_VIDEO_MIN"] = str(qltk_video_min)
        cur_q.setdefault("QLTK_THI_HANH", "tat_ca,video_nghi")
        cur_q.setdefault("QLTK_LLM_MIN", "5")
        cur_q.setdefault("QLTK_LLM_MAX", "10")
        cur_q.setdefault("QLTK_CHUYEN_MOI_VONG", "200")
        cur_q.setdefault("QLTK_CHUYEN_MOI_GIO", "600")
        tmp_q = Path(str(QLTK_ENV_FILE) + ".tmp")
        tmp_q.write_text("\n".join(f"{k}={v}" for k, v in cur_q.items()) + "\n", encoding="utf-8")
        os.replace(tmp_q, QLTK_ENV_FILE)

    # 2) Cập nhật systemd drop-in cho cổng video-noise của cụm này
    VNOISE_DROPIN.parent.mkdir(parents=True, exist_ok=True)
    dropin_txt = (
        "[Service]\n"
        f"Environment=VIDEO_NOISE_TRAN_24H={tran_24h}\n"
        f"Environment=VIDEO_NOISE_MOI_TK={moi_tk}\n"
        f"Environment=VIDEO_NOISE_NGAN_SACH={ngan_sach}\n"
    )
    VNOISE_DROPIN.write_text(dropin_txt, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], timeout=15)
    subprocess.run(["systemctl", "start", SYNC_UNIT, "--no-block"], timeout=10)

    msg = (
        f"Đã lưu cấu hình ({tran_24h} vid/24h · {moi_tk} vid/lúc · tuần {ngan_sach})."
        if IS_ISOLATED
        else f"Đã lưu cấu hình ({tran_24h} vid/24h · {moi_tk} vid/lúc · tuần {ngan_sach} · QLTK min {qltk_video_min})."
    )
    restarted = False
    if restart_now:
        vh = _local_healthz(VNOISE_PORT, "/healthz")
        dang = int(vh.get("dang") or 0)
        if dang > 0 and not force_restart:
            return {
                "ok": True,
                "saved": True,
                "restarted": False,
                "in_flight": dang,
                "message": f"{msg} Đang có {dang} video render nên chưa restart cổng video (bấm Restart lại khi dang=0).",
            }
        subprocess.run(["systemctl", "restart", VNOISE_UNIT], timeout=20)
        restarted = True
        msg += " Đã restart cổng video áp dụng ngay!"
    else:
        msg += " Chưa restart cổng video (sẽ có hiệu lực sau lần restart cổng video kế tiếp)."
    return {"ok": True, "saved": True, "restarted": restarted, "message": msg}


def _act_otpcodesms_services(body: dict[str, Any]) -> dict[str, Any]:
    cfg_p = REG_DIR / "config.json"
    saved_rc: dict[str, Any] = {}
    if cfg_p.is_file():
        try:
            saved_rc = json.loads(cfg_p.read_text(encoding="utf-8"))
        except Exception:
            saved_rc = {}
    raw_key = str(body.get("api_key") or "").strip()
    if not raw_key or "..." in raw_key or raw_key == "***":
        raw_key = str(saved_rc.get("otpcodesms_api_key") or "").strip()
    if not raw_key:
        return {"ok": False, "error": "Vui lòng nhập API Key otpcodesms.com trước khi tải danh sách dịch vụ"}
    base = _otpcodesms_norm_base(str(body.get("api_base") or saved_rc.get("otpcodesms_api_base") or "https://otpcodesms.com"))
    ver = _otpcodesms_norm_version(str(body.get("version") or saved_rc.get("otpcodesms_version") or "v3"))
    try:
        bal_d = _otpcodesms_api_get(base, "get_balance", raw_key, timeout=10.0)
        if not (isinstance(bal_d, dict) and "balance" in bal_d and bal_d.get("success") is not False):
            msg = str((bal_d or {}).get("message") or (bal_d or {}).get("error") or bal_d)[:180]
            return {"ok": False, "error": f"API Key otpcodesms không hợp lệ: {msg}"}
        bal = int(float(bal_d.get("balance") or 0))
        act = _OTPCODESMS_VERSION_ACTIONS.get(ver, "get_mail_services_3")
        svcs = _parse_otpcodesms_services_list(_otpcodesms_api_get(base, act, raw_key, timeout=15.0), ver)
        # Ưu tiên xếp các dịch vụ meta/muse/facebook/other lên đầu rồi theo tồn kho/giá
        def _sort_key(s: dict[str, Any]) -> tuple[int, int, int, str]:
            hay = (s["service"] + " " + s["name"]).lower()
            prio = 0 if any(w in hay for w in ("muse", "meta", "facebook", "fb", "other", "khac")) else 1
            active_rank = 0 if s.get("status") == "active" else 1
            price_v = int(s.get("price") or 999999)
            return (active_rank, prio, price_v, hay)
        svcs.sort(key=_sort_key)
        return {
            "ok": True,
            "balance": bal,
            "version": ver,
            "api_base": base,
            "count": len(svcs),
            "services": svcs[:250],
            "message": f"Đã tải {len(svcs)} dịch vụ Gmail {ver.upper()} (số dư: {bal:,}đ)!",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Không gọi được {base}/api: {exc}"}


def _act_update_mail_sources(body: dict[str, Any]) -> dict[str, Any]:
    cfg_p = REG_DIR / "config.json"
    if not cfg_p.is_file():
        return {"ok": False, "error": f"Không tìm thấy {cfg_p}"}
    try:
        rc = json.loads(cfg_p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"Không đọc được config reg: {exc}"}

    use_smm = bool(body.get("shopmail_auto_refill", rc.get("shopmailmmo_auto_refill", True)))
    use_ocs = bool(body.get("otpcodesms_auto_refill", rc.get("otpcodesms_auto_refill", False)))
    mode = str(body.get("gmail_otp_mode") or rc.get("gmail_otp_mode") or "auto").strip().lower()
    if mode not in ("auto", "shopmailmmo", "otpcodesms"):
        mode = "auto"

    ocs_base = _otpcodesms_norm_base(str(body.get("otpcodesms_api_base") or rc.get("otpcodesms_api_base") or "https://otpcodesms.com"))
    ocs_ver = _otpcodesms_norm_version(str(body.get("otpcodesms_version") or rc.get("otpcodesms_version") or "v4"))
    if ocs_ver not in ("v1", "v2", "v3", "v4"):
        ocs_ver = "v4"
    raw_vs = body.get("otpcodesms_versions")
    ocs_versions: list[str] = []
    if isinstance(raw_vs, list):
        for item in raw_vs:
            nv = _otpcodesms_norm_version(str(item))
            if nv in ("v1", "v2", "v3", "v4") and nv not in ocs_versions:
                ocs_versions.append(nv)
    if ocs_ver in ocs_versions:
        ocs_versions.remove(ocs_ver)
    ocs_versions.insert(0, ocs_ver)
    ocs_svc = str(body.get("otpcodesms_service") or rc.get("otpcodesms_service") or "museai").strip() or "museai"
    try:
        ocs_qty = max(1, min(10, int(body.get("otpcodesms_refill_qty", rc.get("otpcodesms_refill_qty", 3)) or 3)))
    except (TypeError, ValueError):
        ocs_qty = 3

    new_ocs_key = str(body.get("otpcodesms_api_key") or "").strip()
    ocs_bal_msg = ""
    if new_ocs_key and "..." not in new_ocs_key and new_ocs_key != "***":
        if any(c.isspace() for c in new_ocs_key) or len(new_ocs_key) < 6:
            return {"ok": False, "error": "API Key otpcodesms.com không hợp lệ"}
        try:
            bal_d = _otpcodesms_api_get(ocs_base, "get_balance", new_ocs_key, timeout=12.0)
            if not (isinstance(bal_d, dict) and "balance" in bal_d and bal_d.get("success") is not False):
                msg = str((bal_d or {}).get("message") or (bal_d or {}).get("error") or bal_d)[:180]
                return {"ok": False, "error": f"otpcodesms từ chối API Key: {msg}"}
            bal_v = int(float(bal_d.get("balance") or 0))
            ocs_bal_msg = f" (số dư {bal_v:,}đ)"
        except Exception as exc:
            return {"ok": False, "error": f"Không xác thực được API Key tại {ocs_base}/api: {exc}"}
        rc["otpcodesms_api_key"] = new_ocs_key

    if use_ocs and not str(rc.get("otpcodesms_api_key") or "").strip():
        return {"ok": False, "error": "Chưa có API Key của otpcodesms.com — vui lòng dán API Key trước khi bật."}

    rc["shopmailmmo_auto_refill"] = use_smm
    rc["otpcodesms_auto_refill"] = use_ocs
    rc["icloudotp_auto_refill"] = False
    rc["gmail_otp_mode"] = mode
    rc["otpcodesms_api_base"] = ocs_base
    rc["otpcodesms_version"] = ocs_ver
    rc["otpcodesms_versions"] = ocs_versions
    rc["otpcodesms_service"] = ocs_svc
    rc["otpcodesms_refill_qty"] = ocs_qty
    rc.setdefault("otpcodesms_gmail_file", "gmail_otpcodesms.txt")
    rc.setdefault("otpcodesms_domain", "gmail.com")
    rc.setdefault("otpcodesms_refill_max", 100)

    tmp = Path(str(cfg_p) + ".tmp")
    tmp.write_text(json.dumps(rc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_p)

    with _OTPCODESMS_CACHE_LOCK:
        _OTPCODESMS_CACHE["ts"] = 0.0

    restarted = False
    if bool(body.get("restart_reg", True)) and not (REG_DIR / "logs" / "STOP-MXFREE").exists():
        subprocess.run(["systemctl", "restart", REG_UNIT, "--no-block"], timeout=10)
        restarted = True

    parts = []
    if use_smm:
        parts.append("ShopMailMMO")
    if use_ocs:
        srv_txt = "→".join(v.upper() for v in ocs_versions)
        parts.append(f"otpcodesms (Server {srv_txt}/{ocs_svc}, {ocs_qty}/lần{ocs_bal_msg})")
    src_txt = " + ".join(parts) if parts else "TẮT cả 2 nguồn thuê mới (chỉ vắt mail còn trong pool)"
    msg = f"Đã lưu nguồn thuê Gmail: {src_txt} · Ưu tiên: {mode}."
    if restarted:
        msg += " Đang khởi động lại làn Reg để áp dụng ngay!"
    return {"ok": True, "restarted": restarted, "message": msg}


def _act_update_shopmailmmo_key(api_key: str) -> dict[str, Any]:
    k = str(api_key or "").strip()
    if len(k) < 10 or any(c.isspace() for c in k):
        return {"ok": False, "error": "Khoá API ShopMailMMO không hợp lệ (quá ngắn hoặc có khoảng trắng)"}
    # Kiểm tra sống trước khi lưu
    try:
        q = urllib.parse.urlencode({"api_key": k})
        me = _http_get_json(f"{SHOPMAIL_BASE}/me?{q}", timeout=10.0)
        if me.get("status") != "success":
            return {"ok": False, "error": f"ShopMailMMO từ chối khoá: {me.get('message') or 'Invalid key'}"}
        bal = int(float((me.get("data") or {}).get("balance") or 0))
        email = str((me.get("data") or {}).get("email") or "")
    except Exception as exc:
        return {"ok": False, "error": f"Không xác thực được khoá với ShopMailMMO: {exc}"}

    SHOPMAIL_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(SHOPMAIL_KEY_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(k + "\n")
    if IS_ISOLATED:
        cfg_p = REG_DIR / "config.json"
        if cfg_p.is_file():
            try:
                rc = json.loads(cfg_p.read_text(encoding="utf-8"))
                rc["shopmailmmo_api_key"] = k
                rc["shopmailmmo_auto_refill"] = True
                rc["icloudotp_auto_refill"] = False
                rc["gmail_otp_mode"] = "shopmailmmo"
                tmp_c = Path(str(cfg_p) + ".tmp")
                tmp_c.write_text(json.dumps(rc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(tmp_c, cfg_p)
            except Exception as exc:
                log.warning("Không cập nhật được %s: %s", cfg_p, exc)
        pr_ok, _ = _read_proton_auth_info()
        if pr_ok and not (REG_DIR / "logs" / "STOP-MXFREE").exists():
            subprocess.run(["systemctl", "restart", REG_UNIT, "--no-block"], timeout=10)
    else:
        # Đồng bộ vào config.json của reg & restart reg
        subprocess.run(["bash", "/opt/may-goi/cai-ban.sh", "reg"], timeout=60, capture_output=True)
    with _SHOPMAIL_CACHE_LOCK:
        _SHOPMAIL_CACHE["ts"] = 0.0
    extra = ""
    if IS_ISOLATED:
        pr_ok, _ = _read_proton_auth_info()
        extra = " (hãy nhập thêm ProtonVPN bên dưới rồi bấm Bật Reg)" if not pr_ok else " và đã nạp lại Auto-Reg!"
    else:
        extra = " và nạp lại dịch vụ reg!"
    return {
        "ok": True,
        "balance": bal,
        "email": email,
        "message": f"Đã cập nhật khoá ShopMailMMO ({email}, số dư {bal:,}đ){extra}",
    }


def _act_update_proton_auth(body: dict[str, Any]) -> dict[str, Any]:
    if not PROTON_AUTH_FILE:
        return {"ok": False, "error": "Cụm này đang dùng kho Proton hệ thống, không dùng tệp auth đơn lẻ"}
    user = str(body.get("username") or "").strip()
    pwd = str(body.get("password") or "").strip()
    lanes_raw = body.get("lanes")
    lanes = _read_reg_lanes()
    if lanes_raw is not None and str(lanes_raw).strip() != "":
        try:
            lanes = max(1, min(MAX_REG_LANES, int(lanes_raw)))
        except (TypeError, ValueError):
            pass

    if user or pwd:
        if not user or not pwd:
            return {"ok": False, "error": "Cần nhập đủ cả OpenVPN Username và Password của ProtonVPN"}
        if any(c in "\r\n" for c in user + pwd):
            return {"ok": False, "error": "Username/Password không được chứa ký tự xuống dòng"}
        PROTON_AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(PROTON_AUTH_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"{user}\n{pwd}\n")

    REG_DIR.mkdir(parents=True, exist_ok=True)
    (REG_DIR / "so-lan").write_text(f"{lanes}\n", encoding="utf-8")

    pr_ok, masked = _read_proton_auth_info()
    sm_ok = len(_read_shopmail_key()) >= 10
    restarted = False
    if pr_ok and sm_ok and not (REG_DIR / "logs" / "STOP-MXFREE").exists():
        subprocess.run(["systemctl", "restart", REG_UNIT, "--no-block"], timeout=10)
        restarted = True
    msg = f"Đã lưu cấu hình ProtonVPN ({masked or 'giữ nguyên'}) · {lanes} làn reg song song."
    if restarted:
        msg += " Đang khởi động lại Auto-Reg!"
    elif not sm_ok:
        msg += " Hãy nhập thêm API Key ShopMailMMO rồi bấm Bật Reg."
    elif (REG_DIR / "logs" / "STOP-MXFREE").exists():
        msg += " Bấm '▶ Bật lại Reg' để bắt đầu tự động tạo tài khoản!"
    return {"ok": True, "proton_configured": pr_ok, "lanes": lanes, "message": msg}


def _parse_cookie_header(raw_ck: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in str(raw_ck or "").split(";"):
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out


def _act_import_cookies(body: dict[str, Any]) -> dict[str, Any]:
    if not IS_ISOLATED:
        return {"ok": False, "error": "Tính năng nạp cookie trực tiếp chỉ bật trên cụm riêng (luồng chính dùng Muse2API / Hub)"}
    raw = str(body.get("batch") or "").strip()
    if not raw:
        return {"ok": False, "error": "Chưa dán danh sách cookie (email|cookie mỗi dòng)"}
    items: list[dict[str, Any]] = []
    skipped = 0
    for idx, line in enumerate(raw.splitlines(), start=1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "|" in s:
            lbl, ck_s = s.split("|", 1)
            lbl = lbl.strip().lower()
            ck = _parse_cookie_header(ck_s)
        else:
            ck = _parse_cookie_header(s)
            lbl = f"manual_{hashlib.sha1(s.encode('utf-8')).hexdigest()[:10]}@manual.local"
        if not ck.get("hatch_sess"):
            skipped += 1
            continue
        items.append({"label": lbl or f"manual_{idx}@manual.local", "cookies": ck, "expires": {}})
    if not items:
        return {"ok": False, "error": f"Không tìm thấy dòng cookie hợp lệ nào có hatch_sess (bỏ qua {skipped} dòng)"}
    added, updated = _upsert_isolated_accounts(items, note_tag="manual-cookie")
    try:
        vh = _local_healthz(VNOISE_PORT, "/healthz")
        if isinstance(vh, dict) and int(vh.get("dang") or 0) == 0:
            subprocess.run(["systemctl", "restart", VNOISE_UNIT], timeout=15)
    except Exception:
        pass
    return {
        "ok": True,
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "message": f"Đã nạp {added} TK mới + cập nhật {updated} TK vào kho Video riêng (bỏ qua {skipped} dòng thiếu hatch_sess)!",
    }


def _act_restart_service(unit: str, force: bool = False) -> dict[str, Any]:
    u = str(unit or "").strip()
    if u not in ALLOWED_RESTART_UNITS:
        return {"ok": False, "error": f"Không được phép restart dịch vụ: {u}"}
    if u == VNOISE_UNIT and not force:
        vh = _local_healthz(VNOISE_PORT, "/healthz")
        dang = int(vh.get("dang") or 0)
        if dang > 0:
            return {
                "ok": False,
                "in_flight": dang,
                "error": f"Đang có {dang} video render trên cổng này! Chờ về 0 hoặc tích xác nhận ép restart.",
            }
    r = subprocess.run(["systemctl", "restart", u], capture_output=True, text=True, timeout=25)
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or r.stdout or "Restart thất bại")[:200]}
    return {"ok": True, "message": f"Đã restart dịch vụ {u}"}


# ─────────────────────────────────────────────────────────────────────────────
# HTTP Server Handler
# ─────────────────────────────────────────────────────────────────────────────
class DashHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s - " + fmt, self.address_string(), *args)

    def _client_ip(self) -> str:
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return xff or self.client_address[0]

    def _is_authed(self) -> bool:
        # 1) Header X-Dash-Key (cho script/API nội bộ)
        hk = (self.headers.get("X-Dash-Key") or "").strip()
        if hk and hmac.compare_digest(hk, _read_dash_key()):
            return True
        # 2) Signed HttpOnly session cookie
        raw_ck = self.headers.get("Cookie") or ""
        if not raw_ck:
            return False
        jar = http_cookies.SimpleCookie()
        try:
            jar.load(raw_ck)
        except Exception:
            return False
        m = jar.get(SESSION_COOKIE_NAME)
        return _verify_session_token(m.value if m else None)

    def _send_bytes(
        self,
        code: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        hdrs = {"Cache-Control": "no-store"}
        if extra_headers:
            hdrs.update(extra_headers)
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, raw, "application/json; charset=utf-8", hdrs)

    def _send_file(self, filename: str, content_type: str) -> None:
        p = (PUBLIC_DIR / filename).resolve()
        if not str(p).startswith(str(PUBLIC_DIR.resolve())) or not p.is_file():
            self._send_json(404, {"error": "not found"})
            return
        self._send_bytes(200, p.read_bytes(), content_type, {"Cache-Control": "no-cache"})

    def _read_json_body(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 4_194_304:
            return {}
        raw = self.rfile.read(n)
        try:
            d = json.loads(raw.decode("utf-8", errors="replace"))
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}

    def _check_login_rate_limit(self, ip: str) -> bool:
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            arr = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300.0]
            _LOGIN_FAILS[ip] = arr
            return len(arr) < 8

    def _record_login_fail(self, ip: str) -> None:
        now = time.time()
        with _LOGIN_FAIL_LOCK:
            arr = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300.0]
            arr.append(now)
            _LOGIN_FAILS[ip] = arr

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(200, {"status": "ok", "time": int(time.time())})
            return

        if path == "/login":
            if self._is_authed():
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_file("login.html", "text/html; charset=utf-8")
            return

        if path == "/login.js":
            self._send_file("login.js", "application/javascript; charset=utf-8")
            return

        if not self._is_authed():
            if path.startswith("/api/"):
                self._send_json(401, {"error": "Chưa đăng nhập hoặc phiên đã hết hạn"})
                return
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path in ("/", "/index.html"):
            self._send_file("index.html", "text/html; charset=utf-8")
            return
        if path == "/app.js":
            self._send_file("app.js", "application/javascript; charset=utf-8")
            return
        if path == "/api/overview":
            force = (qs.get("refresh", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            self._send_json(200, _build_overview(force_shopmail=force))
            return
        if path == "/api/balance-history":
            items = []
            if LEDGER_FILE.is_file():
                try:
                    lines = LEDGER_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-80:]
                    for ln in lines:
                        if ln.strip():
                            items.append(json.loads(ln))
                except Exception:
                    pass
            self._send_json(200, {"ok": True, "items": items})
            return
        if path == "/api/render/status":
            self._send_json(200, {"ok": True, **_collect_render_overview()})
            return
        if path == "/api/hub-import/status":
            self._send_json(200, {"ok": True, **_collect_hub_import_overview()})
            return
        if path == "/api/render/files":
            wh = _scan_video_warehouse(include_sha=True)
            self._send_json(200, {"ok": True, **wh})
            return
        if path == "/api/render/download":
            rel = (qs.get("path", [""])[0] or "").strip()
            fp = _safe_video_path(rel)
            if not fp or not fp.is_file():
                self._send_json(404, {"error": "Không tìm thấy tệp video"})
                return
            st = fp.stat()
            sha_idx = _load_sha_index()
            meta = sha_idx.get(rel) if isinstance(sha_idx.get(rel), dict) else None
            sha = (
                str(meta["sha256"])
                if (meta and int(meta.get("size") or 0) == st.st_size and meta.get("sha256"))
                else _sha256_file_fast(fp)
            )
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Content-Disposition", f'attachment; filename="{fp.name}"')
            self.send_header("X-File-Sha256", sha)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(fp, "rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path
        body = self._read_json_body()

        if path == "/api/auth/login":
            ip = self._client_ip()
            if not self._check_login_rate_limit(ip):
                self._send_json(429, {"ok": False, "error": "Nhập sai quá nhiều lần. Vui lòng thử lại sau 5 phút."})
                return
            supplied = str(body.get("key") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, _read_dash_key()):
                self._record_login_fail(ip)
                self._send_json(401, {"ok": False, "error": "Sai khoá truy cập quản trị!"})
                return
            tok = _make_session_token()
            is_https = (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
            sec_attr = "; Secure" if is_https else ""
            cookie_hdr = f"{SESSION_COOKIE_NAME}={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_S}{sec_attr}"
            self._send_json(200, {"ok": True}, {"Set-Cookie": cookie_hdr})
            return

        if path == "/api/auth/logout":
            cookie_hdr = f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0"
            self._send_json(200, {"ok": True}, {"Set-Cookie": cookie_hdr})
            return

        if not self._is_authed():
            self._send_json(401, {"error": "Chưa đăng nhập"})
            return

        if path == "/api/actions/reg-toggle":
            res = _act_reg_toggle(bool(body.get("paused")))
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/video-toggle":
            self._send_json(200, _act_video_toggle(bool(body.get("paused"))))
            return
        if path == "/api/actions/run-qltk":
            self._send_json(200, _act_run_qltk())
            return
        if path == "/api/actions/update-video-config":
            res = _act_update_video_config(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/update-shopmailmmo-key":
            res = _act_update_shopmailmmo_key(str(body.get("api_key") or ""))
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/update-proton-auth":
            res = _act_update_proton_auth(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/import-cookies":
            res = _act_import_cookies(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/update-mail-sources":
            res = _act_update_mail_sources(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/otpcodesms-services":
            res = _act_otpcodesms_services(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/actions/restart-service":
            res = _act_restart_service(str(body.get("unit") or ""), force=bool(body.get("force")))
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/render/config":
            saved = _save_render_cfg(body)
            self._send_json(200, {"ok": True, "config": saved, "message": "Đã lưu cấu hình Render 24/7 trên VPS!"})
            return
        if path == "/api/render/toggle":
            en = bool(body.get("enabled"))
            saved = _save_render_cfg({"enabled": en})
            if en:
                subprocess.run(["systemctl", "start", RENDER_UNIT], timeout=15)
            msg = "Đã BẬT Render Video 12s tự động 24/7 trên VPS!" if en else "Đã yêu cầu DỪNG ÊM Render VPS (đang chạy nốt video dở & nhả SP còn lại về DB)."
            self._send_json(200, {"ok": True, "enabled": en, "config": saved, "message": msg})
            return
        if path == "/api/render/release-stuck":
            res = _act_render_release_stuck()
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/render/ack-delete":
            files = body.get("files") if isinstance(body.get("files"), list) else []
            res = _act_render_ack_delete(files)
            self._send_json(200, res)
            return
        if path == "/api/hub-import/config":
            saved = _save_hub_import_cfg(body)
            self._send_json(200, {"ok": True, "config": saved, "message": "Đã lưu cấu hình kết nối hub.aptm.io.vn!"})
            return
        if path == "/api/hub-import/check":
            res = _act_hub_import_check(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/hub-import/pull":
            res = _act_hub_import_pull(body)
            self._send_json(200 if res.get("ok") else 400, res)
            return

        self._send_json(404, {"error": "Not found"})


def main() -> None:
    _ensure_dash_key()
    srv = ThreadingHTTPServer((HOST, PORT), DashHandler)
    log.info("Muse VPS Dashboard lắng nghe tại http://%s:%d (public=%s)", HOST, PORT, PUBLIC_DIR)
    srv.serve_forever()


if __name__ == "__main__":
    main()

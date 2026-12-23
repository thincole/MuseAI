"""vps_backend.py — Remote Muse VPS Gateway backend (tương thích api.kt18.shop).

Kết nối trực tiếp tới cổng video Noise độc lập trên VPS:
  - GET  <base_url>/video/healthz            -> trạng thái sống, đang chạy, trần động, kho TK
  - POST <base_url>/video/v1/videos          -> gửi job {prompt, aspect_ratio, duration, timeout, reference_image} -> 202 {id}
  - GET  <base_url>/video/v1/videos/<id>     -> poll queued | processing | completed | failed
  - GET  <base_url>/video/v1/media/<file>    -> tải trực tiếp file .mp4 về CFG.media_dir
  - POST <base_url>/v1/chat/completions      -> hỗ trợ LLM (model muse-1) khi chạy chế độ chỉ VPS

Thiết kế an toàn đa luồng cho cả 2 chế độ:
  1) `vps`          : 100% video chạy qua VPS (không cần TK local/Hub hay VPN trên máy Windows).
  2) `noise_va_vps` : Hybrid cộng gộp Noise local/Hub + VPS song song theo tỷ lệ tải thực tế,
                      tự điều phối luồng theo `/video/healthz` và tự lùi về nhau khi bên kia bận/429.
"""
from __future__ import annotations

import base64
import json
import logging
import mimetypes
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import requests
from requests.adapters import HTTPAdapter

from config import CFG

log = logging.getLogger("muse2api")

ALLOWED_ASPECTS = ("16:9", "9:16")
ALLOWED_DURATIONS = (5, 6, 8, 10, 15)

_VPS_CONFIG_FILE = os.path.join(CFG.data_dir, "vps_config.json")
_CFG_LOCK = threading.Lock()
_CFG_CACHE: dict[str, Any] | None = None

_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] | None = None
_HEALTH_CACHE_TS: float = 0.0
_HEALTH_TTL_S = 8.0

_SLOT_LOCK = threading.Lock()
_IN_FLIGHT: int = 0
_COOLDOWN_UNTIL: float = 0.0
_COOLDOWN_REASON: str = ""

_STATS_LOCK = threading.Lock()
_STATS: dict[str, Any] = {
    "ok": 0,
    "fail": 0,
    "rate_limited_429": 0,
    "total_wall_s": 0.0,
    "last_error": "",
    "last_ok_at": 0,
    "last_fail_at": 0,
}

_SESSION_LOCK = threading.Lock()
_HTTP_SESSION: requests.Session | None = None

_REFUSAL_HINT_RE = re.compile(
    r"chỉ phản hồi văn bản|từ chối nội dung|content policy|cannot generate|refus|violat|"
    r"không thể tạo video|không thể xử lý yêu cầu này",
    re.I,
)


class VpsError(Exception):
    """Lỗi gọi VPS Muse API.

    loai:
      auth        : 401/403 sai Bearer key
      rate_limit  : 429 VPS đang đầy trần hoặc tạm hết TK rảnh
      unavailable : 503 cổng VPS đang tạm tắt (TAT_VIDEO_NOISE) hoặc mất kết nối
      bad_request : 400/413 tham số không hợp lệ (prompt/ảnh)
      refusal     : VPS/Muse chỉ phản hồi văn bản / từ chối nội dung
      timeout     : hết thời gian chờ tạo video
      temp        : lỗi mạng/5xx tạm thời -> có thể thử lại hoặc fallback
      failed      : lỗi tạo video khác từ phía VPS
      disabled    : chưa cấu hình URL/Key hoặc VPS đang tắt
    """

    def __init__(self, loai: str, message: str, ma_http: int | None = None):
        super().__init__(message)
        self.loai = loai
        self.ma_http = ma_http


def _get_session() -> requests.Session:
    global _HTTP_SESSION
    with _SESSION_LOCK:
        if _HTTP_SESSION is None:
            s = requests.Session()
            s.trust_env = False  # không bị kéo nhầm HTTP_PROXY local của app
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=96)
            s.mount("http://", adapter)
            s.mount("https://", adapter)
            _HTTP_SESSION = s
        return _HTTP_SESSION


def _clean_base_url(url: str | None) -> str:
    s = str(url or "").strip().rstrip("/")
    if not s:
        return ""
    if "://" not in s:
        s = "https://" + s
    # Nếu người dùng dán nhầm cả /video hoặc /video/v1/videos thì tự cắt về gốc domain
    for suffix in ("/video/v1/videos", "/video/healthz", "/video/v1", "/video"):
        if s.lower().endswith(suffix):
            s = s[: -len(suffix)].rstrip("/")
    return s


def mask_api_key(key: str | None) -> str:
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) <= 10:
        return "***"
    return f"{k[:6]}...{k[-4:]}"


def _env_default_config() -> dict[str, Any]:
    url = _clean_base_url(os.environ.get("MUSE_VPS_URL", getattr(CFG, "vps_url", "")))
    key = str(os.environ.get("MUSE_VPS_KEY", getattr(CFG, "vps_api_key", "")) or "").strip()
    try:
        max_c = int(os.environ.get("MUSE_VPS_MAX_CONCURRENCY", str(getattr(CFG, "vps_max_concurrency", 0))) or 0)
    except (TypeError, ValueError):
        max_c = 0
    try:
        timeout_s = int(os.environ.get("MUSE_VPS_TIMEOUT", str(getattr(CFG, "vps_timeout", 300))) or 300)
    except (TypeError, ValueError):
        timeout_s = 300
    env_en = str(os.environ.get("MUSE_VPS_ENABLED", "1")).strip().lower()
    enabled = env_en not in ("0", "false", "off", "no")
    return {
        "base_url": url,
        "api_key": key,
        "max_concurrency": max(0, min(120, max_c)),
        "timeout_s": max(120, min(600, timeout_s)),
        "enabled": enabled,
    }


def _load_config_unlocked() -> dict[str, Any]:
    global _CFG_CACHE
    if _CFG_CACHE is not None:
        return dict(_CFG_CACHE)
    cfg = _env_default_config()
    if os.path.isfile(_VPS_CONFIG_FILE):
        try:
            with open(_VPS_CONFIG_FILE, encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                if "base_url" in saved and str(saved.get("base_url") or "").strip():
                    cfg["base_url"] = _clean_base_url(saved.get("base_url"))
                if "api_key" in saved and str(saved.get("api_key") or "").strip():
                    cfg["api_key"] = str(saved.get("api_key")).strip()
                if "max_concurrency" in saved and saved.get("max_concurrency") is not None:
                    try:
                        cfg["max_concurrency"] = max(0, min(120, int(saved["max_concurrency"])))
                    except (TypeError, ValueError):
                        pass
                if "timeout_s" in saved and saved.get("timeout_s") is not None:
                    try:
                        cfg["timeout_s"] = max(120, min(600, int(saved["timeout_s"])))
                    except (TypeError, ValueError):
                        pass
                if "enabled" in saved and saved.get("enabled") is not None:
                    cfg["enabled"] = bool(saved["enabled"])
        except Exception as exc:
            log.warning("⚠️ [VPS] Không đọc được %s: %s", _VPS_CONFIG_FILE, exc)
    _CFG_CACHE = dict(cfg)
    return dict(cfg)


def get_config(mask_secret: bool = False) -> dict[str, Any]:
    with _CFG_LOCK:
        cfg = _load_config_unlocked()
    configured = bool(cfg.get("base_url") and cfg.get("api_key"))
    if mask_secret:
        out = dict(cfg)
        raw_k = out.pop("api_key", "")
        out["api_key_set"] = bool(raw_k)
        out["api_key_masked"] = mask_api_key(raw_k)
        out["configured"] = configured
        return out
    cfg["configured"] = configured
    return cfg


def save_config(patch: dict[str, Any]) -> dict[str, Any]:
    global _CFG_CACHE, _HEALTH_CACHE, _HEALTH_CACHE_TS, _COOLDOWN_UNTIL, _COOLDOWN_REASON
    with _CFG_LOCK:
        cur = _load_config_unlocked()
        if "base_url" in patch and patch["base_url"] is not None:
            cur["base_url"] = _clean_base_url(patch["base_url"])
        if "api_key" in patch and patch["api_key"] is not None:
            new_k = str(patch["api_key"]).strip()
            # Chỉ ghi đè nếu người dùng nhập key mới thật (không phải chuỗi rỗng hoặc mask)
            if new_k and "..." not in new_k and new_k != "***":
                cur["api_key"] = new_k
        if patch.get("clear_api_key"):
            cur["api_key"] = ""
        if "max_concurrency" in patch and patch["max_concurrency"] is not None:
            try:
                cur["max_concurrency"] = max(0, min(120, int(patch["max_concurrency"])))
            except (TypeError, ValueError):
                pass
        if "timeout_s" in patch and patch["timeout_s"] is not None:
            try:
                cur["timeout_s"] = max(120, min(600, int(patch["timeout_s"])))
            except (TypeError, ValueError):
                pass
        if "enabled" in patch and patch["enabled"] is not None:
            cur["enabled"] = bool(patch["enabled"])
        os.makedirs(CFG.data_dir, exist_ok=True)
        tmp = _VPS_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, indent=2, ensure_ascii=False)
        os.replace(tmp, _VPS_CONFIG_FILE)
        _CFG_CACHE = dict(cur)
    with _HEALTH_LOCK:
        _HEALTH_CACHE = None
        _HEALTH_CACHE_TS = 0.0
    with _SLOT_LOCK:
        _COOLDOWN_UNTIL = 0.0
        _COOLDOWN_REASON = ""
    log.info(
        "🌐 [VPS] Đã lưu cấu hình VPS: url=%s, enabled=%s, max_concurrency=%s (0=auto), timeout=%ss",
        cur.get("base_url") or "(trống)",
        cur.get("enabled"),
        cur.get("max_concurrency"),
        cur.get("timeout_s"),
    )
    return get_config(mask_secret=True)


def is_configured() -> bool:
    cfg = get_config(mask_secret=False)
    return bool(cfg.get("enabled") and cfg.get("base_url") and cfg.get("api_key"))


def _auth_headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }


def _compute_effective_limit(cfg: dict[str, Any], health: dict[str, Any] | None) -> int:
    if not cfg.get("enabled") or not cfg.get("base_url") or not cfg.get("api_key"):
        return 0
    if not health or not health.get("online"):
        return 0
    if health.get("tat"):
        return 0
    tk_ranh = max(0, int(health.get("tk_ranh") or 0))
    dang = max(0, int(health.get("dang") or 0))
    tran = max(0, int(health.get("tran") or 0))
    tk_total_slots = tk_ranh + dang
    if tk_total_slots <= 0:
        return 0
    if health.get("dan_can"):
        cap = 1
    else:
        user_max = int(cfg.get("max_concurrency") or 0)
        if user_max > 0:
            cap = min(user_max, tk_total_slots)
        else:
            # 0 = Tự động theo trần sống `tran` (tự điều chỉnh 2..60 trên VPS)
            cap = min(tran if tran > 0 else 12, tk_total_slots)
    with _SLOT_LOCK:
        local_busy = _IN_FLIGHT
    other_busy = max(0, dang - local_busy)
    return max(0, cap - other_busy)


def _fetch_health_live(base_url: str, api_key: str, timeout: float = 5.0) -> dict[str, Any]:
    t0 = time.monotonic()
    url = f"{base_url}/video/healthz"
    try:
        r = _get_session().get(url, headers=_auth_headers(api_key), timeout=timeout)
        lat_ms = int((time.monotonic() - t0) * 1000)
        if r.status_code in (401, 403):
            return {
                "online": False,
                "auth_ok": False,
                "status": "auth_error",
                "http_status": r.status_code,
                "latency_ms": lat_ms,
                "error": f"Sai API Key VPS (HTTP {r.status_code})",
                "checked_at": time.time(),
            }
        if r.status_code != 200:
            return {
                "online": False,
                "auth_ok": True,
                "status": "http_error",
                "http_status": r.status_code,
                "latency_ms": lat_ms,
                "error": f"VPS /video/healthz trả HTTP {r.status_code}",
                "checked_at": time.time(),
            }
        d = r.json() if r.content else {}
        if not isinstance(d, dict):
            d = {}
        return {
            "online": True,
            "auth_ok": True,
            "status": str(d.get("status") or "ok"),
            "http_status": 200,
            "latency_ms": lat_ms,
            "dang": int(d.get("dang") or 0),
            "tran": int(d.get("tran") or 0),
            "tran_dieu": int(d.get("tran_dieu") or d.get("tran") or 0),
            "tat": bool(d.get("tat")),
            "tk_du": int(d.get("tk_du") or 0),
            "tk_ranh": int(d.get("tk_ranh") or 0),
            "tk_nghi_chuoi": int(d.get("tk_nghi_chuoi") or 0),
            "dan_can": bool(d.get("dan_can")),
            "tu_dieu": bool(d.get("tu_dieu")),
            "ly_do": str(d.get("ly_do") or ""),
            "error": "",
            "checked_at": time.time(),
        }
    except Exception as exc:
        return {
            "online": False,
            "auth_ok": False,
            "status": "unreachable",
            "http_status": 0,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "error": f"Không kết nối được VPS: {type(exc).__name__}: {str(exc)[:120]}",
            "checked_at": time.time(),
        }


def get_health(force: bool = False) -> dict[str, Any]:
    global _HEALTH_CACHE, _HEALTH_CACHE_TS
    cfg = get_config(mask_secret=False)
    configured = bool(cfg.get("base_url") and cfg.get("api_key"))
    if not configured:
        return {
            "configured": False,
            "enabled": bool(cfg.get("enabled")),
            "online": False,
            "auth_ok": False,
            "status": "unconfigured",
            "dang": 0,
            "tran": 0,
            "tat": False,
            "tk_du": 0,
            "tk_ranh": 0,
            "dan_can": False,
            "in_flight_local": get_in_flight(),
            "effective_limit": 0,
            "available_slots": 0,
            "cooldown_remaining_s": 0.0,
            "error": "Chưa cấu hình URL hoặc API Key VPS",
        }
    if not cfg.get("enabled"):
        return {
            "configured": True,
            "enabled": False,
            "online": False,
            "auth_ok": False,
            "status": "disabled",
            "dang": 0,
            "tran": 0,
            "tat": False,
            "tk_du": 0,
            "tk_ranh": 0,
            "dan_can": False,
            "in_flight_local": get_in_flight(),
            "effective_limit": 0,
            "available_slots": 0,
            "cooldown_remaining_s": 0.0,
            "error": "VPS đang tạm tắt trong cấu hình",
        }

    now = time.monotonic()
    with _HEALTH_LOCK:
        if not force and _HEALTH_CACHE is not None and (now - _HEALTH_CACHE_TS) < _HEALTH_TTL_S:
            h = dict(_HEALTH_CACHE)
        else:
            h = None
    if h is None:
        h = _fetch_health_live(cfg["base_url"], cfg["api_key"], timeout=5.0)
        with _HEALTH_LOCK:
            _HEALTH_CACHE = dict(h)
            _HEALTH_CACHE_TS = time.monotonic()

    eff = _compute_effective_limit(cfg, h)
    with _SLOT_LOCK:
        local_busy = _IN_FLIGHT
        cd_rem = max(0.0, _COOLDOWN_UNTIL - time.monotonic())
        cd_reason = _COOLDOWN_REASON if cd_rem > 0 else ""
    h.update(
        {
            "configured": True,
            "enabled": True,
            "in_flight_local": local_busy,
            "effective_limit": eff,
            "available_slots": max(0, eff - local_busy) if cd_rem <= 0 else 0,
            "cooldown_remaining_s": round(cd_rem, 1),
            "cooldown_reason": cd_reason,
            "max_concurrency_setting": int(cfg.get("max_concurrency") or 0),
        }
    )
    return h


def test_connection(base_url: str | None = None, api_key: str | None = None) -> dict[str, Any]:
    cfg = get_config(mask_secret=False)
    url = _clean_base_url(base_url) if base_url else cfg.get("base_url", "")
    key = str(api_key).strip() if (api_key and "..." not in str(api_key) and str(api_key) != "***") else cfg.get("api_key", "")
    if not url or not key:
        return {"ok": False, "error": "Thiếu địa chỉ VPS (URL) hoặc API Key"}
    h = _fetch_health_live(url, key, timeout=8.0)
    eff = _compute_effective_limit({**cfg, "base_url": url, "api_key": key, "enabled": True}, h)
    h["ok"] = bool(h.get("online") and h.get("auth_ok"))
    h["effective_limit"] = eff
    h["base_url"] = url
    # Nếu test đúng URL/key đang lưu thì cập nhật luôn cache
    if url == cfg.get("base_url") and key == cfg.get("api_key"):
        with _HEALTH_LOCK:
            global _HEALTH_CACHE, _HEALTH_CACHE_TS
            _HEALTH_CACHE = dict(h)
            _HEALTH_CACHE_TS = time.monotonic()
    return h


def get_in_flight() -> int:
    with _SLOT_LOCK:
        return _IN_FLIGHT


def get_effective_limit(force_health: bool = False) -> int:
    h = get_health(force=force_health)
    return int(h.get("effective_limit") or 0)


def cooldown_remaining() -> float:
    with _SLOT_LOCK:
        return max(0.0, _COOLDOWN_UNTIL - time.monotonic())


def record_cooldown(seconds: float, reason: str = "") -> None:
    global _COOLDOWN_UNTIL, _COOLDOWN_REASON
    with _SLOT_LOCK:
        until = time.monotonic() + max(1.0, float(seconds))
        if until > _COOLDOWN_UNTIL:
            _COOLDOWN_UNTIL = until
            _COOLDOWN_REASON = reason


def utilization() -> tuple[int, int, float]:
    """Trả về (in_flight_local, effective_limit, ratio)."""
    lim = get_effective_limit()
    with _SLOT_LOCK:
        busy = _IN_FLIGHT
        cd_rem = max(0.0, _COOLDOWN_UNTIL - time.monotonic())
    if lim <= 0 or cd_rem > 0:
        return busy, lim, 999.0
    return busy, lim, busy / float(lim)


def try_acquire_slot(ignore_cooldown: bool = False) -> bool:
    """Chiếm 1 slot gửi job sang VPS (không block). Trả True nếu chiếm được."""
    global _IN_FLIGHT
    lim = get_effective_limit()
    if lim <= 0:
        return False
    with _SLOT_LOCK:
        if not ignore_cooldown and time.monotonic() < _COOLDOWN_UNTIL:
            return False
        if _IN_FLIGHT >= lim:
            return False
        _IN_FLIGHT += 1
        return True


def release_slot() -> None:
    global _IN_FLIGHT
    with _SLOT_LOCK:
        _IN_FLIGHT = max(0, _IN_FLIGHT - 1)


def get_vps_stats() -> dict[str, Any]:
    h = get_health(force=False)
    with _STATS_LOCK:
        st = dict(_STATS)
    ok_cnt = int(st.get("ok") or 0)
    avg_w = round(float(st.get("total_wall_s") or 0.0) / ok_cnt, 1) if ok_cnt > 0 else 0.0
    return {
        "ok": ok_cnt,
        "fail": int(st.get("fail") or 0),
        "rate_limited_429": int(st.get("rate_limited_429") or 0),
        "avg_wall_s": avg_w,
        "last_error": st.get("last_error") or "",
        "last_ok_at": int(st.get("last_ok_at") or 0),
        "last_fail_at": int(st.get("last_fail_at") or 0),
        "in_flight": get_in_flight(),
        "effective_limit": int(h.get("effective_limit") or 0),
        "online": bool(h.get("online")),
        "tk_du": int(h.get("tk_du") or 0),
        "tk_ranh": int(h.get("tk_ranh") or 0),
        "tran": int(h.get("tran") or 0),
        "dang": int(h.get("dang") or 0),
        "tat": bool(h.get("tat")),
        "dan_can": bool(h.get("dan_can")),
        "cooldown_remaining_s": float(h.get("cooldown_remaining_s") or 0.0),
    }


def _record_stat(ok: bool, wall_s: float = 0.0, err: str = "", is_429: bool = False) -> None:
    with _STATS_LOCK:
        if ok:
            _STATS["ok"] += 1
            _STATS["total_wall_s"] += max(0.0, float(wall_s))
            _STATS["last_ok_at"] = int(time.time())
        else:
            if is_429:
                _STATS["rate_limited_429"] += 1
            else:
                _STATS["fail"] += 1
                _STATS["last_fail_at"] = int(time.time())
            if err:
                _STATS["last_error"] = str(err)[:200]


# ─────────────────────────────────────────────────────────────────────────────
# Chuẩn hoá đầu vào theo đúng quy ước /opt/muse-video-noise/video_noise.py
# ─────────────────────────────────────────────────────────────────────────────
def normalize_aspect_ratio(aspect_ratio: str | None = None, size: str | None = None) -> str:
    """VPS chỉ nhận chính xác '16:9' hoặc '9:16'."""
    combined = f"{aspect_ratio or ''} {size or ''}".strip().lower()
    if any(k in combined for k in ("9:16", "9/16", "portrait", "竖屏", "dọc", "720x1280", "1080x1920")):
        return "9:16"
    return "16:9"


def normalize_duration(duration: int | float | None = None) -> int:
    """VPS chỉ nhận chính xác một trong (5, 6, 8, 10, 15). Mặc định 8."""
    try:
        val = int(round(float(duration))) if duration is not None else 8
    except (TypeError, ValueError):
        return 8
    if val in ALLOWED_DURATIONS:
        return val
    return min(ALLOWED_DURATIONS, key=lambda x: (abs(x - val), x))


def _guess_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return fallback


def normalize_reference_image(ref: str | None) -> str | None:
    """Chuẩn hoá reference_image sang data URL base64 (`data:image/...;base64,...`) cho VPS."""
    if not ref:
        return None
    s = str(ref).strip()
    if not s:
        return None
    low = s.lower()
    if low.startswith("data:image/") and ";base64," in low:
        return s
    if low.startswith(("http://", "https://")):
        try:
            r = _get_session().get(s, timeout=15)
            r.raise_for_status()
            raw = r.content
            if len(raw) < 100 or len(raw) > 20 * 1024 * 1024:
                raise VpsError("bad_request", f"Ảnh tham chiếu tải từ URL có kích thước không hợp lệ ({len(raw)} B)")
            ct = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            mime = ct if ct.startswith("image/") else _guess_image_mime(raw)
            return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        except VpsError:
            raise
        except Exception as exc:
            raise VpsError("temp", f"Không tải được ảnh tham chiếu cho VPS: {exc}") from None
    if os.path.isfile(s):
        try:
            raw = Path(s).read_bytes()
            if len(raw) < 100 or len(raw) > 20 * 1024 * 1024:
                raise VpsError("bad_request", f"Tệp ảnh tham chiếu có kích thước không hợp lệ ({len(raw)} B)")
            mt, _ = mimetypes.guess_type(s)
            mime = mt if (mt and mt.startswith("image/")) else _guess_image_mime(raw)
            return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        except VpsError:
            raise
        except Exception as exc:
            raise VpsError("bad_request", f"Không đọc được ảnh tham chiếu cục bộ: {exc}") from None
    # Chuỗi base64 trần không có tiền tố data URL
    try:
        raw = base64.b64decode(s, validate=False)
        if len(raw) >= 100:
            mime = _guess_image_mime(raw)
            return f"data:{mime};base64,{s}"
    except Exception:
        pass
    raise VpsError("bad_request", "Định dạng reference_image không hỗ trợ cho VPS")


def _extract_error_msg(resp: requests.Response) -> str:
    try:
        d = resp.json()
        if isinstance(d, dict):
            return str(d.get("error") or d.get("detail") or d.get("message") or resp.text[:160])
    except Exception:
        pass
    return (resp.text or f"HTTP {resp.status_code}")[:160]


# ─────────────────────────────────────────────────────────────────────────────
# Gọi tạo video trọn gói: POST -> Poll -> Download .mp4
# ─────────────────────────────────────────────────────────────────────────────
def tao_video_vps(
    prompt: str,
    dst_path: str,
    *,
    aspect_ratio: str | None = None,
    size: str | None = None,
    duration: int | float | None = None,
    reference_image: str | None = None,
    timeout: float | None = None,
    on_progress: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Gửi yêu cầu tạo video sang VPS, chờ hoàn tất và tải .mp4 về `dst_path`."""
    cfg = get_config(mask_secret=False)
    if not cfg.get("enabled") or not cfg.get("base_url") or not cfg.get("api_key"):
        raise VpsError("disabled", "Chưa cấu hình hoặc đang tắt kết nối VPS Muse")

    base_url = cfg["base_url"]
    api_key = cfg["api_key"]
    headers = _auth_headers(api_key)
    raw_prompt = str(prompt or "").strip()
    if not raw_prompt:
        raise VpsError("bad_request", "Prompt tạo video rỗng")

    ar = normalize_aspect_ratio(aspect_ratio, size)
    dur = normalize_duration(duration)
    ref_data_url = normalize_reference_image(reference_image) if reference_image else None

    default_to = float(cfg.get("timeout_s") or 300)
    eff_timeout = max(120.0, min(600.0, float(timeout or default_to)))
    t0 = time.monotonic()
    deadline = t0 + eff_timeout

    payload: dict[str, Any] = {
        "prompt": raw_prompt,
        "aspect_ratio": ar,
        "duration": dur,
        "timeout": int(eff_timeout),
    }
    if ref_data_url:
        payload["reference_image"] = ref_data_url

    sess = _get_session()

    # 1) POST /video/v1/videos
    try:
        r_post = sess.post(
            f"{base_url}/video/v1/videos",
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=(12, 30),
        )
    except requests.RequestException as exc:
        record_cooldown(15.0, "Lỗi kết nối VPS")
        _record_stat(False, err=f"POST lỗi mạng: {exc}")
        raise VpsError("unavailable", f"Lỗi kết nối tới VPS ({type(exc).__name__}): {str(exc)[:120]}") from None

    if r_post.status_code in (401, 403):
        msg = _extract_error_msg(r_post)
        _record_stat(False, err=f"HTTP {r_post.status_code}: {msg}")
        raise VpsError("auth", f"VPS từ chối xác thực (HTTP {r_post.status_code}): {msg}", r_post.status_code)
    if r_post.status_code == 429:
        msg = _extract_error_msg(r_post)
        record_cooldown(8.0, f"VPS 429: {msg[:60]}")
        _record_stat(False, err=msg, is_429=True)
        raise VpsError("rate_limit", f"VPS đang đầy việc/chưa có TK rảnh (429): {msg}", 429)
    if r_post.status_code == 503:
        msg = _extract_error_msg(r_post)
        record_cooldown(25.0, f"VPS 503: {msg[:60]}")
        _record_stat(False, err=msg)
        raise VpsError("unavailable", f"Cổng video VPS đang tạm tắt (503): {msg}", 503)
    if r_post.status_code in (400, 413, 422):
        msg = _extract_error_msg(r_post)
        _record_stat(False, err=msg)
        raise VpsError("bad_request", f"VPS từ chối yêu cầu ({r_post.status_code}): {msg}", r_post.status_code)
    if r_post.status_code not in (200, 201, 202):
        msg = _extract_error_msg(r_post)
        record_cooldown(10.0, f"VPS HTTP {r_post.status_code}")
        _record_stat(False, err=msg)
        raise VpsError("temp", f"VPS trả lỗi HTTP {r_post.status_code}: {msg}", r_post.status_code)

    try:
        post_data = r_post.json()
    except ValueError:
        _record_stat(False, err="VPS POST không trả JSON")
        raise VpsError("temp", "VPS POST /video/v1/videos không trả JSON hợp lệ") from None

    tid = str(post_data.get("id") or post_data.get("task_id") or "").strip()
    if not tid:
        _record_stat(False, err="VPS POST thiếu task id")
        raise VpsError("temp", f"VPS không trả về task id: {str(post_data)[:120]}")

    log.info("🌐 [VPS] Đã gửi job %s (%s, %ds, ref=%s)", tid, ar, dur, "có" if ref_data_url else "không")
    if on_progress:
        try:
            on_progress(22)
        except Exception:
            pass

    # 2) Poll GET /video/v1/videos/<tid>
    poll_url = f"{base_url}/video/v1/videos/{urllib.parse.quote(tid, safe='')}"
    net_err_streak = 0
    remote_filename = ""
    vps_account = ""
    first_wait = True

    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise VpsError("failed", "Tác vụ đã bị huỷ")
        rem = deadline - time.monotonic()
        if rem <= 0:
            _record_stat(False, err=f"Hết giờ chờ VPS ({int(eff_timeout)}s)")
            raise VpsError("timeout", f"Hết thời gian chờ VPS tạo video ({int(eff_timeout)}s, task {tid})")

        wait_s = min(4.0 if first_wait else 3.0, rem)
        first_wait = False
        if cancel_event is not None:
            if cancel_event.wait(wait_s):
                raise VpsError("failed", "Tác vụ đã bị huỷ")
        else:
            time.sleep(wait_s)

        elapsed = time.monotonic() - t0
        if on_progress:
            try:
                pct = min(92, max(24, int(22 + elapsed * 0.85)))
                on_progress(pct)
            except Exception:
                pass

        try:
            r_poll = sess.get(poll_url, headers=headers, timeout=(10, 20))
            net_err_streak = 0
        except requests.RequestException as exc:
            net_err_streak += 1
            if net_err_streak >= 5:
                _record_stat(False, err=f"Mất kết nối khi poll VPS: {exc}")
                raise VpsError("temp", f"Mất kết nối khi chờ kết quả VPS ({tid}): {str(exc)[:100]}") from None
            continue

        if r_poll.status_code == 404:
            _record_stat(False, err=f"VPS không thấy task {tid} (404)")
            raise VpsError("temp", f"VPS không tìm thấy tác vụ {tid} (có thể VPS vừa khởi động lại)", 404)
        if r_poll.status_code in (401, 403):
            raise VpsError("auth", f"VPS từ chối xác thực khi poll (HTTP {r_poll.status_code})", r_poll.status_code)
        if r_poll.status_code >= 500:
            net_err_streak += 1
            if net_err_streak >= 5:
                _record_stat(False, err=f"VPS poll HTTP {r_poll.status_code}")
                raise VpsError("temp", f"VPS báo lỗi {r_poll.status_code} khi kiểm tra tiến độ", r_poll.status_code)
            continue

        try:
            pdata = r_poll.json()
        except ValueError:
            continue

        st = str(pdata.get("status") or "").strip().lower()
        vps_account = str(pdata.get("account") or vps_account or "")

        if st in ("completed", "succeeded", "success", "done"):
            res_obj = pdata.get("result") if isinstance(pdata.get("result"), dict) else {}
            remote_filename = str(res_obj.get("filename") or "").strip()
            if not remote_filename:
                raw_url = str(pdata.get("url") or res_obj.get("url") or "").strip()
                if raw_url:
                    remote_filename = raw_url.rstrip("/").rsplit("/", 1)[-1]
            if not remote_filename:
                _record_stat(False, err="VPS completed nhưng thiếu filename")
                raise VpsError("failed", f"VPS báo hoàn tất nhưng thiếu tên tệp video ({tid})")
            break

        if st == "failed":
            err_txt = str(pdata.get("error") or "VPS tạo video thất bại").strip()
            low_e = err_txt.lower()
            if _REFUSAL_HINT_RE.search(err_txt):
                _record_stat(False, err=err_txt)
                raise VpsError("refusal", f"Muse chỉ phản hồi văn bản (VPS): {err_txt}")
            if "không có tài khoản" in low_e or "hết tk" in low_e or "429" in low_e:
                record_cooldown(10.0, err_txt[:60])
                _record_stat(False, err=err_txt, is_429=True)
                raise VpsError("rate_limit", f"VPS tạm hết tài khoản rảnh: {err_txt}", 429)
            _record_stat(False, err=err_txt)
            raise VpsError("failed", f"VPS tạo video thất bại ({tid}): {err_txt}")

    # 3) Download GET /video/v1/media/<remote_filename>
    if on_progress:
        try:
            on_progress(95)
        except Exception:
            pass

    media_url = f"{base_url}/video/v1/media/{urllib.parse.quote(remote_filename, safe='')}"
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    tmp_path = dst_path + ".vps_part"
    written = 0
    head_bytes = b""

    try:
        with sess.get(media_url, headers=headers, stream=True, timeout=(12, 90)) as r_dl:
            if r_dl.status_code != 200:
                msg = _extract_error_msg(r_dl)
                _record_stat(False, err=f"Tải mp4 HTTP {r_dl.status_code}")
                raise VpsError("temp", f"Không tải được tệp video từ VPS (HTTP {r_dl.status_code}): {msg}", r_dl.status_code)
            with open(tmp_path, "wb") as fout:
                for chunk in r_dl.iter_content(chunk_size=131072):
                    if not chunk:
                        continue
                    if len(head_bytes) < 16:
                        head_bytes += chunk[: 16 - len(head_bytes)]
                    fout.write(chunk)
                    written += len(chunk)
        if written < 50_000 or (len(head_bytes) >= 8 and head_bytes[4:8] != b"ftyp"):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            _record_stat(False, err=f"Tệp tải về không hợp lệ ({written} B)")
            raise VpsError("failed", f"Tệp video tải từ VPS không hợp lệ ({written} bytes)")
        os.replace(tmp_path, dst_path)
    except VpsError:
        raise
    except Exception as exc:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        _record_stat(False, err=f"Lỗi tải mp4 từ VPS: {exc}")
        raise VpsError("temp", f"Lỗi tải tệp mp4 từ VPS ({tid}): {str(exc)[:120]}") from None

    wall_s = round(time.monotonic() - t0, 1)
    _record_stat(True, wall_s=wall_s)
    log.info("🌐 [VPS] Video xong %s (tk=%s, %.1fs, %.2f MB)", tid, vps_account[:8] or "?", wall_s, written / (1024 * 1024))
    return {
        "path": str(dst_path),
        "filename": os.path.basename(dst_path),
        "size": written,
        "ext": ".mp4",
        "mime": "video/mp4",
        "kind": "video",
        "via": "vps",
        "wall_s": wall_s,
        "vps_task_id": tid,
        "vps_account": vps_account,
    }


def hoi_chu_vps(prompt: str, timeout: float = 120.0) -> str:
    """Gọi cổng chữ LLM trên VPS (/v1/chat/completions, model muse-1) khi chạy chế độ chỉ VPS."""
    cfg = get_config(mask_secret=False)
    if not cfg.get("enabled") or not cfg.get("base_url") or not cfg.get("api_key"):
        raise VpsError("disabled", "Chưa cấu hình hoặc đang tắt kết nối VPS Muse")
    r = _get_session().post(
        f"{cfg['base_url']}/v1/chat/completions",
        headers={**_auth_headers(cfg["api_key"]), "Content-Type": "application/json"},
        json={"model": "muse-1", "messages": [{"role": "user", "content": str(prompt or "")}]},
        timeout=(12, max(20.0, float(timeout))),
    )
    if r.status_code in (401, 403):
        raise VpsError("auth", f"VPS LLM từ chối xác thực (HTTP {r.status_code})", r.status_code)
    if r.status_code != 200:
        raise VpsError("temp", f"VPS LLM trả HTTP {r.status_code}: {_extract_error_msg(r)}", r.status_code)
    d = r.json()
    choices = d.get("choices") or []
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        if isinstance(msg, dict) and msg.get("content") is not None:
            return str(msg["content"])
    raise VpsError("failed", "VPS LLM không trả về nội dung hợp lệ")

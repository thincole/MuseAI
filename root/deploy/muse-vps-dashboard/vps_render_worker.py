#!/usr/bin/env python3
"""vps_render_worker.py — Worker tạo video Shopee 12s (8s AI + 4s Outro) chạy 24/7 ngay trên VPS kt18.shop.

Luồng hoàn toàn tự động trên VPS (không cần bật máy tính Windows):
  1. Kiểm tra cấu hình sống (/var/lib/shopapi/muse/vps-render/config.json) & ổ đĩa trống (>= min_disk_free_gb).
  2. Kiểm tra cổng video nội bộ http://127.0.0.1:18652/healthz -> chỉ nhận SP từ https://db.aptm.io.vn
     khi VPS thật sự có TK sẵn sàng (`tk_du > 0`, không `tat`, không `dan_can`).
  3. Tải ảnh SP, sinh prompt chuẩn MuseAI (`shopee_engine.build_tvc_prompt` — giống 100% V1/V2 trên Windows).
  4. Gửi job trực tiếp tới 127.0.0.1:18652/v1/videos (0 ms mạng, dùng đúng hạn mức dưỡng TK 2 vid/24h).
  5. Ghép Outro 12s (`shopee_engine.ghep_anh_12s`, mặc định `blur_card_pan_rl`) bằng FFmpeg CPU (`ultrafast`,
     giới hạn 1..6 luồng FFmpeg ưu tiên thấp để chạy mát CPU, không ảnh hưởng reg/video-noise).
  6. Lưu thành phẩm vào `/var/lib/shopapi/muse/videos/<MARKET>_V<ROUND>/<DD-MM-YYYY>/<item_id>.mp4`,
     ghi sidecar SHA-256 để máy tính Windows tải về, đối chiếu khớp size + SHA-256 rồi tự xoá trên VPS.
  7. Báo hoàn tất (`completed`) về https://db.aptm.io.vn; nếu lỗi hạ tầng/TK thì trả SP về hàng chờ (`requeue`).
"""
from __future__ import annotations

import base64
import collections
import concurrent.futures
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Ép chế độ FFmpeg CPU + không dùng SSD staging kiểu Windows trước khi import shopee_engine
os.environ.setdefault("MUSE2API_DISABLE_NVENC", "1")
os.environ.setdefault("MUSE2API_SSD_STAGING", "0")
os.environ.setdefault("MUSE2API_DISK_SPILLOVER", "0")
os.environ.setdefault("MUSE2API_FFMPEG_PRESET", "ultrafast")
os.environ.setdefault("MUSE2API_FFMPEG_CONCURRENCY", "2")

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import shopee_engine  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] vps-render: %(message)s",
)
log = logging.getLogger("vps-render")

TZ_VN = timezone(timedelta(hours=7))

STATE_ROOT = Path(os.environ.get("VPS_RENDER_HOME", "/var/lib/shopapi/muse/vps-render"))
VIDEOS_ROOT = Path(os.environ.get("VPS_VIDEOS_DIR", "/var/lib/shopapi/muse/videos"))
CONFIG_FILE = STATE_ROOT / "config.json"
STATUS_FILE = STATE_ROOT / "status.json"
STATS_FILE = STATE_ROOT / "stats.json"
SHA_INDEX_FILE = VIDEOS_ROOT / ".sha256_index.json"
TMP_DIR = STATE_ROOT / "work_tmp"

VIDEO_NOISE_BASE = os.environ.get("VPS_VIDEO_NOISE_URL", "http://127.0.0.1:18652").rstrip("/")
WORKER_ENV_FILE = Path(os.environ.get("VPS_WORKER_ENV", "/etc/shopapi/muse-worker.env"))
VIDEO_NOISE_MEDIA_DIR = Path(os.environ.get("VPS_VIDEO_NOISE_MEDIA", "/var/lib/shopapi/muse/video-noise"))
LOCKED_DB_ENV_FILE = Path(os.environ.get("VPS_LOCKED_DB_ENV", "")) if os.environ.get("VPS_LOCKED_DB_ENV") else None
MAX_THREADS_CAP = max(1, min(120, int(os.environ.get("VPS_MAX_THREADS", "120") or 120)))
MAX_FFMPEG_CAP = max(1, min(6, int(os.environ.get("VPS_MAX_FFMPEG", "6") or 6)))
MAX_WAREHOUSE_GB = max(0.0, float(os.environ.get("VPS_MAX_WAREHOUSE_GB", "0") or 0.0))
DEFAULT_CLIENT_ID = os.environ.get("VPS_DEFAULT_CLIENT_ID", "VPS-KT18").strip() or "VPS-KT18"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "db_server_url": "https://db.aptm.io.vn",
    "db_api_key": "",
    "client_id": DEFAULT_CLIENT_ID,
    "round_mode": "v2",              # "v1" | "v2" | "auto"
    "market": "PH",                  # "PH" | "VN" | "MY" | "TH" | "ID" | "SG"
    "sort_by": "commission",         # "commission" | "sold"
    "min_item_id": 1,
    "min_commission": 1.0,
    "min_sold": 0,
    "min_monthly_sold": 0,
    "min_price": 0.0,
    "max_price": None,
    "threads": 20,
    "auto_threads": True,
    "ffmpeg_concurrency": 2,
    "aspect_ratio": "9:16",
    "duration": 8,
    "lang": "ph",
    "review_style": "🎲 Random V2 (Không mặt)",
    "scene_choice": "🎲 Random",
    "outro_variant": "blur_card_pan_rl",  # "blur_card_pan_rl" | "v2_auto" | "blur_card_zoom_out" | "blur_card_pan_lr" | "diag_zoom_out" | "v1"
    "output_folder": "",                  # "" = tự động <MARKET>_V<ROUND> (vd MY_V1, PH_V2); hoặc tên thư mục riêng (vd MY, MY_V1, PH_V2)
    "group_by_date": True,                # True = chia thư mục ngày <DD-MM-YYYY>/<item_id>.mp4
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

_STOP_EVENT = threading.Event()
_SHA_LOCK = threading.Lock()
_LOG_LOCK = threading.Lock()
_RECENT_LOGS: collections.deque[str] = collections.deque(maxlen=60)


def _now_vn() -> datetime:
    return datetime.now(TZ_VN)


def _add_log(msg: str) -> None:
    ts = _now_vn().strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    with _LOG_LOCK:
        _RECENT_LOGS.append(line)
    log.info("%s", msg)


def _read_internal_api_key() -> str:
    if not WORKER_ENV_FILE.is_file():
        return ""
    for ln in WORKER_ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if s.startswith("MUSE2API_KEY="):
            return s.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _read_locked_db_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not LOCKED_DB_ENV_FILE or not LOCKED_DB_ENV_FILE.is_file():
        return out
    for ln in LOCKED_DB_ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _warehouse_used_gb() -> float:
    total = 0
    if not VIDEOS_ROOT.is_dir():
        return 0.0
    try:
        for dp, _dns, fns in os.walk(VIDEOS_ROOT):
            for fn in fns:
                if fn.lower().endswith(".mp4"):
                    try:
                        total += (Path(dp) / fn).stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return round(total / (1024**3), 2)


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.is_file():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cfg.update({k: v for k, v in saved.items() if v is not None or k == "max_price"})
        except Exception as exc:
            log.warning("Không đọc được %s: %s", CONFIG_FILE, exc)
    else:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(CONFIG_FILE) + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)
    # Nếu chạy chế độ tenant khóa DB (dùng chung db.aptm.io.vn nhưng ẩn key khỏi tenant),
    # luôn nạp URL/Key/ClientID từ tệp env phía server.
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
    return cfg


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{path}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _record_sha_index(rel_path: str, size: int, sha: str, meta: dict[str, Any]) -> None:
    with _SHA_LOCK:
        idx: dict[str, Any] = {}
        if SHA_INDEX_FILE.is_file():
            try:
                idx = json.loads(SHA_INDEX_FILE.read_text(encoding="utf-8"))
                if not isinstance(idx, dict):
                    idx = {}
            except Exception:
                idx = {}
        idx[rel_path] = {
            "size": int(size),
            "sha256": sha,
            "created_at": int(time.time()),
            **meta,
        }
        _atomic_write_json(SHA_INDEX_FILE, idx)


def _http_json(
    method: str,
    url: str,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"Accept": "application/json", "User-Agent": "MuseVPSRender/1.0"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw[:200]}
            return resp.status, body if isinstance(body, dict) else {"data": body}
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            body = json.loads(raw) if raw else {"error": f"HTTP {exc.code}"}
        except ValueError:
            body = {"error": raw[:200] or f"HTTP {exc.code}"}
        return exc.code, body if isinstance(body, dict) else {"error": str(body)[:200]}


def _video_noise_healthz() -> dict[str, Any]:
    try:
        code, body = _http_json("GET", f"{VIDEO_NOISE_BASE}/healthz", timeout=4.0)
        if code == 200:
            return body
        return {"status": "error", "error": f"HTTP {code}"}
    except Exception as exc:
        return {"status": "offline", "error": str(exc)[:100]}


def _disk_free_gb(path: Path) -> float:
    try:
        p = path if path.exists() else Path("/")
        return round(shutil.disk_usage(p).free / (1024**3), 2)
    except Exception:
        return 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Database Shopee API (db.aptm.io.vn — V1 & V2)
# ─────────────────────────────────────────────────────────────────────────────
def _db_headers(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key, "Authorization": f"Bearer {api_key}"}


def db_claim_jobs(cfg: dict[str, Any], limit: int) -> tuple[list[dict], int]:
    """Claim tối đa `limit` sản phẩm từ db.aptm.io.vn (V1, V2 hoặc Auto)."""
    base = str(cfg.get("db_server_url") or "https://db.aptm.io.vn").rstrip("/")
    api_key = str(cfg.get("db_api_key") or "").strip()
    if not base or not api_key:
        raise RuntimeError("Chưa cấu hình db_server_url hoặc db_api_key")

    client_id = str(cfg.get("client_id") or "VPS-KT18").strip() or "VPS-KT18"
    market = str(cfg.get("market") or "PH").strip().upper() or "PH"
    sort_by = "commission" if "commission" in str(cfg.get("sort_by") or "").lower() or "hoa" in str(cfg.get("sort_by") or "").lower() else "sold"
    min_item_id = max(0, int(cfg.get("min_item_id") if cfg.get("min_item_id") is not None else 1))
    min_commission = float(cfg.get("min_commission") or 0.0)
    min_sold = max(0, int(cfg.get("min_sold") or 0))
    min_monthly_sold = max(0, int(cfg.get("min_monthly_sold") or 0))
    min_price = float(cfg.get("min_price") or 0.0)
    max_price = cfg.get("max_price")
    max_price = float(max_price) if (max_price is not None and str(max_price).strip() != "") else None
    round_mode = str(cfg.get("round_mode") or "v2").strip().lower()

    def _claim_v2() -> list[dict]:
        body: dict[str, Any] = {
            "client_id": client_id,
            "market": market,
            "limit": limit,
            "sort_by": sort_by,
            "min_item_id": min_item_id,
            "min_sold": min_sold,
            "min_price": min_price,
            "target_round": 2,
            "include_existing": True,
        }
        if max_price is not None:
            body["max_price"] = max_price
        code, res = _http_json("POST", f"{base}/api/thinaptm/v2/claim", body, _db_headers(api_key), timeout=25.0)
        if code != 200 or not res.get("success"):
            raise RuntimeError(f"V2 claim lỗi (HTTP {code}): {res.get('error') or res}")
        raw = res.get("products") or []
        prods, _bl, rejected = shopee_engine.normalize_and_filter_products(
            raw,
            min_item_id=min_item_id,
            min_commission=min_commission,
            min_sold=min_sold,
            min_monthly_sold=0,
            min_price=min_price,
            max_price=max_price,
            return_rejected=True,
        )
        if rejected:
            rej_ids = [str(r.get("item_id")) for r in rejected if r.get("item_id")]
            if rej_ids:
                _http_json(
                    "POST",
                    f"{base}/api/thinaptm/v2/skip-blacklist",
                    {"client_id": client_id, "target_round": 2, "item_ids": rej_ids},
                    _db_headers(api_key),
                    timeout=15.0,
                )
        for p in prods:
            p["video_round"] = 2
        return prods

    def _claim_v1() -> list[dict]:
        prods, _bl, rejected = shopee_engine.claim_jobs_from_server(
            server_url=base,
            api_key=api_key,
            client_id=client_id,
            market=market,
            limit=limit,
            sort_by=sort_by,
            min_item_id=min_item_id,
            min_commission=min_commission,
            min_sold=min_sold,
            min_monthly_sold=min_monthly_sold,
            min_price=min_price,
            max_price=max_price,
            return_rejected=True,
        )
        if rejected:
            rej_ids = [r.get("item_id") for r in rejected if r.get("item_id")]
            if rej_ids:
                shopee_engine.mark_blacklisted_jobs_failed(base, api_key, rej_ids)
        for p in prods:
            p["video_round"] = 1
        return prods

    if round_mode == "v2":
        return _claim_v2(), 2
    if round_mode == "v1":
        return _claim_v1(), 1
    # auto: V1 trước, hết V1 chuyển V2
    p1 = _claim_v1()
    if p1:
        return p1, 1
    return _claim_v2(), 2


def db_complete_job(
    cfg: dict[str, Any],
    item_id: str,
    status: str,
    video_round: int = 2,
    video_path: str | None = None,
    requeue: bool = False,
) -> bool:
    base = str(cfg.get("db_server_url") or "https://db.aptm.io.vn").rstrip("/")
    api_key = str(cfg.get("db_api_key") or "").strip()
    if not base or not api_key:
        return False
    for attempt in range(4):
        try:
            if video_round >= 2:
                code, res = _http_json(
                    "POST",
                    f"{base}/api/thinaptm/v2/complete",
                    {
                        "item_id": str(item_id),
                        "status": status,
                        "video_path": video_path,
                        "video_round": video_round,
                        "requeue_to_v2": bool(requeue),
                    },
                    _db_headers(api_key),
                    timeout=20.0,
                )
                if code == 200 and res.get("success"):
                    return True
            else:
                st_v1 = "pending" if (status != "completed" and requeue) else status
                ok = shopee_engine.report_job_completion(
                    server_url=base,
                    api_key=api_key,
                    item_id=str(item_id),
                    status=st_v1,
                    video_path=video_path,
                )
                if ok:
                    return True
        except Exception as exc:
            log.warning("Báo cáo DB lỗi lần %d (%s): %s", attempt + 1, item_id, exc)
        time.sleep(1.5 * (attempt + 1))
    return False


def db_release_all(cfg: dict[str, Any]) -> dict[str, int]:
    base = str(cfg.get("db_server_url") or "https://db.aptm.io.vn").rstrip("/")
    api_key = str(cfg.get("db_api_key") or "").strip()
    client_id = str(cfg.get("client_id") or "VPS-KT18").strip() or "VPS-KT18"
    out = {"released_v1": 0, "released_v2": 0}
    if not base or not api_key:
        return out
    try:
        out["released_v1"] = int(shopee_engine.release_stuck_jobs(base, api_key, client_id) or 0)
    except Exception:
        pass
    try:
        code, res = _http_json(
            "POST",
            f"{base}/api/thinaptm/v2/release",
            {"client_id": client_id},
            _db_headers(api_key),
            timeout=20.0,
        )
        if code == 200:
            out["released_v2"] = int(res.get("released_v2") or 0)
    except Exception:
        pass
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Gọi cổng video Noise nội bộ (127.0.0.1:18652)
# ─────────────────────────────────────────────────────────────────────────────
def _render_clip_local_noise(
    prompt: str,
    ref_data_url: str,
    aspect_ratio: str,
    duration: int,
    internal_key: str,
    timeout_s: float = 300.0,
) -> tuple[Path, str]:
    """Gửi job tới 127.0.0.1:18652, chờ hoàn tất và trả (đường_dẫn_file_mp4_gốc, task_id)."""
    hdrs = {"Authorization": f"Bearer {internal_key}"} if internal_key else {}
    code, body = _http_json(
        "POST",
        f"{VIDEO_NOISE_BASE}/v1/videos",
        {
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "duration": duration,
            "timeout": int(timeout_s),
            "reference_image": ref_data_url,
        },
        headers=hdrs,
        timeout=25.0,
    )
    if code == 429:
        raise RuntimeError(f"VPS_429: {body.get('error') or 'đang đầy / hết TK rảnh'}")
    if code == 503:
        raise RuntimeError(f"VPS_503: {body.get('error') or 'cổng video đang tạm tắt'}")
    if code not in (200, 201, 202):
        raise RuntimeError(f"VPS_POST_{code}: {body.get('error') or body}")

    tid = str(body.get("id") or body.get("task_id") or "").strip()
    if not tid:
        raise RuntimeError("VPS_POST thiếu task id")

    deadline = time.monotonic() + timeout_s
    first = True
    while time.monotonic() < deadline:
        if _STOP_EVENT.is_set():
            raise RuntimeError("VPS_STOPPED: worker dừng")
        time.sleep(4.0 if first else 3.0)
        first = False
        p_code, p_body = _http_json("GET", f"{VIDEO_NOISE_BASE}/v1/videos/{tid}", headers=hdrs, timeout=15.0)
        if p_code != 200:
            continue
        st = str(p_body.get("status") or "").lower()
        if st == "completed":
            fname = str(((p_body.get("result") or {}).get("filename")) or "").strip()
            if not fname:
                raise RuntimeError(f"VPS_NO_FILE: task {tid} thiếu filename")
            # Ưu tiên đọc trực tiếp từ thư mục media nội bộ (0 copy mạng!)
            direct_p = VIDEO_NOISE_MEDIA_DIR / fname
            if direct_p.is_file() and direct_p.stat().st_size >= 50_000:
                return direct_p, tid
            # Fallback tải qua HTTP localhost
            dl_dst = TMP_DIR / f"raw_{tid}.mp4"
            req = urllib.request.Request(f"{VIDEO_NOISE_BASE}/v1/media/{fname}", headers=hdrs)
            with urllib.request.urlopen(req, timeout=60) as resp, open(dl_dst, "wb") as fout:
                shutil.copyfileobj(resp, fout)
            return dl_dst, tid
        if st == "failed":
            err = str(p_body.get("error") or "video_noise failed")
            raise RuntimeError(err)

    raise RuntimeError(f"Hết thời gian chờ render ({int(timeout_s)}s, task {tid})")


# ─────────────────────────────────────────────────────────────────────────────
# Vòng lặp điều phối Render 24/7
# ─────────────────────────────────────────────────────────────────────────────
class RenderSupervisor:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = "stopped"
        self._in_flight_muse = 0
        self._in_flight_ffmpeg = 0
        self._active_workers = 0
        self._completed_session = 0
        self._failed_session = 0
        self._requeued_session = 0
        self._last_error = ""
        self._ok_timestamps: collections.deque[float] = collections.deque(maxlen=600)
        self._work_q: queue.Queue[dict] = queue.Queue()
        self._claimed_in_q: set[str] = set()
        self._stats = self._load_stats()
        self._internal_key = _read_internal_api_key()

    def _load_stats(self) -> dict[str, Any]:
        if STATS_FILE.is_file():
            try:
                d = json.loads(STATS_FILE.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
        return {"total_completed": 0, "by_day": {}}

    def _save_stats_locked(self) -> None:
        try:
            _atomic_write_json(STATS_FILE, self._stats)
        except Exception:
            pass

    def _record_done(self) -> None:
        now_t = time.time()
        day = _now_vn().strftime("%Y-%m-%d")
        with self._lock:
            self._completed_session += 1
            self._ok_timestamps.append(now_t)
            self._stats["total_completed"] = int(self._stats.get("total_completed") or 0) + 1
            by_d = self._stats.setdefault("by_day", {})
            by_d[day] = int(by_d.get(day) or 0) + 1
            self._save_stats_locked()

    def _vpm_locked(self) -> float:
        now_t = time.time()
        recent = [t for t in self._ok_timestamps if now_t - t <= 300.0]
        if not recent:
            return 0.0
        span_min = max(1.0, min(5.0, (now_t - recent[0]) / 60.0 + 0.1))
        return round(len(recent) / span_min, 1)

    def write_status(self, cfg: dict[str, Any], vh: dict[str, Any] | None = None) -> None:
        day = _now_vn().strftime("%Y-%m-%d")
        with self._lock:
            st = {
                "state": self._state,
                "enabled": bool(cfg.get("enabled")),
                "active_workers": self._active_workers,
                "in_flight_muse": self._in_flight_muse,
                "in_flight_ffmpeg": self._in_flight_ffmpeg,
                "queue_size": self._work_q.qsize(),
                "completed_session": self._completed_session,
                "completed_today": int((self._stats.get("by_day") or {}).get(day) or 0),
                "completed_total": int(self._stats.get("total_completed") or 0),
                "failed_session": self._failed_session,
                "requeued_session": self._requeued_session,
                "vpm": self._vpm_locked(),
                "disk_free_gb": _disk_free_gb(VIDEOS_ROOT),
                "vps_tk_du": int((vh or {}).get("tk_du") or 0),
                "vps_tran": int((vh or {}).get("tran") or 0),
                "last_error": self._last_error,
                "updated_at": _now_vn().strftime("%Y-%m-%d %H:%M:%S +07"),
            }
        with _LOG_LOCK:
            st["recent_logs"] = list(_RECENT_LOGS)[-35:]
        try:
            _atomic_write_json(STATUS_FILE, st)
        except Exception:
            pass

    def _drain_queue_and_release(self, cfg: dict[str, Any]) -> None:
        # Xả hàng chờ cục bộ và nhả SP chưa chạy về DB
        dropped = 0
        while True:
            try:
                it = self._work_q.get_nowait()
                dropped += 1
                self._claimed_in_q.discard(str(it.get("item_id")))
            except queue.Empty:
                break
        if dropped > 0:
            rel = db_release_all(cfg)
            _add_log(f"🔓 Đã trả {dropped} SP chưa chạy về DB (released V1={rel['released_v1']}, V2={rel['released_v2']})")

    def _process_product(self, prod: dict[str, Any], cfg: dict[str, Any]) -> None:
        item_id = str(prod.get("item_id") or "").strip()
        name = str(prod.get("name") or "").strip()
        img_url = str(prod.get("image_url") or "").strip()
        rnd = max(1, int(prod.get("video_round") or 2))
        market = str(prod.get("market") or cfg.get("market") or "PH").strip().upper() or "PH"
        custom_dir = _sanitize_output_folder(str(cfg.get("output_folder") or ""))
        group_dir = custom_dir if custom_dir else f"{market}_V{rnd}"
        use_date = bool(cfg.get("group_by_date", True))
        date_dir = _now_vn().strftime("%d-%m-%Y") if use_date else ""
        rel_dir = f"{group_dir}/{date_dir}" if date_dir else group_dir
        final_dir = VIDEOS_ROOT / rel_dir
        final_dir.mkdir(parents=True, exist_ok=True)
        final_path = final_dir / f"{item_id}.mp4"
        rel_path = f"{rel_dir}/{item_id}.mp4"

        if final_path.is_file() and final_path.stat().st_size >= 200_000:
            _add_log(f"⏭️ SP {item_id} đã có sẵn trên VPS -> báo hoàn tất DB")
            db_complete_job(cfg, item_id, "completed", video_round=rnd, video_path=f"VPS:{rel_path}")
            return

        uid = uuid.uuid4().hex[:8]
        img_tmp = TMP_DIR / f"img_{item_id}_{uid}.jpg"
        raw_downloaded_tmp: Path | None = None
        out_tmp = TMP_DIR / f"out12s_{item_id}_{uid}.mp4"
        TMP_DIR.mkdir(parents=True, exist_ok=True)

        try:
            # 1) Tải ảnh SP -> lưu file cho FFmpeg outro + tạo data URL cho Muse
            ok_img = shopee_engine.download_image_to_file(img_url, str(img_tmp), retries=3)
            if not ok_img or not img_tmp.is_file() or img_tmp.stat().st_size < 500:
                _add_log(f"❌ SP {item_id}: không tải được ảnh ({img_url[:60]})")
                db_complete_job(cfg, item_id, "failed", video_round=rnd, requeue=False)
                with self._lock:
                    self._failed_session += 1
                return

            raw_img_bytes = img_tmp.read_bytes()
            mime = "image/png" if raw_img_bytes.startswith(b"\x89PNG") else ("image/webp" if raw_img_bytes[:4] == b"RIFF" else "image/jpeg")
            ref_data_url = f"data:{mime};base64,{base64.b64encode(raw_img_bytes).decode('ascii')}"

            # 2) Dựng prompt chuẩn MuseAI (V1 hoặc V2)
            lang = str(cfg.get("lang") or "ph").strip().lower()
            review_style = str(cfg.get("review_style") or "🎲 Random V2 (Không mặt)")
            scene_choice = str(cfg.get("scene_choice") or "🎲 Random")
            prompt, style_lbl = shopee_engine.build_tvc_prompt(
                name,
                lang=lang,
                review_style=review_style,
                video_round=rnd,
                scene_choice=scene_choice,
                item_id=item_id,
            )

            # 3) Gọi 127.0.0.1:18652/v1/videos
            ar = str(cfg.get("aspect_ratio") or "9:16")
            dur = int(cfg.get("duration") or 8)
            with self._lock:
                self._in_flight_muse += 1
            try:
                raw_clip_path, tid = _render_clip_local_noise(
                    prompt=prompt,
                    ref_data_url=ref_data_url,
                    aspect_ratio=ar,
                    duration=dur,
                    internal_key=self._internal_key,
                    timeout_s=300.0,
                )
                if raw_clip_path.parent == TMP_DIR:
                    raw_downloaded_tmp = raw_clip_path
            finally:
                with self._lock:
                    self._in_flight_muse = max(0, self._in_flight_muse - 1)

            # 4) Ghép Outro 12s (blur_card_pan_rl hoặc biến thể đã chọn)
            outro_var = str(cfg.get("outro_variant") or "blur_card_pan_rl").strip()
            out_meta: dict[str, Any] = {}
            with self._lock:
                self._in_flight_ffmpeg += 1
            try:
                ok_12s = shopee_engine.ghep_anh_12s(
                    video_path=str(raw_clip_path),
                    image_path=str(img_tmp),
                    output_path=str(out_tmp),
                    ai_duration=float(dur),
                    total_duration=12.0,
                    out_meta=out_meta,
                    outro_variant=outro_var,
                    item_id=item_id,
                    video_round=rnd,
                )
            finally:
                with self._lock:
                    self._in_flight_ffmpeg = max(0, self._in_flight_ffmpeg - 1)

            valid_dur, measured_dur = shopee_engine.is_valid_12s_output(str(out_tmp)) if ok_12s else (False, None)
            if not ok_12s or not valid_dur or not out_tmp.is_file() or out_tmp.stat().st_size < 200_000:
                raise RuntimeError(f"Lỗi ghép Outro 12s (ok={ok_12s}, dur={measured_dur})")

            # 5) Lưu nguyên tử + tính SHA-256 cho Windows sync
            sha = _sha256_file(out_tmp)
            fsize = out_tmp.stat().st_size
            os.replace(out_tmp, final_path)
            _record_sha_index(
                rel_path,
                fsize,
                sha,
                {
                    "item_id": item_id,
                    "market": market,
                    "video_round": rnd,
                    "group_dir": group_dir,
                    "date_dir": date_dir,
                    "outro_variant": out_meta.get("outro_variant") or outro_var,
                    "duration": round(float(measured_dur or 12.0), 2),
                },
            )

            # 6) Báo hoàn tất về DB Shopee
            db_complete_job(cfg, item_id, "completed", video_round=rnd, video_path=f"VPS:{rel_path}")
            self._record_done()
            _add_log(
                f"✅ [V{rnd}] Xong SP {item_id} ({out_meta.get('outro_variant') or outro_var}, "
                f"{measured_dur:.1f}s, {fsize / (1024*1024):.1f}MB · {style_lbl}) -> {rel_path}"
            )
        except Exception as exc:
            err_s = str(exc)
            err_low = err_s.lower()
            is_soft = (
                "VPS_429" in err_s
                or "VPS_503" in err_s
                or "VPS_STOPPED" in err_s
                or "Không có tài khoản" in err_s
                or "hết tk" in err_low
                or "het_han_muc" in err_low
                or "loi (phien)" in err_low
                or "loi (qua_tai)" in err_low
                or "loi (vm)" in err_low
                or "loi (vung)" in err_low
                or shopee_engine.is_account_fault(err_s)
            )
            if is_soft:
                db_complete_job(cfg, item_id, "failed", video_round=rnd, requeue=True)
                with self._lock:
                    self._requeued_session += 1
                    self._last_error = err_s[:160]
                _add_log(f"♻️ [V{rnd}] Trả SP {item_id} về hàng chờ DB (lỗi tạm/hết TK): {err_s[:110]}")
            else:
                db_complete_job(cfg, item_id, "failed", video_round=rnd, requeue=False)
                with self._lock:
                    self._failed_session += 1
                    self._last_error = err_s[:160]
                _add_log(f"❌ [V{rnd}] Bỏ qua SP {item_id}: {err_s[:120]}")
        finally:
            self._claimed_in_q.discard(item_id)
            for p in (img_tmp, out_tmp, raw_downloaded_tmp):
                if p and p.is_file():
                    try:
                        p.unlink()
                    except OSError:
                        pass

    def run_forever(self) -> None:
        STATE_ROOT.mkdir(parents=True, exist_ok=True)
        VIDEOS_ROOT.mkdir(parents=True, exist_ok=True)
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        _add_log("🚀 VPS Render Supervisor đã khởi động (chờ bật từ https://muse.aptm.io.vn)")

        active_futs: set[concurrent.futures.Future] = set()
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=132, thread_name_prefix="vrender")
        last_ff_cfg = 0
        last_claim_try = 0.0

        try:
            while not _STOP_EVENT.is_set():
                cfg = load_config()
                # Cập nhật giới hạn FFmpeg động nếu người dùng đổi trên web
                ff_c = max(1, min(MAX_FFMPEG_CAP, int(cfg.get("ffmpeg_concurrency") or 2)))
                if ff_c != last_ff_cfg:
                    shopee_engine.set_ffmpeg_concurrency(ff_c)
                    last_ff_cfg = ff_c

                # Thu dọn future đã xong
                done_futs = {f for f in active_futs if f.done()}
                for f in done_futs:
                    active_futs.discard(f)
                    try:
                        f.result()
                    except Exception as exc:
                        log.warning("Worker exception: %s", exc)
                with self._lock:
                    self._active_workers = len(active_futs)

                vh = _video_noise_healthz()
                enabled = bool(cfg.get("enabled"))
                if not enabled:
                    if self._work_q.qsize() > 0:
                        self._drain_queue_and_release(cfg)
                    with self._lock:
                        self._state = "draining" if active_futs else "stopped"
                    self.write_status(cfg, vh)
                    _STOP_EVENT.wait(3.0)
                    continue

                # Kiểm tra đĩa trống & giới hạn kho video riêng (nếu cấu hình MAX_WAREHOUSE_GB)
                min_gb = float(cfg.get("min_disk_free_gb") or 15.0)
                free_gb = _disk_free_gb(VIDEOS_ROOT)
                wh_gb = _warehouse_used_gb() if MAX_WAREHOUSE_GB > 0 else 0.0
                if free_gb < min_gb or (MAX_WAREHOUSE_GB > 0 and wh_gb >= MAX_WAREHOUSE_GB):
                    if self._work_q.qsize() > 0:
                        self._drain_queue_and_release(cfg)
                    with self._lock:
                        self._state = "disk_low"
                        if MAX_WAREHOUSE_GB > 0 and wh_gb >= MAX_WAREHOUSE_GB:
                            self._last_error = f"Kho video chờ tải đã đạt hạn mức {wh_gb:.1f}GB / {MAX_WAREHOUSE_GB:.0f}GB — hãy tải về máy tính để giải phóng dung lượng"
                        else:
                            self._last_error = f"Ổ đĩa VPS còn {free_gb:.1f}GB < ngưỡng {min_gb:.0f}GB — tạm dừng chờ PC tải về"
                    self.write_status(cfg, vh)
                    _STOP_EVENT.wait(15.0)
                    continue

                # Kiểm tra cổng video nội bộ
                # Lưu ý: khi cổng báo dan_can=True nhưng vẫn còn tk_ranh > 0 và tran >= 1 (DAN_CAN_THU=1),
                # phải cho phép gửi 1 job dò để cổng ghi nhận TK mới (vd vừa kéo từ Hub) và tự mở khóa dan_can!
                v_ok = (vh.get("status") == "ok") and not vh.get("tat")
                v_dan_can = bool(vh.get("dan_can"))
                tk_du = int(vh.get("tk_du") or 0)
                tk_ranh = int(vh.get("tk_ranh") or 0)
                v_tran = int(vh.get("tran") or 0)
                v_dang = int(vh.get("dang") or 0)

                user_threads = max(1, min(MAX_THREADS_CAP, int(cfg.get("threads") or 20)))
                if v_dan_can:
                    # Chỉ dò đúng 1 luồng khi cổng đang ở chế độ đàn cạn nhưng còn TK rảnh
                    other_dang = max(0, v_dang - self._in_flight_muse)
                    probe_cap = max(0, min(max(1, v_tran), tk_ranh + v_dang) - other_dang)
                    target_workers = 1 if (v_ok and tk_du > 0 and probe_cap >= 1) else 0
                elif cfg.get("auto_threads", True):
                    # Bám sát trần động & số TK khả dụng thực tế (trừ job của client khác nếu có)
                    other_dang = max(0, v_dang - self._in_flight_muse)
                    avail_vps = max(0, min(v_tran, tk_ranh + v_dang) - other_dang)
                    target_workers = min(user_threads, avail_vps) if v_ok and tk_du > 0 else 0
                else:
                    target_workers = user_threads if (v_ok and tk_du > 0) else 0

                if target_workers <= 0:
                    if not active_futs and self._work_q.qsize() > 0:
                        self._drain_queue_and_release(cfg)
                    with self._lock:
                        self._state = "waiting_accounts"
                    self.write_status(cfg, vh)
                    _STOP_EVENT.wait(15.0)
                    continue

                # Claim thêm SP từ db.aptm.io.vn khi hàng chờ thấp hơn target_workers
                need_slots = target_workers - len(active_futs)
                claim_min_q = 1 if v_dan_can else max(4, need_slots)
                claim_gap = 45.0 if v_dan_can else 6.0
                if self._work_q.qsize() < claim_min_q and (time.monotonic() - last_claim_try) >= claim_gap:
                    last_claim_try = time.monotonic()
                    base_batch = int(cfg.get("claim_batch_size") or 30)
                    claim_n = 1 if v_dan_can else max(6, min(120, max(base_batch, need_slots + 15)))
                    try:
                        prods, act_rnd = db_claim_jobs(cfg, limit=claim_n)
                        added = 0
                        for p in prods:
                            iid = str(p.get("item_id") or "").strip()
                            if not iid or iid in self._claimed_in_q:
                                continue
                            self._claimed_in_q.add(iid)
                            self._work_q.put(p)
                            added += 1
                        if added > 0:
                            _add_log(f"📦 Nhận thêm {added} SP (Vòng {act_rnd}, {cfg.get('market')}) từ db.aptm.io.vn (hàng chờ: {self._work_q.qsize()})")
                        elif self._work_q.qsize() == 0 and not active_futs:
                            _add_log(f"ℹ️ DB chưa còn SP phù hợp bộ lọc ({cfg.get('round_mode')}/{cfg.get('market')}), chờ 30s thử lại...")
                            last_claim_try = time.monotonic() + 22.0
                    except Exception as exc:
                        with self._lock:
                            self._last_error = f"Claim DB lỗi: {exc}"
                        _add_log(f"⚠️ Lỗi nhận SP từ DB: {exc}")

                # Đẩy worker chạy song song tới target_workers
                while len(active_futs) < target_workers and not self._work_q.empty() and not _STOP_EVENT.is_set():
                    try:
                        prod = self._work_q.get_nowait()
                    except queue.Empty:
                        break
                    fut = ex.submit(self._process_product, prod, dict(cfg))
                    active_futs.add(fut)
                    time.sleep(0.06)

                with self._lock:
                    self._active_workers = len(active_futs)
                    self._state = "running" if (active_futs or not self._work_q.empty()) else "waiting_jobs"
                self.write_status(cfg, vh)
                _STOP_EVENT.wait(2.5)
        finally:
            cfg = load_config()
            self._drain_queue_and_release(cfg)
            ex.shutdown(wait=True)
            with self._lock:
                self._state = "stopped"
                self._active_workers = 0
            self.write_status(cfg, _video_noise_healthz())
            _add_log("🛑 VPS Render Supervisor đã dừng an toàn.")


def main() -> None:
    def _sig(_signum, _frame):
        _STOP_EVENT.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    RenderSupervisor().run_forever()


if __name__ == "__main__":
    main()

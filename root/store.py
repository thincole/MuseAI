"""账号池与任务存储（JSON 落盘，原子写）。"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import date, datetime, timedelta

_LOCK = threading.RLock()
# Khóa riêng cho tasks.json và ghi đĩa accounts.json: ghi đĩa không bao giờ giữ _LOCK chặn thuê/trả tài khoản.
_TASK_LOCK = threading.Lock()
_ACCOUNTS_DISK_LOCK = threading.Lock()

# Tiến độ (progress) đổi mỗi ~0.6s cho từng luồng render: chỉ cập nhật RAM, ghi đĩa tối đa mỗi N giây.
TASK_PERSIST_INTERVAL = 5.0
ACCOUNTS_PERSIST_INTERVAL = 15.0
# Chỉ giữ N task đã kết thúc mới nhất trong tasks.json (task đang chạy luôn được giữ).
TASKS_KEEP = max(50, int(os.environ.get("MUSE2API_TASKS_KEEP", "500") or 500))
_TERMINAL_STATUSES = ("completed", "succeeded", "success", "done", "failed")

# Kẹt VM bao nhiêu lần liên tiếp thì cho TK nghỉ, và nghỉ bao lâu (phút, chỉnh qua .env).
STUCK_COOLDOWN_AFTER = 2
STUCK_COOLDOWN_SECONDS = max(60, int(float(os.environ.get("MUSE2API_STUCK_COOLDOWN_MIN", "60") or 60) * 60))


def _parse_quota_cooldown_tiers() -> tuple[int, ...]:
    raw = os.environ.get("MUSE2API_QUOTA_COOLDOWN_HOURS", "6,12,24").strip()
    vals = []
    for part in raw.split(","):
        try:
            h = float(part.strip())
            if h > 0:
                vals.append(max(300, int(h * 3600)))
        except (TypeError, ValueError):
            pass
    return tuple(vals) if vals else (6 * 3600, 12 * 3600, 24 * 3600)


# Bậc thang nghỉ khi chạm hạn ngạch video (7 ngày / 24h): lần 1 nghỉ 6h -> lần 2 nghỉ 12h -> lần 3+ nghỉ 24h.
QUOTA_COOLDOWN_TIERS: tuple[int, ...] = _parse_quota_cooldown_tiers()

# 决定账号生死的核心 cookie（与 engine.ESSENTIAL_COOKIES 保持一致）
ESSENTIAL_COOKIES = ("hatch_sess", "hatch_gw", "hatch_vml",
                     "hatch_native_auth_device")


def _is_pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


# ---- Hạn mức token của tài khoản Muse (đọc từ Settings → Usage, lưu trong account["quota"]) ----
_TOKEN_RE = re.compile(r"([\d.,]+)\s*([KMBT]?)", re.I)
_TOKEN_MULT = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}


def parse_token_count(text) -> float | None:
    """'488M tokens left' -> 488e6; '0 tokens left' -> 0; không đọc được -> None."""
    m = _TOKEN_RE.search(str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "")) * _TOKEN_MULT[m.group(2).upper()]
    except (ValueError, KeyError):
        return None


def _reset_date(text, today: date) -> date | None:
    """'Oct 14' hoặc '17 tháng 10' -> ngày reset hạn mức tuần gần nhất (năm hiện tại, hoặc năm sau nếu đã lùi quá xa)."""
    s = str(text or "").strip()
    if not s:
        return None
    d = None
    m_vi = re.search(r"(\d{1,2})\s*(?:tháng|thg)\s*(\d{1,2})", s, re.I)
    if m_vi:
        try:
            d = date(today.year, int(m_vi.group(2)), int(m_vi.group(1)))
        except ValueError:
            d = None
    if d is None:
        try:
            d = datetime.strptime(f"{s} {today.year}", "%b %d %Y").date()
        except (ValueError, TypeError):
            return None
    if d < today - timedelta(days=180):
        d = d.replace(year=d.year + 1)
    return d


def account_exhausted(acc: dict, today: date | None = None) -> bool:
    """Tài khoản đã hết SẠCH hạn mức theo lần kiểm tra gần nhất: token phụ = 0 và hạn mức tuần đã dùng 100%,
    và ngày reset tuần CHƯA tới. Qua ngày reset thì coi như có hạn mức tuần mới (cho dùng lại để thử)."""
    q = acc.get("quota") or {}
    if not q.get("found"):
        return False
    tokens = parse_token_count(q.get("extra_left"))
    if tokens is None or tokens > 0:
        return False
    weekly = q.get("weekly_used_pct")
    if weekly is not None and weekly < 100:
        return False
    today = today or date.today()
    reset = _reset_date(q.get("weekly_reset"), today)
    return not (reset and today >= reset)


def is_quota_exhausted_badge(acc: dict) -> bool:
    """Kiểm tra TK có đang ở trạng thái 'Hết token' (0 token phụ & tuần >= 100% hoặc chưa rõ) để hiển thị/dọn dẹp."""
    q = (acc or {}).get("quota") or {}
    if not q.get("found"):
        return False
    tokens = parse_token_count(q.get("extra_left"))
    if tokens != 0:
        return False
    weekly = q.get("weekly_used_pct")
    return weekly is None or weekly >= 100


def normalize_jobs_per_account(n) -> int:
    try:
        return 2 if int(n) >= 2 else 1
    except (TypeError, ValueError):
        return 1


def normalize_dispatch_mode(mode) -> str:
    val = str(mode or "").strip().lower()
    if val in ("smart", "auto", "adaptive", "max", "bandit", "fast"):
        return "smart"
    if val in ("concentrate", "pack", "24h", "fast24h", "sticky"):
        return "concentrate"
    return "even"


def account_sort_key(
    acc: dict,
    busy_slots: int,
    mode: str | None = None,
    now_ts: float | None = None,
    warm_ids: set[str] | None = None,
) -> tuple:
    """Khóa sắp xếp chọn tài khoản:
    - 'even': chia đều luân phiên (ưu tiên 0 slot trước, ít dùng gần đây nhất).
    - 'concentrate': dồn từng TK chạm trần 24h nhanh (ưu tiên TK khỏe không vừa lỗi, lấp đủ 2 slot trước khi mở TK mới, giữ tab ấm).
    - 'smart': tối đa hóa sản lượng video/phút — kết hợp độ ấm phiên Chrome (warm session), tỉ lệ thành công EWMA,
      tốc độ phản hồi proxy/VM, độ ưu tiên khám phá công bằng (tránh bỏ đói TK cũ) và hạn mức token.
    """
    ok_rank = 0 if acc.get("ok") is not False else 1
    m = mode or Store.ACCOUNT_DISPATCH_MODE
    t = time.time() if now_ts is None else now_ts
    aid = acc["id"]
    if m == "smart":
        recent_fail = 1 if (t - Store._LAST_FAIL_TS.get(aid, 0.0)) < 120.0 else 0
        dq = Store._OUTCOMES.get(aid)
        # Bayesian prior 0.75 (2.25 / 3) để TK mới có cơ hội thăm dò, TK hay lỗi nhanh chóng bị hạ điểm
        eff_rate = ((sum(dq) + 2.25) / (len(dq) + 3.0)) if dq else 0.75
        lat = Store._LATENCY_EWMA.get(aid, 75.0)
        speed_bonus = 60.0 / max(20.0, min(lat, 240.0))
        is_warm = bool(warm_ids and aid in warm_ids)
        # Ưu tiên tái sử dụng phiên Chrome ấm (khỏi mất 10-15s mở trang lạnh) hơn điểm công bằng,
        # nhưng nếu TK ấm tụt tỷ lệ thành công (<50%) thì điểm eff_rate giảm mạnh sẽ tự nhường TK mới.
        warm_bonus = 2.6 if (is_warm and busy_slots == 0) else (0.6 if is_warm else 0.0)
        lu = acc.get("last_used") or 0.0
        idle_min = max(0.0, (t - lu) / 60.0) if lu else 120.0
        fairness_bonus = min(1.5, idle_min / 40.0)
        tok = parse_token_count((acc.get("quota") or {}).get("extra_left"))
        token_bonus = 0.4 if (tok is not None and tok >= 200e6) else (-0.25 if (tok is not None and tok < 50e6) else 0.0)
        slot_penalty = 0.9 * busy_slots
        score = 4.0 * eff_rate + 1.8 * speed_bonus + warm_bonus + fairness_bonus + token_bonus - slot_penalty
        return (ok_rank, recent_fail, -round(score, 4), lu)
    if m == "concentrate":
        recent_fail = 1 if (t - Store._LAST_FAIL_TS.get(aid, 0.0)) < 180.0 else 0
        return (ok_rank, recent_fail, -busy_slots, -(acc.get("last_used") or 0.0), -(acc.get("use_count") or 0))
    return (busy_slots, ok_rank, acc.get("last_used") or 0.0, acc.get("use_count") or 0)


# hatch_vml 固定约 2 天，且不因使用而延长 —— 它就是决定账号寿命的那条 cookie。
# 实测对照：生成前后 synced_at 变了、也捞到新 cookie，但 4 条核心 cookie 的
# expires 一动不动。所以拿不到 hatch_vml 的 expires 时，按「导入时间 + 2 天」估算，
# 而不是退回到 hatch_native_auth_device 的 30 天（那个不决定生死，会误导用户）。
VML_TTL = 2 * 86400


def min_expiry(cookies_exp: dict | None) -> int | None:
    """核心 cookie 里最早过期的那个（通用兜底，不区分哪条决定寿命）。"""
    if not cookies_exp:
        return None
    vals = []
    for name in ESSENTIAL_COOKIES:
        v = cookies_exp.get(name)
        try:
            v = int(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    if not vals:
        for v in cookies_exp.values():
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v > 0:
                vals.append(v)
    return min(vals) if vals else None


def account_expiry(cookies_exp: dict | None,
                   base_ts: int | None = None) -> int | None:
    """账号实际失效时间。

    优先级：
      1) hatch_vml 的真实 expires（最准）；
      2) 拿不到就用 base_ts(导入/同步时刻) + VML_TTL 估算 —— 因为寿命就是 2 天；
      3) 都没有再退回核心 cookie 最早过期。
    """
    ce = cookies_exp or {}
    vml = ce.get("hatch_vml")
    if _is_pos(vml):
        return int(vml)
    if base_ts:
        return int(base_ts) + VML_TTL
    return min_expiry(ce)


def _read(path: str, default):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _write(path: str, obj, compact: bool = False):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    dump_kw = {"separators": (",", ":")} if compact else {"indent": 1}
    fd, tmp = tempfile.mkstemp(dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, **dump_kw)
            # Ép dữ liệu xuống đĩa TRƯỚC khi đổi tên: nếu mất điện đúng lúc này, file cũ vẫn còn nguyên
            # (trước đây không fsync nên mất điện có thể để lại file đủ dung lượng nhưng toàn byte 0).
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(obj, f, ensure_ascii=False, **dump_kw)
                    break
                time.sleep(0.05 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass


# ---------------- Sao lưu & tự khôi phục accounts.json (mất điện đột ngột) ----------------
BACKUP_KEEP = 10            # chỉ sao lưu 1 bản mỗi lần mở phần mềm; giữ tối đa bấy nhiêu bản mới nhất
_last_backup_at = 0.0


def _backup_dir(accounts_path: str) -> str:
    return os.path.join(os.path.dirname(accounts_path), "backups")


def _list_backups(accounts_path: str) -> list[str]:
    d = _backup_dir(accounts_path)
    try:
        names = [n for n in os.listdir(d) if n.startswith("accounts-") and n.endswith(".json")]
    except OSError:
        return []
    return [os.path.join(d, n) for n in sorted(names, reverse=True)]   # mới nhất trước


def backup_accounts(accounts_path: str, force: bool = False) -> str | None:
    """Sao lưu accounts.json sang data/backups/accounts-YYYYmmdd-HHMMSS.json. Chỉ gọi 1 lần khi mở phần mềm.
    Chỉ sao lưu khi file đọc được và có TK (không bao giờ ghi đè bản tốt bằng bản hỏng), và bỏ qua nếu nội dung
    giống hệt bản mới nhất. Giữ BACKUP_KEEP bản mới nhất. Trả về đường dẫn bản mới, hoặc None."""
    global _last_backup_at
    now = time.time()
    try:
        data = _read(accounts_path, None)
        if not isinstance(data, list) or not data:
            return None
        newest = _list_backups(accounts_path)[:1]
        if newest and _read(newest[0], None) == data:
            return None
        d = _backup_dir(accounts_path)
        dest = os.path.join(d, time.strftime("accounts-%Y%m%d-%H%M%S.json", time.localtime(now)))
        _write(dest, data)
        _last_backup_at = now
        for old in _list_backups(accounts_path)[BACKUP_KEEP:]:
            try:
                os.unlink(old)
            except OSError:
                pass
        return dest
    except Exception:  # noqa: BLE001
        return None


def load_accounts_with_recovery(accounts_path: str) -> list:
    """Đọc accounts.json. Nếu file hỏng/rỗng/toàn byte 0 (mất điện) thì tự khôi phục từ bản sao lưu hợp lệ mới nhất
    và ghi lại file chính."""
    if not os.path.isfile(accounts_path):
        data = None
    else:
        data = _read(accounts_path, None)
    if isinstance(data, list):
        return data
    import logging
    log = logging.getLogger("muse2api")
    for b in _list_backups(accounts_path):
        cand = _read(b, None)
        if isinstance(cand, list) and cand:
            log.warning("🛟 [Sao lưu] accounts.json bị hỏng/mất -> tự khôi phục %d TK từ %s", len(cand), os.path.basename(b))
            try:
                _write(accounts_path, cand)
            except Exception:  # noqa: BLE001
                pass
            return cand
    if os.path.isfile(accounts_path):
        log.error("⚠ [Sao lưu] accounts.json bị hỏng và KHÔNG có bản sao lưu nào dùng được (thư mục data/backups).")
    return []


_STORE_INSTANCES: dict[str, "Store"] = {}
# Chu kỳ ghi đĩa accounts.json dùng chung hằng số ACCOUNTS_PERSIST_INTERVAL (15.0s) ở đầu file.


class Store:
    def __new__(cls, cfg):
        key = os.path.abspath(getattr(cfg, "accounts_file", "") or "")
        if key and key in _STORE_INSTANCES:
            return _STORE_INSTANCES[key]
        inst = super().__new__(cls)
        if key:
            _STORE_INSTANCES[key] = inst
        return inst

    def __init__(self, cfg):
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self.cfg = cfg
        self._accounts_mtime = 0
        self._accounts_written_at = 0.0
        self._accounts_dirty = False
        self._accounts_flush_ev = threading.Event()
        self._accounts_flusher_started = False
        self.accounts: list[dict] = []
        # Mỗi lần mở phần mềm: nếu accounts.json lành thì sao lưu 1 bản; nếu hỏng thì tự khôi phục từ bản sao lưu.
        load_accounts_with_recovery(cfg.accounts_file)
        backup_accounts(cfg.accounts_file, force=True)
        self._sync_from_disk()
        self.tasks: dict[str, dict] = _read(cfg.tasks_file, {})
        self._tasks_written_at = 0.0
        self._tasks_dirty = False
        self._tasks_flush_ev = threading.Event()
        self._tasks_flusher_started = False
        self._archive_tasks_if_oversized()
        # --- Trạng thái Hub Client (khi máy này chạy ở chế độ Máy Trạm kết nối Máy Chủ) ---
        self._HUB_ACCOUNTS: dict[str, dict] = {}
        self._HUB_LEASES: dict[str, list[str]] = {}
        self._HUB_PENDING_FB: dict[str, dict] = {}
        self._HUB_STATUS_CACHE: dict = {"ts": 0.0, "data": None}
        self._hub_hb_started = False

    def _sync_from_disk(self):
        try:
            # Nếu RAM đang có thay đổi chờ ghi nền hoặc luồng ghi đĩa đang ghi accounts.json -> không đọc đè bản cũ từ đĩa
            if getattr(self, "_accounts_dirty", False) or _ACCOUNTS_DISK_LOCK.locked():
                return
            if not os.path.isfile(self.cfg.accounts_file):
                return
            mtime = os.path.getmtime(self.cfg.accounts_file)
            if mtime == getattr(self, "_accounts_mtime", 0):
                return
            disk_accs = load_accounts_with_recovery(self.cfg.accounts_file)
            mtime = os.path.getmtime(self.cfg.accounts_file)
            for a in disk_accs:
                # TK cũ chưa có cờ muse_locked rõ ràng: chỉ suy ra từ note khi trường muse_locked chưa tồn tại
                if "Muse is disconnected" in (a.get("note") or "") and "muse_locked" not in a:
                    a["muse_locked"] = True
                if "success_count" not in a:
                    a["success_count"] = 0
                    a["success_since_use"] = int(a.get("use_count") or 0)
                if "last_success_at" not in a:
                    a["last_success_at"] = int(a["last_used"]) if (int(a.get("success_count") or 0) > 0 and a.get("last_used")) else None
                ce = a.get("cookies_exp") or {}
                if _is_pos(ce.get("hatch_vml")):
                    a["expires_at"] = int(ce["hatch_vml"])
                # TK thiếu cookie lõi hatch_vml (kẹt bước đăng nhập OAuth/checkpoint): không thể mở ô tải ảnh -> khoá ngay
                cks = a.get("cookies") or {}
                if cks and not cks.get("hatch_vml"):
                    a["ok"] = False
                    a["muse_locked"] = True
                    a["note"] = "Thiếu cookie máy ảo (hatch_vml) do chưa hoàn tất đăng nhập — cần chạy Tự động đăng nhập lại (Relogin)"
                # Nếu TK được reset/mở khóa từ bên ngoài (ok=True, muse_locked=False), xóa luôn cooldown trong RAM
                aid = a.get("id")
                if aid and not a.get("muse_locked") and a.get("ok") is True and "Đã reset" in (a.get("note") or ""):
                    self._COOLDOWN_UNTIL.pop(aid, None)
                    self._STUCK_STREAK.pop(aid, None)
                    self._TIMEOUT_STREAK.pop(aid, None)
                    self._ATTACH_STREAK.pop(aid, None)
                    self._OUTCOMES.pop(aid, None)
                    self._OUTCOME_TS.pop(aid, None)
            self.accounts = disk_accs
            self._accounts_mtime = mtime
        except Exception:
            pass

    def _ensure_accounts_flusher(self):
        if getattr(self, "_accounts_flusher_started", False):
            return
        self._accounts_flusher_started = True

        def _loop():
            while True:
                self._accounts_flush_ev.wait(timeout=ACCOUNTS_PERSIST_INTERVAL)
                self._accounts_flush_ev.clear()
                # Gom đợt thay đổi liên tiếp (vd 20 luồng Lay Cookie POST + gán proxy) vào 1 lần ghi đĩa duy nhất
                delay = 0.2 if getattr(self, "_accounts_flush_urgent", False) else 2.0
                self._accounts_flush_urgent = False
                time.sleep(delay)
                if not getattr(self, "_accounts_dirty", False):
                    continue
                self._flush_accounts_now()

        threading.Thread(target=_loop, daemon=True, name="accounts-disk-flusher").start()

    def _flush_accounts_now(self):
        """Chụp snapshot nhẹ dưới _LOCK (< 2ms) rồi ghi JSON gọn + fsync NGOÀI _LOCK để không bao giờ nghẽn Hub."""
        with _LOCK:
            if not getattr(self, "_accounts_dirty", False):
                return
            snap = [dict(a) for a in self.accounts]
            self._accounts_dirty = False
            self._accounts_written_at = time.time()
        with _ACCOUNTS_DISK_LOCK:
            try:
                _write(self.cfg.accounts_file, snap, compact=True)
                self._accounts_mtime = os.path.getmtime(self.cfg.accounts_file)
            except Exception:
                with _LOCK:
                    self._accounts_dirty = True

    def _save_accounts(self, force: bool = True, urgent: bool = False):
        now = time.time()
        self._accounts_dirty = True
        self._ensure_accounts_flusher()
        if urgent:
            self._accounts_flush_urgent = True
            self._accounts_flush_ev.set()
        elif force or (now - getattr(self, "_accounts_written_at", 0.0)) >= ACCOUNTS_PERSIST_INTERVAL:
            self._accounts_flush_ev.set()

    # ---------- Chế độ Máy Trạm (Cloudflare Hub Client) ----------
    def _hub_cfg(self) -> dict:
        try:
            import hub_manager
            return hub_manager.get_hub_node_config()
        except Exception:
            return {"is_client": False, "hub_server": "https://hub.aptm.io.vn", "client_id": "WORKER", "api_key": "m2a_museai_video_studio_2026"}

    def is_hub_client(self) -> bool:
        return bool(self._hub_cfg().get("is_client"))

    def _hub_remote_busy(self, aid: str) -> int:
        try:
            import hub_manager
            return hub_manager.HUB.get_active_lease_count(aid)
        except Exception:
            return 0

    def _send_hub_req(self, method: str, path: str, payload: dict | None = None, timeout: float = 8.0) -> tuple[int, dict]:
        import urllib.request
        import urllib.error
        cfg = self._hub_cfg()
        base = (cfg.get("hub_server") or "https://hub.aptm.io.vn").rstrip("/")
        url = f"{base}{path}"
        headers = {
            "Content-Type": "application/json",
            "X-Client-Id": str(cfg.get("client_id") or "WORKER"),
        }
        key = cfg.get("api_key") or getattr(self.cfg, "api_key", "") or "m2a_museai_video_studio_2026"
        if key:
            headers["Authorization"] = f"Bearer {key}"
            headers["X-Hub-Key"] = key
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                return resp.status, (json.loads(body) if body else {})
        except urllib.error.HTTPError as he:
            try:
                body = he.read().decode("utf-8", errors="replace")
                return he.code, (json.loads(body) if body else {"detail": body})
            except Exception:
                return he.code, {"detail": str(he)}
        except Exception as exc:
            return 0, {"detail": str(exc)}

    def _fetch_hub_status(self, force: bool = False) -> dict | None:
        now = time.time()
        cache = getattr(self, "_HUB_STATUS_CACHE", None)
        if cache and not force and cache.get("data") and (now - cache.get("ts", 0.0)) < 4.0:
            return cache["data"]
        code, data = self._send_hub_req("GET", "/api/hub/status", timeout=4.0)
        if code == 200 and isinstance(data, dict) and "total_accounts" in data:
            self._HUB_STATUS_CACHE = {"ts": now, "data": data}
            return data
        return cache.get("data") if cache else None

    def get_hub_daily_pacing(self, force: bool = False) -> dict | None:
        if not self.is_hub_client():
            return None
        st = self._fetch_hub_status(force=force)
        if not isinstance(st, dict) or not isinstance(st.get("daily_pacing"), dict):
            return None
        dp = dict(st["daily_pacing"])
        dp["daily_rest_accounts"] = int(st.get("daily_rest_accounts") or 0)
        dp["daily_done_today_accounts"] = int(st.get("daily_done_today_accounts") or 0)
        return dp

    def set_hub_daily_pacing(self, max_videos_per_day: int) -> tuple[bool, dict]:
        n = int(max_videos_per_day)
        if n not in (2, 15):
            return False, {"detail": "Chỉ hỗ trợ preset 2 hoặc 15 video/acc/ngày."}
        if not self.is_hub_client():
            return False, {"detail": "Chế độ standalone không kết nối Hub."}
        code, data = self._send_hub_req("POST", "/api/hub/daily-pacing", payload={"max_videos_per_day": n}, timeout=8.0)
        if code == 200 and isinstance(data, dict) and data.get("success"):
            self._HUB_STATUS_CACHE = None
            return True, data
        return False, (data if isinstance(data, dict) else {"detail": f"HTTP {code}"})

    def get_hub_proxy_pool(self, force: bool = False) -> tuple[bool, list[str]]:
        """Đồng bộ kho Proxy Trung Tâm từ Master Hub (cache 60s, không gây bão request khi 300 luồng chạy).
        Trả về (enabled, proxies). Nếu Hub tắt kho proxy hoặc không phải máy trạm Hub -> (False, [])."""
        if not self.is_hub_client():
            return False, []
        now = time.time()
        cache = getattr(self, "_HUB_PROXY_CACHE", None)
        if cache and not force and (now - cache.get("ts", 0.0)) < 60.0:
            return bool(cache.get("enabled")), list(cache.get("proxies") or [])
        lock = getattr(self, "_HUB_PROXY_LOCK", None)
        if lock is None:
            lock = threading.Lock()
            self._HUB_PROXY_LOCK = lock
        with lock:
            now = time.time()
            cache = getattr(self, "_HUB_PROXY_CACHE", None)
            if cache and not force and (now - cache.get("ts", 0.0)) < 60.0:
                return bool(cache.get("enabled")), list(cache.get("proxies") or [])
            code, data = self._send_hub_req("GET", "/api/hub/proxies", timeout=5.0)
            if code == 200 and isinstance(data, dict):
                enabled = bool(data.get("enabled"))
                proxies = [str(x).strip() for x in (data.get("proxies") or []) if str(x or "").strip()]
                self._HUB_PROXY_CACHE = {"ts": now, "ok_ts": now, "enabled": enabled and bool(proxies), "proxies": proxies}
                return bool(self._HUB_PROXY_CACHE["enabled"]), list(proxies)
            # Lỗi mạng thoáng qua -> giữ lại danh sách cũ thêm tối đa 10 phút, thử cập nhật lại sau 15s
            if cache and (now - cache.get("ok_ts", 0.0)) < 600.0:
                cache["ts"] = now - 45.0
                return bool(cache.get("enabled")), list(cache.get("proxies") or [])
            self._HUB_PROXY_CACHE = {"ts": now - 45.0, "ok_ts": 0.0, "enabled": False, "proxies": []}
            return False, []

    def _ensure_hub_heartbeat(self):
        if getattr(self, "_hub_hb_started", False):
            return
        self._hub_hb_started = True

        def _hb_loop():
            while True:
                time.sleep(25.0)
                try:
                    with _LOCK:
                        active_ids = [lid for lids in self._HUB_LEASES.values() for lid in lids]
                    if not active_ids:
                        continue
                    # Gửi gộp 1 request duy nhất cho toàn bộ 300 lease (0.3s thay vì 300 request tuần tự mất 105s);
                    # nếu Hub Server bản cũ chưa có /heartbeat-batch (404/405) thì lùi về từng lease.
                    code, _ = self._send_hub_req(
                        "POST",
                        "/api/hub/heartbeat-batch",
                        {"lease_ids": active_ids, "extend_sec": 90},
                        timeout=8.0,
                    )
                    if code in (404, 405):
                        for lid in active_ids:
                            self._send_hub_req("POST", "/api/hub/heartbeat", {"lease_id": lid, "extend_sec": 90}, timeout=5.0)
                except Exception:
                    pass

        threading.Thread(target=_hb_loop, daemon=True, name="hub-lease-heartbeat").start()

    # ---------- 账号 ----------
    def add_account(self, cookies: dict, label: str = "",
                    cookies_exp: dict | None = None,
                    enabled: bool = False) -> dict:
        with _LOCK:
            self._sync_from_disk()
            exp = {k: int(v) for k, v in (cookies_exp or {}).items()
                   if _is_pos(v)}
            now = int(time.time())
            clean_label = (label or "").strip()
            init_enabled = bool(enabled)

            # Nếu trong Studio đã có tài khoản (trùng email/label) thì ghi đè chứ không ghi mới
            matched = [
                a for a in self.accounts
                if clean_label and a.get("label", "").strip().lower() == clean_label.lower()
            ]
            if matched:
                target = matched[0]
                # Nếu trước đó có bản sao trùng lặp thì loại bỏ các bản sao thừa
                if len(matched) > 1:
                    extra_ids = {a["id"] for a in matched[1:]}
                    self.accounts = [a for a in self.accounts if a["id"] not in extra_ids]
                target["cookies"] = cookies
                target["cookies_exp"] = exp
                target["expires_at"] = account_expiry(exp, now)
                target["expiry_anchor"] = None
                target["enabled"] = init_enabled
                target["muse_locked"] = False      # cookie mới -> mở khoá TK (đã bị khoá vì phiên hết hạn)
                target["ok"] = None
                target["note"] = (
                    "Đã cập nhật cookie (ghi đè)"
                    if init_enabled
                    else "Mới nhập (ghi đè) — đang TẮT, bấm Bật để giao việc"
                )
                target["synced_at"] = now
                self._save_accounts()
                return target

            aid = uuid.uuid4().hex[:12]
            acc = {"id": aid, "label": clean_label or aid, "cookies": cookies,
                   "cookies_exp": exp, "expires_at": account_expiry(exp, now),
                   "expiry_anchor": None,
                   "enabled": init_enabled, "created_at": now,
                   "last_used": None, "last_keepalive": None, "use_count": 0,
                   "success_count": 0, "success_since_use": 0, "last_success_at": None,
                   "ok": None,
                   "note": "" if init_enabled else "Mới nhập — đang TẮT, bấm Bật để giao việc",
                   "synced_at": None}
            self.accounts.append(acc)
            self._save_accounts()
            return acc

    def list_accounts(self) -> list[dict]:
        if self.is_hub_client():
            return []
        with _LOCK:
            self._sync_from_disk()
            out = []
            now_sec = time.time()
            now_ts = int(now_sec)
            for a in self.accounts:
                item = {k: v for k, v in a.items() if k != "cookies"}
                ce = a.get("cookies_exp") or {}
                if _is_pos(ce.get("hatch_vml")):
                    item["expires_at"] = int(ce["hatch_vml"])
                item["cookie_count"] = len(a.get("cookies", {}))
                item["essential_ok"] = all(
                    a.get("cookies", {}).get(n) for n in ESSENTIAL_COOKIES)
                # 有效期是 hatch_vml 的实测 expires，还是按「2 天寿命」推算的
                item["expires_estimated"] = not _is_pos(ce.get("hatch_vml"))
                item["is_alive"] = bool(
                    a.get("enabled", True) and a.get("cookies")
                    and a.get("ok") is not False
                    and (not a.get("expires_at") or a["expires_at"] > now_ts)
                )
                item["quota_exhausted"] = account_exhausted(a)  # một nguồn sự thật cho giao diện
                cd_until = float(self._COOLDOWN_UNTIL.get(a["id"], 0.0) or 0.0)
                item["cooldown_remaining"] = max(0, int(cd_until - now_sec))
                item["busy_slots"] = int(self._BUSY_COUNT.get(a["id"], 0) + self._hub_remote_busy(a["id"]))
                out.append(item)
            return out

    def get_alive_accounts_count(self) -> int:
        if self.is_hub_client():
            st = self._fetch_hub_status()
            return int(st.get("alive_accounts", 0)) if st else 0
        now_ts = int(time.time())
        with _LOCK:
            self._sync_from_disk()
            return sum(1 for a in self.accounts
                       if a.get("enabled", True) and a.get("cookies")
                       and a.get("ok") is not False
                       and (not a.get("expires_at") or a["expires_at"] > now_ts))

    def proxy_summary(self) -> list[tuple[str, str, str, str]]:
        """Trả về bản tóm tắt siêu nhẹ (id, proxy, proxy_ip, proxy_status) dưới _LOCK (<0.3ms cho 1.600+ TK),
        tránh sao chép toàn bộ dict & gọi _hub_remote_busy hàng nghìn lần trong list_accounts()."""
        if self.is_hub_client():
            return []
        with _LOCK:
            return [
                (
                    a.get("id") or "",
                    a.get("proxy") or "",
                    str(a.get("proxy_ip") or ""),
                    str(a.get("proxy_status") or ""),
                )
                for a in self.accounts
            ]

    def _purge_account_runtime(self, aid: str):
        for dct in (
            self._COOLDOWN_UNTIL, self._QUOTA_STREAK, self._STUCK_STREAK, self._TIMEOUT_STREAK,
            self._ATTACH_STREAK, self._OUTCOMES, self._OUTCOME_TS,
            self._LAST_FAIL_TS, self._LAST_ACQUIRE_TS, self._LATENCY_EWMA,
        ):
            dct.pop(aid, None)

    def delete_account(self, aid: str) -> bool:
        with self._COND:
            self._sync_from_disk()
            n = len(self.accounts)
            self.accounts = [a for a in self.accounts if a["id"] != aid]
            if len(self.accounts) != n:
                self._purge_account_runtime(aid)
                self._save_accounts()
                self._COND.notify_all()
                return True
            return False

    @staticmethod
    def is_cookie_expired_lock(acc: dict) -> bool:
        """True nếu TK đang bị khoá CHỈ vì hết hạn cookie / thiếu hatch_vml (còn sống, chỉ cần lấy lại cookie OTP).
        Trả False nếu TK chết thật (Muse is disconnected / DISABLED / banned / suspended)."""
        if not acc or not acc.get("muse_locked"):
            return False
        note = str(acc.get("note") or "").lower()
        dead_markers = (
            "muse is disconnected",
            "muse ngắt kết nối",
            "tk chết",
            "disabled",
            "suspended",
            "banned",
            "gửi ticket",
        )
        if any(m in note for m in dead_markers):
            return False
        expired_markers = (
            "cookie hết hạn",
            "hết hạn cookie",
            "http 401",
            "thiếu cookie máy ảo",
            "hatch_vml",
            "lấy lại cookie",
            "lấy cookie mới",
            "phiên tk hết hạn",
            "relogin",
            "đăng nhập lại",
        )
        if any(m in note for m in expired_markers):
            return True
        cookies = acc.get("cookies") or {}
        if not cookies.get("hatch_vml"):
            return True
        return False

    @classmethod
    def is_permanently_dead_lock(cls, acc: dict) -> bool:
        """True nếu TK bị khoá vì chết thật (Muse is disconnected / khoá bảo vệ), KHÔNG phải hết hạn cookie 401."""
        return bool(acc and acc.get("muse_locked") and not cls.is_cookie_expired_lock(acc))

    def delete_accounts_by_mode(self, mode: str) -> list[str]:
        """Xóa hàng loạt tài khoản theo chế độ: 'all', 'dead'/'locked' (CHỈ TK chết thật, bảo vệ TK hết cookie 401),
        'cookie_expired' (chỉ xóa TK 401 khi yêu cầu tường minh), 'exhausted'.
        Tự sao lưu kho hiện tại ra data/backups trước khi xóa và chỉ ghi đĩa 1 lần."""
        if self.is_hub_client():
            return []
        m = str(mode or "").strip().lower()
        if m not in ("all", "locked", "dead", "cookie_expired", "exhausted"):
            raise ValueError(f"Unsupported delete mode: {mode!r}")

        def _matches(acc: dict) -> bool:
            if m == "all":
                return True
            if m in ("locked", "dead"):
                return self.is_permanently_dead_lock(acc)
            if m == "cookie_expired":
                return self.is_cookie_expired_lock(acc)
            return is_quota_exhausted_badge(acc) or account_exhausted(acc)

        with self._COND:
            self._sync_from_disk()
            removed_ids = [a["id"] for a in self.accounts if _matches(a)]
            if not removed_ids:
                return []
            if self.accounts:
                self._save_accounts(force=True)
                backup_accounts(self.cfg.accounts_file, force=True)
            rem_set = set(removed_ids)
            self.accounts = [a for a in self.accounts if a["id"] not in rem_set]
            for aid in removed_ids:
                self._purge_account_runtime(aid)
            self._save_accounts(force=True)
            self._COND.notify_all()
            return removed_ids

    @staticmethod
    def is_account_stale_no_success(acc: dict, max_hours: float, now_ts: float | None = None) -> bool:
        """True nếu tài khoản đã quá `max_hours` giờ mà không tạo được video thành công nào.
        - Đã từng tạo video thành công: tính từ `last_success_at`.
        - Chưa từng tạo thành công: tính từ `created_at` (không xóa oan TK mới thêm chưa đủ ngưỡng giờ)."""
        hours = float(max_hours or 0)
        if hours <= 0:
            return False
        now = time.time() if now_ts is None else float(now_ts)
        last_ok = float(acc.get("last_success_at") or 0)
        if last_ok > 0:
            ref_ts = last_ok
        else:
            created = float(acc.get("created_at") or 0)
            if created <= 0:
                return False
            ref_ts = created
        return (now - ref_ts) >= (hours * 3600.0)

    def delete_stale_accounts(self, max_hours: float = 50.0) -> list[dict]:
        """Xóa các tài khoản quá `max_hours` giờ không tạo video thành công (bỏ qua TK đang chạy).
        Tự sao lưu kho hiện tại ra data/backups trước khi xóa. Trả về danh sách tóm tắt TK đã xóa."""
        if self.is_hub_client():
            return []
        hours = max(1.0, min(720.0, float(max_hours or 50.0)))
        now = time.time()
        with self._COND:
            self._sync_from_disk()
            stale = []
            for a in self.accounts:
                aid = a.get("id")
                if not aid:
                    continue
                if (self._BUSY_COUNT.get(aid, 0) + self._hub_remote_busy(aid)) > 0:
                    continue
                if self.is_cookie_expired_lock(a):
                    continue  # Không xóa oan TK chỉ hết hạn cookie (HTTP 401) — vẫn còn sống để lấy lại cookie
                if self.is_account_stale_no_success(a, hours, now_ts=now):
                    stale.append(a)
            if not stale:
                return []
            if self.accounts:
                self._save_accounts(force=True)
                backup_accounts(self.cfg.accounts_file, force=True)
            rem_set = {a["id"] for a in stale}
            removed_info = [
                {
                    "id": a["id"],
                    "label": a.get("label") or a["id"],
                    "last_success_at": a.get("last_success_at"),
                    "created_at": a.get("created_at"),
                }
                for a in stale
            ]
            self.accounts = [a for a in self.accounts if a["id"] not in rem_set]
            for aid in rem_set:
                self._purge_account_runtime(aid)
            self._save_accounts(force=True)
            self._COND.notify_all()
            return removed_info

    def pick_account(self, preferred_id: str | None = None, rotate: bool = True,
                     force_rotate: bool = False, exclude_id: str | None = None) -> dict | None:
        """选择可用账号：优先复用当前已预热的健康账号（减少切号重连耗时），每满 15 次或遇错自动轮转。"""
        if self.is_hub_client():
            acc = self.acquire_account(preferred_id=preferred_id, exclude_id=exclude_id, timeout=15.0)
            if acc:
                threading.Timer(45.0, lambda aid=acc["id"]: self.release_account(aid)).start()
            return acc
        with _LOCK:
            self._sync_from_disk()
            live = [a for a in self.accounts if a.get("enabled", True) and a.get("cookies")]
            if not live:
                return None
            if exclude_id and len(live) > 1:
                live = [a for a in live if a["id"] != exclude_id] or live
            if preferred_id and not force_rotate:
                for a in live:
                    if a["id"] == preferred_id and a.get("ok") is not False:
                        sticky_n = getattr(self, "_sticky_count", 0) if getattr(self, "_sticky_id", None) == preferred_id else 0
                        if not rotate or sticky_n < 15:
                            self._sticky_id = preferred_id
                            self._sticky_count = sticky_n + 1
                            a["last_used"] = time.time()
                            a["use_count"] = a.get("use_count", 0) + 1
                            self._save_accounts(force=False)
                            return a
            healthy = [a for a in live if a.get("ok") is not False]
            candidates = healthy if healthy else live
            candidates.sort(key=lambda a: (a.get("last_used") or 0.0, a.get("use_count") or 0))
            acc = candidates[0]
            self._sticky_id = acc["id"]
            self._sticky_count = 1
            acc["last_used"] = time.time()
            acc["use_count"] = acc.get("use_count", 0) + 1
            self._save_accounts(force=False)
            return acc

    # Số việc đang chạy của từng TK; mỗi TK nhận tối đa MAX_JOBS_PER_ACCOUNT việc cùng lúc (ô "Video/TK": 1 hoặc 2).
    _BUSY_COUNT: dict[str, int] = {}
    _LAST_ACQUIRE_TS: dict[str, float] = {}
    _LAST_FAIL_TS: dict[str, float] = {}
    _LATENCY_EWMA: dict[str, float] = {}
    _WARM_IDS_PROVIDER = None
    MAX_JOBS_PER_ACCOUNT = 1
    # Chế độ chia TK: "smart" = tối ưu tốc độ & warm session, "even" = chia đều, "concentrate" = dồn chạm limit 24h nhanh.
    ACCOUNT_DISPATCH_MODE = "even"
    # Khoảng cách tối thiểu (giây) trước khi giao luồng thứ 2 vào cùng 1 tài khoản đang bận để tránh nghẽn máy ảo Muse.
    SAME_ACCOUNT_STAGGER_SECONDS = 15.0
    # Bỏ qua TK hết sạch cả gói tuần (100%) lẫn token bổ sung (0 token) khi giao việc.
    SKIP_EXHAUSTED = True
    _last_all_exhausted_warn = 0.0
    _COND = threading.Condition(_LOCK)

    @classmethod
    def set_warm_ids_provider(cls, provider_fn):
        cls._WARM_IDS_PROVIDER = provider_fn

    @classmethod
    def _get_warm_ids(cls) -> set[str]:
        fn = cls._WARM_IDS_PROVIDER
        if not callable(fn):
            return set()
        try:
            res = fn()
            return set(res) if res else set()
        except Exception:
            return set()

    def record_latency(self, aid: str, duration_s: float):
        """Cập nhật EWMA thời gian tạo video thành công (giây) cho tài khoản (dùng cho chế độ 'smart')."""
        try:
            d = float(duration_s)
        except (TypeError, ValueError):
            return
        if d <= 0:
            return
        d = max(5.0, min(d, 360.0))
        with self._COND:
            prev = self._LATENCY_EWMA.get(aid)
            self._LATENCY_EWMA[aid] = d if prev is None else (0.35 * d + 0.65 * prev)

    def set_skip_exhausted(self, on) -> bool:
        with self._COND:
            Store.SKIP_EXHAUSTED = bool(on)
            self._COND.notify_all()
        return Store.SKIP_EXHAUSTED

    def block_until(self, aid: str, seconds: float):
        """Cho TK nghỉ `seconds` giây (trong RAM). Dùng khi Muse TỪ CHỐI thật vì hết hạn ngạch."""
        with self._COND:
            self._COOLDOWN_UNTIL[aid] = time.time() + seconds
            if self.is_hub_client():
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                fb["cooldown_seconds"] = max(float(fb.get("cooldown_seconds") or 0.0), float(seconds))
            self._COND.notify_all()

    _QUOTA_STREAK: dict[str, int] = {}

    def record_quota_exhausted(self, aid: str, is_weekly: bool = False) -> int:
        """Bậc thang cooldown khi chạm hạn ngạch video.
        - 24h: lần 1 -> 2 -> 3+ theo QUOTA_COOLDOWN_TIERS (mặc định 6h -> 12h -> 24h).
        - 7 ngày (is_weekly=True): nghỉ thẳng tối thiểu tier cuối / 24h để tránh vòng lặp đánh thức vô ích.
        Trả về số giây nghỉ áp dụng. Tự xóa bậc khi TK tạo được 1 video thành công."""
        tiers = QUOTA_COOLDOWN_TIERS or (7200, 14400, 21600)
        rest_sec = max(int(tiers[-1]), 24 * 3600) if is_weekly else int(tiers[0])
        if self.is_hub_client():
            with self._COND:
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                fb["quota_exhausted"] = True
                if is_weekly:
                    fb["weekly_quota_exhausted"] = True
                # Gửi kèm cooldown_seconds dự phòng để tương thích ngược nếu Hub vẫn đang ở bản cũ (<=v1.3.5)
                fb["cooldown_seconds"] = max(float(fb.get("cooldown_seconds") or 0.0), float(rest_sec))
                self._COOLDOWN_UNTIL[aid] = max(self._COOLDOWN_UNTIL.get(aid, 0.0), time.time() + rest_sec)
                self._COND.notify_all()
            return rest_sec
        with self._COND:
            if is_weekly:
                self._QUOTA_STREAK[aid] = max(self._QUOTA_STREAK.get(aid, 0) + 1, len(tiers))
                sec = rest_sec
            else:
                n = self._QUOTA_STREAK.get(aid, 0) + 1
                self._QUOTA_STREAK[aid] = n
                sec = tiers[min(n - 1, len(tiers) - 1)]
            self._COOLDOWN_UNTIL[aid] = max(self._COOLDOWN_UNTIL.get(aid, 0.0), time.time() + sec)
            self._COND.notify_all()
            return sec

    def set_max_jobs_per_account(self, n) -> int:
        v = normalize_jobs_per_account(n)
        with self._COND:
            Store.MAX_JOBS_PER_ACCOUNT = v
            self._COND.notify_all()
        return Store.MAX_JOBS_PER_ACCOUNT

    def set_account_dispatch_mode(self, mode) -> str:
        v = normalize_dispatch_mode(mode)
        with self._COND:
            Store.ACCOUNT_DISPATCH_MODE = v
            self._COND.notify_all()
        return Store.ACCOUNT_DISPATCH_MODE
    # Cooldown (trong RAM, mở lại app là xóa): TK kẹt VM liên tiếp thì cho nghỉ, hết giờ nghỉ được thử lại 1 lần.
    _STUCK_STREAK: dict[str, int] = {}
    _COOLDOWN_UNTIL: dict[str, float] = {}

    def in_cooldown(self, aid: str) -> bool:
        return self._COOLDOWN_UNTIL.get(aid, 0.0) > time.time()

    def record_vm_stuck(self, aid: str) -> bool:
        """Ghi nhận 1 lần TK không kết nối được VM. Trả về True nếu TK vừa bị cho nghỉ."""
        if self.is_hub_client():
            with self._COND:
                self._HUB_PENDING_FB.setdefault(aid, {})["vm_stuck"] = True
            return False
        with self._COND:
            n = self._STUCK_STREAK.get(aid, 0) + 1
            self._STUCK_STREAK[aid] = n
            if n >= STUCK_COOLDOWN_AFTER:
                self._COOLDOWN_UNTIL[aid] = time.time() + STUCK_COOLDOWN_SECONDS
                return True
            return False

    _ATTACH_STREAK: dict[str, int] = {}

    def record_attach_fail(self, aid: str, limit: int = 3) -> bool:
        """Ghi 1 lần TK không đính được ảnh (no-file-input). Đủ `limit` lần liên tiếp -> True (app cho TK nghỉ)."""
        if self.is_hub_client():
            with self._COND:
                self._HUB_PENDING_FB.setdefault(aid, {})["attach_fail"] = True
            return False
        with self._COND:
            n = self._ATTACH_STREAK.get(aid, 0) + 1
            self._ATTACH_STREAK[aid] = n
            return n >= limit

    _TIMEOUT_STREAK: dict[str, int] = {}

    def record_timeout(self, aid: str, limit: int = 3) -> int:
        """Ghi 1 lần TK "im lặng" (nhận việc nhưng Muse không trả video, hết giờ chờ). Đủ `limit` lần liên tiếp (không xen
        lần thành công nào) -> trả về số giây TK cần nghỉ (TK chưa từng ra video nghỉ 3 giờ, TK từng ra video nghỉ 1 giờ), chưa đủ -> 0.
        Hết giờ nghỉ TK được thử lại; còn timeout thì chuỗi vẫn >= limit nên nghỉ tiếp ngay."""
        if self.is_hub_client():
            with self._COND:
                self._HUB_PENDING_FB.setdefault(aid, {})["timeout_fail"] = True
            return 0
        with self._COND:
            n = self._TIMEOUT_STREAK.get(aid, 0) + 1
            self._TIMEOUT_STREAK[aid] = n
            if n < limit:
                return 0
            acc = next((a for a in self.accounts if a["id"] == aid), None)
            never_ok = not int((acc or {}).get("success_count") or 0)
            seconds = 3 * 3600 if never_ok else 3600
            self._COOLDOWN_UNTIL[aid] = time.time() + seconds
            return seconds

    # Chất lượng TK theo kết quả các lượt gần nhất (trong RAM): TK hay lỗi/im lặng được giao ÍT việc hơn thay vì chia đều.
    QUALITY_WINDOW = 12          # số lượt gần nhất được tính
    QUALITY_MIN_SAMPLES = 6      # chưa đủ số lượt này thì coi như TK tốt (chưa đủ dữ liệu để kết luận)
    QUALITY_PROBE_AFTER = 1200   # TK bị cho 0 việc: sau chừng này giây (kể từ lượt cuối) được thử lại 1 việc
    _OUTCOMES: dict[str, deque] = {}
    _OUTCOME_TS: dict[str, float] = {}

    def record_outcome(self, aid: str, ok: bool):
        """Ghi kết quả 1 lượt tạo video của TK (True = ra video, False = lỗi do TK/Muse/proxy)."""
        if self.is_hub_client():
            with self._COND:
                self._HUB_PENDING_FB.setdefault(aid, {})["outcome_ok"] = bool(ok)
            return
        with self._COND:
            dq = self._OUTCOMES.get(aid)
            if dq is None:
                dq = self._OUTCOMES[aid] = deque(maxlen=self.QUALITY_WINDOW)
            dq.append(bool(ok))
            self._OUTCOME_TS[aid] = time.time()
            if ok:
                self._LAST_FAIL_TS.pop(aid, None)
            else:
                self._LAST_FAIL_TS[aid] = self._OUTCOME_TS[aid]

    def quality_rate(self, aid: str) -> tuple[float | None, int]:
        """(tỉ lệ thành công, số lượt đã ghi) trong cửa sổ gần nhất; tỉ lệ None nếu chưa đủ dữ liệu."""
        dq = self._OUTCOMES.get(aid)
        n = len(dq) if dq else 0
        if n < self.QUALITY_MIN_SAMPLES:
            return None, n
        return sum(dq) / n, n

    def effective_limit(self, aid: str, base_limit: int) -> int:
        """Số việc tối đa TK được nhận cùng lúc: TK tốt = base_limit; thành công 15-50% = 1 việc; dưới 15% = 0 (nghỉ),
        quá QUALITY_PROBE_AFTER giây không có lượt mới thì cho thử lại 1 việc để biết TK đã hồi chưa."""
        rate, _n = self.quality_rate(aid)
        if rate is None or rate >= 0.5:
            return base_limit
        if rate >= 0.15:
            return min(base_limit, 1)
        if time.time() - self._OUTCOME_TS.get(aid, 0.0) >= self.QUALITY_PROBE_AFTER:
            return min(base_limit, 1)
        return 0

    def capacity_snapshot(self) -> dict:
        """Số TK dùng được và tổng số 'ô' việc song song hiện có (để gợi ý số luồng hợp lý)."""
        if self.is_hub_client():
            st = self._fetch_hub_status() or {}
            base = int(st.get("max_slots_per_account") or Store.MAX_JOBS_PER_ACCOUNT or 1)
            total = int(st.get("total_accounts") or 0)
            usable = int(st.get("alive_accounts") or 0)
            slots = int(st.get("total_slots") or (usable * base))
            return {
                "accounts_total": total,
                "accounts_usable": usable,
                "slots": slots,
                "jobs_per_account": base,
                "warm_accounts": len(Store._get_warm_ids()),
                "busy_total": sum(self._BUSY_COUNT.values()),
                "dispatch_mode": Store.ACCOUNT_DISPATCH_MODE,
                "is_hub_client": True,
            }
        with self._COND:
            self._sync_from_disk()
            base = Store.MAX_JOBS_PER_ACCOUNT
            enabled_all = [a for a in self.accounts if a.get("enabled", True)]
            no_vml = sum(1 for a in enabled_all if not (a.get("cookies") or {}).get("hatch_vml"))
            live = [a for a in enabled_all if (a.get("cookies") or {}).get("hatch_vml")]
            unlocked = [a for a in live if not a.get("muse_locked")]
            in_cd = sum(1 for a in unlocked if self.in_cooldown(a["id"]))
            usable = [a for a in unlocked if not self.in_cooldown(a["id"])]
            exh_skipped = 0
            if Store.SKIP_EXHAUSTED and live and not all(account_exhausted(a) for a in live):
                before_n = len(usable)
                usable = [a for a in usable if not account_exhausted(a)]
                exh_skipped = before_n - len(usable)
            low_q = sum(1 for a in usable if self.effective_limit(a["id"], base) <= 0)
            slots = sum(self.effective_limit(a["id"], base) for a in usable)
            usable_ids = {a["id"] for a in usable if self.effective_limit(a["id"], base) > 0}
            warm_ids = Store._get_warm_ids() & usable_ids
            return {
                "accounts_total": len(self.accounts),
                "accounts_usable": len(usable_ids),
                "accounts_cooldown": in_cd,
                "accounts_exhausted": exh_skipped,
                "accounts_low_quality": low_q,
                "accounts_no_vml": no_vml,
                "slots": slots,
                "jobs_per_account": base,
                "warm_accounts": len(warm_ids),
                "busy_total": sum(self._BUSY_COUNT.values()),
                "dispatch_mode": Store.ACCOUNT_DISPATCH_MODE,
            }

    def record_vm_ok(self, aid: str, duration_s: float | None = None):
        """TK vừa render thành công: xóa chuỗi kẹt và giờ nghỉ, cập nhật tốc độ EWMA."""
        if duration_s is not None:
            self.record_latency(aid, duration_s)
        if self.is_hub_client():
            with self._COND:
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                fb["vm_ok"] = True
                if duration_s is not None:
                    fb["duration_s"] = round(float(duration_s), 2)
            return
        self.record_outcome(aid, True)
        with self._COND:
            self._TIMEOUT_STREAK.pop(aid, None)
            self._ATTACH_STREAK.pop(aid, None)
            self._STUCK_STREAK.pop(aid, None)
            self._QUOTA_STREAK.pop(aid, None)
            self._COOLDOWN_UNTIL.pop(aid, None)
            self._LAST_FAIL_TS.pop(aid, None)
            self._COND.notify_all()

    def clear_cooldown(self, aid: str):
        """Xoá giờ nghỉ + chuỗi kẹt VM của TK (không ghi kết quả thành công). Dùng sau khi TK vừa được đổi sang proxy sống."""
        with self._COND:
            self._STUCK_STREAK.pop(aid, None)
            self._TIMEOUT_STREAK.pop(aid, None)
            self._QUOTA_STREAK.pop(aid, None)
            self._COOLDOWN_UNTIL.pop(aid, None)
            self._LAST_FAIL_TS.pop(aid, None)
            self._OUTCOMES.pop(aid, None)
            self._OUTCOME_TS.pop(aid, None)
            self._COND.notify_all()

    def clear_quality_penalties(self) -> int:
        """Xoá điểm phạt chất lượng tạm trong RAM (_OUTCOMES) mà KHÔNG đụng vào cooldown hạn mức 24h (_COOLDOWN_UNTIL)."""
        with self._COND:
            cleared = len(self._OUTCOMES)
            self._OUTCOMES.clear()
            self._OUTCOME_TS.clear()
            self._LAST_FAIL_TS.clear()
            self._COND.notify_all()
            return cleared

    def _acquire_from_hub(self, preferred_id: str | None = None, exclude_id: str | None = None,
                          timeout: float = 60.0) -> dict | None:
        """Máy Trạm thuê 1 Slot tài khoản từ Máy Chủ qua mạng Tailscale."""
        import logging
        log = logging.getLogger("muse2api")
        deadline = time.monotonic() + max(5.0, timeout)
        cfg = self._hub_cfg()
        client_id = str(cfg.get("client_id") or "WORKER")
        payload = {
            "client_id": client_id,
            "task_type": "video",
            "timeout_sec": 150,
            "preferred_id": preferred_id,
            "exclude_ids": [exclude_id] if exclude_id else [],
            "skip_exhausted": Store.SKIP_EXHAUSTED,
        }
        while True:
            code, data = self._send_hub_req("POST", "/api/hub/lease", payload, timeout=10.0)
            if code == 200 and isinstance(data, dict) and data.get("success") and data.get("account"):
                acc = dict(data["account"])
                lease_id = str(data.get("lease_id") or "")
                aid = acc["id"]
                acc["_from_hub"] = True
                acc["_lease_id"] = lease_id
                with self._COND:
                    self._HUB_ACCOUNTS[aid] = acc
                    if lease_id:
                        self._HUB_LEASES.setdefault(aid, []).append(lease_id)
                    self._HUB_PENDING_FB[aid] = {"from_sdk": False}
                self._ensure_hub_heartbeat()
                log.info("🖧 [Hub Client] Đã mượn %s của TK %s (%s) từ Máy Chủ",
                         data.get("slot_label", "Slot"), aid, acc.get("label", aid))
                return acc

            rem = deadline - time.monotonic()
            if rem <= 0:
                log.warning("🖧 [Hub Client] Hết thời gian chờ mượn TK từ Máy Chủ (%s): %s",
                            cfg.get("hub_server"), (data or {}).get("detail") or code)
                return None
            time.sleep(min(2.5, max(0.3, rem)))

    def acquire_account(self, preferred_id: str | None = None, exclude_id: str | None = None,
                        timeout: float = 60.0) -> dict | None:
        """Thuê tài khoản cho luồng render worker. Mỗi tài khoản phục vụ tối đa MAX_JOBS_PER_ACCOUNT luồng cùng lúc,
        ưu tiên TK đang ít việc nhất (chia đều trước khi chồng việc), bỏ qua TK đang nghỉ (cooldown) vì kẹt VM."""
        if self.is_hub_client():
            return self._acquire_from_hub(preferred_id=preferred_id, exclude_id=exclude_id, timeout=timeout)

        deadline = time.monotonic() + timeout
        with self._COND:
            while True:
                self._sync_from_disk()
                busy = self._BUSY_COUNT
                limit = Store.MAX_JOBS_PER_ACCOUNT
                live = [a for a in self.accounts if a.get("enabled", True) and (a.get("cookies") or {}).get("hatch_vml")]
                available = [a for a in live if (busy.get(a["id"], 0) + self._hub_remote_busy(a["id"])) < self.effective_limit(a["id"], limit)
                             and not self.in_cooldown(a["id"]) and not a.get("muse_locked")]
                if exclude_id and len(available) > 1:
                    available = [a for a in available if a["id"] != exclude_id] or available

                if Store.SKIP_EXHAUSTED and available:
                    # Bỏ qua TK hết token: TK còn token đang bận thì luồng CHỜ (không tràn sang TK hết token).
                    # Chỉ khi TOÀN BỘ TK đều hết token mới dùng như cũ (không để hệ thống tự kẹt hoặc đẩy hàng loạt SP vào
                    # trạng thái lỗi) và cảnh báo.
                    if all(account_exhausted(a) for a in live):
                        if time.time() - Store._last_all_exhausted_warn > 300:
                            Store._last_all_exhausted_warn = time.time()
                            import logging
                            logging.getLogger("muse2api").warning(
                                "⚠ [Hạn mức] Tất cả TK đều hết token -> vẫn giao việc như cũ. Kiểm tra lại hạn mức ở tab Tài Khoản Muse.")
                    else:
                        available = [a for a in available if not account_exhausted(a)]

                now_ts = time.time()
                wait_hint = 2.0
                if available:
                    # Nếu TK đang có 1 luồng chạy (busy >= 1), bắt buộc chờ cách luồng trước tối thiểu SAME_ACCOUNT_STAGGER_SECONDS
                    # để 2 luồng không lao vào cùng 1 máy ảo Muse cùng lúc gây nghẽn.
                    stagger = self.SAME_ACCOUNT_STAGGER_SECONDS
                    ready = [
                        a for a in available
                        if (busy.get(a["id"], 0) + self._hub_remote_busy(a["id"])) == 0
                        or (now_ts - self._LAST_ACQUIRE_TS.get(a["id"], 0.0)) >= stagger
                    ]
                    if not ready:
                        soonest = min(
                            max(0.2, stagger - (now_ts - self._LAST_ACQUIRE_TS.get(a["id"], 0.0)))
                            for a in available
                        )
                        wait_hint = min(2.0, soonest)
                    else:
                        warm_ids = Store._get_warm_ids()
                        pick_key = lambda a: account_sort_key(a, busy.get(a["id"], 0) + self._hub_remote_busy(a["id"]), now_ts=now_ts, warm_ids=warm_ids)  # noqa: E731
                        pref = next((a for a in ready if a["id"] == preferred_id and a.get("ok") is not False), None) if preferred_id else None
                        acc = pref if pref else min(ready, key=pick_key)

                        busy[acc["id"]] = busy.get(acc["id"], 0) + 1
                        self._LAST_ACQUIRE_TS[acc["id"]] = now_ts
                        acc["last_used"] = now_ts
                        acc["use_count"] = acc.get("use_count", 0) + 1
                        self._save_accounts(force=False)
                        return acc

                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                self._COND.wait(timeout=min(wait_hint, rem))

    def set_locked(self, aid: str, locked: bool, note: str = ""):
        """Khoá/mở khoá TK bị Muse ngắt kết nối. TK khoá KHÔNG được giao việc (kể cả sau khi khởi động lại phần mềm) cho tới
        khi người dùng mở khoá. Cờ riêng 'muse_locked' (không dùng ghi chú vì tác vụ giữ phiên tự ghi đè ghi chú)."""
        if self.is_hub_client():
            with _LOCK:
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                fb["muse_locked"] = bool(locked)
                if note:
                    fb["note"] = note[:300]
            return
        with _LOCK:
            if self.is_hub_client():
                return None
            self._sync_from_disk()
            for a in self.accounts:
                if a["id"] == aid:
                    a["muse_locked"] = bool(locked)
                    if note:
                        a["note"] = note[:300]
                    if not locked:
                        a["ok"] = None
                    break
            else:
                return
            self._save_accounts()
        with self._COND:
            self._COND.notify_all()

    def reset_all_accounts(self) -> int:
        """Reset toàn bộ tài khoản về trạng thái sẵn sàng hoạt động:
        - Mở khoá muse_locked = False, enabled = True, ok = True
        - Xóa mọi bộ đếm cooldown, kẹt VM, timeout, lịch sử chất lượng trong RAM
        - Gia hạn lại mốc ước tính expires_at (+48h) cho các TK bị đánh dấu quá hạn để cho phép thử lại."""
        now_ts = int(time.time())
        with self._COND:
            self._sync_from_disk()
            count = 0
            for a in self.accounts:
                if a.get("enabled") is None:
                    a["enabled"] = True
                a["checked_at"] = now_ts
                cks = a.get("cookies") or {}
                if not cks.get("hatch_vml"):
                    a["muse_locked"] = True
                    a["ok"] = False
                    a["note"] = "Thiếu cookie máy ảo (hatch_vml) do chưa hoàn tất đăng nhập — cần chạy Tự động đăng nhập lại (Relogin)"
                    continue
                a["muse_locked"] = False
                a["ok"] = True
                a["note"] = "Đã reset — sẵn sàng chạy lại"
                ce = dict(a.get("cookies_exp") or {})
                if _is_pos(ce.get("hatch_vml")) and int(ce["hatch_vml"]) <= now_ts:
                    ce.pop("hatch_vml", None)
                    a["cookies_exp"] = ce
                if not a.get("expires_at") or int(a.get("expires_at") or 0) <= now_ts:
                    a["expiry_anchor"] = now_ts
                    a["expires_at"] = account_expiry(ce, now_ts)
                if a.get("proxy_status") == "dead":
                    a["proxy_status"] = "unknown"
                    a.pop("proxy_error", None)
                count += 1
            self._COOLDOWN_UNTIL.clear()
            self._QUOTA_STREAK.clear()
            self._STUCK_STREAK.clear()
            self._TIMEOUT_STREAK.clear()
            self._ATTACH_STREAK.clear()
            self._OUTCOMES.clear()
            self._OUTCOME_TS.clear()
            self._LATENCY_EWMA.clear()
            self._save_accounts(force=True, urgent=True)
            self._COND.notify_all()
            return count

    def record_success(self, aid: str):
        """Cộng 1 vào 'Video thành công' của TK: chỉ gọi khi video đã ra VÀ ghép/lưu xong (khác 'Số lần dùng' = số lượt
        được giao việc, kể cả lượt lỗi)."""
        if self.is_hub_client():
            cfg = self._hub_cfg()
            pl = {
                "account_id": aid,
                "client_id": cfg.get("client_id") or "WORKER",
                "video_success": True,
            }
            def _do_report(payload=pl):
                for wait_s in (0.0, 1.0, 3.0):
                    if wait_s > 0:
                        time.sleep(wait_s)
                    code, _ = self._send_hub_req("POST", "/api/hub/report", payload, timeout=10.0)
                    if code == 200:
                        return

            rel_pool = getattr(self, "_hub_release_pool", None)
            if rel_pool is None:
                from concurrent.futures import ThreadPoolExecutor
                rel_pool = ThreadPoolExecutor(max_workers=24, thread_name_prefix="hub-rel")
                self._hub_release_pool = rel_pool
            rel_pool.submit(_do_report)
            return
        with _LOCK:
            self._sync_from_disk()
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    a["success_count"] = int(a.get("success_count") or 0) + 1
                    a["last_success_at"] = now_ts
                    self._QUOTA_STREAK.pop(aid, None)
                    break
            else:
                return
            self._save_accounts(force=False)

    def flush(self):
        """Ghi ép toàn bộ dữ liệu tài khoản và tasks xuống đĩa ngay (dùng khi tắt app)."""
        if not self.is_hub_client():
            with _LOCK:
                self._accounts_dirty = True
            self._flush_accounts_now()
        try:
            self._flush_tasks_now()
        except Exception:  # noqa: BLE001
            pass

    def release_account(self, aid: str):
        """Trả tài khoản lại cho Pool sau khi worker hoàn thành tác vụ."""
        lease_id = ""
        fb = {}
        with self._COND:
            lids = self._HUB_LEASES.get(aid)
            if lids:
                lease_id = lids.pop(0)
                if not lids:
                    self._HUB_LEASES.pop(aid, None)
            fb = self._HUB_PENDING_FB.pop(aid, {})
            n = self._BUSY_COUNT.get(aid, 0) - 1
            if n > 0:
                self._BUSY_COUNT[aid] = n
            else:
                self._BUSY_COUNT.pop(aid, None)
            self._COND.notify_all()

        if lease_id or self.is_hub_client():
            cfg = self._hub_cfg()
            status = "success" if fb.get("vm_ok") else ("error" if fb.get("ok") is False or fb.get("muse_locked") else "success")
            payload = {
                "lease_id": lease_id,
                "account_id": aid,
                "client_id": str(cfg.get("client_id") or "WORKER"),
                "status": status,
                "from_sdk": False,
                **fb,
            }
            def _do_release(pl=payload):
                for wait_s in (0.0, 0.5, 1.5, 3.0):
                    if wait_s > 0:
                        time.sleep(wait_s)
                    code, _ = self._send_hub_req("POST", "/api/hub/release", pl, timeout=10.0)
                    if code == 200:
                        return

            rel_pool = getattr(self, "_hub_release_pool", None)
            if rel_pool is None:
                from concurrent.futures import ThreadPoolExecutor
                rel_pool = ThreadPoolExecutor(max_workers=24, thread_name_prefix="hub-rel")
                self._hub_release_pool = rel_pool
            rel_pool.submit(_do_release)

    def touch_keepalive(self, aid: str, ok: bool | None = True, note: str = ""):
        """ok=None 仅记录未确认的检测；保留上次账号状态、成功保活时间和有效期。"""
        if self.is_hub_client():
            with _LOCK:
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                if ok is not None:
                    fb["ok"] = ok
                if note:
                    fb["note"] = note[:300]
            return
        with _LOCK:
            self._sync_from_disk()
            now_ts = int(time.time())
            for a in self.accounts:
                if a["id"] == aid:
                    if ok is not None:
                        a["ok"] = ok
                    if ok is True:
                        a["last_keepalive"] = now_ts
                        # ponytail: 只信实际 Cookie 到期时间或原导入锚点，不凭检测成功虚推 48h。
                        a["expires_at"] = account_expiry(
                            a.get("cookies_exp"), a.get("expiry_anchor") or a.get("created_at"))
                    if note:
                        cur_note = a.get("note") or ""
                        if ("Tự động duy trì" in note or "Phiên hợp lệ (VM:" in note) and any(
                            k in cur_note for k in ("hết hạn ngạch", "hết sạch", "Tác vụ gián đoạn", "403 Region", "chặn khu vực")
                        ):
                            pass
                        else:
                            a["note"] = note[:300]
                    a["checked_at"] = now_ts
            self._save_accounts(force=False)

    def mark(self, aid: str, ok: bool, note: str = ""):
        if self.is_hub_client():
            with _LOCK:
                fb = self._HUB_PENDING_FB.setdefault(aid, {})
                fb["ok"] = bool(ok)
                if note:
                    fb["note"] = note[:300]
            return
        with _LOCK:
            self._sync_from_disk()
            for a in self.accounts:
                if a["id"] == aid:
                    a["ok"] = ok
                    a["note"] = note[:300]
                    a["checked_at"] = int(time.time())
            self._save_accounts(force=False)

    def get_account(self, aid: str) -> dict | None:
        with _LOCK:
            if aid in self._HUB_ACCOUNTS:
                return self._HUB_ACCOUNTS[aid]
            if self.is_hub_client():
                return None
            self._sync_from_disk()
            for a in self.accounts:
                if a["id"] == aid:
                    return a
            return None

    def update_account(self, aid: str, **kw) -> dict | None:
        """更新标签 / 启用状态 / cookies / 有效期等；值为 None 的字段跳过。

        传了 cookies_exp 会自动重算 expires_at，不用调用方自己算。
        估算锚点 expiry_anchor 的维护规则（避免有效期被反复虚推）：
          - 读到了 hatch_vml 的真实 expires  -> 清空锚点，直接用真值；
          - 读不到且锚点为空                -> 把锚点钉在当下（只钉一次）；
          - 补入全新会话 cookie（重登）      -> 调用方显式传 expiry_anchor=now 重置。
        """
        with self._COND:
            self._sync_from_disk()
            for a in self.accounts:
                if a["id"] == aid:
                    for k, v in kw.items():
                        if v is not None:
                            a[k] = v
                    if "cookies_exp" in kw and kw["cookies_exp"] is not None:
                        ce = a["cookies_exp"]
                        if _is_pos(ce.get("hatch_vml")):
                            a["expiry_anchor"] = None
                        elif not a.get("expiry_anchor"):
                            a["expiry_anchor"] = int(time.time())
                        a["expires_at"] = account_expiry(
                            ce, a.get("expiry_anchor") or a.get("created_at"))
                    if "enabled" in kw and kw["enabled"] is not None:
                        if kw["enabled"] and (a.get("note") or "").startswith("Mới nhập"):
                            a["note"] = "Đã bật — sẵn sàng nhận việc"
                    self._save_accounts()
                    self._COND.notify_all()
                    return a
        return None

    def bulk_update_accounts(self, updates: dict[str, dict]) -> int:
        """Cập nhật hàng loạt nhiều tài khoản trong 1 lần ghi accounts.json duy nhất (nhanh gấp ~500x khi gán proxy cho 900+ TK)."""
        if not updates:
            return 0
        changed = 0
        with self._COND:
            self._sync_from_disk()
            for a in self.accounts:
                kw = updates.get(a["id"])
                if not kw:
                    continue
                for k, v in kw.items():
                    if v is not None:
                        a[k] = v
                changed += 1
            if changed:
                self._save_accounts(force=True)
                self._COND.notify_all()
        return changed

    def set_all_enabled(self, enabled: bool) -> int:
        """Bật hoặc Tắt giao việc cho toàn bộ tài khoản trong hệ thống."""
        flag = bool(enabled)
        with self._COND:
            self._sync_from_disk()
            for a in self.accounts:
                a["enabled"] = flag
                if flag and (a.get("note") or "").startswith("Mới nhập"):
                    a["note"] = "Đã bật — sẵn sàng nhận việc"
            self._save_accounts(force=True)
            self._COND.notify_all()
            return len(self.accounts)

    def stats(self) -> dict:
        if self.is_hub_client():
            st = self._fetch_hub_status() or {}
            total = int(st.get("total_accounts") or 0)
            alive = int(st.get("alive_accounts") or 0)
            locked = int(st.get("locked_accounts") or 0)
            return {
                "total": total, "enabled": alive, "disabled": max(0, total - alive),
                "healthy": alive, "error": locked, "expiring": 0, "expired": 0,
                "is_hub_client": True
            }
        with _LOCK:
            self._sync_from_disk()
            now = int(time.time())
            total = len(self.accounts)
            enabled = sum(1 for a in self.accounts if a.get("enabled", True))
            bad = sum(1 for a in self.accounts
                      if a.get("enabled", True) and a.get("ok") is False)
            healthy = sum(1 for a in self.accounts
                          if a.get("enabled", True) and a.get("ok") is True)
            expiring = sum(1 for a in self.accounts
                           if a.get("enabled", True)
                           and a.get("expires_at")
                           and a["expires_at"] - now < 3 * 86400)
        expired = sum(1 for a in self.accounts
                      if a.get("enabled", True)
                      and a.get("expires_at") and a["expires_at"] <= now)
        return {"total": total, "enabled": enabled, "disabled": total - enabled,
                "healthy": healthy, "error": bad,
                "expiring": expiring, "expired": expired}

    # ---------- 任务 ----------
    def _pruned_tasks(self) -> dict[str, dict]:
        """Giữ mọi task đang chạy + TASKS_KEEP task đã kết thúc mới nhất."""
        finished = [t for t in self.tasks.values() if t.get("status") in _TERMINAL_STATUSES]
        if len(finished) <= TASKS_KEEP:
            return self.tasks
        finished.sort(key=lambda t: t.get("created_at") or 0, reverse=True)
        drop = {t["id"] for t in finished[TASKS_KEEP:]}
        return {k: v for k, v in self.tasks.items() if k not in drop}

    def _archive_tasks_if_oversized(self):
        """tasks.json phình to (hàng nghìn task) làm mỗi lần ghi tốn hàng trăm ms CPU.
        Lần đầu gặp: sao lưu nguyên bản ra tasks.archive-<thời gian>.json rồi chỉ giữ phần mới nhất."""
        with _TASK_LOCK:
            pruned = self._pruned_tasks()
            if len(pruned) == len(self.tasks):
                return
            archive = os.path.join(os.path.dirname(self.cfg.tasks_file),
                                   f"tasks.archive-{time.strftime('%Y%m%d-%H%M%S')}.json")
            try:
                _write(archive, self.tasks, compact=True)
            except Exception:  # noqa: BLE001
                return  # không sao lưu được thì giữ nguyên, không xóa lịch sử
            self.tasks = pruned
            self._flush_tasks_locked()

    def _flush_tasks_locked(self):
        """Ghi tasks.json đồng bộ (chỉ dùng cho khởi động/tắt app; runtime dùng nền để không nghẽn event loop)."""
        self.tasks = self._pruned_tasks()
        _write(self.cfg.tasks_file, self.tasks, compact=True)
        self._tasks_written_at = time.time()
        self._tasks_dirty = False

    def _flush_tasks_now(self):
        """Chụp bản sao tasks dưới khóa (<0.2ms) rồi ghi đĩa + fsync NGOÀI khóa _TASK_LOCK."""
        with _TASK_LOCK:
            if not getattr(self, "_tasks_dirty", False):
                return
            self.tasks = self._pruned_tasks()
            snapshot = {k: dict(v) for k, v in self.tasks.items()}
            self._tasks_dirty = False
        _write(self.cfg.tasks_file, snapshot, compact=True)
        self._tasks_written_at = time.time()

    def _tasks_flusher_loop(self):
        """Gom nhiều thay đổi tasks.json và ghi nền tối đa mỗi TASK_PERSIST_INTERVAL giây (không chặn Uvicorn event loop)."""
        while True:
            self._tasks_flush_ev.wait()
            self._tasks_flush_ev.clear()
            wait_s = max(0.2, TASK_PERSIST_INTERVAL - (time.time() - getattr(self, "_tasks_written_at", 0.0)))
            time.sleep(min(wait_s, TASK_PERSIST_INTERVAL))
            try:
                self._flush_tasks_now()
            except Exception:  # noqa: BLE001
                pass

    def _schedule_tasks_flush_locked(self):
        self._tasks_dirty = True
        if not getattr(self, "_tasks_flusher_started", False):
            self._tasks_flusher_started = True
            threading.Thread(target=self._tasks_flusher_loop, daemon=True, name="tasks-json-flusher").start()
        self._tasks_flush_ev.set()

    def create_task(self, kind: str, prompt: str, **extra) -> dict:
        with _TASK_LOCK:
            tid = "task_" + uuid.uuid4().hex[:20]
            now_i = int(time.time())
            t = {"id": tid, "object": "task", "kind": kind, "prompt": prompt,
                 "status": "queued", "created_at": now_i,
                 "updated_at": now_i, "result": None, "error": None}
            if extra:
                t.update(extra)
            self.tasks[tid] = t
            self._schedule_tasks_flush_locked()
            return t

    def update_task(self, tid: str, **kw):
        with _TASK_LOCK:
            t = self.tasks.get(tid)
            if not t:
                return None
            t.update(kw)
            t["updated_at"] = int(time.time())
            self._schedule_tasks_flush_locked()
            return t

    def get_task(self, tid: str) -> dict | None:
        return self.tasks.get(tid)

    def fail_interrupted_tasks(self) -> int:
        """Đóng hàng loạt task ảnh/video còn treo khi khởi động lại, chỉ ghi tasks.json 1 lần."""
        now_ts = int(time.time())
        changed = 0
        with _TASK_LOCK:
            for t in self.tasks.values():
                if t.get("kind") in ("image", "video") and t.get("status") in ("queued", "processing"):
                    t["status"] = "failed"
                    t["error"] = "Dịch vụ khởi động lại làm gián đoạn tác vụ, hãy gửi lại"
                    t["updated_at"] = now_ts
                    changed += 1
            if changed > 0:
                self._flush_tasks_locked()
        return changed

    def list_tasks(self, limit: int = 50) -> list[dict]:
        with _TASK_LOCK:
            items = list(self.tasks.values())
        items.sort(key=lambda t: t.get("created_at") or 0, reverse=True)
        return items[:limit]

    def delete_task(self, tid: str) -> bool:
        with _TASK_LOCK:
            if tid in self.tasks:
                del self.tasks[tid]
                self._flush_tasks_locked()
                return True
            return False

    def clear_tasks(self, keep: int = 0) -> int:
        with _TASK_LOCK:
            items = sorted(self.tasks.values(),
                           key=lambda t: t.get("created_at") or 0, reverse=True)
            keep_ids = {t["id"] for t in items[:keep]}
            removed = len(self.tasks) - len(keep_ids)
            self.tasks = {k: v for k, v in self.tasks.items() if k in keep_ids}
            self._flush_tasks_locked()
            return max(0, removed)

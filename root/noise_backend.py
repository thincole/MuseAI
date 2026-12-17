"""noise_backend.py — MuseAIPro Zero-Chrome Noise Gateway backend.

Gọi trực tiếp Muse (muse.ai) qua WebSocket mã hoá Noise_XX_25519_AESGCM_SHA256
(`wss://hatch.metaaivm.com/v1/noise`), KHÔNG cần Chrome.

Nâng cấp so với bản tham chiếu `MuseAI-nang-cap-khong-Chrome`:
- Hỗ trợ đầy đủ HTTP/SOCKS5 `proxy` cho cả bước HTTPS lấy token, `vm/wake`,
  lẫn bước mở WebSocket Noise (chạy mượt qua 4 tunnel OpenVPN `:32394-32397`
  trên XEON-CT2A và chạy direct `proxy=None` trên XEON-APTM dùng HMA hệ thống).
- Bộ phân loại lỗi tiếng Việt + Anh + Trung đồng bộ với bản v1.2.23
  (ưu tiên nhận diện hết hạn mức 24h trước quá tải, lọc phủ định
  "không phải lỗi tạm thời").
- Đo chính xác `cpu_s` (`time.process_time()`) và `giay` (wall time) cho từng tác vụ.
- Hỗ trợ `cancel_event` & `on_progress` cho worker đa luồng.
"""
from __future__ import annotations

import base64
import hashlib
import os
import random
import re
import secrets
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from curl_cffi import CurlECode, CurlOpt, requests as rq
from curl_cffi.requests import WebSocket
from curl_cffi.requests.exceptions import CurlError
from curl_cffi.requests.websockets import WebSocketTimeout
from muse_cli.gateway import (
    GATEWAY_HOST,
    Gateway,
    GatewayError,
    NoiseTransportFrame,
    RETRYABLE_UPGRADE_STATUS,
    ServiceRequest,
    _hatch_headers,
    media_path,
)
from noise.connection import Keypair, NoiseConnection

# ─────────────────────────────────────────────────────────────────────────────
# 1) Vá muse-cli: CHIA NHỎ khung gửi đi (Noise max 65.535 B/message)
# ─────────────────────────────────────────────────────────────────────────────
SEND_CHUNK = 60000
WS_SEND_TIMEOUT = max(3.0, float(os.environ.get("MUSE_WS_SEND_TIMEOUT", "15.0") or 15.0))
WS_ENVELOPE_TIMEOUT = max(WS_SEND_TIMEOUT, float(os.environ.get("MUSE_WS_ENVELOPE_TIMEOUT", "25.0") or 25.0))


def _send_envelope_chunked(self, service_id, frame_bytes):
    outer = ServiceRequest(service=service_id, payload=frame_bytes).SerializeToString()
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    parts = [outer[i:i + SEND_CHUNK] for i in range(0, len(outer), SEND_CHUNK)] or [b""]
    per_chunk = float(getattr(self, "_send_timeout", None) or WS_SEND_TIMEOUT)
    total_budget = max(per_chunk, WS_ENVELOPE_TIMEOUT if len(parts) > 1 else per_chunk)
    deadline = time.monotonic() + total_budget
    with self._send_lock:
        for i, p in enumerate(parts):
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._ws_broken = True
                raise TimeoutError("gateway send timed out")
            fr = NoiseTransportFrame(
                chunk_id=chunk_id,
                chunk_index=i,
                total_chunks=len(parts),
                payload=p,
            )
            payload = bytes(self.noise.encrypt(fr.SerializeToString()))
            try:
                self.ws.send_bytes(payload, timeout=min(per_chunk, rem))
            except (WebSocketTimeout, rq.exceptions.Timeout):
                self._ws_broken = True
                raise TimeoutError("gateway send timed out") from None
            except BaseException:
                self._ws_broken = True
                raise


Gateway._send_envelope = _send_envelope_chunked


# ─────────────────────────────────────────────────────────────────────────────
# 2) Ngoại lệ & phân loại lỗi (VN + EN + ZH)
# ─────────────────────────────────────────────────────────────────────────────
class MuseLoi(Exception):
    """loai:
    phien        cookie hỏng/hết hạn (401/403 hai lần liền) -> cho tk nghỉ / relogin
    tam          mạng / 429 / 5xx / máy ảo chưa sẵn         -> thử lại hoặc đổi tk
    het_gio      quá thời gian chờ                          -> đổi tk / thử lại
    het_han_muc  hết hạn mức video 24 giờ (~35 video/tk)    -> nghỉ video ~1 giờ
    vung         tk/proxy bị chặn vùng cho video            -> xoay proxy / bỏ tk khỏi video
    qua_tai      Muse báo bận/quá tải tạm thời (502/503)    -> giữ tk, thử lại nhẹ
    tu_choi      chỉ trả văn bản / từ chối nội dung         -> thử 1 tk khác hoặc prompt trung tính
    huy          bị huỷ bởi cancel_event
    loi          lỗi khác (tệp hỏng...)
    """

    def __init__(self, loai: str, cau: str, ma_http: int | None = None):
        super().__init__(cau)
        self.loai = loai
        self.ma_http = ma_http


_RE_HET = re.compile(
    r"额度不足|积分不足|达到上限|配额已用完|额度已用完|"
    r"(?:视频|生成|今日|每日|日)[^\n]{0,20}(?:额度|配额|限额)[^\n]{0,25}(?:用完|耗尽|上限|限制|未恢复|没恢复|恢复)|"
    r"(?:额度|配额|限额)[^\n]{0,20}(?:已用完|耗尽|未恢复|没恢复|还没恢复|恢复后)|"
    r"(?:用完|耗尽|达到)[^\n]{0,25}(?:视频|生成)[^\n]{0,15}(?:额度|配额|上限|限制)|"
    r"每日[^\n]{0,20}(?:视频|配额|额度)[^\n]{0,20}(?:用完|耗尽|上限|限制)|"
    r"(?:24\s*小时|7\s*天|每周|本周)[^\n]{0,25}(?:视频|配额|额度|限额)[^\n]{0,20}(?:用完|耗尽|上限|限制|未恢复|没恢复|达到)|"
    r"次数.{0,6}(?:用完|用尽)|触达\s*429\s*限流|"
    r"429[^\n]{0,20}(?:限流|额度|配额|quota|limit|giới hạn|hạn mức)|"
    r"đã\s*hết\s*mức\s*sử\s*dụng|out\s*of\s*usage|"
    r"hết\s*(?:hạn\s*mức|hạn\s*ngạch|giới\s*hạn|mức\s*sử\s*dụng|quota|lượt\s*(?:tạo|video))|"
    r"(?:đạt|chạm|vượt|hết|lỗi|báo|do|chặn\s*bởi)[^\n]{0,25}(?:giới\s*hạn|hạn\s*mức|hạn\s*ngạch)\s*(?:(?:tạo\s*)?video|sử\s*dụng|24\s*giờ|24h|hàng\s*ngày|7\s*ngày|hàng\s*tuần|theo\s*tuần)|"
    r"giới\s*hạn\s*(?:tạo\s*video|video|sử\s*dụng)?\s*(?:trong\s*|của\s*)?(?:24\s*(?:giờ|h)|hàng\s*ngày|trong\s*ngày|ngày|hôm\s*nay|7\s*ngày|hàng\s*tuần|theo\s*tuần|tuần)|"
    r"(?:hạn\s*mức|hạn\s*ngạch|giới\s*hạn|quota)[^\n]{0,65}(?:đã\s*hết|vẫn\s*đang\s*(?:hết|đóng|áp\s*dụng|chặn|chạm)|đang\s*(?:hết|đóng|áp\s*dụng|chặn|chạm)|cạn\s*kiệt|chưa\s*khôi\s*phục|chưa\s*mở\s*lại|vượt\s*quá|bị\s*chặn|đã\s*đạt|vừa\s*chạm|sẽ\s*reset|có\s*thể\s*đã\s*reset)|"
    r"(?:trong\s*|của\s*)?(?:24\s*giờ|7\s*ngày)\s*(?:qua|gần\s*nhất)?[^\n]{0,35}(?:đã\s*(?:hết|đạt|chạm)|đang\s*(?:hết|chạm|chặn)|bị\s*chặn|vẫn\s*đang\s*(?:chặn|chạm))|"
    r"dung\s*lượng\s*tạo\s*video[^\n]{0,35}(?:đang\s*cạn|đã\s*cạn|cạn|hết)|"
    r"(?:đã\s*(?:xếp|lưu|thêm|ghi)[^\n]{0,100}(?:vào\s*|cuối\s*|trong\s*)?hàng\s*(?:chờ|đợi)|trong\s*hàng\s*(?:chờ|đợi)\s*(?:ở\s*)?(?:vị\s*trí|mục)|vào\s*hàng\s*(?:chờ|đợi),?\s*chưa\s*tạo\s*video|xếp\s*thứ\s*\d+\s*trong\s*hàng\s*(?:chờ|đợi))|"
    r"daily_budget_exhausted|video_daily_budget_exhausted|video\s*budget|"
    r"(?:24-hour|daily|7-day|7\s*days?|last\s*7\s*days?|past\s*7\s*days?|weekly)\s*(?:\([^)]{0,20}\)\s*)?(?:video[\s-]+|usage\s+)?(?:generation\s+)?(?:limit|quota|cap)|"
    r"weekly\s+usage\s+is\s+at\s+100%|"
    r"(?:video[\s-]+|usage\s+)?(?:generation\s+)?(?:limit|quota)\s*(?:\([^)]{0,20}\)\s*)?(?:for\s+the\s+|in\s+the\s+|over\s+the\s+|is\s+still\s+in\s+effect)?(?:(?:last|past)\s+7\s*days?|7-day|7\s*days?)|"
    r"limit\s+for\s+the\s+(?:last|past)\s+7\s*days?|"
    r"video[\s-]+(?:generation\s+)?limit[^\n]{0,65}(?:reached|exhausted|blocked|hit|naabot|confirmed|7-day|7\s*days?|7\s*araw|đã\s*đạt|đạt|hết|chạm|đang\s*đóng|đang\s*áp\s*dụng)|generation\s+limit\s+reached|after\s+the\s+limit\s+resets|"
    r"over\s+(?:its|your|the)\s+7-day\s+(?:video[\s-]+)?limit|"
    r"quota\s+(?:is\s+)?(?:exhausted|maxed|reached|used up)|out\s+of\s+credits|token\s+limit|"
    r"(?:saved\s+and\s+queued|queued\s+this\s+one|queued\s+(?:as\s+)?#\d+|^queued,\s|in\s+the\s+(?:pending|missing|retry)\s+queue|joins\s+your\s+retry\s+queue|to\s+your\s+product-video\s+queue|undelivered\s+(?:product\s+)?videos?\s+ahead|retry\s+the\s+queue\s+in\s+order\s+when\s+the\s+limit)|"
    r"(?:queued|added[^\n]{0,40}queue)\s*(?:for|to)\s*retry[^\n]{0,80}(?:limit|quota|reset|capacity)|"
    r"Scheduled task[\s\S]{0,120}(?:视频|额度|配额|video|quota|tomorrow|will finish|will generate)",
    re.I,
)

_RE_HET_TUAN = re.compile(
    r"7\s*(?:ngày|days?|day|araw|天)|7-day|hàng\s*tuần|theo\s*tuần|weekly|每周|本周|last\s*7\s*days?|past\s*7\s*days?|nakaraang\s*7\s*araw",
    re.I,
)


def la_han_muc_tuan(txt: str) -> bool:
    s = re.sub(r"[*_`]+", "", txt or "")
    return bool(_RE_HET_TUAN.search(s))

_RE_VUNG = re.compile(
    r"区域暂不支持|地区.{0,6}不支持|区域不可用|地区不可用|国家或地区不可用|"
    r"(?:isn't|is\s+not|not)\s+available(?:\s+for\s+this\s+account)?\s+in\s+(?:your|its|this)\s+(?:country|region)|"
    r"region\s*blocked|region(?:al)?\s*(?:restriction|block)|video_not_available|"
    r"không\s*(?:khả\s*dụng|được\s*hỗ\s*trợ|hỗ\s*trợ)[^\n]{0,30}(?:tại|ở)\s*(?:quốc\s*gia|khu\s*vực|vùng)|"
    r"(?:giới\s*hạn|hạn\s*chế|chặn)\s*(?:theo\s*)?(?:khu\s*vực|vùng\s*địa\s*lý|quốc\s*gia)",
    re.I,
)

_RE_NOT_TEMP = re.compile(
    r"không\s+phải\s+(?:là\s+)?(?:lỗi|sự\s*cố)\s*tạm\s*thời|"
    r"not\s+(?:a\s+)?temporary\s+(?:error|issue|outage)",
    re.I,
)

_RE_QUA_TAI = re.compile(
    r"过载|繁忙|故障|暂时不可用|服务.{0,8}(?:异常|不可用|出错)|"
    r"overload|temporarily\s+unavailable|try\s+again\s+later|"
    r"service\s+(?:is\s+)?(?:down|unavailable|overloaded)|"
    r"502\s*Bad\s*Gateway|503\s*Service\s*Unavailable|504\s*Gateway\s*Timeout|"
    r"(?:lỗi\s*hệ\s*thống|lỗi\s*máy\s*chủ|lỗi\s*tạm\s*thời|đang\s*quá\s*tải|tạm\s*thời\s*không\s*khả\s*dụng|"
    r"(?:báo\s*)?lỗi\s*50[0234]|HTTP\s*50[0234])",
    re.I,
)


_RE_DANG_TAO = re.compile(
    r"(?:tôi|em|mình)\s+(?:sẽ\s+|đang\s+)?(?:tạo|làm|dựng|sinh)\s*(?:ngay\s*)?(?:bản\s*)?(?:unboxing|tvc|clip|video|ảnh)|"
    r"đang\s+(?:tạo|làm|dựng|sinh|xử\s*lý)\s*(?:video|ảnh)|"
    r"video\s+đã\s+xong|"
    r"i(?:'ll| will)\s+(?:create|generate|make)\s+(?:the|a|your)?\s*(?:video|image)|"
    r"(?:creating|generating)\s+(?:the|a|your)?\s*(?:video|image)|"
    r"(?:正在|马上|我来|好的.{0,12})(?:为您)?(?:生成|制作|创建)(?:视频|图片)",
    re.I,
)


def phan_loai_van_ban(txt: str) -> str:
    s = re.sub(r"[*_`]+", "", txt or "")
    if _RE_HET.search(s):
        return "het_han_muc"
    if _RE_VUNG.search(s):
        return "vung"
    cleaned = _RE_NOT_TEMP.sub("", s)
    if _RE_QUA_TAI.search(cleaned):
        return "qua_tai"
    return "tu_choi"


# ─────────────────────────────────────────────────────────────────────────────
# 3) Token: /api/session -> /api/auth/check -> /api/hatch/token (có proxy)
# ─────────────────────────────────────────────────────────────────────────────
TOKEN_TTL = 15 * 60
HTTP_TIMEOUT = 18
_tok_cache: dict[str, tuple[float, dict]] = {}
_tok_lock = threading.Lock()


def _khoa_tk(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()[:16]


def _norm_proxy(proxy: str | None) -> str | None:
    p = (proxy or "").strip()
    return p or None


def _http_json(
    buoc: str,
    method: str,
    url: str,
    cookie: str,
    access_token: str | None = None,
    body: dict | None = None,
    proxy: str | None = None,
):
    px = _norm_proxy(proxy)
    kw = {"headers": _hatch_headers(cookie, access_token), "impersonate": "chrome", "timeout": HTTP_TIMEOUT}
    if px:
        kw["proxy"] = px
    try:
        if method == "GET":
            r = rq.get(url, **kw)
        elif body is None:
            r = rq.post(url, data=b"", **kw)
        else:
            r = rq.post(url, json=body, **kw)
    except Exception as e:
        raise MuseLoi("tam", f"{buoc}: {type(e).__name__}: {str(e)[:120]}") from None
    if r.status_code in (401, 403):
        raise MuseLoi("phien", f"{buoc} -> {r.status_code}", r.status_code)
    if r.status_code != 200:
        raise MuseLoi("tam", f"{buoc} -> {r.status_code}", r.status_code)
    try:
        return r.json()
    except ValueError:
        raise MuseLoi("tam", f"{buoc}: khong phai JSON") from None


def _wake_vm(cookie: str, access_token: str, vm_id: str, proxy: str | None = None, retry_count: int = 0):
    px = _norm_proxy(proxy)
    kw = {
        "headers": _hatch_headers(cookie, access_token),
        "json": {"vm_id": vm_id, "retry_count": retry_count},
        "impersonate": "chrome",
        "timeout": 15,
    }
    if px:
        kw["proxy"] = px
    try:
        r = rq.post("https://muse.ai/api/hatch/vm/wake", **kw)
        return r.status_code
    except Exception:
        return -1


def _is_proxy_transport_err(exc: Exception) -> bool:
    """Nhận diện lỗi tầng mạng/TLS/proxy (chết tunnel VPN, SSL_ERROR_SYSCALL, timeout) để xoay ngay sang tunnel sống."""
    if isinstance(exc, MuseLoi) and exc.ma_http == 429:
        return False
    low = f"{type(exc).__name__}: {exc}".lower()
    return any(
        k in low
        for k in (
            "sslerror",
            "ssl_error_syscall",
            "connection closed abruptly",
            "proxyerror",
            "curl: (35)",
            "curl: (56)",
            "curl: (28)",
            "curl: (7)",
            "curl: (52)",
            "readtimeout",
            "connecttimeout",
            "connectionreset",
            "remotedisconnected",
            "brokenpipe",
            "eof occurred",
            "failed to perform",
            "gateway send timed out",
            "websockettimeout",
            "socket write timeout",
        )
    )


def _is_region_unavailable_err(exc: Exception) -> bool:
    """Nhận diện muse.ai/api/session trả status=unavailable (hay xảy ra trên tunnel VPN vùng bị Muse giới hạn như DE/EU)."""
    low = str(exc or "").lower()
    return "status=unavailable" in low


def _lay_token_moi(
    cookie: str,
    han: float,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    proxy_out: list | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
) -> dict:
    lan_401 = 0
    lan = 0
    cur_proxy = proxy
    while True:
        try:
            info = _http_json("session", "GET", "https://muse.ai/api/session", cookie, proxy=cur_proxy)
            vm = info.get("vm_id") if isinstance(info, dict) else None
            if not vm:
                st = (info or {}).get("status") if isinstance(info, dict) else None
                if st in ("unauthenticated", "logged_out", "signed_out"):
                    raise MuseLoi("phien", f"session status={st}")
                raise MuseLoi("tam", f"may ao chua san (status={st})")
            if on_proxy_ok and cur_proxy:
                try:
                    on_proxy_ok(cur_proxy)
                except Exception:
                    pass
            at = _http_json("auth", "POST", "https://muse.ai/api/auth/check", cookie, proxy=cur_proxy).get("access_token")
            if not at:
                raise MuseLoi("tam", "auth/check khong co access_token")
            ht = _http_json(
                "hatch",
                "POST",
                "https://muse.ai/api/hatch/token",
                cookie,
                at,
                {"vmAddress": f"wss://{vm}.metaaivm.com/", "vmName": vm},
                proxy=cur_proxy,
            ).get("token")
            if not ht:
                raise MuseLoi("tam", "hatch/token khong co token")
            if proxy_out is not None:
                proxy_out[:] = [cur_proxy]
            return {"vm_id": vm, "access_token": at, "hatch_token": ht}
        except MuseLoi as e:
            lan += 1
            lan_401 = lan_401 + 1 if e.loai == "phien" else 0
            if lan_401 >= 2:
                raise
            is_429 = (e.ma_http == 429)
            max_tries = 6 if is_429 else 4
            if is_429:
                cool = _ws_record_429(cur_proxy)
                if lan >= max_tries or time.time() + 1.5 >= han:
                    raise
                if proxy_getter:
                    old_px = cur_proxy
                    cur_proxy = proxy_getter(True)
                    if cur_proxy != old_px:
                        time.sleep(0.2 + 0.25 * random.random())
                        continue
                time.sleep(min(cool, max(0.0, han - time.time() - 0.5)))
                continue
            rotated_live = False
            if _is_region_unavailable_err(e):
                if on_proxy_region_unavail and cur_proxy:
                    try:
                        on_proxy_region_unavail(cur_proxy)
                    except Exception:
                        pass
                if proxy_getter:
                    old_px = cur_proxy
                    try:
                        nxt = proxy_getter(True)
                    except Exception:
                        nxt = None
                    if nxt and nxt != old_px:
                        cur_proxy = nxt
                        rotated_live = True
                if not rotated_live:
                    max_tries = min(max_tries, 2)
            elif _is_proxy_transport_err(e):
                if on_proxy_bad and cur_proxy:
                    try:
                        on_proxy_bad(cur_proxy)
                    except Exception:
                        pass
                if proxy_getter:
                    old_px = cur_proxy
                    try:
                        nxt = proxy_getter(True)
                    except Exception:
                        nxt = None
                    if nxt and nxt != old_px:
                        cur_proxy = nxt
                        rotated_live = True
            if lan >= max_tries or time.time() + 1 >= han:
                if e.loai == "phien":
                    raise MuseLoi("tam", f"{e} (401/403 mot lan)", e.ma_http) from None
                raise
            if rotated_live:
                time.sleep(0.15 + 0.2 * random.random())
            else:
                time.sleep(min(0.6 * 2 ** (lan - 1) * (0.6 + 0.8 * random.random()), max(0.0, han - time.time() - 0.5)))


def lay_token(
    cookie: str,
    han: float,
    lam_moi: bool = False,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    proxy_out: list | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
) -> dict:
    k = _khoa_tk(cookie)
    with _tok_lock:
        c = _tok_cache.get(k)
        if c and not lam_moi and time.time() - c[0] < TOKEN_TTL:
            if proxy_out is not None:
                proxy_out[:] = [proxy]
            return c[1]
    tok = _lay_token_moi(
        cookie,
        han,
        proxy=proxy,
        proxy_getter=proxy_getter,
        on_proxy_bad=on_proxy_bad,
        proxy_out=proxy_out,
        on_proxy_region_unavail=on_proxy_region_unavail,
        on_proxy_ok=on_proxy_ok,
    )
    with _tok_lock:
        _tok_cache[k] = (time.time(), tok)
    return tok


def xoa_cache_token(cookie: str | None = None):
    with _tok_lock:
        if cookie is None:
            _tok_cache.clear()
        else:
            _tok_cache.pop(_khoa_tk(cookie), None)


# ─────────────────────────────────────────────────────────────────────────────
# 4) WebSocket Noise hỗ trợ Proxy (HTTP CONNECT / SOCKS5 hoặc direct)
#    + Bộ điều tốc mở WS theo từng IP/proxy & tự giãn nhịp chung khi dính HTTP 429
# ─────────────────────────────────────────────────────────────────────────────
_ws_sem = threading.BoundedSemaphore(int(os.environ.get("MUSE_WS_OPEN_CONC", "80")))
_WS_PACE_LOCK = threading.Lock()
_WS_IP_NEXT_OPEN: dict[str, float] = {}   # proxy_key -> mốc monotonic sớm nhất cho lượt mở WS kế tiếp trên IP đó
_WS_IP_429_STREAK: dict[str, int] = {}    # proxy_key -> chuỗi dính HTTP 429 liên tiếp (tự hạ khi mở OK)
# Khoảng cách tối thiểu giữa 2 lần mở WS trên CÙNG 1 IP: mặc định 0.25s (~4 WS/s/IP = ~240 video/phút/IP).
# Máy chạy 5 OVPN (CT2A) có 5 khoá độc lập -> ~20 WS/s; máy chạy 1 HMA (APTM) giãn đều ~4 WS/s, không dồn bão 429.
_WS_OPEN_INTERVAL_S = float(os.environ.get("MUSE_WS_OPEN_INTERVAL_S", "0.25") or 0.25)


def _ws_ip_key(proxy: str | None) -> str:
    return _norm_proxy(proxy) or "DIRECT"


def _ws_pace_wait(proxy: str | None, han: float) -> None:
    """Điều tốc mở WebSocket theo từng IP/proxy để không dồn hàng chục handshake trong 1 giây gây HTTP 429."""
    key = _ws_ip_key(proxy)
    while True:
        rem = han - time.time() - 4.0
        if rem <= 0:
            return
        now = time.monotonic()
        with _WS_PACE_LOCK:
            next_ts = _WS_IP_NEXT_OPEN.get(key, 0.0)
            streak = _WS_IP_429_STREAK.get(key, 0)
            gap = max(0.05, _WS_OPEN_INTERVAL_S * (1.0 + min(streak, 6) * 0.45))
            if next_ts <= now:
                _WS_IP_NEXT_OPEN[key] = now + gap
                return
            wait = next_ts - now
            if wait <= 15.0:
                _WS_IP_NEXT_OPEN[key] = next_ts + gap
                break
        # Hàng đợi IP này đang dài (ví dụ 200-300 luồng cùng khởi động qua 1 IP) -> ngủ ngắn rồi kiểm tra lại
        time.sleep(min(rem, 0.4 + 0.5 * random.random()))
    if wait > 0:
        time.sleep(min(wait, max(0.0, han - time.time() - 3.0)))


def _ws_record_429(proxy: str | None) -> float:
    """Ghi nhận HTTP 429 cho IP/proxy và giãn nhịp chung để các luồng khác trên cùng IP không đâm tiếp vào 429."""
    key = _ws_ip_key(proxy)
    now = time.monotonic()
    with _WS_PACE_LOCK:
        streak = min(_WS_IP_429_STREAK.get(key, 0) + 1, 8)
        _WS_IP_429_STREAK[key] = streak
        cool = min(10.0, (2.2 + 1.1 * min(streak, 5)) * (0.85 + 0.3 * random.random()))
        _WS_IP_NEXT_OPEN[key] = max(_WS_IP_NEXT_OPEN.get(key, 0.0), now + cool)
        return cool


def _ws_record_ok(proxy: str | None) -> None:
    key = _ws_ip_key(proxy)
    with _WS_PACE_LOCK:
        st = _WS_IP_429_STREAK.get(key, 0)
        if st <= 1:
            _WS_IP_429_STREAK.pop(key, None)
        else:
            _WS_IP_429_STREAK[key] = st - 1


def _open_websocket_proxied(url: str, proxy: str | None = None, on_retry=None, connect_timeout: float = 25.0) -> WebSocket:
    deadline = time.monotonic() + connect_timeout
    woke = False
    px = _norm_proxy(proxy)
    for delay in (2, 3, None):
        status = None

        def response_header(line):
            nonlocal status
            match = re.match(rb"HTTP/\S+ (\d{3})(?:\s|$)", line)
            if match:
                code = int(match[1])
                # Khi qua HTTP CONNECT proxy, dòng đầu là "HTTP/1.1 200 Connection established";
                # bỏ qua 200 proxy tunnel để ghi nhận mã upgrade thật từ gateway (101/401/429/502...)
                if not (px and code == 200 and b"established" in line.lower()):
                    status = code
            return len(line)

        ws = WebSocket()
        try:
            kw = {
                "impersonate": "chrome",
                "timeout": max(2.0, deadline - time.monotonic()),
                "verify": True,
                "curl_options": {CurlOpt.HEADERFUNCTION: response_header},
            }
            if px:
                kw["proxy"] = px
            ws.connect(url, **kw)
            return ws
        except CurlError as e:
            if isinstance(e, rq.exceptions.Timeout) or e.code == CurlECode.OPERATION_TIMEDOUT:
                raise TimeoutError("gateway connect timed out") from None
            if status in RETRYABLE_UPGRADE_STATUS:
                if delay is not None and time.monotonic() + delay < deadline:
                    if not woke and on_retry is not None:
                        woke = True
                        try:
                            on_retry(status)
                        except Exception:
                            pass
                    if time.monotonic() + delay < deadline:
                        time.sleep(delay)
                    if time.monotonic() < deadline:
                        continue
                message = f"Muse gateway tạm thời không khả dụng (HTTP {status})"
            elif status is not None and status >= 300:
                message = f"Muse gateway từ chối WebSocket (HTTP {status})"
            else:
                message = f"Không mở được WebSocket tới Muse gateway (curl error {e.code})"
            raise GatewayError(status if status is not None and status >= 300 else -1, {"error": message}) from None


class ProxiedGateway(Gateway):
    """Mở rộng `muse_cli.gateway.Gateway` để định tuyến qua HTTP/SOCKS proxy khi cần."""

    def __init__(
        self,
        cookies: str,
        vm_id: str,
        access_token: str,
        hatch_token: str,
        proxy: str | None = None,
    ):
        self.vm_id = vm_id
        self.proxy = _norm_proxy(proxy)
        url = (
            f"wss://{GATEWAY_HOST}/v1/noise?vm_id={vm_id}"
            f"&auth_token={urllib.parse.quote(hatch_token, safe='')}"
        )
        self.ws = _open_websocket_proxied(
            url,
            proxy=self.proxy,
            on_retry=lambda _st: _wake_vm(cookies, access_token, vm_id, proxy=self.proxy),
        )
        try:
            noise = NoiseConnection.from_name(b"Noise_XX_25519_AESGCM_SHA256")
            noise.set_as_initiator()
            noise.set_keypair_from_private_bytes(Keypair.STATIC, os.urandom(32))
            noise.start_handshake()
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            m2, _ = self.ws.recv(timeout=20)
            noise.read_message(bytes(m2))
            self.ws.send_bytes(bytes(noise.write_message(b"")), timeout=20)
            assert noise.handshake_finished
        except (WebSocketTimeout, rq.exceptions.Timeout):
            self.close()
            raise TimeoutError("gateway handshake timed out") from None
        except BaseException:
            self.close()
            raise
        self.noise = noise
        self.stream = 1
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()
        self._chunks = {}
        self._ws_broken = False
        self._send_timeout = WS_SEND_TIMEOUT


def mo_gateway(
    cookie: str,
    han: float,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
) -> ProxiedGateway:
    lam_moi, lan_loi = False, 0
    cur_proxy = proxy_getter(False) if proxy_getter else proxy
    while True:
        px_out: list = [cur_proxy]
        tok = lay_token(
            cookie,
            han,
            lam_moi,
            proxy=cur_proxy,
            proxy_getter=proxy_getter,
            on_proxy_bad=on_proxy_bad,
            proxy_out=px_out,
            on_proxy_region_unavail=on_proxy_region_unavail,
            on_proxy_ok=on_proxy_ok,
        )
        if px_out:
            cur_proxy = px_out[0]
        _ws_pace_wait(cur_proxy, han)
        if not _ws_sem.acquire(timeout=max(0.5, han - time.time() - 2)):
            raise MuseLoi("het_gio", "cho mo websocket qua lau")
        try:
            gw = ProxiedGateway(cookie, proxy=cur_proxy, **tok)
            _ws_record_ok(cur_proxy)
            return gw
        except GatewayError as e:
            st = e.status
            if st in (401, 403) and not lam_moi:
                lam_moi = True
                continue
            if st == 429:
                cool = _ws_record_429(cur_proxy)
                if lan_loi < 6 and time.time() + 5 < han:
                    lan_loi += 1
                    old_proxy = cur_proxy
                    if proxy_getter:
                        cur_proxy = proxy_getter(True)
                    # Nếu xoay được sang proxy/IP khác (Multi-Tunnel OVPN) -> chỉ nghỉ ngắn 0.3s rồi thử IP mới ngay;
                    # nếu vẫn cùng 1 IP (HMA) -> chờ hết nhịp giãn chung của IP này.
                    if cur_proxy != old_proxy:
                        time.sleep(0.25 + 0.35 * random.random())
                    else:
                        time.sleep(min(cool, max(0.2, han - time.time() - 3.0)))
                    continue
            if (st in (400, 407, -1) or st in RETRYABLE_UPGRADE_STATUS) and lan_loi < 2 and time.time() + 4 < han:
                lan_loi += 1
                if on_proxy_bad and cur_proxy and st in (407, -1):
                    try:
                        on_proxy_bad(cur_proxy)
                    except Exception:
                        pass
                if proxy_getter:
                    cur_proxy = proxy_getter(True)
                time.sleep(0.5 + 0.7 * random.random())
                continue
            raise MuseLoi("tam", f"websocket -> {st} ({e.payload})", st) from None
        except Exception as e:
            if on_proxy_bad and cur_proxy and _is_proxy_transport_err(e):
                try:
                    on_proxy_bad(cur_proxy)
                except Exception:
                    pass
            if lan_loi < 2 and time.time() + 4 < han:
                lan_loi += 1
                if proxy_getter:
                    cur_proxy = proxy_getter(True)
                time.sleep(0.5 + 0.7 * random.random())
                continue
            raise MuseLoi("tam", f"websocket: {type(e).__name__}: {str(e)[:120]}") from None
        finally:
            _ws_sem.release()


def _dong(gw, force: bool = False):
    try:
        ws = getattr(gw, "ws", None)
        if ws is None:
            return
        if force or getattr(gw, "_ws_broken", False) or getattr(ws, "closed", False):
            ws.terminate()
        else:
            ws.close(timeout=1.5)
    except Exception:
        try:
            gw.ws.terminate()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# 5) Phiên chat: mở mới -> gửi -> poll -> cancel + delete
# ─────────────────────────────────────────────────────────────────────────────
def _mo_phien(gw) -> str:
    res = gw.call_json(
        "session.start",
        body={"method": "/api/session/start", "params": {"origin": "fresh", "lifecycle": "persistent"}},
        timeout=20,
    )
    sid = (res.get("session_id") or res.get("id")) if isinstance(res, dict) else None
    if not sid:
        raise MuseLoi("tam", "session.start khong tra id")
    return sid


def _dong_phien(gw, sid, skip_rpc: bool = False):
    broken = skip_rpc or getattr(gw, "_ws_broken", False) or getattr(getattr(gw, "ws", None), "closed", False)
    if sid and not broken:
        prev_send_to = getattr(gw, "_send_timeout", WS_SEND_TIMEOUT)
        gw._send_timeout = 4.0
        try:
            for m in ("chat.cancel", "session.delete"):
                try:
                    gw.call_json(
                        m,
                        body={"method": "/api/session/delete", "session_id": sid}
                        if m == "session.delete"
                        else {"session_id": sid},
                        timeout=4.0,
                    )
                except Exception:
                    gw._ws_broken = True
                    break
        finally:
            gw._send_timeout = prev_send_to
    _dong(gw, force=bool(broken or getattr(gw, "_ws_broken", False)))


def muc_chu(t: str) -> dict:
    return {"type": "text", "text": t}


def muc_anh(data: bytes, mime: str = "image/png") -> dict:
    ext = {"image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(mime, "jpg")
    return {
        "type": "image",
        "mime_type": mime,
        "data_base64": base64.b64encode(data).decode(),
        "filename": f"img_{secrets.token_hex(4)}.{ext}",
    }


def _gui(gw, sid: str, items: list[dict]):
    node_id = secrets.token_hex(8)
    gw._open("chat.stream", body={"items": items, "node_id": node_id, "capabilities": {}, "session_id": sid})


def _su_kien(gw, sid: str, limit: int, timeout: float = 15.0) -> list[dict]:
    h = gw.call_json("chat.history", body={"limit": limit, "session_id": sid}, timeout=timeout)
    return sorted(
        [e for e in (h or {}).get("chat_events") or [] if isinstance(e, dict)],
        key=lambda e: e.get("seq") or 0,
    )


_RAC = [
    re.compile(r"\[\[?hatch_[a-z_]+:[^\]]*\]\]?"),
    re.compile(r"!\[[^\]]*\]\((?:sandbox://|/media/raw/)[^)]*\)"),
]


def lam_sach(t: str) -> str:
    t = (t or "").translate(dict.fromkeys(map(ord, "⁦⁧⁨⁩​﻿"), None))
    for r in _RAC:
        t = r.sub("", t)
    t = re.sub(r"\[([^\]]*)\]\((?:sandbox://|/media/raw/)[^)]*\)", r"\1", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


# ─────────────────────────────────────────────────────────────────────────────
# 6) CHAT / LLM
# ─────────────────────────────────────────────────────────────────────────────
def hoi_chu(
    cookie: str,
    cau_hoi: str,
    anh: list[tuple[bytes, str]] | None = None,
    timeout: float = 100.0,
    proxy: str | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    t0 = time.time()
    han = t0 + timeout
    gw = mo_gateway(cookie, min(han, t0 + 45), proxy=proxy)
    sid = None
    try:
        sid = _mo_phien(gw)
        moc = max([e.get("seq") or 0 for e in _su_kien(gw, sid, 1)] or [0])
        _gui(gw, sid, [muc_anh(b, m) for b, m in (anh or [])] + [muc_chu(cau_hoi)])
        while time.time() < han:
            if cancel_event and cancel_event.is_set():
                raise MuseLoi("huy", "da huy tac vu")
            time.sleep(0.6)
            for ev in _su_kien(gw, sid, 12, timeout=max(1.0, min(15.0, han - time.time()))):
                if ev.get("event_name") != "message.assistant" or (ev.get("seq") or 0) <= moc:
                    continue
                p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                if p.get("status") and (p.get("display_text") or p.get("content")):
                    if str(p.get("status")).lower() in ("error", "failed", "failure"):
                        raise MuseLoi("tam", f"muse status={p.get('status')}")
                    return lam_sach(p.get("display_text") or p.get("content"))
        raise MuseLoi("het_gio", f"khong tra loi trong {timeout:.0f}s")
    except MuseLoi:
        raise
    except GatewayError as e:
        gw._ws_broken = True
        raise MuseLoi("tam", f"gateway status={e.status}", e.status) from None
    except Exception as e:
        gw._ws_broken = True
        raise MuseLoi("tam", f"{type(e).__name__}: {str(e)[:150]}") from None
    finally:
        _dong_phien(gw, sid)


# ─────────────────────────────────────────────────────────────────────────────
# 7) ẢNH và VIDEO
# ─────────────────────────────────────────────────────────────────────────────
def _is_dead_ws_error(exc: Exception) -> bool:
    s = f"{type(exc).__name__}: {exc}".lower()
    return any(
        k in s
        for k in (
            "ws_recv", "ws_send", "curl: (55)", "curl: (56)", "curl: (7)", "curl: (35)",
            "closed", "reset", "broken pipe", "bad_decrypt", "invalidtag", "eof",
            "timed out", "timeout", "connection", "socket",
        )
    )


def _cho_tep(
    gw,
    cookie: str,
    sid: str,
    khoa: str,
    han: float,
    nhip: float,
    giay_im: float,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
):
    tra_loi, seq_cuoi, luc_moi = None, -1, time.time()
    reconnects = 0
    max_reconnects = 3
    consec_err = 0
    # Video cần ít nhất ~30s phía Muse mới dựng xong -> trễ nhẹ lần hỏi đầu để giảm tải poll khi chạy >100 luồng
    if khoa == "videos":
        first_wait = min(6.0, max(0.0, han - time.time() - 5.0))
        if first_wait > 0:
            time.sleep(first_wait)
    while time.time() < han:
        if cancel_event and cancel_event.is_set():
            raise MuseLoi("huy", "da huy tac vu")
        time.sleep(nhip)
        try:
            evs = _su_kien(gw, sid, 30, timeout=min(18.0, max(3.0, han - time.time())))
            consec_err = 0
        except Exception as exc:
            consec_err += 1
            # Socket đã đứt (curl 55/56, proxy cắt tunnel...) -> ĐÓNG socket chết và NỐI LẠI ngay để tiếp tục đọc đúng `sid`!
            # Không nuốt lỗi lặp vô hạn tới hết giờ 420s.
            if _is_dead_ws_error(exc) or consec_err >= 2:
                if reconnects >= max_reconnects or time.time() + 10.0 >= han:
                    raise MuseLoi("tam", f"đứt kết nối WS khi chờ kết quả ({type(exc).__name__}: {str(exc)[:100]})") from None
                reconnects += 1
                consec_err = 0
                _dong(gw, force=True)
                time.sleep(0.6 + 0.8 * random.random())
                gw = mo_gateway(cookie, min(han, time.time() + 30.0), proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok)
            continue
        s = max([int(e.get("seq") or 0) for e in evs] or [0])
        if s != seq_cuoi:
            seq_cuoi, luc_moi = s, time.time()
            if on_progress:
                try:
                    on_progress(f"seq={s} events={len(evs)}")
                except Exception:
                    pass
        tep = None
        for ev in evs:
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            data = p.get("data") if isinstance(p.get("data"), dict) else {}
            for x in data.get(khoa) or []:
                if isinstance(x, dict) and not x.get("missing") and (
                    x.get("path") or (x.get("variants") or {}).get("original")
                ):
                    tep = x
            if ev.get("event_name") == "message.assistant" and p.get("status"):
                tra_loi = str(p.get("display_text") or p.get("content") or "")
        if tep is not None:
            return tep, gw
        if tra_loi is not None:
            txt = lam_sach(tra_loi)
            loai = phan_loai_van_ban(txt)
            if loai in ("het_han_muc", "vung", "qua_tai"):
                nguong = min(giay_im, 10.0)
            elif khoa == "videos" and _RE_DANG_TAO.search(txt):
                nguong = max(giay_im, 125.0)
            else:
                nguong = giay_im
            if time.time() - luc_moi > nguong:
                raise MuseLoi(loai, "Muse chỉ trả văn bản: " + txt[:240])
    raise MuseLoi("het_gio", "hết thời gian chờ tạo")


def kich_thuoc_anh(b: bytes) -> tuple[int | None, int | None, str]:
    try:
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            c = b[12:16]
            if c == b"VP8X":
                return 1 + int.from_bytes(b[24:27], "little"), 1 + int.from_bytes(b[27:30], "little"), "webp"
            if c == b"VP8 ":
                w, h = struct.unpack("<HH", b[26:30])
                return w & 0x3FFF, h & 0x3FFF, "webp"
            if c == b"VP8L":
                v = int.from_bytes(b[21:25], "little")
                return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1, "webp"
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", b[16:24])
            return w, h, "png"
    except Exception:
        pass
    return None, None, "?"


@dataclass
class KetQuaAnh:
    data: bytes
    dinh_dang: str
    rong: int | None
    cao: int | None
    giay: float
    cpu_s: float = 0.0


@dataclass
class KetQuaVideo:
    duong: Path
    kich_thuoc: int
    giay: float
    cpu_s: float = 0.0
    vm_id: str = ""


def tao_anh(
    cookie: str,
    prompt: str,
    anh_tham_chieu: tuple[bytes, str] | None = None,
    timeout: float = 180.0,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
) -> KetQuaAnh:
    t0 = time.time()
    c0 = time.thread_time()
    han = t0 + timeout
    _stat_start()
    gw = None
    sid = None
    ok = False
    err_msg = ""
    wall_s = 0.0
    cpu_s = 0.0
    try:
        gw = mo_gateway(cookie, min(han, t0 + 45), proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok)
        sid = _mo_phien(gw)
        _gui(gw, sid, ([muc_anh(*anh_tham_chieu)] if anh_tham_chieu else []) + [muc_chu(prompt)])
        muc, gw = _cho_tep(
            gw, cookie, sid, "images", han, nhip=2.5, giay_im=15.0,
            proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_progress=on_progress, cancel_event=cancel_event,
            on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok,
        )
        b = None
        for dl_try in range(2):
            try:
                b = gw.download_file(muc, timeout=max(10.0, min(60.0, han - time.time())))
                break
            except Exception:
                if dl_try == 0 and time.time() + 12.0 < han:
                    _dong(gw, force=True)
                    gw = mo_gateway(cookie, min(han, time.time() + 25.0), proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok)
                    continue
                raise
        w, h, fmt = kich_thuoc_anh(b or b"")
        if not b or len(b) < 10_000 or not w:
            raise MuseLoi("loi", "tệp ảnh hỏng")
        wall_s = round(time.time() - t0, 1)
        cpu_s = round(time.thread_time() - c0, 3)
        ok = True
        return KetQuaAnh(b, fmt, w, h, wall_s, cpu_s)
    except MuseLoi as e:
        err_msg = f"{e.loai}: {e}"
        if e.loai == "tam" and gw is not None:
            gw._ws_broken = True
        raise
    except GatewayError as e:
        err_msg = f"gateway status={e.status}"
        if gw is not None:
            gw._ws_broken = True
        raise MuseLoi("tam", err_msg, e.status) from None
    except Exception as e:
        err_msg = f"{type(e).__name__}: {str(e)[:150]}"
        if gw is not None:
            gw._ws_broken = True
        raise MuseLoi("tam", err_msg) from None
    finally:
        if gw is not None:
            _dong_phien(gw, sid)
        _stat_finish(ok, wall_s, cpu_s, err_msg)


def tao_video(
    cookie: str,
    prompt: str,
    duong_luu: str | Path,
    anh_tham_chieu: tuple[bytes, str] | None = None,
    timeout: float = 220.0,
    proxy: str | None = None,
    proxy_getter: Callable[[bool], str | None] | None = None,
    on_proxy_bad: Callable[[str], None] | None = None,
    on_progress: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    on_proxy_region_unavail: Callable[[str], None] | None = None,
    on_proxy_ok: Callable[[str], None] | None = None,
) -> KetQuaVideo:
    t0 = time.time()
    c0 = time.thread_time()
    han = t0 + timeout
    dich = Path(duong_luu)
    _stat_start()
    gw = None
    sid = None
    ok = False
    err_msg = ""
    wall_s = 0.0
    cpu_s = 0.0
    try:
        gw = mo_gateway(cookie, min(han, t0 + 75), proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok)
        sid = _mo_phien(gw)
        _gui(gw, sid, ([muc_anh(*anh_tham_chieu)] if anh_tham_chieu else []) + [muc_chu(prompt)])
        muc, gw = _cho_tep(
            gw, cookie, sid, "videos", han, nhip=4.5, giay_im=55.0,
            proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_progress=on_progress, cancel_event=cancel_event,
            on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok,
        )
        dich.parent.mkdir(parents=True, exist_ok=True)
        tam = dich.with_suffix(".part")
        mpath = media_path(muc)
        for dl_try in range(2):
            try:
                with open(tam, "wb") as f:
                    gw.request_to(
                        f,
                        "media.raw",
                        timeout=max(25.0, min(120.0, han - time.time() + 45.0)),
                        route={"method": "media.raw", "http": "GET", "path": mpath},
                    )
                break
            except Exception:
                tam.unlink(missing_ok=True)
                if dl_try == 0:
                    _dong(gw, force=True)
                    gw = mo_gateway(cookie, time.time() + 30.0, proxy=proxy, proxy_getter=proxy_getter, on_proxy_bad=on_proxy_bad, on_proxy_region_unavail=on_proxy_region_unavail, on_proxy_ok=on_proxy_ok)
                    continue
                raise
        with open(tam, "rb") as f:
            dau = f.read(16)
        size = tam.stat().st_size
        if size < 50_000 or dau[4:8] != b"ftyp":
            tam.unlink(missing_ok=True)
            raise MuseLoi("loi", "tệp video hỏng")
        os.replace(tam, dich)
        wall_s = round(time.time() - t0, 1)
        cpu_s = round(time.thread_time() - c0, 3)
        ok = True
        return KetQuaVideo(dich, size, wall_s, cpu_s, gw.vm_id)
    except MuseLoi as e:
        err_msg = f"{e.loai}: {e}"
        if e.loai == "tam" and gw is not None:
            gw._ws_broken = True
        raise
    except GatewayError as e:
        err_msg = f"gateway status={e.status}"
        if gw is not None:
            gw._ws_broken = True
        raise MuseLoi("tam", err_msg, e.status) from None
    except Exception as e:
        err_msg = f"{type(e).__name__}: {str(e)[:150]}"
        if gw is not None:
            gw._ws_broken = True
        raise MuseLoi("tam", err_msg) from None
    finally:
        if gw is not None:
            _dong_phien(gw, sid)
        _stat_finish(ok, wall_s, cpu_s, err_msg)


_NOISE_STATS_LOCK = threading.Lock()
_NOISE_STATS = {
    "active": 0,
    "ok": 0,
    "fail": 0,
    "total_cpu_s": 0.0,
    "total_wall_s": 0.0,
    "last_err": "",
}


def get_noise_stats() -> dict:
    with _NOISE_STATS_LOCK:
        ok = _NOISE_STATS["ok"]
        return {
            "active": _NOISE_STATS["active"],
            "ok": ok,
            "fail": _NOISE_STATS["fail"],
            "avg_cpu_s": round(_NOISE_STATS["total_cpu_s"] / ok, 3) if ok else 0.0,
            "avg_wall_s": round(_NOISE_STATS["total_wall_s"] / ok, 1) if ok else 0.0,
            "last_err": _NOISE_STATS["last_err"],
        }


def _stat_start():
    with _NOISE_STATS_LOCK:
        _NOISE_STATS["active"] += 1


def _stat_finish(ok: bool, wall_s: float = 0.0, cpu_s: float = 0.0, err: str = ""):
    with _NOISE_STATS_LOCK:
        _NOISE_STATS["active"] = max(0, _NOISE_STATS["active"] - 1)
        if ok:
            _NOISE_STATS["ok"] += 1
            _NOISE_STATS["total_wall_s"] += max(0.0, wall_s)
            _NOISE_STATS["total_cpu_s"] += max(0.0, cpu_s)
        else:
            _NOISE_STATS["fail"] += 1
            if err:
                _NOISE_STATS["last_err"] = err[:180]


def _guess_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "image/jpeg"


def parse_reference_image(image_data: str | bytes | tuple[bytes, str] | None, proxy: str | None = None) -> tuple[bytes, str] | None:
    """Chuyển đổi ảnh tham chiếu (data URL / đường dẫn tệp / URL http / base64 thô / bytes) sang `(bytes, mime)`."""
    if not image_data:
        return None
    if isinstance(image_data, tuple) and len(image_data) == 2 and isinstance(image_data[0], (bytes, bytearray)):
        return bytes(image_data[0]), str(image_data[1] or _guess_image_mime(bytes(image_data[0])))
    if isinstance(image_data, (bytes, bytearray)):
        b = bytes(image_data)
        return b, _guess_image_mime(b)
    s = str(image_data).strip()
    if not s:
        return None
    if s.startswith("data:") and ";base64," in s:
        head, b64 = s.split(";base64,", 1)
        mime = head[5:].strip() or "image/jpeg"
        raw = base64.b64decode(b64)
        return raw, mime
    if s.startswith(("http://", "https://")):
        kw = {"impersonate": "chrome", "timeout": 20}
        px = _norm_proxy(proxy)
        if px:
            kw["proxy"] = px
        r = rq.get(s, **kw)
        if r.status_code != 200 or not r.content:
            raise MuseLoi("loi", f"tải ảnh tham chiếu thất bại HTTP {r.status_code}")
        ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        mime = ct if ct.startswith("image/") else _guess_image_mime(r.content)
        return r.content, mime
    if os.path.isfile(s):
        raw = Path(s).read_bytes()
        return raw, _guess_image_mime(raw)
    try:
        raw = base64.b64decode(s, validate=True)
        if raw:
            return raw, _guess_image_mime(raw)
    except Exception:
        pass
    raise MuseLoi("loi", "không đọc được dữ liệu ảnh tham chiếu")


# ─────────────────────────────────────────────────────────────────────────────
# 8) Trích chuỗi cookie từ 1 tài khoản MuseAI
# ─────────────────────────────────────────────────────────────────────────────
def cookie_tu_tai_khoan(acc: dict) -> str | None:
    ck = acc.get("cookies") or {}
    items = ck.items() if isinstance(ck, dict) else [(x.get("name"), x.get("value")) for x in ck]
    cap = [(k, v) for k, v in items if k and str(k).startswith("hatch_") and v]
    if not any(k == "hatch_sess" for k, _ in cap):
        return None
    return "; ".join(f"{k}={v}" for k, v in cap)

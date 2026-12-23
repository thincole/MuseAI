"""noise_backend.py — gọi Muse (muse.ai) qua giao thức Noise, KHÔNG cần Chrome.

Dùng cho cả 3 việc: CHAT (LLM), ẢNH, VIDEO. Mỗi lượt: lấy token -> mở WebSocket Noise tới máy ảo của tài khoản
-> mở 1 phiên chat mới -> gửi câu lệnh -> đọc lịch sử phiên tới khi có kết quả -> tải tệp gốc qua đường hầm
-> huỷ + xoá phiên. CPU máy chủ của bạn gần như 0 (đo: ~0,2 CPU-giây cho 1 video; Chrome cần 60–200).

Phụ thuộc: muse-cli của nikships (Python), xem requirements.txt. Module này chỉ dùng phần `gateway` của nó.
Đầu vào tài khoản: chuỗi cookie dạng "hatch_sess=...; hatch_vml=...; ..." (mọi cookie tên bắt đầu bằng hatch_,
lấy từ store của MuseAI). Tối thiểu phải có hatch_sess. Module KHÔNG ghi cookie/token ra đĩa hay log.

Hàm chính:
    hoi_chu(cookie, cau_hoi, anh=None, timeout=100)                       -> str
    tao_anh(cookie, prompt, anh_tham_chieu=None, timeout=180)              -> KetQuaAnh(data, dinh_dang, rong, cao, giay)
    tao_video(cookie, prompt, duong_luu, anh_tham_chieu=None, timeout=420) -> KetQuaVideo(duong, kich_thuoc, giay)
Mọi lỗi -> MuseLoi(loai=...), xem MuseLoi bên dưới để biết nên làm gì với từng loại.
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
from dataclasses import dataclass
from pathlib import Path

from curl_cffi import requests as rq
from muse_cli.gateway import (Gateway, GatewayError, NoiseTransportFrame, RETRYABLE_UPGRADE_STATUS,
                              ServiceRequest, _hatch_headers, media_path)

# ─────────────────────────────────────────────────────────────────────────────
# 1) Vá muse-cli: CHIA NHỎ khung gửi đi.
# Noise giới hạn 65.535 byte/thông điệp. muse-cli gửi mỗi yêu cầu thành đúng 1 thông điệp, nên câu lệnh dài hoặc
# ảnh tham chiếu > ~60 KB bị hỏng ("NoiseInvalidMessage"). Chia theo đúng lược đồ chunk_id/chunk_index/total_chunks
# mà chiều NHẬN đang dùng — máy chủ ghép lại được (đã đo).
# ─────────────────────────────────────────────────────────────────────────────
SEND_CHUNK = 60000


def _send_envelope_chunked(self, service_id, frame_bytes):
    outer = ServiceRequest(service=service_id, payload=frame_bytes).SerializeToString()
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    parts = [outer[i:i + SEND_CHUNK] for i in range(0, len(outer), SEND_CHUNK)] or [b""]
    with self._send_lock:
        for i, p in enumerate(parts):
            fr = NoiseTransportFrame(chunk_id=chunk_id, chunk_index=i, total_chunks=len(parts), payload=p)
            self.ws.send_bytes(bytes(self.noise.encrypt(fr.SerializeToString())))


Gateway._send_envelope = _send_envelope_chunked

# ─────────────────────────────────────────────────────────────────────────────
# 2) Lỗi
# ─────────────────────────────────────────────────────────────────────────────


class MuseLoi(Exception):
    """loai:
    phien        cookie hỏng/hết hạn (401/403 hai lần liền)   -> cho tk nghỉ, đăng nhập lại
    tam          mạng / 429 / 5xx / máy ảo chưa sẵn            -> thử lại hoặc đổi tk
    het_gio      quá thời gian chờ                             -> đổi tk / thử lại
    het_han_muc  hết hạn mức video 24 giờ (~35 video/tk)        -> cho tk nghỉ video ~1 giờ rồi thử lại
    vung         tk bị chặn vùng cho video                      -> bỏ tk khỏi việc video
    qua_tai      Muse báo bận/quá tải                           -> nghỉ tk ~30 phút
    tu_choi      chỉ trả văn bản (có thể là từ chối nội dung)    -> THỬ 1 TK KHÁC trước khi báo lỗi cho khách
    loi          lỗi khác (tệp hỏng...)
    """

    def __init__(self, loai: str, cau: str, ma_http: int | None = None):
        super().__init__(cau)
        self.loai = loai
        self.ma_http = ma_http


# ─────────────────────────────────────────────────────────────────────────────
# 3) Token: /api/session -> /api/auth/check -> /api/hatch/token (HTTPS, giả vân tay Chrome bằng curl_cffi)
# Tự viết thay cho fetch_* của muse-cli vì thư viện coi MỌI mã khác 200 là lỗi đăng nhập, kể cả 503 do mạng.
# 401/403 phải gặp 2 LẦN LIÊN TIẾP mới kết luận cookie hỏng (1 lần lẻ thường là lỗi tạm).
# Token sống ~15 phút: cache theo tài khoản.
# ─────────────────────────────────────────────────────────────────────────────
TOKEN_TTL = 15 * 60
HTTP_TIMEOUT = 15
_tok_cache: dict[str, tuple[float, dict]] = {}
_tok_lock = threading.Lock()


def _khoa_tk(cookie: str) -> str:
    return hashlib.sha256(cookie.encode()).hexdigest()[:16]


def _http_json(buoc: str, method: str, url: str, cookie: str, access_token=None, body=None):
    try:
        h = _hatch_headers(cookie, access_token)
        if method == "GET":
            r = rq.get(url, headers=h, impersonate="chrome", timeout=HTTP_TIMEOUT)
        elif body is None:
            r = rq.post(url, headers=h, data=b"", impersonate="chrome", timeout=HTTP_TIMEOUT)
        else:
            r = rq.post(url, headers=h, json=body, impersonate="chrome", timeout=HTTP_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        raise MuseLoi("tam", f"{buoc}: {type(e).__name__}") from None
    if r.status_code in (401, 403):
        raise MuseLoi("phien", f"{buoc} -> {r.status_code}", r.status_code)
    if r.status_code != 200:
        raise MuseLoi("tam", f"{buoc} -> {r.status_code}", r.status_code)
    try:
        return r.json()
    except ValueError:
        raise MuseLoi("tam", f"{buoc}: khong phai JSON") from None


def _lay_token_moi(cookie: str, han: float) -> dict:
    lan_401 = 0
    lan = 0
    while True:
        try:
            info = _http_json("session", "GET", "https://muse.ai/api/session", cookie)
            vm = info.get("vm_id") if isinstance(info, dict) else None
            if not vm:
                st = (info or {}).get("status") if isinstance(info, dict) else None
                if st in ("unauthenticated", "logged_out", "signed_out"):
                    raise MuseLoi("phien", f"session status={st}")
                raise MuseLoi("tam", f"may ao chua san (status={st})")
            at = _http_json("auth", "POST", "https://muse.ai/api/auth/check", cookie).get("access_token")
            if not at:
                raise MuseLoi("tam", "auth/check khong co access_token")
            ht = _http_json("hatch", "POST", "https://muse.ai/api/hatch/token", cookie, at,
                            {"vmAddress": f"wss://{vm}.metaaivm.com/", "vmName": vm}).get("token")
            if not ht:
                raise MuseLoi("tam", "hatch/token khong co token")
            return {"vm_id": vm, "access_token": at, "hatch_token": ht}
        except MuseLoi as e:
            lan += 1
            lan_401 = lan_401 + 1 if e.loai == "phien" else 0
            if lan_401 >= 2:
                raise
            if lan >= 4 or time.time() + 1 >= han:
                if e.loai == "phien":  # mới 1 lần: chưa kết luận
                    raise MuseLoi("tam", f"{e} (401/403 mot lan)", e.ma_http) from None
                raise
            time.sleep(min(0.6 * 2 ** (lan - 1) * (0.6 + 0.8 * random.random()), max(0, han - time.time() - 0.5)))


def lay_token(cookie: str, han: float, lam_moi: bool = False) -> dict:
    k = _khoa_tk(cookie)
    with _tok_lock:
        c = _tok_cache.get(k)
        if c and not lam_moi and time.time() - c[0] < TOKEN_TTL:
            return c[1]
    tok = _lay_token_moi(cookie, han)
    with _tok_lock:
        _tok_cache[k] = (time.time(), tok)
    return tok


# ─────────────────────────────────────────────────────────────────────────────
# 4) Mở WebSocket Noise (wss://hatch.metaaivm.com/v1/noise, muse-cli lo bắt tay)
# Mở WS dồn dập từ 1 IP -> 429 "gateway refused" (giới hạn THEO IP, không theo tk) -> giới hạn số lần bắt tay
# đồng thời và thử lại 1 lần có giãn cách. 401/403 lúc mở WS = token cũ -> lấy token mới 1 lần.
# ─────────────────────────────────────────────────────────────────────────────
_ws_sem = threading.BoundedSemaphore(int(os.environ.get("MUSE_WS_OPEN_CONC", "48")))


def mo_gateway(cookie: str, han: float) -> Gateway:
    lam_moi, lan_429 = False, 0
    while True:
        tok = lay_token(cookie, han, lam_moi)
        if not _ws_sem.acquire(timeout=max(0.5, han - time.time() - 2)):
            raise MuseLoi("het_gio", "cho mo websocket qua lau")
        try:
            return Gateway(cookie, **tok)
        except GatewayError as e:
            st = e.status
            if st in (401, 403) and not lam_moi:
                lam_moi = True
                continue
            if (st == 429 or st in RETRYABLE_UPGRADE_STATUS or st == -1) and lan_429 < 1 and time.time() + 3 < han:
                lan_429 += 1
                time.sleep(0.6 + 0.8 * random.random())
                continue
            raise MuseLoi("tam", f"websocket -> {st}", st) from None
        except Exception as e:  # noqa: BLE001
            raise MuseLoi("tam", f"websocket: {type(e).__name__}") from None
        finally:
            _ws_sem.release()


def _dong(gw):
    try:
        gw.close()
    except Exception:  # noqa: BLE001
        pass


# ─────────────────────────────────────────────────────────────────────────────
# 5) Phiên chat: mỗi việc 1 phiên MỚI, xong thì chat.cancel + session.delete
# (cancel để agent không chạy tiếp ngầm và tốn ví; delete để danh sách hội thoại không phình).
# ─────────────────────────────────────────────────────────────────────────────


def _mo_phien(gw) -> str:
    res = gw.call_json("session.start", body={"method": "/api/session/start",
                                              "params": {"origin": "fresh", "lifecycle": "persistent"}}, timeout=20)
    sid = (res.get("session_id") or res.get("id")) if isinstance(res, dict) else None
    if not sid:
        raise MuseLoi("tam", "session.start khong tra id")
    return sid


def _dong_phien(gw, sid):
    if sid:
        for m in ("chat.cancel", "session.delete"):
            try:
                gw.call_json(m, body={"method": "/api/session/delete", "session_id": sid} if m == "session.delete"
                             else {"session_id": sid}, timeout=8)
            except Exception:  # noqa: BLE001
                pass
    _dong(gw)


def muc_chu(t: str) -> dict:
    return {"type": "text", "text": t}


def muc_anh(data: bytes, mime: str = "image/png") -> dict:
    ext = {"image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(mime, "jpg")
    return {"type": "image", "mime_type": mime, "data_base64": base64.b64encode(data).decode(),
            "filename": f"img_{secrets.token_hex(4)}.{ext}"}


def _gui(gw, sid, items):
    node_id = secrets.token_hex(8)
    gw._open("chat.stream", body={"items": items, "node_id": node_id, "capabilities": {}, "session_id": sid})


def _su_kien(gw, sid, limit, timeout=15) -> list:
    h = gw.call_json("chat.history", body={"limit": limit, "session_id": sid}, timeout=timeout)
    return sorted([e for e in (h or {}).get("chat_events") or [] if isinstance(e, dict)], key=lambda e: e.get("seq") or 0)


_RAC = [re.compile(r"\[\[?hatch_[a-z_]+:[^\]]*\]\]?"), re.compile(r"!\[[^\]]*\]\((?:sandbox://|/media/raw/)[^)]*\)")]


def lam_sach(t: str) -> str:
    t = (t or "").translate(dict.fromkeys(map(ord, "⁦⁧⁨⁩​﻿"), None))
    for r in _RAC:
        t = r.sub("", t)
    t = re.sub(r"\[([^\]]*)\]\((?:sandbox://|/media/raw/)[^)]*\)", r"\1", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


# ─────────────────────────────────────────────────────────────────────────────
# 6) CHAT / LLM
# Trả lời xong = sự kiện message.assistant CÓ payload.status (đang viết dở thì chưa có status).
# Chạy song song được: nhiều phiên cùng lúc trên CÙNG 1 tk (đo 6 phiên/tk OK). Không còn GEN_LOCK 1 luồng.
# ─────────────────────────────────────────────────────────────────────────────


def hoi_chu(cookie: str, cau_hoi: str, anh: list[tuple[bytes, str]] | None = None, timeout: float = 100.0) -> str:
    t0 = time.time()
    han = t0 + timeout
    gw = mo_gateway(cookie, min(han, t0 + 45))
    sid = None
    try:
        sid = _mo_phien(gw)
        moc = max([e.get("seq") or 0 for e in _su_kien(gw, sid, 1)] or [0])
        _gui(gw, sid, [muc_anh(b, m) for b, m in (anh or [])] + [muc_chu(cau_hoi)])
        while time.time() < han:
            time.sleep(0.6)
            for ev in _su_kien(gw, sid, 12, timeout=max(1.0, min(15, han - time.time()))):
                if ev.get("event_name") != "message.assistant" or (ev.get("seq") or 0) <= moc:
                    continue
                p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
                if p.get("status") and (p.get("display_text") or p.get("content")):
                    if str(p.get("status")).lower() in ("error", "failed", "failure"):
                        raise MuseLoi("tam", f"muse status={p.get('status')}")  # chữ lúc này là thông báo lỗi
                    return lam_sach(p.get("display_text") or p.get("content"))
        raise MuseLoi("het_gio", f"khong tra loi trong {timeout:.0f}s")
    except MuseLoi:
        raise
    except GatewayError as e:
        raise MuseLoi("tam", f"gateway status={e.status}", e.status) from None
    except Exception as e:  # noqa: BLE001  socket chết, hết giờ, giải mã hỏng...
        raise MuseLoi("tam", f"{type(e).__name__}: {str(e)[:150]}") from None
    finally:
        _dong_phien(gw, sid)


# ─────────────────────────────────────────────────────────────────────────────
# 7) ẢNH và VIDEO: kết quả nằm trong MÁY ẢO của tk (workspace/imagine_media/...), báo qua sự kiện
#    payload.data.images[i] / payload.data.videos[i] = {path: "sandbox://workspace/imagine_media/...", byte_len, ...}
# Tải BẢN GỐC qua đường hầm (ảnh 16:9 = 2048×1152 WebP; web chỉ vẽ bản xem trước 498 px).
# "Chỉ trả văn bản": có câu trả lời đã xong mà N giây không thêm sự kiện nào vẫn không có tệp.
# ─────────────────────────────────────────────────────────────────────────────
_RE_HET = re.compile(r"额度|配额|上限|次数.{0,6}(?:用完|用尽)|daily_budget_exhausted|video\s*budget|"
                     r"(?:24-hour|daily)\s+video\s+(?:generation\s+)?(?:limit|quota)|quota\s+(?:is\s+)?"
                     r"(?:exhausted|maxed|reached|used up)|out\s+of\s+usage", re.I)
_RE_VUNG = re.compile(r"区域暂不支持|地区.{0,6}不支持|region\s*blocked|not\s+available\s+in\s+your\s+(?:region|country)|"
                      r"video_not_available", re.I)
_RE_QUA_TAI = re.compile(r"过载|繁忙|故障|暂时不可用|服务.{0,8}(?:异常|不可用|出错)|overload|temporarily\s+unavailable|"
                         r"try\s+again\s+later|service\s+(?:is\s+)?(?:down|unavailable)", re.I)


def phan_loai_van_ban(txt: str) -> str:
    if _RE_HET.search(txt or ""):
        return "het_han_muc"
    if _RE_VUNG.search(txt or ""):
        return "vung"
    if _RE_QUA_TAI.search(txt or ""):
        return "qua_tai"
    return "tu_choi"


def _cho_tep(gw, sid, khoa: str, han: float, nhip: float, giay_im: float):
    """khoa = 'images' | 'videos'. -> mục tệp (dict). Lỗi -> MuseLoi."""
    tra_loi, seq_cuoi, luc_moi = None, -1, time.time()
    while time.time() < han:
        time.sleep(nhip)
        try:
            evs = _su_kien(gw, sid, 60, timeout=20)
        except Exception:  # noqa: BLE001  1 lượt hỏi hỏng không bỏ việc đang dựng
            continue
        s = max([int(e.get("seq") or 0) for e in evs] or [0])
        if s != seq_cuoi:
            seq_cuoi, luc_moi = s, time.time()
        tep = None
        for ev in evs:
            p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
            data = p.get("data") if isinstance(p.get("data"), dict) else {}
            for x in data.get(khoa) or []:
                if isinstance(x, dict) and not x.get("missing") and (x.get("path") or (x.get("variants") or {}).get("original")):
                    tep = x
            if ev.get("event_name") == "message.assistant" and p.get("status"):
                tra_loi = str(p.get("display_text") or p.get("content") or "")
        if tep is not None:
            return tep
        if tra_loi is not None and time.time() - luc_moi > giay_im:
            txt = lam_sach(tra_loi)
            raise MuseLoi(phan_loai_van_ban(txt), "Muse chi tra van ban: " + txt[:200])
    raise MuseLoi("het_gio", "het thoi gian cho tao")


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
    except Exception:  # noqa: BLE001
        pass
    return None, None, "?"


@dataclass
class KetQuaAnh:
    data: bytes
    dinh_dang: str
    rong: int | None
    cao: int | None
    giay: float


@dataclass
class KetQuaVideo:
    duong: Path
    kich_thuoc: int
    giay: float


def tao_anh(cookie: str, prompt: str, anh_tham_chieu: tuple[bytes, str] | None = None,
            timeout: float = 180.0) -> KetQuaAnh:
    """`prompt` nên dựng bằng build_image_prompt có sẵn của MuseAI (giữ nguyên câu chữ đang chạy tốt).
    Mỗi lượt 1 ảnh. Muốn n ảnh: gọi n lượt song song (khác tk hoặc cùng tk)."""
    t0 = time.time()
    han = t0 + timeout
    gw = mo_gateway(cookie, min(han, t0 + 45))
    sid = None
    try:
        sid = _mo_phien(gw)
        _gui(gw, sid, ([muc_anh(*anh_tham_chieu)] if anh_tham_chieu else []) + [muc_chu(prompt)])
        muc = _cho_tep(gw, sid, "images", han, nhip=2.0, giay_im=15.0)
        b = gw.download_file(muc, timeout=max(10, min(60, han - time.time())))
        w, h, fmt = kich_thuoc_anh(b or b"")
        if not b or len(b) < 10_000 or not w:
            raise MuseLoi("loi", "tep anh hong")
        return KetQuaAnh(b, fmt, w, h, round(time.time() - t0, 1))
    except MuseLoi:
        raise
    except GatewayError as e:
        raise MuseLoi("tam", f"gateway status={e.status}", e.status) from None
    except Exception as e:  # noqa: BLE001  socket chết, hết giờ, giải mã hỏng...
        raise MuseLoi("tam", f"{type(e).__name__}: {str(e)[:150]}") from None
    finally:
        _dong_phien(gw, sid)


def tao_video(cookie: str, prompt: str, duong_luu: str | Path, anh_tham_chieu: tuple[bytes, str] | None = None,
              timeout: float = 420.0) -> KetQuaVideo:
    """`prompt` nên dựng bằng build_video_prompt có sẵn của MuseAI (câu TIẾNG TRUNG: đo thấy Muse cắt đúng số giây
    và đúng 1280×720 / 720×1280; câu tiếng Anh vẫn ra video nhưng không tự cắt).
    Ghi mp4 vào `duong_luu`. Thời gian thường 45–104 s; 4 video cùng lúc trên 1 tk vẫn OK (118–136 s)."""
    t0 = time.time()
    han = t0 + timeout
    dich = Path(duong_luu)
    gw = mo_gateway(cookie, min(han, t0 + 45))
    sid = None
    try:
        sid = _mo_phien(gw)
        _gui(gw, sid, ([muc_anh(*anh_tham_chieu)] if anh_tham_chieu else []) + [muc_chu(prompt)])
        muc = _cho_tep(gw, sid, "videos", han, nhip=3.0, giay_im=60.0)
        dich.parent.mkdir(parents=True, exist_ok=True)
        tam = dich.with_suffix(".part")
        with open(tam, "wb") as f:
            gw.request_to(f, "media.raw", timeout=max(20, min(300, han - time.time() + 60)),
                          route={"method": "media.raw", "http": "GET", "path": media_path(muc)})
        with open(tam, "rb") as f:
            dau = f.read(16)
        size = tam.stat().st_size
        if size < 50_000 or dau[4:8] != b"ftyp":
            tam.unlink(missing_ok=True)
            raise MuseLoi("loi", "tep video hong")
        os.replace(tam, dich)
        return KetQuaVideo(dich, size, round(time.time() - t0, 1))
    except MuseLoi:
        raise
    except GatewayError as e:
        raise MuseLoi("tam", f"gateway status={e.status}", e.status) from None
    except Exception as e:  # noqa: BLE001  socket chết, hết giờ, giải mã hỏng...
        raise MuseLoi("tam", f"{type(e).__name__}: {str(e)[:150]}") from None
    finally:
        _dong_phien(gw, sid)


# ─────────────────────────────────────────────────────────────────────────────
# 8) Lấy chuỗi cookie từ 1 tài khoản trong store của MuseAI (accounts.json: {"cookies": {...}})
# ─────────────────────────────────────────────────────────────────────────────


def cookie_tu_tai_khoan(acc: dict) -> str | None:
    ck = acc.get("cookies") or {}
    items = ck.items() if isinstance(ck, dict) else [(x.get("name"), x.get("value")) for x in ck]
    cap = [(k, v) for k, v in items if k and str(k).startswith("hatch_") and v]
    if not any(k == "hatch_sess" for k, _ in cap):
        return None
    return "; ".join(f"{k}={v}" for k, v in cap)

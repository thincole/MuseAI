"""iCloudOTP (otp.aptm.io.vn / /opt/icloud-rental) Public API v1 client & multi-OTP mailbox adapter.

Endpoints (local bridge http://10.99.0.1:18765 or https://otp.aptm.io.vn):
  - GET  /api/v1/balance?api_key=...
  - POST /api/v1/rent?api_key=...&count=N
  - GET  /api/v1/otp?api_key=...&rental_id=...
  - POST /api/v1/refund?api_key=...&rental_id=...
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass

import requests

from mailbox import MailError

DEFAULT_ICLOUDOTP_BASE = "http://10.99.0.1:18765"

_OTP_USED_DIR = "/run/mxfree/otp-da-dung"


def _otp_used_on() -> bool:
    return os.environ.get("MXFREE_OTP_USED", "1") != "0"


def _otp_used_path(low: str) -> str:
    safe = re.sub(r"[^a-z0-9._@-]", "_", (low or "").strip().lower())
    return os.path.join(_OTP_USED_DIR, f"{safe}.txt")


def _otp_used_load(low: str) -> set[str]:
    if not _otp_used_on():
        return set()
    out: set[str] = set()
    cut = time.time() - 3600.0
    try:
        with open(_otp_used_path(low), "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        if float(parts[1]) >= cut:
                            out.add(parts[0])
                    except ValueError:
                        pass
    except Exception:
        pass
    return out


def _otp_used_add(low: str, code: str) -> None:
    if not _otp_used_on() or not code:
        return
    try:
        os.makedirs(_OTP_USED_DIR, exist_ok=True)
        with open(_otp_used_path(low), "a", encoding="utf-8") as f:
            f.write(f"{code} {time.time():.6f}\n")
    except Exception:
        pass


class ICloudOtpError(RuntimeError):
    """Loi tam thoi khi goi iCloudOTP API (het kho, mang, timeout...)."""


class ICloudOtpFatalError(ICloudOtpError):
    """Loi nghiem trong: sai API key hoac het so du."""


@dataclass
class ICloudOtpOrder:
    """1 don thue email @icloud.com tu otp.aptm.io.vn.

    Dinh dang luu trong gmail_icloudotp.txt:
        email|icloudotp|rental_id|created_at
    """

    email: str
    rental_id: str
    created_at: int = 0
    price: int = 0

    def to_line(self) -> str:
        return (
            f"{self.email.strip().lower()}|icloudotp|{str(self.rental_id).strip()}"
            f"|{int(self.created_at or 0)}"
        )


def parse_icloudotp_line(line: str) -> ICloudOtpOrder | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "#" in raw:
        raw = raw.split("#", 1)[0].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    if "@" not in email:
        return None
    if parts[1].lower() != "icloudotp":
        return None
    rental_id = parts[2]
    if not rental_id:
        return None
    try:
        created_at = int(parts[3]) if len(parts) >= 4 and parts[3] else 0
    except ValueError:
        created_at = 0
    return ICloudOtpOrder(
        email=email,
        rental_id=rental_id,
        created_at=created_at,
    )


def _extract_6_digit(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{6}", s):
        return s
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", s)
    return m.group(1) if m else ""


def is_icloud_out_of_stock_error(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "hết và đang chờ apple",
            "vừa hết",
            "hết kho",
            "hết hàng",
            "out of stock",
            "http 503",
            "stock=0",
        )
    )


def _is_fatal_icloud_error(status_code: int, msg: str) -> bool:
    if status_code == 401:
        return True
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "api key không hợp lệ",
            "tài khoản đã bị khoá",
            "số dư không đủ",
            "không đủ số dư",
            "insufficient balance",
            "unauthorized",
        )
    )


class ICloudOtpClient:
    """HTTP client cho iCloudOTP API v1 (http://10.99.0.1:18765 hoac https://otp.aptm.io.vn)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_ICLOUDOTP_BASE,
        timeout: float = 20.0,
    ):
        self.api_key = (api_key or "").strip()
        self.base = (base or DEFAULT_ICLOUDOTP_BASE).strip().rstrip("/")
        self.timeout = max(5.0, float(timeout))
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 RegMuse-ICloudOTP/1.0",
                "Accept": "application/json",
            }
        )

    def reset_session(self) -> None:
        with self._lock:
            try:
                self.session.close()
            except Exception:
                pass
            self.session = requests.Session()
            self.session.trust_env = False
            self.session.headers.update(
                {
                    "User-Agent": "Mozilla/5.0 RegMuse-ICloudOTP/1.0",
                    "Accept": "application/json",
                }
            )

    def _req(self, method: str, path: str, params: dict | None = None, timeout: float | None = None) -> dict:
        if not self.api_key:
            raise ICloudOtpFatalError("Chưa cấu hình icloudotp_api_key")
        url = f"{self.base}{path}"
        p = dict(params or {})
        p["api_key"] = self.api_key
        t = float(timeout if timeout is not None else self.timeout)
        try:
            with self._lock:
                resp = self.session.request(method, url, params=p, timeout=t)
        except Exception as exc:
            raise ICloudOtpError(f"Lỗi kết nối iCloudOTP ({self.base}): {exc}") from exc

        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            data = {"detail": resp.text[:200]}

        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
            detail = ""
            if isinstance(data, dict):
                detail = str(data.get("detail") or data.get("message") or data.get("error") or "").strip()
            msg = detail or f"HTTP {resp.status_code}"
            if _is_fatal_icloud_error(resp.status_code, msg):
                raise ICloudOtpFatalError(msg)
            raise ICloudOtpError(f"HTTP {resp.status_code}: {msg}")

        return data if isinstance(data, dict) else {}

    def balance_info(self) -> dict:
        return self._req("GET", "/api/v1/balance", timeout=10.0)

    def balance(self) -> int:
        info = self.balance_info()
        return int(info.get("balance") or 0)

    def stock(self) -> int:
        info = self.balance_info()
        return int(info.get("stock") or 0)

    def rent_emails(self, quantity: int = 1) -> tuple[list[ICloudOtpOrder], dict]:
        qty = max(1, min(20, int(quantity or 1)))
        data = self._req("POST", "/api/v1/rent", params={"count": qty}, timeout=35.0)
        items = data.get("data") or []
        now_ts = int(time.time())
        orders: list[ICloudOtpOrder] = []
        total_vnd = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            em = str(it.get("email") or "").strip().lower()
            rid = str(it.get("rental_id") or "").strip()
            price = int(it.get("price") or 0)
            if em and rid:
                orders.append(ICloudOtpOrder(email=em, rental_id=rid, created_at=now_ts, price=price))
                total_vnd += price
        meta = {
            "balance": int(data.get("balance") or 0),
            "total_vnd": total_vnd,
            "count": len(orders),
        }
        return orders, meta

    def get_otp(self, rental_id: str, email: str = "") -> tuple[str, int, str, str, bool]:
        """Tra ve (otp_6digit, received_at_sec, status, detail_msg, is_terminal)."""
        params: dict[str, str] = {}
        if rental_id:
            params["rental_id"] = str(rental_id)
        elif email:
            params["email"] = email.strip().lower()
        data = self._req("GET", "/api/v1/otp", params=params, timeout=12.0)
        st = str(data.get("status") or "").strip().lower()
        raw_otp = str(data.get("otp") or "").strip()
        otp = _extract_6_digit(raw_otp)
        if not otp:
            # Fallback tim 6 so trong subject/snippet neu extract_smart_otp bat nham do dai khac
            for fld in (data.get("subject"), data.get("snippet")):
                c = _extract_6_digit(str(fld or ""))
                if c:
                    otp = c
                    break
        raw_ts = int(data.get("otp_received_at") or 0)
        # Chuan hoa ms -> giay
        recv_sec = (raw_ts // 1000) if raw_ts > 10_000_000_000 else raw_ts
        is_term = st in ("refunded", "cancelled", "expired")
        return otp, recv_sec, st, str(data.get("subject") or ""), is_term


class ICloudOtpMailbox:
    """Bo doc OTP @icloud.com tuong thich 100% giao dien RoutedMailbox (ho tro vat nhieu acc / 1 mail)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_ICLOUDOTP_BASE,
        accounts: dict[str, ICloudOtpOrder] | None = None,
        poll: float = 3.0,
        timeout: float = 160.0,
    ):
        self.client = ICloudOtpClient(api_key=api_key, base=base)
        self.poll = max(2.0, float(poll or 3.0))
        self.timeout = max(30.0, float(timeout or 160.0))
        self.abort_event: threading.Event | None = None
        self._lock = threading.Lock()
        self._accounts: dict[str, ICloudOtpOrder] = {
            k.strip().lower(): v for k, v in (accounts or {}).items()
        }
        self._last_code: dict[str, str] = {}
        self._last_received_at: dict[str, int] = {}
        self._seen_codes: dict[str, set[str]] = {}

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self.abort_event = ev

    def reset_session(self) -> None:
        self.client.reset_session()

    def has_account(self, address: str) -> bool:
        low = (address or "").strip().lower()
        with self._lock:
            return low in self._accounts

    def add_accounts(self, orders: list[ICloudOtpOrder]) -> None:
        with self._lock:
            for o in orders:
                low = o.email.strip().lower()
                if low:
                    self._accounts[low] = o

    def _get_order(self, address: str) -> ICloudOtpOrder:
        low = (address or "").strip().lower()
        with self._lock:
            o = self._accounts.get(low)
        if o is None:
            raise MailError(f"Không tìm thấy đơn thuê iCloudOTP cho {low}")
        return o

    def _sleep_or_abort(self, seconds: float) -> None:
        if self.abort_event is not None:
            self.abort_event.wait(seconds)
        else:
            time.sleep(seconds)

    def cursor(self, address: str) -> str:
        """Luu moc (otp_cu@ts_cu) truoc khi Meta gui OTP moi."""
        low = (address or "").strip().lower()
        order = self._get_order(low)
        now_sec = int(time.time())
        prev_code = ""
        prev_ts = now_sec
        try:
            otp, recv_sec, _st, _msg, _term = self.client.get_otp(order.rental_id, email=low)
            if otp:
                prev_code = otp
                with self._lock:
                    self._last_code[low] = otp
                    self._seen_codes.setdefault(low, set()).add(otp)
            if recv_sec > 0:
                prev_ts = max(prev_ts, recv_sec)
                with self._lock:
                    self._last_received_at[low] = max(self._last_received_at.get(low, 0), recv_sec)
        except Exception:
            with self._lock:
                prev_code = self._last_code.get(low, "")
                prev_ts = max(now_sec, self._last_received_at.get(low, 0))
        return f"{prev_code}@{prev_ts}"

    def wait_code(
        self,
        address: str,
        since: str = "",
        timeout: float | None = None,
        fallback_after: float = 90.0,
        fresh_window: float = 300.0,
        match: str = "",
    ) -> str:
        low = (address or "").strip().lower()
        order = self._get_order(low)
        wait_limit = float(timeout if timeout is not None else self.timeout)
        deadline = time.time() + wait_limit

        prev_code = ""
        from_ts = 0
        raw_since = (since or "").strip()
        if "@" in raw_since:
            p_code, p_ts = raw_since.split("@", 1)
            prev_code = p_code.strip()
            try:
                from_ts = int(p_ts.strip() or 0)
            except ValueError:
                from_ts = 0
        elif raw_since:
            prev_code = raw_since

        # Cho phep lech dong ho 90s giua server Meta / iCloud / VPS
        floor_ts = max(0, from_ts - 90) if from_ts > 0 else max(0, int(time.time()) - 120)

        consec_term = 0
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, recv_sec, st, msg, is_term = self.client.get_otp(order.rental_id, email=low)
            except ICloudOtpFatalError:
                raise
            except ICloudOtpError:
                self._sleep_or_abort(self.poll)
                continue

            chosen_code = ""
            with self._lock:
                seen = self._seen_codes.get(low, set()) | _otp_used_load(low)
                last_ts = self._last_received_at.get(low, 0)
                if otp and otp != prev_code and otp not in seen:
                    # Chap nhan neu timestamp moi hon floor_ts (hoac API chua co ts -> recv_sec == 0)
                    if recv_sec == 0 or recv_sec >= floor_ts or recv_sec > last_ts:
                        chosen_code = otp

            if chosen_code:
                _otp_used_add(low, chosen_code)
                with self._lock:
                    self._last_code[low] = chosen_code
                    self._seen_codes.setdefault(low, set()).add(chosen_code)
                    if recv_sec > self._last_received_at.get(low, 0):
                        self._last_received_at[low] = recv_sec
                return chosen_code

            if is_term:
                consec_term += 1
                if consec_term >= 2:
                    raise MailError(f"Đơn iCloudOTP đã bị hoàn/hủy ({st}: {msg}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP iCloudOTP cho {low}")

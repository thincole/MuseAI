"""otpcodesms.com Public API client & multi-OTP Gmail V1-V5 mailbox adapter.

Postman Docs: https://documenter.getpostman.com/view/52706314/2sBYAuRWHZ
Default Base URL: https://otpcodesms.com (endpoint: GET {base}/api?action=...&key=...)

Supported Gmail API versions:
  - v1: get_mail_services   / get_mail   / get_mail_code   / cancel_mail
  - v2: get_mail_services_2 / get_mail_2 / get_mail_code_2 (1h30m, max 100 OTPs)
  - v3: get_mail_services_3 / get_mail_3 / get_mail_code_3 (10m auto-refund, 1h30m, max 100 OTPs)
  - v4: get_mail_services_4 / get_mail_4 / get_mail_code_4 (25m, cron refund)
  - v5: get_mail_services_5 / get_mail_5 / get_mail_code_5 (30m, max 20 OTPs)
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

from mailbox import MailError

DEFAULT_OTPCODESMS_BASE = "https://otpcodesms.com"
DEFAULT_OTPCODESMS_VERSION = "v3"
DEFAULT_OTPCODESMS_SERVICE = "facebook"
DEFAULT_OTPCODESMS_DOMAIN = "gmail.com"

VERSION_ACTIONS: dict[str, dict[str, str]] = {
    "v1": {"services": "get_mail_services", "rent": "get_mail", "code": "get_mail_code", "cancel": "cancel_mail"},
    "v2": {"services": "get_mail_services_2", "rent": "get_mail_2", "code": "get_mail_code_2", "cancel": ""},
    "v3": {"services": "get_mail_services_3", "rent": "get_mail_3", "code": "get_mail_code_3", "cancel": ""},
    "v4": {"services": "get_mail_services_4", "rent": "get_mail_4", "code": "get_mail_code_4", "cancel": ""},
    "v5": {"services": "get_mail_services_5", "rent": "get_mail_5", "code": "get_mail_code_5", "cancel": ""},
}

_OTP_USED_DIR = "/run/mxfree/otp-da-dung"


def normalize_version(raw: str) -> str:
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
    return DEFAULT_OTPCODESMS_VERSION


def _otp_used_on() -> bool:
    return os.environ.get("MXFREE_OTP_USED", "1") != "0"


def _otp_used_path(low: str) -> str:
    safe = re.sub(r"[^a-z0-9._@-]", "_", (low or "").strip().lower())
    return os.path.join(_OTP_USED_DIR, f"{safe}.txt")


def _otp_used_load(low: str) -> set[str]:
    if not _otp_used_on():
        return set()
    out: set[str] = set()
    cut = time.time() - 5400.0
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


class OtpCodeSmsError(RuntimeError):
    """Loi tam thoi khi goi otpcodesms.com API (het kho, TOO_FAST, mang, timeout...)."""


class OtpCodeSmsFatalError(OtpCodeSmsError):
    """Loi nghiem trong: sai API key hoac het so du."""


@dataclass
class OtpCodeSmsOrder:
    """1 don thue Gmail nhan OTP tu otpcodesms.com.

    Dinh dang luu trong gmail_otpcodesms.txt:
        email|otpcodesms|request_id|version|service|created_at|price
    """

    email: str
    request_id: str
    version: str = DEFAULT_OTPCODESMS_VERSION
    service: str = DEFAULT_OTPCODESMS_SERVICE
    created_at: int = 0
    price: int = 0

    def to_line(self) -> str:
        ver = normalize_version(self.version)
        svc = (self.service or DEFAULT_OTPCODESMS_SERVICE).strip()
        return (
            f"{self.email.strip().lower()}|otpcodesms|{str(self.request_id).strip()}"
            f"|{ver}|{svc}|{int(self.created_at or 0)}|{int(self.price or 0)}"
        )


def parse_otpcodesms_line(line: str) -> OtpCodeSmsOrder | None:
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    if "#" in raw:
        raw = raw.split("#", 1)[0].strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        return None
    email = parts[0].lower()
    if "@" not in email or parts[1].lower() != "otpcodesms":
        return None
    req_id = parts[2]
    if not req_id:
        return None
    version = normalize_version(parts[3]) if len(parts) >= 4 and parts[3] else DEFAULT_OTPCODESMS_VERSION
    service = parts[4] if len(parts) >= 5 and parts[4] else DEFAULT_OTPCODESMS_SERVICE
    try:
        created_at = int(parts[5]) if len(parts) >= 6 and parts[5] else 0
    except ValueError:
        created_at = 0
    try:
        price = int(float(parts[6])) if len(parts) >= 7 and parts[6] else 0
    except ValueError:
        price = 0
    return OtpCodeSmsOrder(
        email=email,
        request_id=req_id,
        version=version,
        service=service,
        created_at=created_at,
        price=price,
    )


def _extract_6_digit(text: str) -> str:
    s = str(text or "").strip()
    if not s or s.lower() in ("is_coming", "waiting", "pending", "none", "null"):
        return ""
    if re.fullmatch(r"\d{6}", s):
        return s
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", s)
    return m.group(1) if m else ""


def _is_fatal_error_msg(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "invalid api key",
            "api key không hợp lệ",
            "sai api key",
            "unauthorized",
            "not enough balance",
            "insufficient balance",
            "insufficient funds",
            "không đủ tiền",
            "không đủ số dư",
            "số dư không đủ",
            "hết số dư",
            "hết tiền",
            "balance is not enough",
            "account banned",
            "account locked",
            "tài khoản bị khóa",
        )
    )


def is_otpcodesms_out_of_stock_error(msg: str) -> bool:
    low = (msg or "").strip().lower()
    return any(
        k in low
        for k in (
            "out of stock",
            "no mail",
            "no email",
            "no gmail",
            "hết hàng",
            "hết kho",
            "hết mail",
            "hết gmail",
            "không còn mail",
            "tạm hết",
            "temporarily unavailable",
            "stock = 0",
            "not available",
            "service unavailable",
        )
    )


def _is_terminal_status(status: str, msg: str = "") -> bool:
    st = (status or "").strip().lower()
    m = (msg or "").strip().lower()
    if st in (
        "expired",
        "cancelled",
        "canceled",
        "refunded",
        "failed",
        "timeout",
        "completed",
        "done",
        "closed",
        "finished",
        "max_otp",
        "error",
    ):
        return True
    return any(
        k in m
        for k in (
            "expired",
            "hết hạn",
            "not found",
            "không tìm thấy",
            "cancelled",
            "canceled",
            "refunded",
            "đã hủy",
            "đã hoàn",
            "timeout",
        )
    )


class OtpCodeSmsClient:
    """HTTP client cho https://otpcodesms.com/api (GET ?action=...&key=...)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPCODESMS_BASE,
        timeout: float = 25.0,
    ):
        self.api_key = (api_key or "").strip()
        base_clean = (base or DEFAULT_OTPCODESMS_BASE).strip().rstrip("/")
        if base_clean.endswith("/api"):
            base_clean = base_clean[:-4]
        self.base = base_clean or DEFAULT_OTPCODESMS_BASE
        self.api_url = f"{self.base}/api"
        self.timeout = max(5.0, float(timeout))
        self._lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RegMuse-OtpCodeSms/1.0",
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
            self.session.headers.update(
                {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RegMuse-OtpCodeSms/1.0",
                    "Accept": "application/json",
                }
            )

    def _call(self, action: str, extra: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        if not self.api_key:
            raise OtpCodeSmsFatalError("Chưa cấu hình otpcodesms_api_key")
        params: dict[str, Any] = {"action": action, "key": self.api_key}
        if extra:
            for k, v in extra.items():
                if v is not None and str(v) != "":
                    params[k] = v
        t = float(timeout if timeout is not None else self.timeout)
        try:
            with self._lock:
                resp = self.session.get(self.api_url, params=params, timeout=t)
        except Exception as exc:
            raise OtpCodeSmsError(f"Lỗi kết nối otpcodesms ({self.base}): {exc}") from exc

        raw_text = (resp.text or "").strip()
        try:
            data: Any = resp.json() if raw_text else {}
        except ValueError:
            data = {"message": raw_text[:240]}

        if resp.status_code >= 400:
            msg = ""
            if isinstance(data, dict):
                msg = str(data.get("message") or data.get("error") or data.get("detail") or "").strip()
            msg = msg or raw_text[:200] or f"HTTP {resp.status_code}"
            if resp.status_code == 401 or _is_fatal_error_msg(msg):
                raise OtpCodeSmsFatalError(msg)
            raise OtpCodeSmsError(f"HTTP {resp.status_code}: {msg}")

        return data

    def balance(self) -> int:
        data = self._call("get_balance", timeout=12.0)
        if isinstance(data, dict) and "balance" in data and data.get("success") is not False:
            return int(float(data.get("balance") or 0))
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or data.get("detail") or "").strip()
        msg = msg or str(data)[:200]
        if _is_fatal_error_msg(msg):
            raise OtpCodeSmsFatalError(msg)
        raise OtpCodeSmsError(f"get_balance lỗi: {msg}")

    def list_services(self, version: str = DEFAULT_OTPCODESMS_VERSION) -> list[dict[str, Any]]:
        ver = normalize_version(version)
        act = VERSION_ACTIONS[ver]["services"]
        data = self._call(act, timeout=15.0)
        if isinstance(data, dict):
            # Co the la loi {"message": "Invalid api key!"} hoac envelope {"data": [...]}
            for k in ("data", "services", "items", "result"):
                if isinstance(data.get(k), list):
                    data = data[k]
                    break
            else:
                msg = str(data.get("message") or data.get("error") or data.get("detail") or "").strip()
                if _is_fatal_error_msg(msg):
                    raise OtpCodeSmsFatalError(msg)
                raise OtpCodeSmsError(msg or f"Không đọc được danh sách dịch vụ {ver}")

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
            dom = str(item.get("domain") or DEFAULT_OTPCODESMS_DOMAIN).strip()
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

    def rent_email(
        self,
        version: str = DEFAULT_OTPCODESMS_VERSION,
        service: str = DEFAULT_OTPCODESMS_SERVICE,
        domain: str = DEFAULT_OTPCODESMS_DOMAIN,
    ) -> OtpCodeSmsOrder:
        ver = normalize_version(version)
        act = VERSION_ACTIONS[ver]["rent"]
        svc = (service or DEFAULT_OTPCODESMS_SERVICE).strip()
        extra: dict[str, Any] = {"service": svc}
        if ver == "v1" and domain:
            extra["domain"] = domain.strip()
        data = self._call(act, extra=extra, timeout=25.0)
        if not isinstance(data, dict):
            raise OtpCodeSmsError(f"Phản hồi lạ khi thuê Gmail ({ver}): {str(data)[:160]}")

        mail = str(data.get("mail") or data.get("email") or "").strip().lower()
        req_id = str(data.get("request_id") or data.get("id") or "").strip()
        if data.get("success") is False or not mail or not req_id:
            msg = str(data.get("message") or data.get("error") or data.get("detail") or data).strip()
            if _is_fatal_error_msg(msg):
                raise OtpCodeSmsFatalError(msg)
            raise OtpCodeSmsError(msg[:220])

        try:
            price = int(float(data.get("price") or 0))
        except (TypeError, ValueError):
            price = 0
        return OtpCodeSmsOrder(
            email=mail,
            request_id=req_id,
            version=ver,
            service=svc,
            created_at=int(time.time()),
            price=price,
        )

    def rent_emails(
        self,
        version: str = DEFAULT_OTPCODESMS_VERSION,
        service: str = DEFAULT_OTPCODESMS_SERVICE,
        quantity: int = 1,
        domain: str = DEFAULT_OTPCODESMS_DOMAIN,
    ) -> tuple[list[OtpCodeSmsOrder], dict[str, Any]]:
        qty = max(1, min(15, int(quantity or 1)))
        orders: list[OtpCodeSmsOrder] = []
        total_vnd = 0
        last_err: Exception | None = None
        for i in range(qty):
            if i > 0:
                time.sleep(0.4)
            try:
                o = self.rent_email(version=version, service=service, domain=domain)
                orders.append(o)
                total_vnd += int(o.price or 0)
            except OtpCodeSmsFatalError:
                if orders:
                    break
                raise
            except Exception as exc:
                last_err = exc
                if orders:
                    break
                raise
        bal = None
        try:
            bal = self.balance()
        except Exception:
            pass
        if not orders and last_err is not None:
            raise last_err
        return orders, {"count": len(orders), "total_vnd": total_vnd, "balance": bal}

    def get_otp(self, request_id: str, version: str = DEFAULT_OTPCODESMS_VERSION) -> tuple[str, int, str, str, bool, bool]:
        """Tra ve (otp_6digit, otp_count, status, msg, is_terminal, is_too_fast)."""
        ver = normalize_version(version)
        act = VERSION_ACTIONS[ver]["code"]
        data = self._call(act, extra={"id": str(request_id).strip()}, timeout=15.0)
        if not isinstance(data, dict):
            raw = str(data or "")
            if "too_fast" in raw.lower():
                return "", 0, "too_fast", raw[:120], False, True
            return "", 0, "", raw[:120], False, False

        msg = str(data.get("message") or data.get("error") or data.get("detail") or "").strip()
        st = str(data.get("status") or "").strip()
        raw_otp = str(data.get("otp_code") or data.get("code") or data.get("otp") or "").strip()

        combined = f"{st} {msg} {raw_otp}".lower()
        if "too_fast" in combined or "too fast" in combined or "quá nhanh" in combined:
            return "", 0, "too_fast", msg or st, False, True
        if _is_fatal_error_msg(msg):
            raise OtpCodeSmsFatalError(msg)

        try:
            otp_count = int(float(data.get("otp_count") or 0))
        except (TypeError, ValueError):
            otp_count = 0

        otp = _extract_6_digit(raw_otp)
        if not otp:
            for fld in (data.get("content"), data.get("text"), data.get("sms"), data.get("mail_content")):
                c = _extract_6_digit(str(fld or ""))
                if c:
                    otp = c
                    break

        is_term = _is_terminal_status(st, msg)
        return otp, otp_count, st, msg, is_term, False

    def cancel_order(self, request_id: str, version: str = "v1") -> dict[str, Any]:
        ver = normalize_version(version)
        act = VERSION_ACTIONS[ver].get("cancel") or ""
        if not act:
            return {"success": False, "message": f"Phiên bản {ver} không hỗ trợ hủy thủ công"}
        res = self._call(act, extra={"id": str(request_id).strip()}, timeout=15.0)
        return res if isinstance(res, dict) else {"raw": str(res)}


class OtpCodeSmsMailbox:
    """Bo doc OTP Gmail tu otpcodesms.com tuong thich 100% giao dien RoutedMailbox (ho tro vat nhieu acc / 1 Gmail)."""

    def __init__(
        self,
        api_key: str,
        base: str = DEFAULT_OTPCODESMS_BASE,
        default_version: str = DEFAULT_OTPCODESMS_VERSION,
        accounts: dict[str, OtpCodeSmsOrder] | None = None,
        poll: float = 4.5,
        timeout: float = 160.0,
    ):
        self.client = OtpCodeSmsClient(api_key=api_key, base=base)
        self.default_version = normalize_version(default_version)
        self.poll = max(4.0, float(poll or 4.5))
        self.timeout = max(30.0, float(timeout or 160.0))
        self.abort_event: threading.Event | None = None
        self._lock = threading.Lock()
        self._accounts: dict[str, OtpCodeSmsOrder] = {
            k.strip().lower(): v for k, v in (accounts or {}).items()
        }
        self._last_code: dict[str, str] = {}
        self._last_count: dict[str, int] = {}
        self._seen_codes: dict[str, set[str]] = {}

    def set_abort_event(self, ev: threading.Event | None) -> None:
        self.abort_event = ev

    def reset_session(self) -> None:
        self.client.reset_session()

    def has_account(self, address: str) -> bool:
        low = (address or "").strip().lower()
        with self._lock:
            return low in self._accounts

    def add_accounts(self, orders: list[OtpCodeSmsOrder]) -> None:
        with self._lock:
            for o in orders:
                low = o.email.strip().lower()
                if low:
                    self._accounts[low] = o

    def _get_order(self, address: str) -> OtpCodeSmsOrder:
        low = (address or "").strip().lower()
        with self._lock:
            o = self._accounts.get(low)
        if o is None:
            raise MailError(f"Không tìm thấy đơn thuê otpcodesms cho {low}")
        return o

    def _sleep_or_abort(self, seconds: float) -> None:
        if self.abort_event is not None:
            if self.abort_event.wait(max(0.0, float(seconds))):
                raise MailError("Đã dừng ngay theo yêu cầu")
        else:
            time.sleep(max(0.0, float(seconds)))

    def cursor(self, address: str) -> str:
        """Luu moc (otp_count:otp_cu) truoc khi Meta gui OTP moi."""
        low = (address or "").strip().lower()
        order = self._get_order(low)
        ver = normalize_version(order.version or self.default_version)
        prev_count = 0
        prev_code = ""
        try:
            otp, cnt, _st, _msg, _term, _fast = self.client.get_otp(order.request_id, version=ver)
            if cnt > 0:
                prev_count = cnt
            if otp:
                prev_code = otp
                with self._lock:
                    self._last_code[low] = otp
                    self._seen_codes.setdefault(low, set()).add(otp)
            if prev_count > 0:
                with self._lock:
                    self._last_count[low] = max(self._last_count.get(low, 0), prev_count)
        except Exception:
            with self._lock:
                prev_count = self._last_count.get(low, 0)
                prev_code = self._last_code.get(low, "")
        return f"{prev_count}:{prev_code}"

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
        ver = normalize_version(order.version or self.default_version)
        wait_limit = float(timeout if timeout is not None else self.timeout)
        deadline = time.time() + wait_limit

        prev_count = 0
        prev_code = ""
        raw_since = (since or "").strip()
        if ":" in raw_since:
            p_cnt, p_code = raw_since.split(":", 1)
            try:
                prev_count = int(p_cnt.strip() or 0)
            except ValueError:
                prev_count = 0
            prev_code = p_code.strip()
        elif raw_since:
            prev_code = raw_since

        consec_term = 0
        # Doi nhip dau ngan truoc khi poll tranh TOO_FAST ngay sau cursor()
        self._sleep_or_abort(2.5)
        while time.time() < deadline:
            if self.abort_event is not None and self.abort_event.is_set():
                raise MailError("Đã dừng ngay theo yêu cầu")
            try:
                otp, cnt, st, msg, is_term, is_too_fast = self.client.get_otp(order.request_id, version=ver)
            except OtpCodeSmsFatalError:
                raise
            except OtpCodeSmsError:
                self._sleep_or_abort(self.poll)
                continue

            if is_too_fast:
                self._sleep_or_abort(max(self.poll + 2.0, 6.0))
                continue

            chosen_code = ""
            with self._lock:
                seen = self._seen_codes.get(low, set()) | _otp_used_load(low)
                last_cnt = max(prev_count, self._last_count.get(low, 0))
                if otp and otp not in seen:
                    if cnt > last_cnt or (otp != prev_code):
                        chosen_code = otp

            if chosen_code:
                _otp_used_add(low, chosen_code)
                with self._lock:
                    self._last_code[low] = chosen_code
                    self._seen_codes.setdefault(low, set()).add(chosen_code)
                    if cnt > self._last_count.get(low, 0):
                        self._last_count[low] = cnt
                return chosen_code

            if is_term:
                consec_term += 1
                if consec_term >= 2:
                    raise MailError(f"Đơn otpcodesms ({ver}) đã hết hạn/hủy ({st}: {msg}) cho {low}")
            else:
                consec_term = 0

            self._sleep_or_abort(self.poll)

        raise MailError(f"Hết {int(wait_limit)}s không thấy mã OTP otpcodesms ({ver}) cho {low}")

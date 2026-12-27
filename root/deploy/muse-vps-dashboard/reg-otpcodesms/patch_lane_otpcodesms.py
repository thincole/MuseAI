#!/usr/bin/env python3
"""Idempotently wire otpcodesms.com Gmail V1-V5 provider into a lane-mxfree directory
and disable icloudotp auto-refill.

Usage: python3 patch_lane_otpcodesms.py /opt/muse-reg/lane-mxfree /path/to/otpcodesms.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if new in text:
        return text
    if old not in text:
        raise RuntimeError(f"Anchor not found for {label}")
    return text.replace(old, new, 1)


def patch_config_py(p: Path) -> None:
    t = p.read_text(encoding="utf-8")
    if "otpcodesms_api_key" in t:
        print(f"  config.py already patched")
        return

    t = replace_once(
        t,
        '    "icloudotp_refill_max": 60,\n',
        '    "icloudotp_refill_max": 60,\n'
        '    "otpcodesms_gmail_file": "gmail_otpcodesms.txt",\n'
        '    "otpcodesms_api_key": "",\n'
        '    "otpcodesms_api_base": "https://otpcodesms.com",\n'
        '    "otpcodesms_version": "v3",\n'
        '    "otpcodesms_service": "facebook",\n'
        '    "otpcodesms_domain": "gmail.com",\n'
        '    "otpcodesms_auto_refill": False,\n'
        '    "otpcodesms_refill_qty": 3,\n'
        '    "otpcodesms_refill_max": 100,\n',
        "config.DEFAULTS",
    )
    t = replace_once(
        t,
        '    icloudotp_refill_max: int = 60\n',
        '    icloudotp_refill_max: int = 60\n'
        '    otpcodesms_gmail_file: str = DEFAULTS["otpcodesms_gmail_file"]\n'
        '    otpcodesms_api_key: str = ""\n'
        '    otpcodesms_api_base: str = DEFAULTS["otpcodesms_api_base"]\n'
        '    otpcodesms_version: str = DEFAULTS["otpcodesms_version"]\n'
        '    otpcodesms_service: str = DEFAULTS["otpcodesms_service"]\n'
        '    otpcodesms_domain: str = DEFAULTS["otpcodesms_domain"]\n'
        '    otpcodesms_auto_refill: bool = False\n'
        '    otpcodesms_refill_qty: int = 3\n'
        '    otpcodesms_refill_max: int = 100\n',
        "config.Config",
    )

    helpers = '''
def read_otpcodesms_accounts(cfg: Config) -> dict[str, "OtpCodeSmsOrder"]:
    """Doc tat ca tai khoan Gmail thue tu otpcodesms.com trong gmail_otpcodesms.txt va gmail.txt."""
    from otpcodesms import parse_otpcodesms_line

    out: dict[str, "OtpCodeSmsOrder"] = {}
    for rel in (cfg.otpcodesms_gmail_file, cfg.gmail_file):
        path = cfg.abs(rel)
        if not path or not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                acc = parse_otpcodesms_line(line)
                if acc is not None:
                    out[acc.email] = acc
    return out


def append_otpcodesms_accounts(path: str, orders: list) -> int:
    """Luu danh sach don Gmail otpcodesms.com vao gmail_otpcodesms.txt (tranh trung lap)."""
    from otpcodesms import parse_otpcodesms_line

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    existing: dict[str, str] = {}
    order: list[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                acc = parse_otpcodesms_line(line)
                if acc is not None and acc.email not in existing:
                    existing[acc.email] = acc.to_line()
                    order.append(acc.email)
    added = 0
    now_ts = int(time.time())
    for acc in orders:
        addr = acc.email.strip().lower()
        if not addr:
            continue
        if int(getattr(acc, "created_at", 0) or 0) <= 0:
            acc.created_at = now_ts
        if addr not in existing:
            order.append(addr)
            added += 1
        existing[addr] = acc.to_line()
    with open(path, "w", encoding="utf-8") as fh:
        for addr in order:
            fh.write(existing[addr] + "\\n")
    return added


def archive_dead_otpcodesms(cfg: Config, email: str, reason: str = "") -> bool:
    """Chuyen 1 don otpcodesms het han/huy/chan vinh vien sang otpcodesms_expired.txt."""
    from otpcodesms import parse_otpcodesms_line

    target = (email or "").strip().lower()
    src_path = cfg.abs(cfg.otpcodesms_gmail_file)
    if not target or not src_path or not os.path.isfile(src_path):
        return False
    keep_lines: list[str] = []
    removed_line = ""
    with open(src_path, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            acc = parse_otpcodesms_line(line)
            if acc is not None and acc.email == target:
                removed_line = line
            else:
                keep_lines.append(line)
    if not removed_line:
        return False
    with open(src_path, "w", encoding="utf-8") as fh:
        for ln in keep_lines:
            fh.write(ln + "\\n")
    dead_path = cfg.abs("otpcodesms_expired.txt")
    import time as _time
    stamp = _time.strftime("%Y-%m-%d %H:%M:%S")
    with open(dead_path, "a", encoding="utf-8") as fh:
        fh.write(f"{removed_line} # {stamp} | {reason}\\n")
    return True


'''
    t = replace_once(
        t,
        'def read_otpgmail_accounts(cfg: Config)',
        helpers + 'def read_otpgmail_accounts(cfg: Config)',
        "config.helpers",
    )

    t = replace_once(
        t,
        '    from shopmailmmo import parse_shopmailmmo_line\n\n    now_ts = int(time.time())\n    stamp = time.strftime("%Y-%m-%d %H:%M:%S")\n    removed = {"otpgmail": 0, "gmail94": 0, "shopmailmmo": 0}\n',
        '    from shopmailmmo import parse_shopmailmmo_line\n    from otpcodesms import parse_otpcodesms_line\n\n    now_ts = int(time.time())\n    stamp = time.strftime("%Y-%m-%d %H:%M:%S")\n    removed = {"otpgmail": 0, "gmail94": 0, "shopmailmmo": 0, "otpcodesms": 0}\n',
        "config.prune_init",
    )
    t = replace_once(
        t,
        '        "shopmailmmo",\n    )\n    return removed\n',
        '        "shopmailmmo",\n    )\n'
        '    _prune_file(\n'
        '        cfg.otpcodesms_gmail_file,\n'
        '        "otpcodesms_expired.txt",\n'
        '        parse_otpcodesms_line,\n'
        '        lambda a: int(getattr(a, "created_at", 0) or 0) > 0 and (now_ts - int(a.created_at)) >= 7200,\n'
        '        lambda a, ln: (setattr(a, "created_at", now_ts) or a.to_line())\n'
        '        if int(getattr(a, "created_at", 0) or 0) <= 0\n'
        '        else ln,\n'
        '        "otpcodesms",\n'
        '    )\n'
        '    return removed\n',
        "config.prune_otpcodesms",
    )
    t = replace_once(
        t,
        '    from icloudotp import parse_icloudotp_line\n    shopmailmmo_map = read_shopmailmmo_accounts(cfg)\n    icloudotp_map = read_icloudotp_accounts(cfg)\n',
        '    from icloudotp import parse_icloudotp_line\n    from otpcodesms import parse_otpcodesms_line\n    shopmailmmo_map = read_shopmailmmo_accounts(cfg)\n    otpcodesms_map = read_otpcodesms_accounts(cfg)\n    icloudotp_map = read_icloudotp_accounts(cfg)\n',
        "config.load_maps",
    )
    t = replace_once(
        t,
        '                ic_acc = parse_icloudotp_line(raw)\n',
        '                ocs_acc = parse_otpcodesms_line(raw)\n'
        '                if ocs_acc is not None:\n'
        '                    addr = ocs_acc.email\n'
        '                    if addr not in tagged_in_main:\n'
        '                        main_order.append(addr)\n'
        '                    tagged_in_main[addr] = "otpcodesms"\n'
        '                    continue\n'
        '                ic_acc = parse_icloudotp_line(raw)\n',
        "config.load_parse_main",
    )
    t = replace_once(
        t,
        '        if addr in icloudotp_map or tagged_in_main.get(addr) == "icloudotp":\n            src = "icloudotp"\n',
        '        if addr in otpcodesms_map or tagged_in_main.get(addr) == "otpcodesms":\n            src = "otpcodesms"\n'
        '        elif addr in icloudotp_map or tagged_in_main.get(addr) == "icloudotp":\n            src = "icloudotp"\n',
        "config.load_resolve_src",
    )
    t = replace_once(
        t,
        '    for addr in icloudotp_map:\n',
        '    for addr in otpcodesms_map:\n'
        '        if addr in seen:\n'
        '            continue\n'
        '        seen.add(addr)\n'
        '        entries.append((addr, "otpcodesms"))\n'
        '    for addr in icloudotp_map:\n',
        "config.load_append",
    )
    p.write_text(t, encoding="utf-8")
    print("  patched config.py")


def patch_mailbox_py(p: Path) -> None:
    t = p.read_text(encoding="utf-8")
    if "self.otpcodesms" in t:
        print("  mailbox.py already patched")
        return

    t = replace_once(
        t,
        '        shopmailmmo: object | None = None,\n        icloudotp: object | None = None,\n',
        '        shopmailmmo: object | None = None,\n        otpcodesms: object | None = None,\n        icloudotp: object | None = None,\n',
        "mailbox.init_sig",
    )
    t = replace_once(
        t,
        '        self.shopmailmmo = shopmailmmo\n        self.icloudotp = icloudotp\n',
        '        self.shopmailmmo = shopmailmmo\n        self.otpcodesms = otpcodesms\n        self.icloudotp = icloudotp\n',
        "mailbox.init_attr",
    )
    t = replace_once(
        t,
        '        if self.mode == "shopmailmmo":\n            return "shopmailmmo"\n',
        '        if self.mode == "shopmailmmo":\n            return "shopmailmmo"\n        if self.mode == "otpcodesms":\n            return "otpcodesms"\n',
        "mailbox.resolve_explicit",
    )
    t = replace_once(
        t,
        '        if src == "icloudotp" or (\n',
        '        if src == "otpcodesms" or (\n'
        '            self.otpcodesms is not None\n'
        '            and hasattr(self.otpcodesms, "has_account")\n'
        '            and self.otpcodesms.has_account(addr)  # type: ignore[attr-defined]\n'
        '        ):\n'
        '            if self.otpcodesms is not None:\n'
        '                return "otpcodesms"\n'
        '        if src == "icloudotp" or (\n',
        "mailbox.resolve_auto",
    )
    t = replace_once(
        t,
        '        if resolved == "icloudotp" and self.icloudotp is not None:\n            return self.icloudotp\n',
        '        if resolved == "otpcodesms" and self.otpcodesms is not None:\n            return self.otpcodesms\n'
        '        if resolved == "icloudotp" and self.icloudotp is not None:\n            return self.icloudotp\n',
        "mailbox.pick",
    )
    t = replace_once(
        t,
        '        if self.icloudotp is not None and hasattr(self.icloudotp, "reset_session"):\n            self.icloudotp.reset_session()  # type: ignore[attr-defined]\n',
        '        if self.otpcodesms is not None and hasattr(self.otpcodesms, "reset_session"):\n            self.otpcodesms.reset_session()  # type: ignore[attr-defined]\n'
        '        if self.icloudotp is not None and hasattr(self.icloudotp, "reset_session"):\n            self.icloudotp.reset_session()  # type: ignore[attr-defined]\n',
        "mailbox.reset",
    )
    t = replace_once(
        t,
        '        if self.icloudotp is not None and hasattr(self.icloudotp, "set_abort_event"):\n            self.icloudotp.set_abort_event(ev)  # type: ignore[attr-defined]\n',
        '        if self.otpcodesms is not None and hasattr(self.otpcodesms, "set_abort_event"):\n            self.otpcodesms.set_abort_event(ev)  # type: ignore[attr-defined]\n'
        '        if self.icloudotp is not None and hasattr(self.icloudotp, "set_abort_event"):\n            self.icloudotp.set_abort_event(ev)  # type: ignore[attr-defined]\n',
        "mailbox.abort",
    )
    p.write_text(t, encoding="utf-8")
    print("  patched mailbox.py")


def patch_flows_py(p: Path) -> None:
    t = p.read_text(encoding="utf-8")
    if "OtpCodeSmsFatalError" in t:
        print("  flows.py already patched")
        return

    t = replace_once(
        t,
        'from icloudotp import ICloudOtpFatalError\n',
        'from icloudotp import ICloudOtpFatalError\nfrom otpcodesms import OtpCodeSmsFatalError\n',
        "flows.import_top",
    )
    t = replace_once(
        t,
        'if mode in ("shopmailmmo", "icloudotp", "gmail94", "otpgmail"):',
        'if mode in ("shopmailmmo", "otpcodesms", "icloudotp", "gmail94", "otpgmail"):',
        "flows.muse_inbox",
    )
    t = replace_once(
        t,
        '    from icloudotp import ICloudOtpFatalError\n',
        '    from icloudotp import ICloudOtpFatalError\n    from otpcodesms import OtpCodeSmsFatalError\n',
        "flows.import_native",
    )
    t = replace_once(
        t,
        '(OtpGmailFatalError, Gmail94FatalError, ShopMailMMOFatalError, ICloudOtpFatalError)',
        '(OtpGmailFatalError, Gmail94FatalError, ShopMailMMOFatalError, OtpCodeSmsFatalError, ICloudOtpFatalError)',
        "flows.fatal_tuple",
    )
    p.write_text(t, encoding="utf-8")
    print("  patched flows.py")


def patch_runner_py(p: Path) -> None:
    t = p.read_text(encoding="utf-8")
    if "otpcodesms_mb" in t:
        print("  runner.py already patched")
        return

    t = replace_once(
        t,
        '    append_icloudotp_accounts,\n',
        '    append_icloudotp_accounts,\n    append_otpcodesms_accounts,\n',
        "runner.import_append",
    )
    t = replace_once(
        t,
        '    archive_dead_icloudotp,\n',
        '    archive_dead_icloudotp,\n    archive_dead_otpcodesms,\n',
        "runner.import_archive",
    )
    t = replace_once(
        t,
        '    read_icloudotp_accounts,\n',
        '    read_icloudotp_accounts,\n    read_otpcodesms_accounts,\n',
        "runner.import_read",
    )
    t = replace_once(
        t,
        'from icloudotp import ICloudOtpFatalError, ICloudOtpMailbox, is_icloud_out_of_stock_error\n',
        'from icloudotp import ICloudOtpFatalError, ICloudOtpMailbox, is_icloud_out_of_stock_error\n'
        'from otpcodesms import OtpCodeSmsFatalError, OtpCodeSmsMailbox, is_otpcodesms_out_of_stock_error\n',
        "runner.import_otpcodesms",
    )
    t = replace_once(
        t,
        '        self.icloudotp_accounts = read_icloudotp_accounts(cfg)\n',
        '        self.otpcodesms_accounts = read_otpcodesms_accounts(cfg)\n'
        '        self.otpcodesms_mb: OtpCodeSmsMailbox | None = (\n'
        '            OtpCodeSmsMailbox(\n'
        '                api_key=cfg.otpcodesms_api_key,\n'
        '                base=cfg.otpcodesms_api_base,\n'
        '                default_version=cfg.otpcodesms_version,\n'
        '                accounts=self.otpcodesms_accounts,\n'
        '                poll=max(float(cfg.mail_poll_seconds or 4.5), 4.0),\n'
        '                timeout=cfg.mail_timeout_seconds,\n'
        '            )\n'
        '            if (self.otpcodesms_accounts or self.otp_mode == "otpcodesms" or (cfg.otpcodesms_api_key or "").strip())\n'
        '            else None\n'
        '        )\n'
        '        self.icloudotp_accounts = read_icloudotp_accounts(cfg)\n',
        "runner.init_mb",
    )
    t = replace_once(
        t,
        '            shopmailmmo=self.shopmailmmo_mb,\n            icloudotp=self.icloudotp_mb,\n',
        '            shopmailmmo=self.shopmailmmo_mb,\n            otpcodesms=self.otpcodesms_mb,\n            icloudotp=self.icloudotp_mb,\n',
        "runner.routed_mb",
    )
    t = replace_once(
        t,
        '            if low in self.icloudotp_accounts:\n                archive_dead_icloudotp(self.cfg, low, reason)\n',
        '            if low in self.otpcodesms_accounts:\n                archive_dead_otpcodesms(self.cfg, low, reason)\n'
        '            elif low in self.icloudotp_accounts:\n                archive_dead_icloudotp(self.cfg, low, reason)\n',
        "runner.archive_dead",
    )
    t = replace_once(
        t,
        '        ic_ready = (\n'
        '            bool(cfg.icloudotp_auto_refill)\n'
        '            and bool((cfg.icloudotp_api_key or "").strip())\n'
        '            and self.icloudotp_mb is not None\n'
        '            and "icloudotp" not in self._provider_exhausted\n'
        '        )\n',
        '        ocs_ready = (\n'
        '            bool(cfg.otpcodesms_auto_refill)\n'
        '            and bool((cfg.otpcodesms_api_key or "").strip())\n'
        '            and self.otpcodesms_mb is not None\n'
        '            and "otpcodesms" not in self._provider_exhausted\n'
        '        )\n'
        '        ic_ready = (\n'
        '            bool(cfg.icloudotp_auto_refill)\n'
        '            and bool((cfg.icloudotp_api_key or "").strip())\n'
        '            and self.icloudotp_mb is not None\n'
        '            and "icloudotp" not in self._provider_exhausted\n'
        '        )\n',
        "runner.active_refill_ready",
    )
    t = replace_once(
        t,
        '        order = ["shopmailmmo", "icloudotp", "gmail94", "otpgmail"]\n',
        '        order = ["shopmailmmo", "otpcodesms", "icloudotp", "gmail94", "otpgmail"]\n',
        "runner.active_refill_order",
    )
    t = replace_once(
        t,
        '            "shopmailmmo": (smm_ready, int(cfg.shopmailmmo_refill_max or 0)),\n            "icloudotp": (ic_ready, int(cfg.icloudotp_refill_max or 0)),\n',
        '            "shopmailmmo": (smm_ready, int(cfg.shopmailmmo_refill_max or 0)),\n            "otpcodesms": (ocs_ready, int(cfg.otpcodesms_refill_max or 0)),\n            "icloudotp": (ic_ready, int(cfg.icloudotp_refill_max or 0)),\n',
        "runner.active_refill_flags",
    )
    t = replace_once(
        t,
        'if self._active_refill_provider() not in ("shopmailmmo", "icloudotp"):',
        'if self._active_refill_provider() not in ("shopmailmmo", "otpcodesms", "icloudotp"):',
        "runner.try_refill_guard",
    )

    thue_ocs_method = '''    def _thue_bu_otpcodesms(self, need_count: int = 0) -> list[str]:
        """Thue bu Gmail tu otpcodesms.com (Gmail V1-V5, chay song song hoac du phong khi ShopMailMMO het kho)."""
        if self.otpcodesms_mb is None or "otpcodesms" in self._provider_exhausted:
            return []
        now = time.time()
        if now < self._provider_next_try_at.get("otpcodesms", 0.0):
            return []
        cfg = self.cfg
        max_cap = max(0, int(cfg.otpcodesms_refill_max or 0))
        base_qty = max(1, int(cfg.otpcodesms_refill_qty or 3))
        qty = max(base_qty, int(need_count)) if need_count > 0 else base_qty
        qty = min(qty, 8)
        if max_cap > 0:
            left = max_cap - self._refilled_count
            if left <= 0:
                self._provider_exhausted.add("otpcodesms")
                self.log(f"! [TỰ THUÊ BÙ OtpCodeSms] Đã chạm trần {max_cap} mail/lượt chạy — dừng thuê thêm.")
                return []
            qty = min(qty, left)
        ver = (cfg.otpcodesms_version or "v3").strip().lower()
        svc = (cfg.otpcodesms_service or "facebook").strip()
        dom = (cfg.otpcodesms_domain or "gmail.com").strip()
        self.log(f"[TỰ THUÊ BÙ OtpCodeSms] Đang thuê thêm {qty} Gmail ({ver}, service={svc}) từ {cfg.otpcodesms_api_base}...")
        try:
            orders, meta = self.otpcodesms_mb.client.rent_emails(version=ver, service=svc, quantity=qty, domain=dom)
        except OtpCodeSmsFatalError as exc:
            self._provider_exhausted.add("otpcodesms")
            self.log(f"! [TỰ THUÊ BÙ OtpCodeSms] Tắt thuê bù otpcodesms ({exc}).")
            return []
        except Exception as exc:
            if is_otpcodesms_out_of_stock_error(str(exc)):
                self._provider_next_try_at["otpcodesms"] = time.time() + 45.0
                self.log(f"! [CANH KHO OtpCodeSms] Kho Gmail ({ver}/{svc}) tạm hết ({exc}) -> thử lại sau 45s")
                return []
            err_n = self._provider_consec_err.get("otpcodesms", 0) + 1
            self._provider_consec_err["otpcodesms"] = err_n
            if err_n >= 5:
                self._provider_exhausted.add("otpcodesms")
                self.log(f"! [TỰ THUÊ BÙ OtpCodeSms] Lỗi 5 lần liên tiếp ({exc}) -> tạm dừng thuê otpcodesms.")
            else:
                wait_s = min(20.0 * err_n, 120.0)
                self._provider_next_try_at["otpcodesms"] = time.time() + wait_s
                self.log(f"! [TỰ THUÊ BÙ OtpCodeSms] Lỗi lần {err_n}/5 ({exc}) -> thử lại sau {int(wait_s)}s")
            return []

        if not orders:
            self._provider_next_try_at["otpcodesms"] = time.time() + 45.0
            return []

        self._provider_consec_err["otpcodesms"] = 0
        self._refilled_count += len(orders)
        self._provider_next_try_at["otpcodesms"] = time.time() + self.REFILL_MIN_INTERVAL_SEC
        self._refill_next_try_at = time.time() + self.REFILL_MIN_INTERVAL_SEC
        append_otpcodesms_accounts(cfg.abs(cfg.otpcodesms_gmail_file), orders)
        added_emails: list[str] = []
        for o in orders:
            addr = o.email.strip().lower()
            self.otpcodesms_accounts[addr] = o
            self.email_sources[addr] = "otpcodesms"
            self.mailbox.email_sources[addr] = "otpcodesms"
            added_emails.append(addr)
        self.otpcodesms_mb.add_accounts(orders)
        now_rent = int(time.time())
        with self._counter_lock:
            for addr in added_emails:
                self._gmail_rented_at[addr] = now_rent
                self._refilled_emails.append((addr, "otpcodesms"))
        bal_txt = f", còn dư {meta['balance']:,}đ" if meta.get("balance") is not None else ""
        cap_txt = f"{self._refilled_count}/{max_cap}" if max_cap > 0 else f"{self._refilled_count}/∞"
        self.log(
            f"[TỰ THUÊ BÙ OtpCodeSms] Đã thuê thêm {len(orders)} Gmail ({ver}/{svc}, đã bù {cap_txt}, {meta.get('total_vnd', 0):,}đ{bal_txt}): "
            + ", ".join(added_emails)
        )
        return added_emails

'''
    t = replace_once(
        t,
        '    def _thue_bu_icloudotp(self, need_count: int = 0) -> list[str]:\n',
        thue_ocs_method + '    def _thue_bu_icloudotp(self, need_count: int = 0) -> list[str]:\n',
        "runner.thue_bu_otpcodesms",
    )

    t = replace_once(
        t,
        '        for addr, o in read_icloudotp_accounts(self.cfg).items():\n',
        '        for addr, o in read_otpcodesms_accounts(self.cfg).items():\n'
        '            if addr in self.otpcodesms_accounts:\n'
        '                continue\n'
        '            self.otpcodesms_accounts[addr] = o\n'
        '            self.email_sources[addr] = "otpcodesms"\n'
        '            self.mailbox.email_sources[addr] = "otpcodesms"\n'
        '            if self.otpcodesms_mb is not None:\n'
        '                self.otpcodesms_mb.add_accounts([o])\n'
        '            with self._counter_lock:\n'
        '                self._refilled_emails.append((addr, "otpcodesms"))\n'
        '                self._gmail_rented_at[addr] = int(getattr(o, "created_at", 0) or time.time())\n'
        '            moi.append(addr)\n'
        '        for addr, o in read_icloudotp_accounts(self.cfg).items():\n',
        "runner.mail_thue_lan_khac",
    )

    # Fallback from ShopMailMMO -> otpcodesms when ShopMailMMO fatal/out-of-stock/empty
    t = replace_once(
        t,
        '                    if "icloudotp" in self._active_refill_providers():\n                        return self._thue_bu_icloudotp(need_count)\n',
        '                    if "otpcodesms" in self._active_refill_providers():\n                        return self._thue_bu_otpcodesms(need_count)\n'
        '                    if "icloudotp" in self._active_refill_providers():\n                        return self._thue_bu_icloudotp(need_count)\n',
        "runner.smm_fatal_fallback",
    )
    t = replace_once(
        t,
        '                        self.log(f"! [CANH KHO ShopMailMMO] Kho tạm hết hàng ({exc}) -> thử iCloudOTP dự phòng / canh lại sau 45s")\n'
        '                        if "icloudotp" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("icloudotp", 0.0):\n'
        '                            ic_res = self._thue_bu_icloudotp(need_count)\n'
        '                            if ic_res:\n'
        '                                return ic_res\n',
        '                        self.log(f"! [CANH KHO ShopMailMMO] Kho tạm hết hàng ({exc}) -> thử nguồn dự phòng / canh lại sau 45s")\n'
        '                        if "otpcodesms" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("otpcodesms", 0.0):\n'
        '                            ocs_res = self._thue_bu_otpcodesms(need_count)\n'
        '                            if ocs_res:\n'
        '                                return ocs_res\n'
        '                        if "icloudotp" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("icloudotp", 0.0):\n'
        '                            ic_res = self._thue_bu_icloudotp(need_count)\n'
        '                            if ic_res:\n'
        '                                return ic_res\n',
        "runner.smm_oos_fallback",
    )
    t = replace_once(
        t,
        '                if not orders:\n'
        '                    self._provider_next_try_at["shopmailmmo"] = time.time() + 45.0\n'
        '                    if "icloudotp" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("icloudotp", 0.0):\n',
        '                if not orders:\n'
        '                    self._provider_next_try_at["shopmailmmo"] = time.time() + 45.0\n'
        '                    if "otpcodesms" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("otpcodesms", 0.0):\n'
        '                        ocs_res = self._thue_bu_otpcodesms(need_count)\n'
        '                        if ocs_res:\n'
        '                            return ocs_res\n'
        '                    if "icloudotp" in self._active_refill_providers() and time.time() >= self._provider_next_try_at.get("icloudotp", 0.0):\n',
        "runner.smm_empty_fallback",
    )
    t = replace_once(
        t,
        '            if provider == "icloudotp":\n                return self._thue_bu_icloudotp(need_count)\n',
        '            if provider == "otpcodesms":\n                return self._thue_bu_otpcodesms(need_count)\n\n'
        '            if provider == "icloudotp":\n                return self._thue_bu_icloudotp(need_count)\n',
        "runner.provider_dispatch",
    )
    t = replace_once(
        t,
        '        n_ic = sum(1 for m in pool if self._email_otp_mode(m) == "icloudotp")\n',
        '        n_ocs = sum(1 for m in pool if self._email_otp_mode(m) == "otpcodesms")\n'
        '        n_ic = sum(1 for m in pool if self._email_otp_mode(m) == "icloudotp")\n',
        "runner.pool_count",
    )
    t = replace_once(
        t,
        '        if n_ic:\n            parts.append(f"{n_ic} iCloudOTP -> otp.aptm.io.vn")\n',
        '        if n_ocs:\n            parts.append(f"{n_ocs} OtpCodeSms -> {cfg.otpcodesms_api_base}")\n'
        '        if n_ic:\n            parts.append(f"{n_ic} iCloudOTP -> otp.aptm.io.vn")\n',
        "runner.pool_log",
    )
    t = replace_once(
        t,
        '\n            if "icloudotp" in self._active_refill_providers():\n                cap_ic =',
        '\n            if "otpcodesms" in self._active_refill_providers():\n'
        '                cap_ocs = str(int(cfg.otpcodesms_refill_max)) if int(cfg.otpcodesms_refill_max or 0) > 0 else "không giới hạn"\n'
        '                self.log(\n'
        '                    f"Tự thuê bù OtpCodeSms ({cfg.otpcodesms_api_base}): BẬT ({cfg.otpcodesms_version}/{cfg.otpcodesms_service}, "\n'
        '                    f"bù {max(1, int(cfg.otpcodesms_refill_qty or 3))} mail/lần, trần {cap_ocs} mail)"\n'
        '                )\n'
        '            if "icloudotp" in self._active_refill_providers():\n                cap_ic =',
        "runner.startup_log",
    )
    t = t.replace(
        '"shopmailmmo": "ShopMailMMO API",\n                "icloudotp": "iCloudOTP API",',
        '"shopmailmmo": "ShopMailMMO API",\n                "otpcodesms": "OtpCodeSms API",\n                "icloudotp": "iCloudOTP API",',
    )
    t = t.replace(
        '"shopmailmmo": "ShopMailMMO API",\n                    "icloudotp": "iCloudOTP API",',
        '"shopmailmmo": "ShopMailMMO API",\n                    "otpcodesms": "OtpCodeSms API",\n                    "icloudotp": "iCloudOTP API",',
    )
    p.write_text(t, encoding="utf-8")
    print("  patched runner.py")


def patch_chay_scripts(lane_dir: Path) -> None:
    for sh_name in ("chay-mxfree.sh", "chay-mxfree-m2.sh"):
        sh_p = lane_dir / sh_name
        if not sh_p.is_file():
            continue
        t = sh_p.read_text(encoding="utf-8")
        old = 'len(c.get("shopmailmmo_api_key") or "")>10'
        new = '(len(c.get("shopmailmmo_api_key") or "")>10 or len(c.get("otpcodesms_api_key") or "")>10)'
        if new not in t and old in t:
            sh_p.write_text(t.replace(old, new, 1), encoding="utf-8")
            print(f"  patched {sh_name}")


def patch_config_json(lane_dir: Path) -> None:
    cfg_p = lane_dir / "config.json"
    if not cfg_p.is_file():
        return
    rc = json.loads(cfg_p.read_text(encoding="utf-8"))
    rc["icloudotp_auto_refill"] = False
    if str(rc.get("gmail_otp_mode") or "").lower() == "icloudotp":
        rc["gmail_otp_mode"] = "auto"
    rc.setdefault("otpcodesms_gmail_file", "gmail_otpcodesms.txt")
    rc.setdefault("otpcodesms_api_key", "")
    rc.setdefault("otpcodesms_api_base", "https://otpcodesms.com")
    rc.setdefault("otpcodesms_version", "v3")
    rc.setdefault("otpcodesms_service", "facebook")
    rc.setdefault("otpcodesms_domain", "gmail.com")
    rc.setdefault("otpcodesms_auto_refill", False)
    rc.setdefault("otpcodesms_refill_qty", 3)
    rc.setdefault("otpcodesms_refill_max", 100)
    tmp = Path(str(cfg_p) + ".tmp")
    tmp.write_text(json.dumps(rc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_p)
    print(f"  updated {cfg_p} (icloudotp_auto_refill=False, otpcodesms defaults ready)")


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: patch_lane_otpcodesms.py <lane_dir> <otpcodesms_py>")
        sys.exit(2)
    lane_dir = Path(sys.argv[1])
    src_ocs = Path(sys.argv[2])
    print(f"=== Patching {lane_dir} ===")
    dst_ocs = lane_dir / "otpcodesms.py"
    raw = src_ocs.read_bytes().replace(b"\r\n", b"\n")
    dst_ocs.write_bytes(raw)
    patch_config_py(lane_dir / "config.py")
    patch_mailbox_py(lane_dir / "mailbox.py")
    patch_flows_py(lane_dir / "flows.py")
    patch_runner_py(lane_dir / "runner.py")
    patch_chay_scripts(lane_dir)
    patch_config_json(lane_dir)
    subprocess.check_call(
        [
            "python3",
            "-m",
            "py_compile",
            str(lane_dir / "otpcodesms.py"),
            str(lane_dir / "config.py"),
            str(lane_dir / "mailbox.py"),
            str(lane_dir / "flows.py"),
            str(lane_dir / "runner.py"),
        ]
    )
    print(f"=== {lane_dir} COMPILE_OK ===")


if __name__ == "__main__":
    main()

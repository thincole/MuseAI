#!/usr/bin/env python3
"""muse2_sync_accounts.py — Đồng bộ tài khoản Muse đã reg từ kho reg riêng (muse2)
vào /var/lib/shopapi/muse2/accounts.json + tai-nguyen.json cho cổng Video Noise riêng (:18672).

Không cần container Muse2API thứ 2 (tiết kiệm ~850MB RAM & 40% CPU) và cách ly 100% với luồng 1.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

REG_ACCOUNTS_FILE = Path(os.environ.get("MUSE2_REG_ACCOUNTS", "/opt/muse2-reg/lane-mxfree/muse_noise_accounts.json"))
STATE_DIR = Path(os.environ.get("MUSE2_STATE_DIR", "/var/lib/shopapi/muse2"))
ACCOUNTS_FILE = Path(os.environ.get("MUSE2_ACCOUNTS_FILE", str(STATE_DIR / "accounts.json")))
TAI_NGUYEN_FILE = Path(os.environ.get("MUSE2_TAI_NGUYEN_FILE", str(STATE_DIR / "tai-nguyen.json")))
LOCK_FILE = Path(os.environ.get("MUSE2_SYNC_LOCK", "/run/lock/shopapi-muse2-sync.lock"))
VNOISE_PORT = int(os.environ.get("MUSE2_VNOISE_PORT", "18672") or 18672)
VNOISE_UNIT = os.environ.get("MUSE2_VNOISE_UNIT", "shopapi-muse2-video-noise")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{path}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    for _ in range(3):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            time.sleep(0.25)
    return default


def _acc_id_for_label(label: str, existing_id: str = "") -> str:
    if existing_id and len(existing_id) >= 6:
        return existing_id
    return hashlib.sha1(label.lower().encode("utf-8")).hexdigest()[:12]


def sync_once() -> dict[str, int]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

        cur_raw = _load_json(ACCOUNTS_FILE, {"accounts": []})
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
                a["id"] = _acc_id_for_label(lbl)
            by_label[lbl] = a

        tn_raw = _load_json(TAI_NGUYEN_FILE, {"tk": {}})
        tn_tk = tn_raw.get("tk") if isinstance(tn_raw, dict) and isinstance(tn_raw.get("tk"), dict) else {}

        reg_list = _load_json(REG_ACCOUNTS_FILE, [])
        if not isinstance(reg_list, list):
            reg_list = []

        added = 0
        updated = 0
        now_ts = int(time.time())

        for item in reg_list:
            if not isinstance(item, dict):
                continue
            lbl = str(item.get("label") or "").strip().lower()
            if not lbl:
                continue
            ck_raw = item.get("cookies") if isinstance(item.get("cookies"), dict) else {}
            ck = {str(k): str(v) for k, v in ck_raw.items() if k and v}
            if not ck.get("hatch_sess"):
                continue
            exp_raw = item.get("cookies_exp") or item.get("expires") or {}
            exp = {str(k): int(v) for k, v in exp_raw.items() if isinstance(v, (int, float)) and v > 0} if isinstance(exp_raw, dict) else {}

            old = by_label.get(lbl)
            if old is None:
                aid = _acc_id_for_label(lbl, str(item.get("id") or ""))
                by_label[lbl] = {
                    "id": aid,
                    "label": lbl,
                    "cookies": ck,
                    "cookies_exp": exp,
                    "enabled": True,
                    "created_at": int(item.get("created_at") or now_ts),
                    "synced_at": now_ts,
                    "note": str(item.get("note") or "reg-muse2"),
                }
                added += 1
            else:
                old_ck = old.get("cookies") if isinstance(old.get("cookies"), dict) else {}
                need_upd = False
                if ck.get("hatch_vml") and not old_ck.get("hatch_vml"):
                    need_upd = True
                elif ck.get("hatch_sess") != old_ck.get("hatch_sess") and int(item.get("created_at") or 0) > int(old.get("created_at") or 0):
                    need_upd = True
                if need_upd:
                    merged_ck = dict(old_ck)
                    merged_ck.update(ck)
                    old["cookies"] = merged_ck
                    if exp:
                        old_exp = dict(old.get("cookies_exp") or {})
                        old_exp.update(exp)
                        old["cookies_exp"] = old_exp
                    old["synced_at"] = now_ts
                    updated += 1

        # Bảo đảm mọi tài khoản hợp lệ đều có mặt trong tai-nguyen.json với vai='video' và vai_tu=0
        tn_changed = False
        for lbl, acc in by_label.items():
            aid = str(acc.get("id") or _acc_id_for_label(lbl))
            acc["id"] = aid
            ck = acc.get("cookies") if isinstance(acc.get("cookies"), dict) else {}
            if not ck.get("hatch_sess"):
                continue
            if aid not in tn_tk or not isinstance(tn_tk[aid], dict):
                tn_tk[aid] = {
                    "id": aid,
                    "email": lbl,
                    "vai": "video",
                    "vai_tu": 0,
                    "loai": "rieng",
                    "dat": {"enabled": True, "ok": True, "locked": False},
                }
                tn_changed = True
            else:
                rec = tn_tk[aid]
                if rec.get("vai") != "video":
                    rec["vai"] = "video"
                    rec["vai_tu"] = 0
                    tn_changed = True

        if added > 0 or updated > 0 or not ACCOUNTS_FILE.is_file():
            _atomic_write_json(ACCOUNTS_FILE, {"accounts": list(by_label.values())})
        if tn_changed or added > 0 or not TAI_NGUYEN_FILE.is_file():
            _atomic_write_json(TAI_NGUYEN_FILE, {"tk": tn_tk, "updated_at": now_ts})

    # Nếu vừa nạp thêm TK mới và cổng video-noise riêng đang kẹt dan_can (dang=0), restart để mở khóa ngay
    if added > 0 or updated > 0:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{VNOISE_PORT}/healthz", timeout=3.0) as r:
                vh = json.loads(r.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(vh, dict) and vh.get("dan_can") and int(vh.get("dang") or 0) == 0:
                    subprocess.run(["systemctl", "restart", VNOISE_UNIT], timeout=15)
        except Exception:
            pass

    return {"added": added, "updated": updated, "total": len(by_label)}


if __name__ == "__main__":
    res = sync_once()
    print(json.dumps(res, ensure_ascii=False))

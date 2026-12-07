#!/usr/bin/env python3
"""Read-only health & throughput snapshot for XEON-CT2A and XEON-APTM (plus DB benchmarks)."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

try:
    from config import CFG
    API_KEY = getattr(CFG, "api_key", "") or ""
except Exception:
    API_KEY = ""

DB_URL = "https://db.aptm.io.vn"
DB_KEY = "shopee_secret_2026"
LOG_PATH = os.path.join(ROOT_DIR, "data", "monitor_machines.log")

LAN_MACHINES = [
    ("XEON-CT2A", "127.0.0.1", r"D:\PH"),
    ("XEON-APTM", "192.168.1.150", ""),
]


class _FILE_BASIC_INFO(ctypes.Structure):
    _fields_ = [
        ("CreationTime", ctypes.c_int64),
        ("LastAccessTime", ctypes.c_int64),
        ("LastWriteTime", ctypes.c_int64),
        ("ChangeTime", ctypes.c_int64),
        ("FileAttributes", wt.DWORD),
    ]


def _ft_to_ts(ft: int) -> float:
    return (ft - 116444736000000000) / 1e7 if ft else 0.0


def _scan_dir_metrics(folder: str, window_min: int = 30) -> dict:
    if not os.path.isdir(folder):
        return {"exists": False}
    now = time.time()
    cut_30 = now - window_min * 60
    cut_10 = now - 600
    cut_5 = now - 300
    c30 = c10 = c5 = 0
    latest_mtime = 0.0
    latest_name = ""
    parts_recent = 0
    stalls: list[tuple[float, str]] = []
    k32 = ctypes.windll.kernel32 if sys.platform == "win32" else None

    # Quét cả thư mục ngày DD-MM-YYYY (hôm nay + hôm qua) lẫn thư mục chính (cho máy chưa update / file cũ)
    scan_dirs: list[str] = []
    today_dt = datetime.now()
    for off in (0, 1):
        sub = os.path.join(folder, (today_dt - timedelta(days=off)).strftime("%d-%m-%Y"))
        if os.path.isdir(sub):
            scan_dirs.append(sub)
    scan_dirs.append(folder)

    for sdir in scan_dirs:
        try:
            for e in os.scandir(sdir):
                name = e.name
                if name.endswith(".part"):
                    try:
                        if now - e.stat().st_mtime < 600:
                            parts_recent += 1
                    except OSError:
                        pass
                    continue
                if not name.endswith(".mp4"):
                    continue
                try:
                    st = e.stat()
                except OSError:
                    continue
                mt = st.st_mtime
                if mt < cut_30:
                    continue
                c30 += 1
                if mt >= cut_10:
                    c10 += 1
                if mt >= cut_5:
                    c5 += 1
                if mt > latest_mtime:
                    latest_mtime = mt
                    latest_name = f"{os.path.basename(sdir)}/{name}" if sdir != folder else name
                if k32 is not None:
                    h = k32.CreateFileW(e.path, 0x80, 7, None, 3, 0x02000000, None)
                    if h not in (-1, 0xFFFFFFFFFFFFFFFF):
                        try:
                            info = _FILE_BASIC_INFO()
                            if k32.GetFileInformationByHandleEx(h, 0, ctypes.byref(info), ctypes.sizeof(info)):
                                d = _ft_to_ts(info.ChangeTime) - _ft_to_ts(info.LastWriteTime)
                                if d >= 3.0:
                                    stalls.append((d, name))
                        finally:
                            k32.CloseHandle(h)
        except OSError:
            continue
    stalls.sort(reverse=True)
    return {
        "exists": True,
        "c5": c5,
        "c10": c10,
        "c30": c30,
        "vpm5": round(c5 / 5.0, 1),
        "vpm10": round(c10 / 10.0, 1),
        "vpm30": round(c30 / float(window_min), 1),
        "last_ago_s": int(now - latest_mtime) if latest_mtime else -1,
        "latest": latest_name,
        "recent_parts": parts_recent,
        "rename_stalls_3s": len(stalls),
        "max_rename_stall_s": round(stalls[0][0], 1) if stalls else 0.0,
    }


def _http_json(url: str, headers: dict, timeout: float = 8.0) -> tuple[dict | None, str]:
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")), ""
    except Exception as exc:
        return None, str(exc)


def main() -> int:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"=== MuseAI Machine Monitor @ {now_str} ===")

    db_data, db_err = _http_json(
        f"{DB_URL}/api/machine-speeds",
        {"X-API-Key": DB_KEY, "User-Agent": "MuseAI-Monitor/1.0"},
        timeout=12.0,
    )
    db_map: dict[str, dict] = {}
    if db_data and db_data.get("rows"):
        print("\n[DB /api/machine-speeds]")
        for r in db_data["rows"]:
            cid = str(r.get("claimed_by") or "")
            db_map[cid] = r
            c3, c5, c10, c60 = (int(r.get(k) or 0) for k in ("c3", "c5", "c10", "c60"))
            print(
                f"  {cid:16s} 3m={c3/3:5.1f}/p  5m={c5/5:5.1f}/p  "
                f"10m={c10/10:5.1f}/p  60m={c60/60:5.1f}/p ({c60:4d})  last={r.get('sec_ago')}s"
            )
    else:
        print(f"\n[DB /api/machine-speeds ERR] {db_err}")

    m_hdrs = {"Authorization": f"Bearer {API_KEY}", "X-API-Key": API_KEY}
    summary_parts = [now_str]

    for name, ip, folder in LAN_MACHINES:
        print(f"\n--- {name} ({ip}) | {folder or 'remote-local-disk'} ---")
        if folder:
            disk = _scan_dir_metrics(folder, window_min=30)
            print(
                f"  Disk({folder}): 5m={disk.get('vpm5', 0)}/p  10m={disk.get('vpm10', 0)}/p  "
                f"30m={disk.get('vpm30', 0)}/p ({disk.get('c30', 0)} files)  "
                f"last={disk.get('last_ago_s')}s ({disk.get('latest', '')})  "
                f"rename_stalls>=3s={disk.get('rename_stalls_3s', 0)} (max={disk.get('max_rename_stall_s', 0)}s)  "
                f"active_parts={disk.get('recent_parts', 0)}"
            )
        else:
            disk = {}

        ver, verr = _http_json(f"http://{ip}:18610/api/version", m_hdrs, timeout=6.0)
        if not ver:
            print(f"  API(:18610): unreachable ({verr})")
            db_row = db_map.get(name, {})
            summary_parts.append(
                f"{name}:db3m={int(db_row.get('c3') or 0)/3:.1f}/p,disk5m={disk.get('vpm5',0)}/p,stalls={disk.get('rename_stalls_3s',0)},api=down"
            )
            continue

        cap, _ = _http_json(f"http://{ip}:18610/api/shopee/capacity?mode=manual&requested=120", m_hdrs, timeout=6.0)
        fst, _ = _http_json(f"http://{ip}:18610/api/shopee/fail-stats?window_minutes=30", m_hdrs, timeout=6.0)
        svj, _ = _http_json(f"http://{ip}:18610/api/shopee/save-jobs-status?ids=", m_hdrs, timeout=4.0)
        stg, _ = _http_json(f"http://{ip}:18610/api/shopee/settings", m_hdrs, timeout=4.0)

        print(f"  API(:18610): v{ver.get('version', '?')}  save_running={(svj or {}).get('running_count', '?')}")
        if cap:
            print(
                f"  Capacity: workers={cap.get('busy_total')}/{cap.get('recommended_workers')}  "
                f"goodput={cap.get('goodput_vpm')}/p  avg_dur={cap.get('avg_duration_s')}s  "
                f"CPU={cap.get('cpu_pct')}%  RAM={cap.get('ram_used_pct')}%  "
                f"Chrome={cap.get('chrome_shards_running')}/{cap.get('chrome_shards_max')} "
                f"(tabs={cap.get('active_sessions')}, in_use={cap.get('sessions_in_use')})  "
                f"FFmpeg={cap.get('ffmpeg_active')}/{cap.get('ffmpeg_limit')}  "
                f"TK_usable={cap.get('accounts_usable')}/{cap.get('accounts_total')} (cd={cap.get('accounts_cooldown')})"
            )
        if stg:
            print(
                f"  Settings: threads={stg.get('threads')}  ffmpeg={stg.get('ffmpeg_concurrency')}  "
                f"dispatch={stg.get('account_dispatch_mode')}  skip_check={stg.get('skip_check_clips')}  "
                f"db={stg.get('sv_server_url')}"
            )
        if fst:
            ok_n, fail_n = int(fst.get("ok") or 0), int(fst.get("fail") or 0)
            sr = round(float(fst.get("success_rate") or 0) * 100, 1)
            reasons = fst.get("fail_reasons") or {}
            top_r = ", ".join(f"{k}={v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:5])
            print(f"  FailStats(30m): ok={ok_n} fail={fail_n} rate={sr}%  top=[{top_r}]")

        db_row = db_map.get(name, {})
        summary_parts.append(
            f"{name}:db3m={int(db_row.get('c3') or 0)/3:.1f}/p,disk5m={disk.get('vpm5',0)}/p,"
            f"stalls={disk.get('rename_stalls_3s',0)}(max={disk.get('max_rename_stall_s',0)}s),"
            f"ok30m={(fst or {}).get('ok','?')},fail30m={(fst or {}).get('fail','?')}"
        )

    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(" | ".join(summary_parts) + "\n")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

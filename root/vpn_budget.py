"""Bo dieu phoi han muc ProtonVPN dung chung tren cung 1 may Windows (MuseAI + Reg MuseAcc).

Muc tieu:
- 3 may tinh dung chung 2 tai khoan ProtonVPN (2 x 10 = 20 ket noi toan he thong)
- Moi may tinh CO DINH tran toi da 6 VPN dong thoi (tong 3 may = 18/20, du 2 slot du phong UDP)
  va toi da 3 VPN / moi tai khoan ProtonVPN / may (tong 3 may = 9/10 moi tai khoan).
- Ca 2 tool (`MuseAI` chay openvpn.exe va `E:\\00- Reg MuseAcc` chay wireproxy.exe / openvpn.exe)
  cung doc/ghi 1 file trang thai chung (`C:\\ProgramData\\MuseAI\\machine_vpn_slots.json`)
  ket hop quet tien trinh song tren Windows de:
  1) Khong bao gio vuot qua 6 VPN/may du chay 1 tool hay ca 2 tool song song.
  2) Khi MuseAI bat N tunnel (vd 2), Reg MuseAcc tu dong ha tran xuong con 6 - N (vd 4)
     va uu tien dung tai khoan ProtonVPN con trong (acc2) de giu <= 3/acc/may.
  3) Khi MuseAI tat/giam VPN, Reg MuseAcc tu dong mo rong tro lai toi 6 VPN.
  4) Neu 1 tien trinh bi crash/kill dot ngot, PID chet tu dong bi don ngay lap tuc.
"""
from __future__ import annotations

import contextlib
import csv
import ctypes
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import Any

try:
    import msvcrt  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


def _read_env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        raw = str(os.environ.get(name, "")).strip()
        if raw:
            return max(lo, min(hi, int(raw)))
    except Exception:
        pass
    return default


MACHINE_MAX_VPNS: int = _read_env_int("MUSE_MACHINE_MAX_VPNS", 6, 1, 20)
MACHINE_MAX_PER_ACCOUNT: int = _read_env_int("MUSE_MACHINE_MAX_PER_ACCOUNT", 3, 1, 10)
RESERVATION_TTL_SEC: float = 45.0
PROCESS_SCAN_CACHE_SEC: float = 1.2

_VPN_EXE_NAMES = ("openvpn.exe", "wireproxy.exe")
_TOOL_LABELS = {
    "museai": "MuseAI",
    "reg_muse": "Reg MuseAcc",
    "external": "VPN ngoài",
}

_LOCAL_LOCK = threading.Lock()
_ACL_INITIALIZED_DIRS: set[str] = set()
_PROC_CACHE_TS: float = 0.0
_PROC_CACHE_DATA: list[dict[str, Any]] = []


def get_state_file_path() -> str:
    override = str(os.environ.get("MUSE_VPN_STATE_FILE", "")).strip()
    if override:
        return os.path.abspath(override)
    base = (
        os.environ.get("PROGRAMDATA")
        or os.environ.get("ALLUSERSPROFILE")
        or os.environ.get("LOCALAPPDATA")
        or tempfile.gettempdir()
    )
    return os.path.join(base, "MuseAI", "machine_vpn_slots.json")


def _ensure_shared_dir(path: str) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    if not folder:
        return
    os.makedirs(folder, exist_ok=True)
    if os.name == "nt" and folder not in _ACL_INITIALIZED_DIRS:
        _ACL_INITIALIZED_DIRS.add(folder)
        # Cap quyen Users Modify de ca MuseAI (Admin) lan Reg MuseAcc (non-Admin) deu doc/ghi duoc
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.run(
                ["icacls", folder, "/grant", "*S-1-5-32-545:(OI)(CI)M", "/Q"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                creationflags=flags,
            )
        except Exception:
            pass


def make_owner_id(tool: str, tag: str = "") -> str:
    clean_tool = re.sub(r"[^a-z0-9_-]+", "_", (tool or "app").strip().lower()) or "app"
    pid = os.getpid()
    if tag:
        clean_tag = re.sub(r"[^a-z0-9_-]+", "_", str(tag).strip().lower())[:24]
        return f"{clean_tool}:{pid}:{clean_tag}"
    return f"{clean_tool}:{pid}"


def norm_account_group(raw: str | None) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return "acc1"
    m = re.match(r"^(?:wg|acc|auth)(\d+)(?:[-_.]|$)", s)
    if m and m.group(1):
        return f"acc{m.group(1)}"
    if re.match(r"^acc\d+$", s):
        return s
    return "acc1"


def is_pid_alive(pid: int) -> bool:
    """Kiem tra nhanh PID con song khong (ho tro ca tien trinh Admin khi goi tu non-Admin)."""
    try:
        p = int(pid)
    except Exception:
        return False
    if p <= 0:
        return False
    if p == os.getpid():
        return True
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, p)
            if not handle:
                err = ctypes.get_last_error()
                return err == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(p, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def scan_live_vpn_processes(force: bool = False) -> list[dict[str, Any]]:
    """Quet tat ca tien trinh openvpn.exe va wireproxy.exe dang chay tren may."""
    if str(os.environ.get("MUSE_VPN_BUDGET_DISABLE_PROCSCAN", "")).strip() == "1":
        return []
    global _PROC_CACHE_TS, _PROC_CACHE_DATA
    now_m = time.monotonic()
    with _LOCAL_LOCK:
        if not force and (now_m - _PROC_CACHE_TS) < PROCESS_SCAN_CACHE_SEC:
            return [dict(x) for x in _PROC_CACHE_DATA]

    found: list[dict[str, Any]] = []
    seen_pids: set[int] = set()

    # Cach 1: psutil (nhanh, co san cmdline)
    psutil_ok = False
    try:
        import psutil  # type: ignore[import-not-found]

        psutil_ok = True
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = str(proc.info.get("name") or "").strip().lower()
                if name not in _VPN_EXE_NAMES:
                    continue
                pid = int(proc.info.get("pid") or 0)
                if pid <= 0 or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                cmdline = ""
                try:
                    cmdline = " ".join(proc.cmdline() or [])
                except Exception:
                    cmdline = ""
                found.append({"pid": pid, "exe": name, "cmdline": cmdline})
            except Exception:
                continue
    except Exception:
        psutil_ok = False

    # Cach 2: fallback tasklist tren Windows neu may khong cai psutil
    if not psutil_ok and os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        for exe_name in _VPN_EXE_NAMES:
            try:
                r = subprocess.run(
                    ["tasklist", "/FO", "CSV", "/NH", "/FI", f"IMAGENAME eq {exe_name}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=4,
                    creationflags=flags,
                )
                for row in csv.reader(io.StringIO(r.stdout or "")):
                    if len(row) < 2:
                        continue
                    if row[0].strip().lower() != exe_name:
                        continue
                    try:
                        pid = int(row[1].strip())
                    except ValueError:
                        continue
                    if pid > 0 and pid not in seen_pids:
                        seen_pids.add(pid)
                        found.append({"pid": pid, "exe": exe_name, "cmdline": ""})
            except Exception:
                continue

    with _LOCAL_LOCK:
        _PROC_CACHE_TS = time.monotonic()
        _PROC_CACHE_DATA = [dict(x) for x in found]
    return found


def _infer_unregistered_proc(proc: dict[str, Any]) -> tuple[str, str, str]:
    """Suy doan (tool, account_group, proto) cho tien trinh VPN chua dang ky trong state file."""
    exe = str(proc.get("exe") or "").lower()
    cmd = str(proc.get("cmdline") or "").lower()
    if exe == "wireproxy.exe":
        if "muse_wg_ma_" in cmd or "museai" in cmd:
            tool = "museai"
        else:
            tool = "reg_muse"
        proto = "wireguard"
    else:
        proto = "openvpn"
        if "muse_ovpn_" in cmd or "reg museacc" in cmd:
            tool = "reg_muse"
        elif "museai" in cmd or "\\vpn\\run" in cmd or "/vpn/run" in cmd or not cmd:
            tool = "museai"
        else:
            tool = "external"

    if any(tok in cmd for tok in ("auth2.txt", "wg2-", "acc2-", "acc2_")):
        ag = "acc2"
    elif any(tok in cmd for tok in ("auth3.txt", "wg3-", "acc3-", "acc3_")):
        ag = "acc3"
    else:
        ag = "acc1"
    return tool, ag, proto


@contextlib.contextmanager
def _file_lock(state_path: str, timeout: float = 2.5):
    """Khoa lien tien trinh tren file .lock ben canh machine_vpn_slots.json."""
    _ensure_shared_dir(state_path)
    lock_path = state_path + ".lock"
    fh = None
    locked = False
    try:
        fh = open(lock_path, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        deadline = time.monotonic() + max(0.2, float(timeout))
        while True:
            try:
                fh.seek(0)
                if os.name == "nt" and msvcrt is not None:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                elif fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                else:
                    break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
        yield locked
    except Exception:
        yield False
    finally:
        if fh is not None:
            if locked:
                try:
                    fh.seek(0)
                    if os.name == "nt" and msvcrt is not None:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            try:
                fh.close()
            except Exception:
                pass


def _read_state_unlocked(state_path: str) -> dict[str, Any]:
    if not os.path.isfile(state_path):
        return {"version": 1, "owners": {}}
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("owners"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "owners": {}}


def _write_state_unlocked(state_path: str, state: dict[str, Any]) -> bool:
    _ensure_shared_dir(state_path)
    state["version"] = 1
    state["updated_at"] = round(time.time(), 3)
    state["max_vpns"] = MACHINE_MAX_VPNS
    state["max_per_account"] = MACHINE_MAX_PER_ACCOUNT
    tmp_path = f"{state_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
            fh.flush()
        for attempt in range(4):
            try:
                os.replace(tmp_path, state_path)
                return True
            except PermissionError:
                if attempt >= 3:
                    raise
                time.sleep(0.03 * (attempt + 1))
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
    return False


def _prune_state_in_place(state: dict[str, Any], now: float) -> bool:
    """Don sach owner/tunnel/reservation da chet hoac het han. Tra ve True neu co thay doi."""
    owners = state.get("owners")
    if not isinstance(owners, dict):
        state["owners"] = {}
        return True
    dirty = False
    for oid in list(owners.keys()):
        rec = owners.get(oid)
        if not isinstance(rec, dict):
            owners.pop(oid, None)
            dirty = True
            continue
        owner_pid = int(rec.get("owner_pid") or 0)
        owner_alive = is_pid_alive(owner_pid) if owner_pid > 0 else False

        raw_tunnels = rec.get("tunnels")
        alive_tunnels: list[dict[str, Any]] = []
        if isinstance(raw_tunnels, list):
            for t in raw_tunnels:
                if not isinstance(t, dict):
                    dirty = True
                    continue
                tpid = int(t.get("pid") or 0)
                if tpid > 0:
                    if is_pid_alive(tpid):
                        alive_tunnels.append(t)
                    else:
                        dirty = True
                elif owner_alive:
                    # Tunnel dang service (vd WireGuard service) gan voi owner_pid
                    alive_tunnels.append(t)
                else:
                    dirty = True
        if len(alive_tunnels) != len(raw_tunnels or []):
            rec["tunnels"] = alive_tunnels
            dirty = True

        resv = rec.get("reservation")
        if isinstance(resv, dict):
            exp = float(resv.get("expires_at") or 0.0)
            cnt = int(resv.get("count") or 0)
            if not owner_alive or cnt <= 0 or exp <= now:
                rec["reservation"] = None
                dirty = True
        elif resv is not None:
            rec["reservation"] = None
            dirty = True

        # Bo owner neu da chet va khong con tunnel song nao
        if not owner_alive and not alive_tunnels:
            owners.pop(oid, None)
            dirty = True
        elif not alive_tunnels and not rec.get("reservation"):
            # Owner con song nhung dang giu 0 tunnel va 0 reservation -> giu cho toi khi > 120s
            upd = float(rec.get("updated_at") or 0.0)
            if (now - upd) > 120.0:
                owners.pop(oid, None)
                dirty = True
    return dirty


def sync_tunnels(
    owner_id: str,
    tool: str,
    tunnels: list[dict[str, Any]],
    *,
    clear_reserve: bool = False,
    owner_pid: int | None = None,
) -> bool:
    """Cap nhat danh sach tunnel dang song cua tool nay vao file trang thai chung."""
    state_path = get_state_file_path()
    now = time.time()
    opid = int(owner_pid or os.getpid())
    norm_tunnels: list[dict[str, Any]] = []
    seen_keys: set[tuple[int, str]] = set()
    for t in tunnels or []:
        if not isinstance(t, dict):
            continue
        tpid = int(t.get("pid") or 0)
        name = str(t.get("name") or "").strip()[:120]
        ag = norm_account_group(t.get("account_group"))
        proto = str(t.get("proto") or "openvpn").strip().lower()[:24]
        key = (tpid, name.lower())
        if tpid > 0 and key in seen_keys:
            continue
        seen_keys.add(key)
        norm_tunnels.append({
            "pid": tpid,
            "name": name,
            "account_group": ag,
            "proto": proto,
        })

    with _file_lock(state_path):
        state = _read_state_unlocked(state_path)
        _prune_state_in_place(state, now)
        owners = state.setdefault("owners", {})
        prev = owners.get(owner_id) if isinstance(owners.get(owner_id), dict) else {}
        resv = None if clear_reserve else prev.get("reservation")
        if not norm_tunnels and not resv:
            owners.pop(owner_id, None)
        else:
            owners[owner_id] = {
                "tool": str(tool or "app").strip().lower(),
                "owner_pid": opid,
                "updated_at": round(now, 3),
                "tunnels": norm_tunnels,
                "reservation": resv,
            }
        return _write_state_unlocked(state_path, state)


def set_reservation(
    owner_id: str,
    tool: str,
    count: int,
    *,
    accounts: dict[str, int] | None = None,
    ttl_sec: float = RESERVATION_TTL_SEC,
    owner_pid: int | None = None,
) -> bool:
    """Dat cho truoc N slot VPN de tool khac (vd Reg MuseAcc) tu dong nhuong bot tunnel."""
    state_path = get_state_file_path()
    now = time.time()
    opid = int(owner_pid or os.getpid())
    cnt = max(0, min(MACHINE_MAX_VPNS, int(count or 0)))
    norm_accts: dict[str, int] = {}
    for k, v in (accounts or {}).items():
        iv = max(0, int(v or 0))
        if iv > 0:
            ag = norm_account_group(k)
            norm_accts[ag] = norm_accts.get(ag, 0) + iv

    with _file_lock(state_path):
        state = _read_state_unlocked(state_path)
        _prune_state_in_place(state, now)
        owners = state.setdefault("owners", {})
        prev = owners.get(owner_id) if isinstance(owners.get(owner_id), dict) else {}
        prev_tunnels = prev.get("tunnels") if isinstance(prev.get("tunnels"), list) else []
        if cnt <= 0:
            if not prev_tunnels:
                owners.pop(owner_id, None)
            else:
                prev["reservation"] = None
                prev["updated_at"] = round(now, 3)
        else:
            owners[owner_id] = {
                "tool": str(tool or "app").strip().lower(),
                "owner_pid": opid,
                "updated_at": round(now, 3),
                "tunnels": prev_tunnels,
                "reservation": {
                    "count": cnt,
                    "accounts": norm_accts,
                    "expires_at": round(now + max(5.0, float(ttl_sec)), 3),
                },
            }
        return _write_state_unlocked(state_path, state)


def clear_reservation(owner_id: str) -> bool:
    return set_reservation(owner_id, "", 0)


def clear_owner(owner_id: str) -> bool:
    """Xoa toan bo slot + reservation cua owner nay (khi tat VPN hoac thoat app)."""
    state_path = get_state_file_path()
    now = time.time()
    with _file_lock(state_path):
        state = _read_state_unlocked(state_path)
        _prune_state_in_place(state, now)
        owners = state.get("owners")
        if isinstance(owners, dict) and owner_id in owners:
            owners.pop(owner_id, None)
            return _write_state_unlocked(state_path, state)
    return True


def get_snapshot(
    self_owner_id: str = "",
    *,
    own_pids: set[int] | None = None,
    include_reservations: bool = True,
    force_proc_scan: bool = False,
) -> dict[str, Any]:
    """Doc buc tranh toan canh VPN dang chay tren may (ket hop file trang thai + quet tien trinh song)."""
    state_path = get_state_file_path()
    now = time.time()
    with _file_lock(state_path):
        state = _read_state_unlocked(state_path)
        dirty = _prune_state_in_place(state, now)
        if dirty:
            _write_state_unlocked(state_path, state)
        owners_copy = json.loads(json.dumps(state.get("owners") or {}))

    live_procs = scan_live_vpn_processes(force=force_proc_scan)
    own_pid_set: set[int] = {int(p) for p in (own_pids or ()) if int(p or 0) > 0}

    own_live = 0
    own_by_account: dict[str, int] = {}
    other_live = 0
    other_live_by_account: dict[str, int] = {}
    other_reserved = 0
    other_reserved_by_account: dict[str, int] = {}
    by_tool: dict[str, int] = {}
    other_by_tool: dict[str, int] = {}
    other_tunnel_names: set[str] = set()
    registered_pids: set[int] = set()

    for oid, rec in owners_copy.items():
        if not isinstance(rec, dict):
            continue
        tool = str(rec.get("tool") or "external").strip().lower()
        tunnels = rec.get("tunnels") if isinstance(rec.get("tunnels"), list) else []
        t_live_cnt = 0
        t_live_acct: dict[str, int] = {}
        t_names: set[str] = set()
        for t in tunnels:
            if not isinstance(t, dict):
                continue
            tpid = int(t.get("pid") or 0)
            if tpid > 0:
                registered_pids.add(tpid)
            ag = norm_account_group(t.get("account_group"))
            tname = str(t.get("name") or "").strip().lower()
            if tname:
                t_names.add(tname)
            t_live_cnt += 1
            t_live_acct[ag] = t_live_acct.get(ag, 0) + 1

        by_tool[tool] = by_tool.get(tool, 0) + t_live_cnt
        if self_owner_id and oid == self_owner_id:
            own_live += t_live_cnt
            for ag, c in t_live_acct.items():
                own_by_account[ag] = own_by_account.get(ag, 0) + c
        else:
            other_live += t_live_cnt
            other_tunnel_names.update(t_names)
            if t_live_cnt > 0:
                other_by_tool[tool] = other_by_tool.get(tool, 0) + t_live_cnt
            for ag, c in t_live_acct.items():
                other_live_by_account[ag] = other_live_by_account.get(ag, 0) + c
            if include_reservations and isinstance(rec.get("reservation"), dict):
                resv = rec["reservation"]
                if float(resv.get("expires_at") or 0.0) > now:
                    rcnt = max(0, int(resv.get("count") or 0))
                    delta = max(0, rcnt - t_live_cnt)
                    other_reserved += delta
                    if delta > 0:
                        other_by_tool[tool] = max(other_by_tool.get(tool, 0), rcnt)
                    raccts = resv.get("accounts") if isinstance(resv.get("accounts"), dict) else {}
                    for rag, rac in raccts.items():
                        ag = norm_account_group(rag)
                        ad = max(0, int(rac or 0) - t_live_acct.get(ag, 0))
                        if ad > 0:
                            other_reserved_by_account[ag] = other_reserved_by_account.get(ag, 0) + ad

    # Bo sung cac tien trinh openvpn.exe / wireproxy.exe dang chay that nhung chua dang ky trong JSON
    # (vd ban MuseAI/Reg cu dang chay truoc khi khoi dong lai, hoac OpenVPN GUI ben ngoai)
    for proc in live_procs:
        pid = int(proc.get("pid") or 0)
        if pid <= 0 or pid in registered_pids:
            continue
        if pid in own_pid_set:
            own_live += 1
            own_by_account["acc1"] = own_by_account.get("acc1", 0) + 1
            continue
        tool, ag, _proto = _infer_unregistered_proc(proc)
        by_tool[tool] = by_tool.get(tool, 0) + 1
        other_live += 1
        other_by_tool[tool] = other_by_tool.get(tool, 0) + 1
        other_live_by_account[ag] = other_live_by_account.get(ag, 0) + 1

    other_effective = other_live + other_reserved
    other_by_account: dict[str, int] = dict(other_live_by_account)
    for ag, c in other_reserved_by_account.items():
        other_by_account[ag] = other_by_account.get(ag, 0) + c

    total_live = own_live + other_live
    free_for_self = max(0, MACHINE_MAX_VPNS - other_live)
    free_for_self_respecting_reserve = max(0, MACHINE_MAX_VPNS - other_effective)

    other_parts = [
        f"{_TOOL_LABELS.get(k, k)}: {v}"
        for k, v in sorted(other_by_tool.items())
        if v > 0
    ]

    return {
        "max_vpns": MACHINE_MAX_VPNS,
        "max_per_account": MACHINE_MAX_PER_ACCOUNT,
        "own_live": own_live,
        "own_by_account": own_by_account,
        "other_live": other_live,
        "other_reserved": other_reserved,
        "other_effective": other_effective,
        "other_live_by_account": other_live_by_account,
        "other_by_account": other_by_account,
        "total_live": total_live,
        "free_machine_slots": max(0, MACHINE_MAX_VPNS - total_live),
        "free_for_self": free_for_self,
        "free_for_self_respecting_reserve": free_for_self_respecting_reserve,
        "by_tool": by_tool,
        "other_by_tool": other_by_tool,
        "other_tunnel_names": sorted(other_tunnel_names),
        "other_tools_summary": ", ".join(other_parts),
    }


def wait_for_budget(
    owner_id: str,
    tool: str,
    wanted_count: int,
    *,
    accounts: dict[str, int] | None = None,
    own_pids: set[int] | None = None,
    timeout: float = 12.0,
    ttl_sec: float = RESERVATION_TTL_SEC,
    stop_event: threading.Event | None = None,
) -> tuple[int, dict[str, Any]]:
    """Dat cho cho `wanted_count` tunnel va cho ngan de tool khac (vd Reg MuseAcc) tu nhuong slot.

    Tra ve (allowed_count, snapshot) voi allowed_count <= min(wanted_count, MACHINE_MAX_VPNS - other_live).
    """
    want = max(1, min(MACHINE_MAX_VPNS, int(wanted_count or 1)))
    set_reservation(owner_id, tool, want, accounts=accounts, ttl_sec=max(ttl_sec, timeout + 25.0))
    deadline = time.monotonic() + max(0.0, float(timeout))
    snap = get_snapshot(self_owner_id=owner_id, own_pids=own_pids, include_reservations=False, force_proc_scan=True)
    while snap["free_for_self"] < want and time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            break
        time.sleep(0.45)
        snap = get_snapshot(self_owner_id=owner_id, own_pids=own_pids, include_reservations=False, force_proc_scan=True)
    allowed = min(want, snap["free_for_self"])
    return allowed, snap

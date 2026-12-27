"""vps_video_sync.py — Đồng bộ tải video thành phẩm 12s từ VPS (muse.aptm.io.vn) về máy tính Windows.

An toàn dữ liệu tuyệt đối:
  1. Tải đa luồng (mặc định 6 luồng) vào tệp tạm `.vps_dl_part` và tính đồng thời dung lượng + SHA-256.
  2. Kiểm tra khớp 100% `size == remote.size`, `sha256 == remote.sha256` và header MP4 `ftyp`.
  3. Đổi tên nguyên tử (atomic replace) sang tệp `.mp4` đích theo đúng thư mục ngày (`<out_dir>/<DD-MM-YYYY>/<item_id>.mp4`).
  4. Chỉ khi đã xác minh khớp 100% trên đĩa Windows (và `delete_after_verify=True`), mới gửi yêu cầu
     `POST /api/render/ack-delete` kèm `{path, size, sha256}` để VPS đối chiếu lần 2 rồi xoá giải phóng ổ đĩa.

Dùng được cả 2 cách:
  - Chạy trực tiếp từ Windows: `python root/vps_video_sync.py` (hoặc mở `Tai_Video_VPS.bat`).
  - Gọi từ giao diện MuseAI Studio (nút `📥 Tải Video VPS`).
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter

try:
    from config import CFG
    _DATA_DIR = CFG.data_dir
except Exception:
    _BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    _DATA_DIR = os.path.join(_BASE_DIR, "data")
    # Tự nạp .env nếu chạy độc lập không qua config.py
    _env_p = os.path.join(_BASE_DIR, ".env")
    if os.path.isfile(_env_p):
        for _ln in open(_env_p, encoding="utf-8", errors="ignore"):
            _s = _ln.strip()
            if _s and not _s.startswith("#") and "=" in _s:
                _k, _v = _s.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

log = logging.getLogger("vps_video_sync")

SYNC_CONFIG_FILE = os.path.join(_DATA_DIR, "vps_sync_config.json")
_CFG_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()
_SESSION: requests.Session | None = None
_STOP_EVENT = threading.Event()
_SYNC_THREAD: threading.Thread | None = None

_SYNC_STATE: dict[str, Any] = {
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "total_files": 0,
    "done_files": 0,
    "skipped_files": 0,
    "deleted_remote": 0,
    "failed_files": 0,
    "bytes_downloaded": 0,
    "speed_mbps": 0.0,
    "last_error": "",
    "recent_logs": [],
}
_LOGS_DEQUE: collections.deque[str] = collections.deque(maxlen=60)


def _add_log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    with _STATE_LOCK:
        _LOGS_DEQUE.append(line)
        _SYNC_STATE["recent_logs"] = list(_LOGS_DEQUE)[-30:]
    log.info("%s", msg)


def _get_session() -> requests.Session:
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            s = requests.Session()
            s.trust_env = False
            ad = HTTPAdapter(pool_connections=16, pool_maxsize=32)
            s.mount("http://", ad)
            s.mount("https://", ad)
            _SESSION = s
        return _SESSION


def _mask_key(k: str) -> str:
    s = (k or "").strip()
    if not s:
        return ""
    if len(s) <= 10:
        return "***"
    return f"{s[:6]}...{s[-4:]}"


def _default_dirs_from_shopee() -> tuple[str, str]:
    v1 = os.environ.get("VPS_SYNC_OUT_V1", "").strip()
    v2 = os.environ.get("VPS_SYNC_OUT_V2", "").strip()
    sp_file = os.path.join(_DATA_DIR, "shopee_settings.json")
    if (not v1 or not v2) and os.path.isfile(sp_file):
        try:
            d = json.loads(Path(sp_file).read_text(encoding="utf-8"))
            if not v1 and d.get("out_dir"):
                v1 = str(d["out_dir"]).strip()
            if not v2 and d.get("out_dir_v2"):
                v2 = str(d["out_dir_v2"]).strip()
        except Exception:
            pass
    return v1 or r"D:\PH", v2 or r"D:\PH_V2"


def get_sync_config(mask_secret: bool = False) -> dict[str, Any]:
    def_v1, def_v2 = _default_dirs_from_shopee()
    def_root = os.environ.get("VPS_SYNC_OUT_ROOT", "").strip()
    if not def_root:
        try:
            def_root = str(Path(def_v2).parent) or "D:\\"
        except Exception:
            def_root = "D:\\"
    cfg: dict[str, Any] = {
        "dash_url": os.environ.get("MUSE_VPS_DASH_URL", "https://muse.aptm.io.vn").strip().rstrip("/"),
        "dash_key": os.environ.get("MUSE_VPS_DASH_KEY", "").strip(),
        "sync_mode": os.environ.get("VPS_SYNC_MODE", "mirror_folder").strip().lower() or "mirror_folder",
        "out_root": def_root,
        "out_dir_v1": def_v1,
        "out_dir_v2": def_v2,
        "delete_after_verify": True,
        "workers": 6,
    }
    with _CFG_LOCK:
        if os.path.isfile(SYNC_CONFIG_FILE):
            try:
                saved = json.loads(Path(SYNC_CONFIG_FILE).read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for k in ("dash_url", "dash_key", "sync_mode", "out_root", "out_dir_v1", "out_dir_v2", "delete_after_verify", "workers"):
                        if k in saved and saved[k] is not None and str(saved[k]).strip() != "":
                            cfg[k] = saved[k]
            except Exception:
                pass
    cfg["dash_url"] = str(cfg["dash_url"] or "https://muse.aptm.io.vn").strip().rstrip("/")
    sm = str(cfg.get("sync_mode") or "mirror_folder").strip().lower()
    cfg["sync_mode"] = sm if sm in ("mirror_folder", "by_round") else "mirror_folder"
    cfg["out_root"] = str(cfg.get("out_root") or "D:\\").strip()
    cfg["workers"] = max(1, min(16, int(cfg.get("workers") or 6)))
    cfg["delete_after_verify"] = bool(cfg.get("delete_after_verify", True))
    cfg["configured"] = bool(cfg["dash_url"] and cfg["dash_key"])
    if mask_secret:
        out = dict(cfg)
        raw_k = str(out.pop("dash_key", "") or "")
        out["dash_key_set"] = bool(raw_k)
        out["dash_key_masked"] = _mask_key(raw_k)
        return out
    return cfg


def save_sync_config(patch: dict[str, Any]) -> dict[str, Any]:
    cur = get_sync_config(mask_secret=False)
    if "dash_url" in patch and str(patch["dash_url"] or "").strip():
        u = str(patch["dash_url"]).strip().rstrip("/")
        if "://" not in u:
            u = "https://" + u
        cur["dash_url"] = u
    if "dash_key" in patch and patch["dash_key"] is not None:
        nk = str(patch["dash_key"]).strip()
        if nk and "..." not in nk and nk != "***":
            cur["dash_key"] = nk
    if "sync_mode" in patch and str(patch["sync_mode"] or "").strip().lower() in ("mirror_folder", "by_round"):
        cur["sync_mode"] = str(patch["sync_mode"]).strip().lower()
    if "out_root" in patch and str(patch["out_root"] or "").strip():
        cur["out_root"] = str(patch["out_root"]).strip()
    if "out_dir_v1" in patch and str(patch["out_dir_v1"] or "").strip():
        cur["out_dir_v1"] = str(patch["out_dir_v1"]).strip()
    if "out_dir_v2" in patch and str(patch["out_dir_v2"] or "").strip():
        cur["out_dir_v2"] = str(patch["out_dir_v2"]).strip()
    if "delete_after_verify" in patch and patch["delete_after_verify"] is not None:
        cur["delete_after_verify"] = bool(patch["delete_after_verify"])
    if "workers" in patch and patch["workers"] is not None:
        try:
            cur["workers"] = max(1, min(16, int(patch["workers"])))
        except (TypeError, ValueError):
            pass
    cur.pop("configured", None)
    with _CFG_LOCK:
        os.makedirs(_DATA_DIR, exist_ok=True)
        tmp = SYNC_CONFIG_FILE + ".tmp"
        Path(tmp).write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, SYNC_CONFIG_FILE)
    return get_sync_config(mask_secret=True)


def fetch_remote_summary(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    c = cfg or get_sync_config(mask_secret=False)
    if not c.get("dash_url") or not c.get("dash_key"):
        return {"ok": False, "error": "Chưa cấu hình URL hoặc Khoá truy cập muse.aptm.io.vn"}
    try:
        r = _get_session().get(
            f"{c['dash_url']}/api/render/status",
            headers={"X-Dash-Key": c["dash_key"]},
            timeout=10,
        )
        if r.status_code == 401:
            return {"ok": False, "error": "Sai khoá truy cập muse.aptm.io.vn (HTTP 401)"}
        r.raise_for_status()
        d = r.json()
        return {"ok": True, **d}
    except Exception as exc:
        return {"ok": False, "error": f"Không kết nối được {c['dash_url']}: {exc}"}


def _sha256_local(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _resolve_local_dest(item: dict[str, Any], cfg: dict[str, Any]) -> Path:
    mode = str(cfg.get("sync_mode") or "mirror_folder").strip().lower()
    fn = os.path.basename(str(item.get("filename") or item.get("path") or ""))
    date_dir = str(item.get("date_dir") or "").strip()
    if mode == "mirror_folder":
        root_dir = Path(cfg.get("out_root") or "D:\\")
        rel = str(item.get("path") or "").strip().replace("\\", "/").lstrip("/")
        safe_parts = [p for p in rel.split("/") if p and p not in (".", "..")]
        if safe_parts:
            return root_dir.joinpath(*safe_parts)
    rnd = int(item.get("video_round") or 2)
    base_dir = Path(cfg["out_dir_v2"] if rnd >= 2 else cfg["out_dir_v1"])
    if date_dir:
        return base_dir / date_dir / fn
    return base_dir / fn


def get_sync_status() -> dict[str, Any]:
    with _STATE_LOCK:
        return dict(_SYNC_STATE)


def stop_sync() -> dict[str, Any]:
    _STOP_EVENT.set()
    return {"ok": True, "message": "Đã gửi lệnh dừng đồng bộ (đang hoàn tất các file đang tải dở)"}


def run_sync_once(cfg: dict[str, Any] | None = None, verbose: bool = False) -> dict[str, Any]:
    c = cfg or get_sync_config(mask_secret=False)
    if not c.get("dash_url") or not c.get("dash_key"):
        raise RuntimeError("Chưa cấu hình URL hoặc Khoá truy cập muse.aptm.io.vn")

    _STOP_EVENT.clear()
    base = c["dash_url"]
    headers = {"X-Dash-Key": c["dash_key"]}
    delete_after = bool(c.get("delete_after_verify", True))
    workers = max(1, min(16, int(c.get("workers") or 6)))
    sess = _get_session()

    t0 = time.monotonic()
    with _STATE_LOCK:
        _SYNC_STATE.update(
            {
                "running": True,
                "started_at": int(time.time()),
                "finished_at": 0,
                "total_files": 0,
                "done_files": 0,
                "skipped_files": 0,
                "deleted_remote": 0,
                "failed_files": 0,
                "bytes_downloaded": 0,
                "speed_mbps": 0.0,
                "last_error": "",
            }
        )

    try:
        _add_log(f"🔍 Đang quét danh sách video trên {base} ...")
        r_list = sess.get(f"{base}/api/render/files", headers=headers, timeout=30)
        if r_list.status_code == 401:
            raise RuntimeError("Sai khoá truy cập muse.aptm.io.vn (HTTP 401)")
        r_list.raise_for_status()
        data = r_list.json()
        files = data.get("files") or []
        with _STATE_LOCK:
            _SYNC_STATE["total_files"] = len(files)

        if not files:
            _add_log("✅ Không có video mới nào chờ tải trên VPS.")
            return get_sync_status()

        dest_hint = (
            f"Gốc {c['out_root']} (giữ nguyên tên thư mục VPS)"
            if c.get("sync_mode") == "mirror_folder"
            else f"V1: {c['out_dir_v1']} · V2: {c['out_dir_v2']}"
        )
        _add_log(
            f"📥 Tìm thấy {len(files)} video ({data.get('total_mb', 0)} MB) -> "
            f"tải {workers} luồng ({dest_hint} · tự xoá VPS: {'BẬT' if delete_after else 'TẮT'})"
        )
        if verbose:
            print(f"[SYNC] {len(files)} video ({data.get('total_mb', 0)} MB), {workers} luong, auto-delete={delete_after}")

        ack_lock = threading.Lock()
        pending_ack: list[dict[str, Any]] = []

        def flush_ack(force: bool = False) -> None:
            if not delete_after:
                return
            batch: list[dict[str, Any]] = []
            with ack_lock:
                if not pending_ack or (not force and len(pending_ack) < 10):
                    return
                batch = pending_ack[:]
                pending_ack.clear()
            try:
                r_del = sess.post(
                    f"{base}/api/render/ack-delete",
                    headers={**headers, "Content-Type": "application/json"},
                    json={"files": batch},
                    timeout=30,
                )
                if r_del.status_code == 200:
                    d_del = r_del.json()
                    dc = int(d_del.get("deleted_count") or 0)
                    with _STATE_LOCK:
                        _SYNC_STATE["deleted_remote"] += dc
            except Exception as exc:
                _add_log(f"⚠️ Lỗi gọi ack-delete trên VPS: {exc}")

        def download_one(item: dict[str, Any]) -> None:
            if _STOP_EVENT.is_set():
                return
            rel = str(item.get("path") or "")
            rem_size = int(item.get("size") or 0)
            rem_sha = str(item.get("sha256") or "").lower()
            dest = _resolve_local_dest(item, c)
            dest.parent.mkdir(parents=True, exist_ok=True)

            # Nếu file local đã tồn tại & khớp 100% size + SHA-256 -> bỏ qua tải lại, vẫn cho phép ack-delete
            if dest.is_file() and dest.stat().st_size == rem_size and rem_sha:
                try:
                    if _sha256_local(dest).lower() == rem_sha:
                        with _STATE_LOCK:
                            _SYNC_STATE["skipped_files"] += 1
                            _SYNC_STATE["done_files"] += 1
                        if delete_after:
                            with ack_lock:
                                pending_ack.append({"path": rel, "size": rem_size, "sha256": rem_sha})
                            flush_ack(force=False)
                        return
                except Exception:
                    pass

            tmp_p = Path(str(dest) + ".vps_dl_part")
            dl_url = f"{base}/api/render/download?path={urllib.parse.quote(rel, safe='/')}"
            try:
                h = hashlib.sha256()
                written = 0
                head = b""
                with sess.get(dl_url, headers=headers, stream=True, timeout=(15, 120)) as r:
                    r.raise_for_status()
                    with open(tmp_p, "wb") as fout:
                        for chunk in r.iter_content(chunk_size=262144):
                            if _STOP_EVENT.is_set():
                                raise InterruptedError("Bị dừng bởi người dùng")
                            if not chunk:
                                continue
                            if len(head) < 16:
                                head += chunk[: 16 - len(head)]
                            fout.write(chunk)
                            h.update(chunk)
                            written += len(chunk)

                got_sha = h.hexdigest().lower()
                if written != rem_size:
                    raise RuntimeError(f"Sai dung lượng ({written} != {rem_size})")
                if rem_sha and got_sha != rem_sha:
                    raise RuntimeError(f"Sai SHA-256 ({got_sha[:12]} != {rem_sha[:12]})")
                if len(head) >= 8 and head[4:8] != b"ftyp":
                    raise RuntimeError("Header tệp không phải MP4 hợp lệ")

                os.replace(tmp_p, dest)
                elapsed = max(0.2, time.monotonic() - t0)
                with _STATE_LOCK:
                    _SYNC_STATE["done_files"] += 1
                    _SYNC_STATE["bytes_downloaded"] += written
                    _SYNC_STATE["speed_mbps"] = round((_SYNC_STATE["bytes_downloaded"] / (1024 * 1024)) / elapsed, 2)
                    done_n = _SYNC_STATE["done_files"]
                    tot_n = _SYNC_STATE["total_files"]
                if verbose or done_n % 10 == 0 or done_n == tot_n:
                    _add_log(f"✅ [{done_n}/{tot_n}] Đã tải & xác minh SHA-256: {dest.name} ({written / (1024*1024):.1f} MB)")
                    if verbose:
                        print(f"  [{done_n}/{tot_n}] OK {dest} ({written / (1024*1024):.1f} MB)")

                if delete_after:
                    with ack_lock:
                        pending_ack.append({"path": rel, "size": written, "sha256": got_sha})
                    flush_ack(force=False)
            except InterruptedError:
                if tmp_p.is_file():
                    tmp_p.unlink(missing_ok=True)
            except Exception as exc:
                if tmp_p.is_file():
                    tmp_p.unlink(missing_ok=True)
                with _STATE_LOCK:
                    _SYNC_STATE["failed_files"] += 1
                    _SYNC_STATE["last_error"] = f"{os.path.basename(rel)}: {exc}"
                _add_log(f"❌ Tải lỗi {rel}: {exc}")
                if verbose:
                    print(f"  [ERR] {rel}: {exc}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(download_one, it) for it in files]
            for fut in concurrent.futures.as_completed(futs):
                fut.result()

        flush_ack(force=True)
        st = get_sync_status()
        _add_log(
            f"🎉 Hoàn tất đồng bộ: xong {st['done_files']}/{st['total_files']} video "
            f"({st['bytes_downloaded'] / (1024*1024):.1f} MB, {st['speed_mbps']} MB/s), "
            f"đã xoá an toàn trên VPS: {st['deleted_remote']}, lỗi: {st['failed_files']}."
        )
        return st
    except Exception as exc:
        with _STATE_LOCK:
            _SYNC_STATE["last_error"] = str(exc)
        _add_log(f"❌ Lỗi đồng bộ VPS: {exc}")
        raise
    finally:
        with _STATE_LOCK:
            _SYNC_STATE["running"] = False
            _SYNC_STATE["finished_at"] = int(time.time())


def start_sync_background(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    global _SYNC_THREAD
    with _STATE_LOCK:
        if _SYNC_STATE.get("running"):
            return {"ok": False, "error": "Đang có tiến trình tải video từ VPS chạy rồi"}
    c = cfg or get_sync_config(mask_secret=False)
    if not c.get("dash_url") or not c.get("dash_key"):
        return {"ok": False, "error": "Chưa cấu hình URL hoặc Khoá muse.aptm.io.vn"}

    def _run():
        try:
            run_sync_once(c, verbose=False)
        except Exception:
            pass

    _SYNC_THREAD = threading.Thread(target=_run, daemon=True, name="vps-video-sync")
    _SYNC_THREAD.start()
    return {"ok": True, "message": "Đã bắt đầu đồng bộ video từ VPS về máy tính!"}


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Đồng bộ tải video 12s từ VPS (muse.aptm.io.vn) về Windows")
    parser.add_argument("--once", action="store_true", help="Tải 1 lượt rồi thoát")
    parser.add_argument("--watch", type=int, default=0, help="Tự quét tải định kỳ mỗi N giây (vd --watch 60)")
    parser.add_argument("--mode", choices=["mirror_folder", "by_round"], default="", help="mirror_folder = giữ nguyên tên thư mục VPS dưới --out-root; by_round = gộp theo V1/V2")
    parser.add_argument("--out-root", default="", help="Thư mục gốc khi dùng mirror_folder (vd D:\\)")
    parser.add_argument("--out-v1", default="", help="Thư mục lưu V1 khi dùng by_round (vd D:\\PH)")
    parser.add_argument("--out-v2", default="", help="Thư mục lưu V2 khi dùng by_round (vd D:\\PH_V2)")
    parser.add_argument("--keep-vps", action="store_true", help="Không xoá file trên VPS sau khi tải")
    parser.add_argument("--workers", type=int, default=0, help="Số luồng tải song song (1..16)")
    args = parser.parse_args()

    patch: dict[str, Any] = {}
    if args.mode:
        patch["sync_mode"] = args.mode
    if args.out_root:
        patch["out_root"] = args.out_root
    if args.out_v1:
        patch["out_dir_v1"] = args.out_v1
    if args.out_v2:
        patch["out_dir_v2"] = args.out_v2
    if args.keep_vps:
        patch["delete_after_verify"] = False
    if args.workers > 0:
        patch["workers"] = args.workers
    if patch:
        save_sync_config(patch)

    cfg = get_sync_config(mask_secret=False)
    if args.once:
        st = run_sync_once(cfg, verbose=True)
        print(
            f"\nXONG: {st['done_files']}/{st['total_files']} video | "
            f"Da xoa VPS: {st['deleted_remote']} | Loi: {st['failed_files']} | "
            f"Toc do: {st['speed_mbps']} MB/s"
        )
        return

    if args.watch > 0:
        interval = max(15, args.watch)
        print(f"=== TU DONG DONG BO VIDEO TU {cfg['dash_url']} (moi {interval}s) ===")
        print(f"  Thu muc V1: {cfg['out_dir_v1']}  |  V2: {cfg['out_dir_v2']}  |  Tu xoa VPS: {cfg['delete_after_verify']}")
        while True:
            try:
                run_sync_once(get_sync_config(mask_secret=False), verbose=True)
            except Exception as exc:
                print(f"[ERR] {exc}")
            time.sleep(interval)

    # Interactive menu khi bấm đúp Tai_Video_VPS.bat
    while True:
        cfg = get_sync_config(mask_secret=False)
        rem = fetch_remote_summary(cfg)
        sto = (rem.get("storage") or {}) if rem.get("ok") else {}
        print("\n============================================================")
        print("   DONG BO VIDEO 12s TU VPS (muse.aptm.io.vn) VE MAY TINH")
        print("============================================================")
        print(f"  VPS URL       : {cfg['dash_url']}")
        if cfg["sync_mode"] == "mirror_folder":
            print(f"  Che do luu    : Giu dung ten thu muc VPS -> {cfg['out_root']}<folder_VPS>\\<ngay>\\<id>.mp4")
        else:
            print(f"  Che do luu    : Co dinh theo vong (V1: {cfg['out_dir_v1']} | V2: {cfg['out_dir_v2']})")
        print(f"  Tu xoa tren VPS sau khi khop Size+SHA256: {'BAT' if cfg['delete_after_verify'] else 'TAT'}")
        print(f"  So luong tai  : {cfg['workers']}")
        if rem.get("ok"):
            print(f"  Kho cho tai   : {sto.get('file_count', 0)} video ({sto.get('total_mb', 0)} MB)")
        else:
            print(f"  Trang thai VPS: LOI ({rem.get('error')})")
        print("------------------------------------------------------------")
        print("  [1] Tai ngay toan bo video tu VPS ve may tinh")
        print("  [2] Cam chay tu dong tai moi 60 giay (Watch mode)")
        print("  [3] Doi che do & thu muc luu tren Windows")
        print("  [4] Bat/Tat tu dong xoa file tren VPS sau khi tai xong")
        print("  [0] Thoat")
        ch = input("\nChon (1/2/3/4/0): ").strip()
        if ch == "1":
            try:
                st = run_sync_once(cfg, verbose=True)
                print(f"\n==> XONG: {st['done_files']}/{st['total_files']} video | Da xoa VPS: {st['deleted_remote']} | Loi: {st['failed_files']}")
            except Exception as exc:
                print(f"\n==> LOI: {exc}")
        elif ch == "2":
            print("Dang theo doi moi 60s (Nhan Ctrl+C de dung)...")
            try:
                while True:
                    run_sync_once(get_sync_config(mask_secret=False), verbose=True)
                    time.sleep(60)
            except KeyboardInterrupt:
                print("\nDa dung che do Watch.")
        elif ch == "3":
            print("  1) Giu dung ten thu muc VPS (khuyen dung cho nhieu thi truong: D:\\MY_V1, D:\\PH_V2...)")
            print("  2) Gop co dinh vao 2 thu muc V1 / V2")
            m_ch = input("Chon che do (1/2) [Enter giu nguyen]: ").strip()
            if m_ch == "1" or (not m_ch and cfg["sync_mode"] == "mirror_folder"):
                rt = input(f"Thu muc goc Windows [{cfg['out_root']}]: ").strip()
                save_sync_config({"sync_mode": "mirror_folder", "out_root": rt or cfg["out_root"]})
            else:
                v1 = input(f"Thu muc luu V1 [{cfg['out_dir_v1']}]: ").strip()
                v2 = input(f"Thu muc luu V2 [{cfg['out_dir_v2']}]: ").strip()
                save_sync_config({"sync_mode": "by_round", "out_dir_v1": v1 or cfg["out_dir_v1"], "out_dir_v2": v2 or cfg["out_dir_v2"]})
            print("Da luu cau hinh thu muc moi!")
        elif ch == "4":
            save_sync_config({"delete_after_verify": not cfg["delete_after_verify"]})
            print("Da doi che do tu xoa file tren VPS!")
        elif ch == "0":
            break


if __name__ == "__main__":
    _cli()

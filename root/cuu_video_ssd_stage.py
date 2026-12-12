"""Cứu toàn bộ video 12s đã ghép xong còn nằm trong ssd_stage (và hàng đợi pending_save_jobs.json nếu có)
sau sự cố treo ổ đĩa / tắt nóng app:
  1. Quét thư mục ssd_stage (mặc định root/data/ssd_stage và các ổ SSD cục bộ) tìm muse_stage_out_*_<item_id>.mp4.
  2. Kiểm tra file nguyên vẹn (>=200KB, thời lượng 11.0–13.5s qua ffprobe).
  3. Hỏi DB Master trạng thái từng item_id để xếp đúng Vòng 2 (out_dir_v2) hay Vòng 1 (out_dir), giữ đúng thư mục ngày.
  4. Chuyển atomic sang thư mục xuất và báo completed về DB Master (tự sửa video_round=-1 -> 2 cho V2).
  5. Nếu có data/pending_save_jobs.json (từ v1.3.13+), tự ghép nốt clip 8s còn chờ trong data/media/.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
import re
import sys
import time

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import CFG
import shopee_engine


_STAGE_OUT_RE = re.compile(r"^muse_stage_out_\d+_[0-9a-fA-F]+_(\d{6,20})\.(mp4|mov|webm)$", re.IGNORECASE)


def _load_settings() -> dict:
    p = os.path.join(CFG.data_dir, "shopee_settings.json")
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _discover_stage_dirs(extra_dirs: list[str] | None = None) -> list[str]:
    if extra_dirs:
        cands = list(extra_dirs)
    else:
        cands = []
        env_dir = os.environ.get("MUSE2API_SSD_TEMP_DIR", "").strip()
        if env_dir:
            cands.append(env_dir)
        cands.append(os.path.join(CFG.data_dir, "ssd_stage"))
        try:
            topo = shopee_engine.get_drive_topology(refresh=True)
            for drv, info in topo.items():
                if info.get("is_ssd"):
                    cands.append(shopee_engine._stage_dir_for_drive(drv))
        except Exception:
            pass

    seen: set[str] = set()
    out: list[str] = []
    for d in cands:
        if not d:
            continue
        norm = os.path.normcase(os.path.abspath(d))
        if norm in seen:
            continue
        seen.add(norm)
        if os.path.isdir(d):
            out.append(os.path.abspath(d))
    return out


def _detect_round_from_master(server_url: str, api_key: str, item_id: str, default_round: int = 2) -> int:
    try:
        base = shopee_engine._normalize_db_server_url(server_url).rstrip("/")
        headers = {"User-Agent": "MuseAI/1.0"}
        if api_key:
            headers["X-API-Key"] = api_key
        res = shopee_engine.seed_http_json(
            f"{base}/api/thinaptm/v2/job-status/{item_id}",
            method="GET",
            headers=headers,
            timeout=10.0,
        )
        row = res.get("item") or res.get("product") or res
        if isinstance(row, dict):
            st = str(row.get("video_status") or "").lower()
            try:
                vr = int(row.get("video_round") if row.get("video_round") is not None else 1)
            except (TypeError, ValueError):
                vr = 1
            if st == "processing_v2" or vr == -1 or (st == "completed" and vr >= 1):
                return 2
            if st in ("pending", "processing", "failed"):
                return 1
    except Exception:
        pass
    return default_round


def _report_completed_to_master(server_url: str, api_key: str, item_id: str, video_path: str, video_round: int) -> bool:
    base = shopee_engine._normalize_db_server_url(server_url).rstrip("/")
    headers = {"User-Agent": "MuseAI/1.0", "Content-Type": "application/json"}
    if api_key:
        headers["X-API-Key"] = api_key
    try:
        if video_round >= 2:
            res = shopee_engine.seed_http_json(
                f"{base}/api/thinaptm/v2/complete",
                method="POST",
                headers=headers,
                data={
                    "item_id": str(item_id),
                    "status": "completed",
                    "video_path": video_path,
                    "video_round": int(video_round),
                    "requeue_to_v2": False,
                },
                timeout=15.0,
            )
            return bool(res.get("success"))
        return bool(shopee_engine.report_job_completion(base, api_key, str(item_id), "completed", video_path))
    except Exception as exc:
        print(f"  [!] Báo DB lỗi cho SP {item_id} (V{video_round}): {exc}")
        return False


def _daily_folder_for_mtime(base_dir: str, mtime: float, use_daily: bool) -> str:
    if not use_daily:
        return base_dir
    day_str = datetime.fromtimestamp(mtime).strftime("%d-%m-%Y")
    return os.path.join(base_dir, day_str)


def salvage_ssd_stage(
    *,
    stage_dirs: list[str] | None = None,
    out_dir_v1: str = "",
    out_dir_v2: str = "",
    server_url: str = "",
    api_key: str = "",
    use_daily: bool = True,
    force_round: int = 0,
    dry_run: bool = False,
    skip_db: bool = False,
) -> dict:
    cfg = _load_settings()
    out_v1 = (out_dir_v1 or cfg.get("out_dir") or r"E:\PH").strip()
    out_v2 = (out_dir_v2 or cfg.get("out_dir_v2") or r"E:\PH_V2").strip()
    srv = (server_url or cfg.get("sv_server_url") or shopee_engine.DEFAULT_SERVER_URL).strip()
    key = (api_key or cfg.get("sv_api_key") or shopee_engine.DEFAULT_API_KEY).strip()
    if "daily_out_subdir" in cfg and use_daily:
        use_daily = bool(cfg.get("daily_out_subdir", True))

    dirs = _discover_stage_dirs(stage_dirs)
    stats = {
        "stage_dirs": dirs,
        "found": 0,
        "rescued": 0,
        "db_updated": 0,
        "already_exists": 0,
        "invalid_corrupt": 0,
        "transfer_failed": 0,
        "v1_count": 0,
        "v2_count": 0,
    }

    print("============================================================")
    print("  CUU VIDEO 12S TU SSD STAGE -> THU MUC XUAT + DONG BO DB")
    print("============================================================")
    print(f"  Out V1 : {out_v1}")
    print(f"  Out V2 : {out_v2}")
    print(f"  DB     : {srv}")
    print(f"  Quet   : {dirs or '(khong tim thay thu muc ssd_stage)'}")
    if dry_run:
        print("  [CHE DO DRY-RUN — CHI KIEM TRA, KHONG DI CHUYEN FILE]")
    print("------------------------------------------------------------")

    candidates: list[tuple[str, str, str, float]] = []
    for sdir in dirs:
        try:
            for entry in os.scandir(sdir):
                if not entry.is_file():
                    continue
                m = _STAGE_OUT_RE.match(entry.name)
                if not m:
                    continue
                item_id = m.group(1)
                ext = "." + m.group(2).lower()
                try:
                    st = entry.stat()
                except OSError:
                    continue
                candidates.append((entry.path, item_id, ext, st.st_mtime))
        except OSError as exc:
            print(f"  [!] Khong doc duoc {sdir}: {exc}")

    # Nếu 1 item_id có nhiều bản stage, ưu tiên bản mới nhất
    candidates.sort(key=lambda x: x[3], reverse=True)
    stats["found"] = len(candidates)
    if not candidates:
        print("  Khong co file muse_stage_out_* nao trong ssd_stage.")
        return stats

    print(f"  Tim thay {len(candidates)} file thanh pham trong ssd_stage. Dang kiem tra & cuu...")
    seen_ids: set[str] = set()

    for fpath, item_id, ext, mtime in candidates:
        if item_id in seen_ids:
            if not dry_run:
                shopee_engine._safe_remove(fpath)
            continue
        try:
            fsize = os.path.getsize(fpath)
        except OSError:
            stats["invalid_corrupt"] += 1
            continue
        if fsize < 200_000:
            stats["invalid_corrupt"] += 1
            print(f"  [BO QUA] {os.path.basename(fpath)} qua nho ({fsize} bytes)")
            continue

        dur = shopee_engine.probe_media_duration(fpath)
        if dur is not None and (dur < 10.5 or dur > 14.0):
            stats["invalid_corrupt"] += 1
            print(f"  [BO QUA] SP {item_id}: do dai {dur:.2f}s khong phai video 12s")
            continue

        rnd = force_round if force_round in (1, 2) else (
            2 if skip_db else _detect_round_from_master(srv, key, item_id, default_round=2)
        )
        target_base = out_v2 if rnd >= 2 else out_v1
        target_dir = _daily_folder_for_mtime(target_base, mtime, use_daily)
        dst_path = os.path.join(target_dir, f"{item_id}{ext}")

        seen_ids.add(item_id)
        if os.path.isfile(dst_path) and os.path.getsize(dst_path) >= 200_000:
            stats["already_exists"] += 1
            print(f"  [DA CO] SP {item_id} (V{rnd}) da co san tai {dst_path}")
            if not dry_run:
                if not skip_db and _report_completed_to_master(srv, key, item_id, dst_path, rnd):
                    stats["db_updated"] += 1
                shopee_engine._safe_remove(fpath)
            continue

        if dry_run:
            stats["rescued"] += 1
            if rnd >= 2:
                stats["v2_count"] += 1
            else:
                stats["v1_count"] += 1
            print(f"  [DRY-RUN] SP {item_id} (V{rnd}, {dur or 0:.1f}s) -> {dst_path}")
            continue

        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError as exc:
            stats["transfer_failed"] += 1
            print(f"  [LOI] Khong tao duoc thu muc {target_dir}: {exc}")
            continue

        ok_mv = shopee_engine.atomic_transfer_file(fpath, dst_path, move=True)
        if not ok_mv:
            stats["transfer_failed"] += 1
            print(f"  [LOI] Khong chuyen duoc SP {item_id} -> {dst_path}")
            continue

        stats["rescued"] += 1
        if rnd >= 2:
            stats["v2_count"] += 1
        else:
            stats["v1_count"] += 1
        db_ok = False if skip_db else _report_completed_to_master(srv, key, item_id, dst_path, rnd)
        if db_ok:
            stats["db_updated"] += 1
        print(f"  [OK] SP {item_id} (V{rnd}, {dur or 0:.1f}s) -> {dst_path} | DB={'OK' if db_ok else 'skip/err'}")

    return stats


def salvage_pending_save_jobs(*, dry_run: bool = False, skip_db: bool = False) -> dict:
    """Ghép nốt các clip 8s trong data/media/ đã được lưu lại bản đồ ở data/pending_save_jobs.json (từ v1.3.13+)."""
    p_file = os.path.join(CFG.data_dir, "pending_save_jobs.json")
    out = {"found": 0, "rescued": 0, "failed": 0}
    if not os.path.isfile(p_file):
        return out
    try:
        with open(p_file, "r", encoding="utf-8-sig") as f:
            jobs = json.load(f)
    except Exception as exc:
        print(f"  [!] Khong doc duoc {p_file}: {exc}")
        return out
    if not isinstance(jobs, list) or not jobs:
        return out

    cfg = _load_settings()
    srv = (cfg.get("sv_server_url") or shopee_engine.DEFAULT_SERVER_URL).strip()
    key = (cfg.get("sv_api_key") or shopee_engine.DEFAULT_API_KEY).strip()
    img_cache_dir = os.path.join(CFG.data_dir, "shopee_images_cache")

    out["found"] = len(jobs)
    print("------------------------------------------------------------")
    print(f"  Tim thay {len(jobs)} job ghep con do trong pending_save_jobs.json...")
    remaining = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        item_id = str(job.get("item_id") or "").strip()
        fn = str(job.get("filename") or "").strip()
        src = fn if (os.path.isabs(fn) and os.path.isfile(fn)) else os.path.join(CFG.media_dir, os.path.basename(fn))
        if not item_id or not os.path.isfile(src) or os.path.getsize(src) < 200_000:
            continue
        rnd = max(1, int(job.get("video_round") or 1))
        base_out = (job.get("out_dir") or (cfg.get("out_dir_v2") if rnd >= 2 else cfg.get("out_dir")) or r"E:\PH").strip()
        use_daily = bool(job.get("daily_out_subdir", cfg.get("daily_out_subdir", True)))
        target_dir = _daily_folder_for_mtime(base_out, os.path.getmtime(src), use_daily)
        target_name = os.path.basename(str(job.get("target_name") or f"{item_id}.mp4"))
        dst = os.path.join(target_dir, target_name)

        if dry_run:
            print(f"  [DRY-RUN PENDING] SP {item_id} (V{rnd}) {os.path.basename(src)} -> {dst}")
            out["rescued"] += 1
            continue

        os.makedirs(target_dir, exist_ok=True)
        ghep = bool(job.get("ghep_anh", True))
        ok = False
        if ghep:
            img_path = os.path.join(img_cache_dir, f"{item_id}.jpg")
            img_url = str(job.get("image_url") or "").strip()
            if (not os.path.isfile(img_path) or os.path.getsize(img_path) <= 100) and img_url:
                os.makedirs(img_cache_dir, exist_ok=True)
                shopee_engine.download_image_to_file(img_url, img_path)
            if os.path.isfile(img_path) and os.path.getsize(img_path) > 100:
                ok = shopee_engine.ghep_anh_12s(
                    src, img_path, dst,
                    outro_variant=str(job.get("outro_variant") or ("v2_auto" if rnd >= 2 else "v1")),
                    item_id=item_id,
                    video_round=rnd,
                )
        else:
            ok = shopee_engine.atomic_transfer_file(src, dst, move=False)

        if ok and os.path.isfile(dst) and os.path.getsize(dst) >= 200_000:
            out["rescued"] += 1
            if not skip_db:
                _report_completed_to_master(srv, key, item_id, dst, rnd)
            shopee_engine._safe_remove(src)
            print(f"  [OK PENDING] SP {item_id} (V{rnd}) -> {dst}")
        else:
            out["failed"] += 1
            remaining.append(job)
            print(f"  [LOI PENDING] SP {item_id} (V{rnd}) ghep/luu that bai")

    if not dry_run:
        if remaining:
            shopee_engine._atomic_write_json(p_file, remaining, compact=True)
        else:
            shopee_engine._safe_remove(p_file)
    return out


def inspect_orphan_media(clean: bool = False) -> tuple[int, float]:
    d = CFG.media_dir
    if not os.path.isdir(d):
        return 0, 0.0
    count = 0
    total_bytes = 0
    for entry in os.scandir(d):
        if entry.is_file() and entry.name.lower().endswith((".mp4", ".mov", ".webm")):
            try:
                sz = entry.stat().st_size
            except OSError:
                continue
            count += 1
            total_bytes += sz
            if clean:
                shopee_engine._safe_remove(entry.path)
    return count, total_bytes / (1024 ** 3)


def main() -> int:
    ap = argparse.ArgumentParser(description="Cuu video 12s tu ssd_stage & pending_save_jobs.json")
    ap.add_argument("--dry-run", action="store_true", help="Chi kiem tra, khong di chuyen file hay cap nhat DB")
    ap.add_argument("--skip-db", action="store_true", help="Chi chuyen file, khong goi DB Master")
    ap.add_argument("--round", type=int, default=0, choices=(0, 1, 2), help="Ep Vong 1 hoac Vong 2 (mac dinh 0 = tu hoi DB)")
    ap.add_argument("--stage-dir", action="append", default=[], help="Them thu muc ssd_stage tuy chon")
    ap.add_argument("--out-v1", default="", help="Thu muc xuat V1")
    ap.add_argument("--out-v2", default="", help="Thu muc xuat V2")
    ap.add_argument("--clean-media", action="store_true", help="Don luon file 8s mo coi trong data/media sau khi cuu")
    args = ap.parse_args()

    t0 = time.perf_counter()
    try:
        st = salvage_ssd_stage(
            stage_dirs=args.stage_dir or None,
            out_dir_v1=args.out_v1,
            out_dir_v2=args.out_v2,
            force_round=args.round,
            dry_run=args.dry_run,
            skip_db=args.skip_db,
        )
        ps = salvage_pending_save_jobs(dry_run=args.dry_run, skip_db=args.skip_db)
        m_cnt, m_gb = inspect_orphan_media(clean=(args.clean_media and not args.dry_run))
    finally:
        shopee_engine.close_seed_http_session()

    print("============================================================")
    print(f"  TONG KET ({time.perf_counter() - t0:.1f}s):")
    print(f"   - ssd_stage tim thay : {st['found']} file")
    print(f"   - Da cuu thanh cong  : {st['rescued']} file (V1={st['v1_count']}, V2={st['v2_count']}) | Da co san={st['already_exists']}")
    print(f"   - Dong bo DB Master  : {st['db_updated']} SP (tu sua video_round=-1 -> 2)")
    print(f"   - File hong / loi    : hong={st['invalid_corrupt']} | loi chuyen={st['transfer_failed']}")
    if ps["found"]:
        print(f"   - Pending jobs (8s)  : cuu {ps['rescued']}/{ps['found']} (loi={ps['failed']})")
    if m_cnt:
        action_note = "DA DON SACH" if (args.clean_media and not args.dry_run) else "chay them --clean-media de don"
        print(f"   - data\\media con     : {m_cnt} file ({m_gb:.2f} GB) [{action_note}]")
    print("============================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

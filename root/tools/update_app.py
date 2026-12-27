#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MuseAI - Công cụ Cập nhật Phiên bản Mới nhất từ GitHub
Kho lưu trữ: https://github.com/thincole/MuseAI

Hỗ trợ đồng thời 2 chế độ:
  1. Git Update: Dành cho máy có cài đặt Git và thư mục là Git repository.
  2. Direct GitHub Download (Zero-Git): Tự động tải bản mới nhất trực tiếp từ GitHub qua file ZIP,
     áp dụng cập nhật mượt mà mà KHÔNG CẦN CÀI ĐẶT GIT. Bảo vệ an toàn dữ liệu người dùng (.env, data, logs, output).
"""
from __future__ import annotations

import base64
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

# Đảm bảo console hiển thị tiếng Việt UTF-8 chuẩn trên Windows
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

_CURR_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_CURR_DIR)
_PARENT_DIR = os.path.dirname(_ROOT_DIR)

if os.path.isfile(os.path.join(_PARENT_DIR, "Chay_MESUAI.bat")) or os.path.isdir(os.path.join(_PARENT_DIR, "root")):
    BASE_DIR = _PARENT_DIR
else:
    BASE_DIR = _ROOT_DIR

VERSION_FILE = os.path.join(_ROOT_DIR, "version.txt")
REQUIREMENTS_FILE = os.path.join(_ROOT_DIR, "requirements.txt")
TARGET_REPO = "https://github.com/thincole/MuseAI.git"

GITHUB_API_ZIP_URL = "https://api.github.com/repos/thincole/MuseAI/zipball/main"

GITHUB_ZIP_URLS = [
    "https://codeload.github.com/thincole/MuseAI/zip/refs/heads/main",
    "https://github.com/thincole/MuseAI/archive/refs/heads/main.zip",
]

# Danh mục thư mục & file bảo mật cá nhân — TUYỆT ĐỐI KHÔNG GHI ĐÈ KHI CẬP NHẬT
PROTECTED_ITEMS = {
    ".env",
    ".gh_token",
    ".git",
    "data",
    "output",
    "temp",
    "logs",
    "venv",
    "__pycache__",
    ".idea",
    ".vscode",
}

PROTECTED_EXTENSIONS = (
    ".log",
    ".session",
)


def run_cmd(
    cmd: list[str],
    check: bool = False,
    capture: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    kwargs: dict = {
        "cwd": BASE_DIR,
        "text": True,
    }
    if env is not None:
        kwargs["env"] = env
    if capture:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    return subprocess.run(cmd, check=check, **kwargs)


def _get_token_file_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".github_read_token")


def _normalize_token(raw: str | None) -> str | None:
    if not raw:
        return None
    for line in raw.splitlines():
        token = line.strip().lstrip("\ufeff")
        if token and not token.startswith("#"):
            return token
    return None


def load_github_token() -> tuple[str | None, str | None]:
    """Đọc GitHub Read-only PAT từ biến môi trường hoặc file cục bộ (KHÔNG hardcode trong repo)."""
    for env_name in ("GH_READ_TOKEN", "GITHUB_TOKEN"):
        t = _normalize_token(os.environ.get(env_name))
        if t:
            return t, f"biến môi trường {env_name}"

    for path in (_get_token_file_path(), os.path.join(BASE_DIR, ".gh_token")):
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    t = _normalize_token(f.read())
                if t:
                    return t, path
            except Exception:
                pass
    return None, None


def save_github_token(token: str) -> str:
    path = _get_token_file_path()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(token.strip() + "\n")
    return path


def prompt_for_github_token(had_token: bool) -> str | None:
    token_path = _get_token_file_path()
    print()
    if had_token:
        print("[!] Repo là Private hoặc GitHub Read-only token hiện tại đã hết hạn / không đủ quyền.")
    else:
        print("[!] Repo đang ở chế độ Private — cần GitHub Read-only PAT (Contents: Read-only) để tải cập nhật.")

    if not (sys.stdin and sys.stdin.isatty()):
        print(f"    -> Hãy lưu token vào file: {token_path}")
        print("    -> Hoặc đặt biến môi trường GH_READ_TOKEN rồi chạy lại.")
        return None

    try:
        raw = input("    Dán GitHub Read-only PAT (chỉ cần nhập 1 lần cho máy này, Enter để hủy): ")
    except (EOFError, KeyboardInterrupt):
        return None

    token = _normalize_token(raw)
    if not token:
        return None

    try:
        saved = save_github_token(token)
        print(f"[✓] Đã lưu token cục bộ tại: {saved} (dùng chung cho mọi tool trên máy này).")
    except Exception as exc:
        print(f"[!] Không lưu được file token ({exc}), vẫn tiếp tục dùng cho lần cập nhật này.")
    return token


def _git_token_args(token: str) -> tuple[list[str], dict[str, str]]:
    b64 = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "never"
    return [
        "-c", "credential.helper=",
        "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64}",
    ], env


def get_version() -> str:
    if os.path.isfile(VERSION_FILE):
        try:
            with open(VERSION_FILE, "r", encoding="utf-8") as f:
                v = f.read().strip()
                if v:
                    return v
        except Exception:
            pass
    return "Chưa xác định"


def find_git() -> str | None:
    """Tự động tìm kiếm Git trong PATH và các vị trí cài đặt phổ biến trên Windows."""
    # 1. Thử qua PATH
    git_which = shutil.which("git")
    if git_which:
        return git_which

    # 2. Tìm trong các thư mục cài đặt mặc định trên Windows
    if sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files\Git\bin\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
            r"C:\Program Files (x86)\Git\bin\git.exe",
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Git\cmd\git.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Programs\Git\bin\git.exe"),
            r"C:\Git\cmd\git.exe",
            r"C:\Git\bin\git.exe",
        ]
        for c in candidates:
            if c and os.path.isfile(c):
                return c

    return None


def try_git_update(git_exe: str) -> bool:
    """Cập nhật phần mềm qua Git nếu có kho lưu trữ .git."""
    dot_git = os.path.join(BASE_DIR, ".git")
    if not os.path.isdir(dot_git):
        return False

    print("[*] Phát hiện kho Git cục bộ. Đang đồng bộ cập nhật qua Git...")
    try:
        # Cấu hình safe.directory
        run_cmd([git_exe, "config", "--global", "--add", "safe.directory", BASE_DIR], capture=True)

        # Đảm bảo remote origin trỏ đúng kho GitHub
        remotes = run_cmd([git_exe, "remote"], capture=True).stdout or ""
        if "origin" in remotes.split():
            run_cmd([git_exe, "remote", "set-url", "origin", TARGET_REPO], capture=True)
        else:
            run_cmd([git_exe, "remote", "add", "origin", TARGET_REPO], capture=True)

        print("[*] Đang kéo mã nguồn mới nhất (git pull origin main)...")
        token, _ = load_github_token()
        git_prefix: list[str] = []
        git_env: dict[str, str] | None = None

        fetch_res = None
        if token:
            tok_prefix, tok_env = _git_token_args(token)
            fetch_res = run_cmd([git_exe, *tok_prefix, "fetch", "origin", "main", "--tags"], capture=True, env=tok_env)
            if fetch_res.returncode == 0:
                git_prefix, git_env = tok_prefix, tok_env

        if fetch_res is None or fetch_res.returncode != 0:
            fetch_res = run_cmd([git_exe, "fetch", "origin", "main", "--tags"], capture=True)
            if fetch_res.returncode != 0:
                print("[!] Git fetch chưa thành công. Tự động chuyển sang tải trực tiếp từ GitHub...")
                return False

        pull_res = run_cmd([git_exe, *git_prefix, "pull", "origin", "main"], env=git_env)

        if pull_res.returncode != 0:
            print("[!] Phát hiện có thay đổi tệp cục bộ, đang lưu trữ tạm (stash)...")
            run_cmd([git_exe, "stash"])
            retry_pull = run_cmd([git_exe, *git_prefix, "pull", "origin", "main"], env=git_env)
            run_cmd([git_exe, "stash", "pop"], capture=True)
            if retry_pull.returncode != 0:
                print("[!] Git pull chưa thành công. Tự động chuyển sang tải trực tiếp từ GitHub...")
                return False

        return True
    except Exception as e:
        print(f"[!] Lỗi khi chạy lệnh Git: {e}")
        return False


def update_via_direct_download() -> bool:
    """Tải trực tiếp bản phát hành mới nhất từ GitHub qua ZIP (Zero-Git, không cần cài đặt Git)."""
    print("[*] Khởi động chế độ Cập nhật Trực tiếp (Zero-Git): Không cần cài đặt Git!")
    print("[*] Đang kết nối tới máy chủ GitHub để tải gói cập nhật mới nhất...")

    # Tạo SSL context an toàn, hỗ trợ cả các hệ thống Windows có chứng chỉ cũ
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    def _download_zip(url: str, auth_token: str | None = None) -> bytes:
        req_headers = {
            "User-Agent": "MuseAI-Updater/1.0",
            "Accept": "application/vnd.github+json" if auth_token else "application/vnd.github.v3+json, application/zip, */*",
        }
        if auth_token:
            req_headers["Authorization"] = f"Bearer {auth_token}"
            req_headers["X-GitHub-Api-Version"] = "2022-11-28"

        print(f"[*] Đang tải từ: {url} ...")
        req = urllib.request.Request(url, headers=req_headers)
        with urllib.request.urlopen(req, context=ctx, timeout=45) as resp:
            total_size = resp.getheader("Content-Length")
            total_bytes = int(total_size) if total_size and total_size.isdigit() else 0

            chunks = []
            downloaded = 0
            start_t = time.time()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                downloaded += len(chunk)
                if total_bytes > 0:
                    pct = int(downloaded * 100 / total_bytes)
                    mb = downloaded / (1024 * 1024)
                    total_mb = total_bytes / (1024 * 1024)
                    print(f"\r    -> Tiến độ: {mb:.2f} MB / {total_mb:.2f} MB ({pct}%)", end="", flush=True)
                else:
                    mb = downloaded / (1024 * 1024)
                    print(f"\r    -> Tiến độ: Đã tải {mb:.2f} MB", end="", flush=True)

            print()
            data = b"".join(chunks)
            if data:
                elapsed = time.time() - start_t
                print(f"[✓] Tải thành công ({len(data) / (1024 * 1024):.2f} MB) trong {elapsed:.1f}s!")
            return data

    token, token_src = load_github_token()
    attempts: list[tuple[str, str | None]] = []
    if token:
        print(f"[*] Phát hiện GitHub Read-only token ({token_src}) -> tải qua GitHub Zipball API...")
        attempts.append((GITHUB_API_ZIP_URL, token))
    else:
        attempts.extend((u, None) for u in GITHUB_ZIP_URLS)

    zip_data = None
    last_error = None
    saw_auth_error = False

    for url, auth_token in attempts:
        try:
            zip_data = _download_zip(url, auth_token)
            if zip_data:
                break
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (401, 403, 404):
                saw_auth_error = True
            print(f"\n[!] Thử tải từ nguồn này không thành công (HTTP {exc.code}: {exc.reason})...")
        except Exception as exc:
            last_error = exc
            print(f"\n[!] Thử tải từ nguồn này không thành công ({exc}), đang thử nguồn dự phòng...")

    if not zip_data and saw_auth_error:
        new_token = prompt_for_github_token(had_token=bool(token))
        if new_token:
            try:
                zip_data = _download_zip(GITHUB_API_ZIP_URL, new_token)
            except Exception as exc:
                last_error = exc
                print(f"\n[!] Tải bằng token mới thất bại: {exc}")

    if not zip_data:
        print(f"\n[LỖI] Không thể tải bản cập nhật từ GitHub: {last_error}")
        print(f"Vui lòng kiểm tra kết nối mạng hoặc GitHub Read-only PAT tại: {_get_token_file_path()}")
        return False

    # Giải nén gói cập nhật ra thư mục tạm
    temp_dir = tempfile.mkdtemp(prefix="museai_update_")
    zip_path = os.path.join(temp_dir, "update.zip")
    try:
        with open(zip_path, "wb") as f:
            f.write(zip_data)

        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(temp_dir)

        # File ZIP của GitHub thường chứa 1 thư mục gốc con: ví dụ MuseAI-main/
        subdirs = [d for d in os.listdir(temp_dir) if os.path.isdir(os.path.join(temp_dir, d)) and d != "__MACOSX"]
        if subdirs:
            source_root = os.path.join(temp_dir, subdirs[0])
        else:
            source_root = temp_dir

        print("[*] Đang ghi đè và áp dụng các tệp cập nhật mới...")
        updated_count = 0

        for root, dirs, files in os.walk(source_root):
            rel_dir = os.path.relpath(root, source_root)
            if rel_dir == ".":
                rel_dir = ""

            # Bỏ qua các thư mục bảo vệ
            top_dir = rel_dir.split(os.sep)[0] if rel_dir else ""
            if top_dir in PROTECTED_ITEMS:
                continue

            dest_dir = os.path.join(BASE_DIR, rel_dir) if rel_dir else BASE_DIR
            os.makedirs(dest_dir, exist_ok=True)

            for file_name in files:
                rel_file_path = os.path.join(rel_dir, file_name) if rel_dir else file_name

                # Bảo vệ an toàn dữ liệu người dùng (.env, data, logs)
                first_part = rel_file_path.split(os.sep)[0]
                if first_part in PROTECTED_ITEMS or file_name in PROTECTED_ITEMS:
                    continue
                if any(file_name.lower().endswith(ext) for ext in PROTECTED_EXTENSIONS):
                    continue
                if file_name.startswith("log.txt"):
                    continue

                src_file = os.path.join(root, file_name)
                dest_file = os.path.join(dest_dir, file_name)

                try:
                    if os.path.exists(dest_file):
                        # Xóa cờ Read-Only nếu có để tránh PermissionError trên Windows
                        os.chmod(dest_file, stat.S_IWRITE)
                    shutil.copy2(src_file, dest_file)
                    updated_count += 1
                except Exception as cp_err:
                    print(f"    [!] Bỏ qua file bận {rel_file_path}: {cp_err}")

        print(f"[✓] Đã cập nhật thành công {updated_count} tệp tin mới nhất từ GitHub!")
        return True

    finally:
        # Dọn dẹp thư mục tạm
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


def main():
    print("=" * 68)
    print("        MuseAI Video Studio Pro - Cập Nhật Phiên Bản Mới Nhất")
    print(f"        Kho lưu trữ: https://github.com/thincole/MuseAI")
    print("=" * 68)
    print()

    old_ver = get_version()
    print(f"[*] Phiên bản hiện tại trên máy: {old_ver}")
    print()

    success = False
    git_exe = find_git()
    dot_git = os.path.join(BASE_DIR, ".git")

    # Ưu tiên 1: Cập nhật qua Git nếu máy có cài đặt Git và thư mục là Git repo
    if git_exe and os.path.isdir(dot_git):
        success = try_git_update(git_exe)

    # Ưu tiên 2: Tự động tải trực tiếp từ GitHub (Zero-Git Mode) nếu không có Git hoặc Git lỗi
    if not success:
        success = update_via_direct_download()

    if not success:
        print()
        print("[X] TIẾN TRÌNH CẬP NHẬT THẤT BẠI!")
        print("Vui lòng kiểm tra lại kết nối mạng Internet và thử lại sau.")
        return 1

    new_ver = get_version()

    # Cập nhật các thư viện phụ thuộc trong requirements.txt nếu có
    if os.path.isfile(REQUIREMENTS_FILE):
        print()
        print("[*] Đang kiểm tra các thư viện phụ thuộc (pip install -r requirements.txt)...")
        try:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-r", REQUIREMENTS_FILE, "--quiet", "--no-warn-script-location"],
                cwd=BASE_DIR,
                check=False
            )
        except Exception as e:
            print(f"[!] Cảnh báo kiểm tra thư viện: {e}")

    # Tự kiểm tra và cài OpenVPN nếu máy chưa có (cài rồi thì bỏ qua ngay; không có winget -> tải trực tiếp MSI chính chủ)
    if sys.platform == "win32":
        def _has_ovpn() -> bool:
            return any(
                os.path.isfile(p)
                for p in (
                    r"C:\Program Files\OpenVPN\bin\openvpn.exe",
                    r"C:\Program Files (x86)\OpenVPN\bin\openvpn.exe",
                )
            ) or bool(shutil.which("openvpn"))

        if not _has_ovpn():
            if shutil.which("winget"):
                print()
                print("[*] Chưa thấy OpenVPN -> đang thử cài đặt qua winget...")
                try:
                    subprocess.run(
                        [
                            "winget", "install", "--id", "OpenVPNTechnologies.OpenVPN",
                            "-e", "--silent", "--accept-package-agreements", "--accept-source-agreements",
                        ],
                        check=False,
                    )
                except Exception as e:
                    print(f"[!] Cảnh báo cài OpenVPN qua winget: {e}")

            if not _has_ovpn():
                print()
                print("[*] Đang tải bộ cài OpenVPN 2.7.9 MSI chính chủ (không cần winget)...")
                msi_path = os.path.join(tempfile.gettempdir(), "OpenVPN-2.7.9-amd64.msi")
                msi_url = "https://swupdate.openvpn.org/community/releases/OpenVPN-2.7.9-I002-amd64.msi"
                try:
                    ctx_ovpn = ssl.create_default_context()
                    req_ovpn = urllib.request.Request(msi_url, headers={"User-Agent": "MuseAI-Updater/1.0"})
                    with urllib.request.urlopen(req_ovpn, context=ctx_ovpn, timeout=60) as resp, open(msi_path, "wb") as out_f:
                        shutil.copyfileobj(resp, out_f)
                    print("[*] Đang chạy cài đặt OpenVPN MSI (bấm Yes nếu Windows hỏi quyền Admin)...")
                    subprocess.run(
                        [
                            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                            f"Start-Process msiexec.exe -ArgumentList '/i','{msi_path}','/qn','/norestart' -Verb RunAs -Wait",
                        ],
                        check=False,
                    )
                    if _has_ovpn():
                        print("[✓] Đã cài đặt OpenVPN thành công!")
                    else:
                        print("[!] Cài OpenVPN chưa hoàn tất — kiểm tra quyền Administrator.")
                except Exception as e:
                    print(f"[!] Lỗi tải/cài OpenVPN MSI: {e}")
                finally:
                    try:
                        if os.path.isfile(msi_path):
                            os.unlink(msi_path)
                    except OSError:
                        pass

    print()
    print("=" * 68)
    print(" [✓] TIẾN TRÌNH CẬP NHẬT HOÀN TẤT THÀNH CÔNG!")
    print()
    print(f" Phiên bản trước    : {old_ver}")
    print(f" Phiên bản hiện tại : {new_ver}")
    print()
    print(" Bạn có thể khởi động lại phần mềm ngay bằng file: Chay_MESUAI.bat")
    print("=" * 68)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())

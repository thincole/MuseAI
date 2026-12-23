"""muse2api 配置。"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field

_DEFAULT_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    """自动加载项目根目录下的 .env 文件（不覆盖已存在的系统环境变量）。"""
    base = os.environ.get("MUSE2API_HOME") or _DEFAULT_BASE_DIR
    env_path = os.path.join(base, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_dotenv()


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _detect_chromium() -> str:
    """优先使用 MUSE2API_CHROMIUM；若未设置或路径不存在，则自动探测系统已安装的 Chromium/Chrome。"""
    configured = os.environ.get("MUSE2API_CHROMIUM", "").strip()
    if configured and (os.path.isfile(configured) or shutil.which(configured)):
        return configured
    candidates = [
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "chromium",
        "chromium-browser",
        "google-chrome",
        "chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for c in candidates:
        if os.path.isfile(c) or shutil.which(c):
            return c
    return configured or "chromium"


@dataclass
class Config:
    base_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME", _DEFAULT_BASE_DIR))
    host: str = field(default_factory=lambda: _env("MUSE2API_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(_env("MUSE2API_PORT", "18610")))

    # 浏览器
    chromium: str = field(default_factory=_detect_chromium)
    cdp_port: int = field(default_factory=lambda: int(_env("MUSE2API_CDP_PORT", "19210")))
    home_dir: str = field(default_factory=lambda: _env("MUSE2API_HOME_DIR", os.path.expanduser("~")))
    extra_path: str = field(default_factory=lambda: _env("MUSE2API_EXTRA_PATH", "/snap/bin"))
    site_url: str = field(default_factory=lambda: _env("MUSE2API_SITE", "https://muse.ai/"))
    login_wait: int = field(default_factory=lambda: int(_env("MUSE2API_LOGIN_WAIT", "60")))

    # 浏览器 profile 根目录。
    # 踩过的坑：snap 版 chromium 受 AppArmor 约束，只能读写 $HOME 下的路径。
    # 传 --user-data-dir=/opt/... 或 /tmp/... 不会报错，但会被静默忽略，
    # 浏览器回落到 ~/snap/chromium/common/chromium。
    # 所以必须落在 $HOME 下（不要用点开头的隐藏目录，snap 的 home 接口排除隐藏文件）。
    profile_root: str = field(
        default_factory=lambda: _env("MUSE2API_PROFILE_ROOT",
                                     os.path.join(os.path.expanduser("~"),
                                                  "muse2api-profiles")))

    # 鉴权（留空时 app 启动会自动生成随机 key 并写入 .env）
    api_key: str = field(default_factory=lambda: _env("MUSE2API_KEY", ""))

    # 对外地址（管理页面显示「接入地址」用；留空则页面用当前域名兜底）
    public_base: str = field(
        default_factory=lambda: _env("MUSE2API_PUBLIC_BASE", ""))

    # 允许跨域调用导入接口的来源（Cookie 助手脚本从 muse.ai 页面提交时用）
    cors_origins: str = field(
        default_factory=lambda: _env("MUSE2API_CORS_ORIGINS",
                                     "https://muse.ai,https://www.muse.ai"))

    # 生成
    image_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_IMAGE_TIMEOUT", "240")))
    video_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_VIDEO_TIMEOUT", "600")))
    chat_timeout: int = field(default_factory=lambda: int(_env("MUSE2API_CHAT_TIMEOUT", "300")))

    # 工具调用（function calling）协议适配开关，**默认关闭**。
    # 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"（原话：「我不会按这种 JSON
    # 格式输出'伪工具调用'」），强行注入协议反而会污染正常回答。
    # 所以默认只做「参数兼容」（客户端传 tools 不会 422），不注入、不解析。
    # 若目标模型行为有变，可设 MUSE2API_TOOL_PROTOCOL=1 打开这层适配再试。
    tool_protocol: bool = field(
        default_factory=lambda: _env("MUSE2API_TOOL_PROTOCOL", "0").strip() != "0")

    # 保活设置：是否对已禁用的账号执行自动保活，**默认关闭**。
    # 开启后，被管理员在后台手动禁用的账号仍会由后台守护进程执行自动保活与 VM 唤醒，
    # 保持会话活性不失效，但依然不会参与正常业务生图、生视频与对话轮转调度。
    keepalive_disabled_accounts: bool = field(
        default_factory=lambda: _env("MUSE2API_KEEPALIVE_DISABLED_ACCOUNTS", "0").strip() != "0")

    # Dọn thư mục data/media tự động (mặc định TẮT = 0 -> không xóa gì).
    # media_retention_days: xóa file cũ hơn N ngày. media_max_files: giữ tối đa N file mới nhất.
    media_retention_days: int = field(default_factory=lambda: int(_env("MUSE2API_MEDIA_RETENTION_DAYS", "0")))
    media_max_files: int = field(default_factory=lambda: int(_env("MUSE2API_MEDIA_MAX_FILES", "0")))

    # Dọn file tạm định kỳ cho máy cắm 24/7 (chỉ xóa file/thư mục rỗi quá ngưỡng tuổi & không bị khóa,
    # tuyệt đối bỏ qua file đang dùng bởi luồng render/FFmpeg/Chrome/tool khác và KHÔNG đụng out_dir/temp).
    temp_cleanup_interval_minutes: int = field(
        default_factory=lambda: int(_env("MUSE2API_TEMP_CLEANUP_INTERVAL_MIN", "60")))
    temp_cleanup_min_age_minutes: int = field(
        default_factory=lambda: int(_env("MUSE2API_TEMP_CLEANUP_AGE_MIN", "60")))
    temp_cleanup_include_system_temp: bool = field(
        default_factory=lambda: _env("MUSE2API_TEMP_CLEANUP_SYSTEM", "1").strip() != "0")
    temp_cleanup_orphan_media_hours: int = field(
        default_factory=lambda: int(_env("MUSE2API_TEMP_CLEANUP_MEDIA_HOURS", "6")))

    # Trình duyệt Anti-Detect & TTL (Tránh phát hiện bot & rò rỉ IP)
    browser_ttl_seconds: int = field(default_factory=lambda: int(_env("MUSE2API_BROWSER_TTL", "1800")))
    browser_max_tasks: int = field(default_factory=lambda: int(_env("MUSE2API_BROWSER_MAX_TASKS", "6")))
    browser_max_idle_sessions: int = field(default_factory=lambda: int(_env("MUSE2API_MAX_IDLE_SESSIONS", "0")))
    browser_idle_timeout_seconds: int = field(default_factory=lambda: int(_env("MUSE2API_IDLE_SESSION_TTL", "120")))
    browser_process_ttl_seconds: int = field(default_factory=lambda: int(_env("MUSE2API_PROCESS_TTL", "7200")))
    # Multi-Chrome Pool: 0 = tự động chọn số tiến trình Chrome theo RAM/CPU (tối đa 8 Chrome trên máy >=96GB, mỗi Chrome ~25 tab)
    chrome_instances: int = field(default_factory=lambda: int(_env("MUSE2API_CHROME_INSTANCES", "0")))
    tabs_per_chrome: int = field(default_factory=lambda: int(_env("MUSE2API_TABS_PER_CHROME", "25")))
    anti_detect: bool = field(default_factory=lambda: _env("MUSE2API_ANTI_DETECT", "1").strip() != "0")

    # Chế độ engine tạo video/ảnh/chat:
    # - "noise"            : 100% không dùng Chrome (giao thức Noise trực tiếp, ~0.2s CPU/video)
    # - "noise_va_vps"     : Hybrid cộng gộp Noise local/Hub + VPS Muse API song song
    # - "vps"              : Chỉ dùng VPS Muse API (không cần TK local/Hub hay VPN trên máy này)
    # - "noise_roi_chrome" : ưu tiên Noise, lỗi tạm/hết giờ tự lùi sang Chrome
    # - "chrome"           : dùng trình duyệt Chrome truyền thống
    engine_mode: str = field(default_factory=lambda: _env("MUSE2API_ENGINE_MODE", "noise").strip().lower())
    noise_ws_open_conc: int = field(default_factory=lambda: int(_env("MUSE_WS_OPEN_CONC", "48")))

    # Cổng VPS Muse độc lập (vd: https://api.kt18.shop)
    vps_url: str = field(default_factory=lambda: _env("MUSE_VPS_URL", "").strip())
    vps_api_key: str = field(default_factory=lambda: _env("MUSE_VPS_KEY", "").strip())
    vps_max_concurrency: int = field(default_factory=lambda: int(_env("MUSE_VPS_MAX_CONCURRENCY", "0") or 0))
    vps_timeout: int = field(default_factory=lambda: int(_env("MUSE_VPS_TIMEOUT", "300") or 300))

    @property
    def data_dir(self) -> str:
        return os.path.join(self.base_dir, "data")

    @property
    def media_dir(self) -> str:
        return os.path.join(self.data_dir, "media")

    @property
    def download_dir(self) -> str:
        return os.path.join(self.data_dir, "downloads")

    @property
    def profile_dir(self) -> str:
        """生成用浏览器 profile。"""
        return os.path.join(self.profile_root, "generate")

    @property
    def accounts_file(self) -> str:
        return os.path.join(self.data_dir, "accounts.json")

    @property
    def tasks_file(self) -> str:
        return os.path.join(self.data_dir, "tasks.json")

    def ensure_dirs(self):
        for d in (self.base_dir, self.data_dir, self.media_dir, self.download_dir,
                  self.profile_dir):
            os.makedirs(d, exist_ok=True)


CFG = Config()

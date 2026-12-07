"""Muse 生成引擎：用真实网页会话驱动 muse.ai 完成生图/生视频。

已验证流程：
  注入 cookie -> 打开 https://muse.ai/ -> 定位 textarea(placeholder=消息)
  -> Input.insertText 填入 -> 点「发送」
  -> 等待新的附件容器 [data-testid^=hatch-chat-attachment-presentation-]
  -> 从该容器内的 img/video 取 blob 字节 -> 落盘
"""
from __future__ import annotations

import base64
import io
import ipaddress
import mimetypes
import socket
import urllib.error
import urllib.parse
import urllib.request
import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
import uuid

from cdp import CDP, http_json

log = logging.getLogger("muse2api")

ATT_SEL = '[data-testid^="hatch-chat-attachment-presentation-"]'

# 远程参考图大小上限
MAX_REFERENCE_IMAGE_BYTES = 20 << 20

# Python 直连下载生成结果的大小上限（防止异常响应把内存吃满）
MAX_DIRECT_DOWNLOAD_BYTES = 1 << 30
# 经 CDP 分块取回 blob 时每次 Runtime.evaluate 读取的最大字节数
CDP_EXTRACT_CHUNK_BYTES = 8 << 20


# ---------------- SSRF 防护（远程参考图） ----------------
def _check_public_http_url(url: str) -> str | None:
    """校验 URL 只指向公网地址。合法返回 None，否则返回拒绝原因。

    解析主机名的全部地址，任一地址落在回环/私网/链路本地/保留/组播/非全局段即拒绝，
    防止调用方借参考图下载探测或访问服务器内网（SSRF）。
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "Không phân tích được URL"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "Chỉ cho phép URL http(s)"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "Cổng không hợp lệ"
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        return f"Phân giải tên miền thất bại ({type(exc).__name__})"
    if not infos:
        return "Phân giải tên miền thất bại"
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return "Phân giải ra địa chỉ không hợp lệ"
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified or not ip.is_global):
            return f"Địa chỉ đích {ip} không phải địa chỉ công cộng"
    return None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """每一跳重定向都重新做公网地址校验，避免 302 跳到内网绕过检查。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = _check_public_http_url(newurl)
        if why:
            raise urllib.error.URLError(f"Đích chuyển hướng bị từ chối: {why}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------- 聊天滚动容器查找（带缓存） ----------------
# 原实现每次都 querySelectorAll('*') + getComputedStyle 全量扫描，chat_stream 高频轮询时开销很大。
# 现在把找到的容器缓存在 window.__m2aScroller（不可枚举属性，{el, ts}），
# 只有缓存失效（节点已脱离 DOM / 不再可滚动 / 超过有效期）时才全量重扫；
# 有效期保证页面中途出现更大的滚动容器时最多 1.5s 后仍会切换过去，选取语义与原来一致
# （overflowY 为 auto/scroll 且 scrollHeight > clientHeight+100 中 scrollHeight 最大者）。
# 执行后局部变量 __sc 为滚动容器（可能为 null），并已滚到底部。
_SCROLLER_JS = (
    "var __sc=(function(){"
    "var now=Date.now();var c=window.__m2aScroller;"
    "if(c&&c.el&&c.el.isConnected&&(now-c.ts)<15000&&c.el.scrollHeight>c.el.clientHeight+50)return c.el;"
    "if(c&&!c.el&&(now-c.ts)<5000)return null;"
    "var best=null,bestH=0;"
    "var els=document.querySelectorAll('main,section,div');"
    "for(var i=0;i<els.length;i++){"
    "var e=els[i];"
    "if(e.clientHeight<120||e.scrollHeight<=e.clientHeight+100)continue;"
    "var ov=getComputedStyle(e).overflowY;"
    "if((ov==='auto'||ov==='scroll')&&e.scrollHeight>bestH){best=e;bestH=e.scrollHeight;}}"
    "var v={el:best,ts:now};"
    "try{Object.defineProperty(window,'__m2aScroller',{value:v,writable:true,configurable:true,enumerable:false});}"
    "catch(e){window.__m2aScroller=v;}"
    "return best;})();"
    "if(__sc&&(__sc.scrollTop+__sc.clientHeight<__sc.scrollHeight-20))__sc.scrollTop=__sc.scrollHeight;"
)

_SCROLL_BOTTOM_JS = (
    "(function(){"
    + _SCROLLER_JS +
    "var s=document.scrollingElement||document.body;"
    "if(s&&(s.scrollTop+s.clientHeight<s.scrollHeight-20))s.scrollTop=s.scrollHeight;"
    "if(!__sc){var el=document.querySelector('textarea');if(el)el.scrollIntoView({block:'end'});}"
    "return 1;})()"
)


# ---------------- 生成结果取字节（分块 CDP / Python 直连） ----------------
# 第 1 步：页面内 fetch 成 Blob，挂到 window 上一个唯一的不可枚举 key，只返回大小与 mime
_EXTRACT_PREP_JS = r"""
(async function(src, key){
  try{
    if(!src) return JSON.stringify({ok:false,err:'no-media-src'});
    var r = await fetch(src);
    if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
    var b = await r.blob();
    Object.defineProperty(window, key, {value:b, writable:true, configurable:true, enumerable:false});
    return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:src});
  }catch(e){
    return JSON.stringify({ok:false, err:String(e)});
  }
})(%s, %s)
"""

# 第 2 步：按 [start, end) 读取一个切片的 base64（每次 <= CDP_EXTRACT_CHUNK_BYTES）
_EXTRACT_SLICE_JS = r"""
(async function(key, start, end){
  try{
    var b = window[key];
    if(!b) return JSON.stringify({ok:false, err:'blob-missing'});
    var part = b.slice(start, end);
    var b64 = await new Promise(function(resolve, reject){
      var reader = new FileReader();
      reader.onloadend = function(){
        var res = reader.result || '';
        var comma = res.indexOf(',');
        resolve(comma >= 0 ? res.slice(comma + 1) : res);
      };
      reader.onerror = function(e){ reject(e); };
      reader.readAsDataURL(part);
    });
    return JSON.stringify({ok:true, b64:b64});
  }catch(e){
    return JSON.stringify({ok:false, err:String(e)});
  }
})(%s, %d, %d)
"""

# 第 3 步：释放 window 上的 Blob 引用
_EXTRACT_FREE_JS = "(function(k){try{delete window[k];}catch(e){}return 1;})(%s)"


def _parse_js_json(raw) -> dict:
    try:
        info = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return {"ok": False, "err": f"Phân tích thất bại {str(raw)[:150]}"}
    if not isinstance(info, dict):
        return {"ok": False, "err": f"Phân tích thất bại {str(raw)[:150]}"}
    return info


def _cdp_extract_media(page: CDP, src: str) -> dict:
    """经 CDP 分块取回页面内媒体字节。

    返回 {"ok": True, "data": bytes, "mime": str, "url": str} 或 {"ok": False, "err": str}。
    大文件不再一次性 base64 塞进单条 CDP 消息，而是每次最多读取 CDP_EXTRACT_CHUNK_BYTES。
    """
    key = "__m2aBlob_" + uuid.uuid4().hex
    try:
        info = _parse_js_json(page.js(_EXTRACT_PREP_JS % (json.dumps(src), json.dumps(key)),
                                      await_promise=True, timeout=600))
        if not info.get("ok"):
            return {"ok": False, "err": info.get("err", "không rõ")}
        try:
            size = int(info.get("size") or 0)
        except (TypeError, ValueError):
            return {"ok": False, "err": "blob-size-invalid"}
        if size > MAX_DIRECT_DOWNLOAD_BYTES:
            return {"ok": False, "err": f"blob-too-large ({size} bytes)"}
        buf = bytearray()
        off = 0
        while off < size:
            end = min(off + CDP_EXTRACT_CHUNK_BYTES, size)
            part = _parse_js_json(page.js(_EXTRACT_SLICE_JS % (json.dumps(key), off, end),
                                          await_promise=True, timeout=300))
            if not part.get("ok"):
                return {"ok": False, "err": part.get("err", "slice-failed")}
            chunk = base64.b64decode(part.get("b64") or "")
            if len(chunk) != end - off:
                return {"ok": False, "err": f"slice-size-mismatch {len(chunk)}/{end - off}"}
            buf += chunk
            off = end
        return {"ok": True, "data": bytes(buf), "mime": info.get("mime", "") or "",
                "url": info.get("url", "") or ""}
    finally:
        try:
            page.js(_EXTRACT_FREE_JS % json.dumps(key), timeout=20)
        except Exception:  # noqa: BLE001
            pass


def _page_cookie_header(page: CDP | None, url: str) -> str:
    """从浏览器读取该 URL 适用的 cookie（与浏览器自己请求时发送的一致）。"""
    if page is None:
        return ""
    try:
        msg = page.send("Network.getCookies", {"urls": [url]}, timeout=10)
    except Exception:  # noqa: BLE001
        return ""
    pairs = []
    for c in (msg.get("result", {}).get("cookies") or []):
        name = c.get("name")
        if name:
            pairs.append(f"{name}={c.get('value', '')}")
    return "; ".join(pairs)


def _http_download_media(url: str, proxies: dict | None, cookie_header: str = "",
                         timeout: int = 60) -> tuple[bytes | None, str]:
    """流式下载媒体，带大小上限与状态/类型校验。失败返回 (None, 原因)。"""
    import requests
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://muse.ai/",
        "Accept": "*/*",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    with requests.get(url, headers=headers, proxies=proxies, timeout=timeout, stream=True) as resp:
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code}"
        mime = resp.headers.get("content-type") or ""
        base_mime = mime.split(";", 1)[0].strip().lower()
        # 登录页/错误页不是媒体：交给 CDP 兜底，避免把 HTML 当成品保存
        if base_mime.startswith("text/") or base_mime in (
                "application/json", "application/xml", "application/xhtml+xml"):
            return None, f"Phản hồi không phải media ({base_mime})"
        try:
            clen = int(resp.headers.get("content-length") or 0)
        except ValueError:
            clen = 0
        if clen > MAX_DIRECT_DOWNLOAD_BYTES:
            return None, f"Vượt quá dung lượng tối đa ({clen} bytes)"
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=1 << 20):
            if not chunk:
                continue
            buf += chunk
            if len(buf) > MAX_DIRECT_DOWNLOAD_BYTES:
                return None, "Vượt quá dung lượng tối đa"
        if len(buf) <= 1024:
            return None, f"Nội dung quá nhỏ ({len(buf)} bytes)"
        return bytes(buf), mime

# 决定账号生死的核心 cookie（缺失或过期 = 会话失效）
ESSENTIAL_COOKIES = ("hatch_sess", "hatch_gw", "hatch_vml",
                     "hatch_native_auth_device")

STEALTH_JS = """
(function() {
    try {
        // 1. Gỡ bỏ dấu hiệu tự động hóa (WebDriver)
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
        delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;

        // 2. Giả lập đối tượng window.chrome chuẩn trình duyệt người dùng thật
        window.chrome = {
            runtime: {},
            loadTimes: function() {},
            csi: function() {},
            app: {}
        };

        // 3. Giả lập danh sách plugin tiêu chuẩn của Google Chrome Windows
        Object.defineProperty(navigator, 'plugins', {
            get: () => [
                { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                { name: 'Native Client', filename: 'internal-nacl-plugin', description: '' }
            ]
        });

        // 4. Cấu hình ngôn ngữ chuẩn người dùng
        Object.defineProperty(navigator, 'languages', {
            get: () => ['vi-VN', 'vi', 'en-US', 'en']
        });

        // 5. Cấu hình phần cứng chuẩn máy tính người dùng thật (8 CPU cores)
        Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
        Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });

        // 6. Giả lập Card đồ họa rời (NVIDIA RTX 3060) thay vì SwiftShader / Mesa của máy chủ ảo / Headless
        const getParameter = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function(param) {
            // UNMASKED_VENDOR_WEBGL
            if (param === 37445) return 'Google Inc. (NVIDIA)';
            // UNMASKED_RENDERER_WEBGL
            if (param === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)';
            return getParameter.apply(this, arguments);
        };
        if (typeof WebGL2RenderingContext !== 'undefined') {
            const getParam2 = WebGL2RenderingContext.prototype.getParameter;
            WebGL2RenderingContext.prototype.getParameter = function(param) {
                if (param === 37445) return 'Google Inc. (NVIDIA)';
                if (param === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)';
                return getParam2.apply(this, arguments);
            };
        }

        // 7. Khóa rò rỉ IP qua WebRTC (WebRTC IP Leak Guard)
        if (window.RTCPeerConnection) {
            const OrigRTC = window.RTCPeerConnection;
            window.RTCPeerConnection = function(cfg, ...rest) {
                if (cfg && cfg.iceServers) {
                    // Xóa các STUN công khai có thể làm lộ IP gốc thật ra ngoài proxy
                    cfg.iceServers = [];
                }
                const pc = new OrigRTC(cfg, ...rest);
                return pc;
            };
            window.RTCPeerConnection.prototype = OrigRTC.prototype;
        }

        // 8. Quyền thông báo
        const originalQuery = window.navigator.permissions.query;
        window.navigator.permissions.query = (parameters) => (
            parameters.name === 'notifications' ?
                Promise.resolve({ state: Notification.permission }) :
                originalQuery(parameters)
        );
    } catch(e) {}
})();
"""


class MuseAuthError(RuntimeError):
    pass


class MuseGenerationError(RuntimeError):
    pass


class MuseVMUnavailableError(MuseGenerationError):
    """Máy ảo Muse của tài khoản không nhận prompt / không mở được phiên — dùng để cho tài khoản nghỉ (cooldown)."""


class MuseAccountDisconnectedError(MuseGenerationError):
    """Muse hiện "Muse is disconnected ... Submit a feedback ticket to reconnect" = TK bị Muse khoá bảo vệ.
    Đổi IP/proxy không cứu được; luồng phải bỏ TK này ngay và dùng TK khác (không tính là 1 lần thử của sản phẩm).
    Cũng dùng cho màn hình "Something went wrong" (phiên TK hỏng). Thuộc tính kind: "disconnected" | "wrong"."""
    kind = "disconnected"


# Để trình duyệt tự quản lý kết nối VM như người dùng thật: không bơm cookie hatch_gw (token cổng VM) lấy từ
# Python vào trình duyệt và không gọi /api/hatch/vm/wake từ Python khi mở phiên (trang muse.ai tự xin token + tự
# đánh thức VM). Log 09/10: 4/5 TK luôn render được KHÔNG có hatch_gw, 57/58 TK luôn kẹt "Connecting..." CÓ hatch_gw.
# Muốn quay lại cách cũ: đặt MUSE2API_BROWSER_MANAGES_VM=0 trong .env.
BROWSER_MANAGES_VM = os.environ.get("MUSE2API_BROWSER_MANAGES_VM", "1").strip() != "0"
_BROWSER_SKIP_COOKIES = ("hatch_gw",)


def _detect_total_ram_gb() -> float:
    """Đọc tổng RAM máy (GB) để tự quyết định số tiến trình Chrome tối đa trong Multi-Chrome Pool."""
    try:
        import psutil
        return psutil.virtual_memory().total / (1024 ** 3)
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes
            class _MemStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            st = _MemStatus()
            st.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                return st.ullTotalPhys / (1024 ** 3)
        except Exception:
            pass
    try:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / (1024 ** 3)
    except Exception:
        return 16.0


def _auto_chrome_instances(tabs_per_chrome: int = 25) -> int:
    """Tính số tiến trình Chrome tối ưu theo cấu hình máy (mỗi Chrome ~25 tab cho mượt IPC, lazy-start khi tải vượt ngưỡng)."""
    total_gb = _detect_total_ram_gb()
    cpu = os.cpu_count() or 4
    reserve = max(6.0, total_gb * 0.1)
    hw_max = max(1, min(int((total_gb - reserve) / 0.5), int(cpu * 2.25)))
    # Giới hạn cứng theo RAM vật lý: 16GB->1, 32GB->2, 64GB->4, >=96GB (128GB)->8 Chrome (gánh 150-200 tab mượt)
    if total_gb < 24.0:
        ram_shard_cap = 1
    elif total_gb < 48.0:
        ram_shard_cap = 2
    elif total_gb < 96.0:
        ram_shard_cap = 4
    else:
        ram_shard_cap = 8
    needed = max(1, (hw_max + max(12, tabs_per_chrome) - 1) // max(12, tabs_per_chrome))
    return max(1, min(8, ram_shard_cap, needed))


def _auto_max_idle_sessions() -> int:
    """Tự co giãn số tab ấm giữ sẵn trong RAM theo tổng RAM máy.
    Từ khi có StaticCache (mở tab mới ~0.5s), không cần giữ 36-64 tab rảnh ngốn CPU nền."""
    total_gb = _detect_total_ram_gb()
    if total_gb >= 96.0:
        return 24
    if total_gb >= 48.0:
        return 16
    if total_gb >= 24.0:
        return 12
    return 8


def _find_free_cdp_port(preferred: int) -> int:
    """Ưu tiên cổng preferred; nếu cổng bị ứng dụng khác chiếm thì lấy cổng trống kế tiếp."""
    import socket
    for p in range(preferred, preferred + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _ChromeShard:
    """Một tiến trình Chrome CDP độc lập trong Multi-Chrome Pool (profile riêng, cổng CDP riêng, khóa riêng)."""

    def __init__(self, index: int, cdp_port: int, profile_dir: str):
        self.index = index
        self.cdp_port = cdp_port
        self.profile_dir = profile_dir
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self.lock = threading.Lock()
        self.start_lock = threading.Lock()
        self.active_contexts = 0
        self.last_active_at = time.time()
        self.started_at = 0.0
        self._log = None
        self._data_dir = ""
        self._static_cache = None

    def attach_static_cache(self, target_id: str, proxy_url: str | None = None) -> bool:
        """Gắn bộ đệm tài nguyên tĩnh (/_next/static/*, /images/*) qua CDP Fetch riêng của shard."""
        if not target_id or not self._data_dir:
            return False
        try:
            from static_cache import ShardStaticCache, get_global_static_cache
            if self._static_cache is None or self._static_cache.cdp_port != self.cdp_port:
                if self._static_cache is not None:
                    try:
                        self._static_cache.close()
                    except Exception:
                        pass
                cache = get_global_static_cache(self._data_dir)
                self._static_cache = ShardStaticCache(self.cdp_port, cache)
            return self._static_cache.attach_target(target_id, proxy_url=proxy_url)
        except Exception as exc:  # noqa: BLE001
            log.debug("StaticCache attach skipped on shard #%d: %s", self.index, exc)
            return False

    def detach_static_cache(self, target_id: str | None) -> None:
        if not target_id or self._static_cache is None:
            return
        try:
            self._static_cache.detach_target(target_id)
        except Exception:  # noqa: BLE001
            pass

    def debug_url(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}/json/version"

    def is_running(self) -> bool:
        if self.browser is None:
            return False
        ws = getattr(self.browser, "ws", None)
        if ws is not None and not getattr(ws, "connected", True):
            return False
        return bool(self.proc is None or self.proc.poll() is None)

    def start(self, cfg, allow_orphan_kill: bool = False, kill_fn=None):
        with self.start_lock:
            self._data_dir = getattr(cfg, "data_dir", "") or self._data_dir
            if self.is_running():
                return
            # Đóng kết nối cũ nếu tiến trình trước vừa chết
            if self._static_cache is not None:
                try:
                    self._static_cache.close()
                except Exception:
                    pass
                self._static_cache = None
            if self.browser is not None:
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
                self.active_contexts = 0

            # Thử tái sử dụng CDP đang khỏe sẵn trên đúng cổng của shard này
            if not self.proc:
                try:
                    v = http_json(self.debug_url(), timeout=1)
                    if v and "webSocketDebuggerUrl" in v:
                        self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                        self.last_active_at = time.time()
                        self.started_at = self.last_active_at
                        # Dọn sạch toàn bộ BrowserContext mồ côi còn sót từ tiến trình app trước khi restart
                        purged = self.purge_orphan_contexts(keep_bc_ids=set(), force_all=True)
                        if purged:
                            log.info("🧹 [Multi-Chrome] Đã dọn %d BrowserContext mồ côi khi nối lại Chrome Shard #%d (:%d)",
                                     purged, self.index, self.cdp_port)
                        return
                except Exception:
                    pass
                if allow_orphan_kill and callable(kill_fn):
                    kill_fn()
                elif self.index > 0:
                    # Shard phụ: nếu cổng mặc định bị tiến trình khác giữ thì chuyển sang cổng trống
                    self.cdp_port = _find_free_cdp_port(self.cdp_port)

            os.makedirs(self.profile_dir, exist_ok=True)
            for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
                lp = os.path.join(self.profile_dir, lock_name)
                if os.path.exists(lp) or os.path.islink(lp):
                    try:
                        os.unlink(lp)
                    except Exception:
                        pass

            env = dict(os.environ)
            env.setdefault("HOME", cfg.home_dir)
            env["PATH"] = (cfg.extra_path + os.pathsep + env.get("PATH", "")) if cfg.extra_path else env.get("PATH", "")
            args = [
                cfg.chromium,
                "--headless=new", "--no-sandbox", "--disable-gpu",
                "--disable-dev-shm-usage", "--disable-background-networking",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--disable-ipc-flooding-protection",
                "--no-first-run", "--no-default-browser-check",
                "--disable-extensions",
                "--disable-component-extensions-with-background-pages",
                "--disable-default-apps",
                "--disable-sync",
                "--disk-cache-size=67108864",
                "--media-cache-size=67108864",
                "--disable-gpu-shader-disk-cache",
                "--autoplay-policy=no-user-gesture-required",
                "--mute-audio",
                "--disable-smooth-scrolling",
                "--window-size=1440,900",
                f"--remote-debugging-port={self.cdp_port}",
                f"--remote-allow-origins=http://127.0.0.1:{self.cdp_port},"
                f"http://localhost:{self.cdp_port}",
                f"--user-data-dir={self.profile_dir}",
                "--disable-blink-features=AutomationControlled",
                "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--force-webrtc-ip-handling-policy",
                "--disable-features=IsolateOrigins,site-per-process,WebUIOmniboxPopup,OmniboxPopupWebUI,WebUIInProcessResourceLoading,TopChromeWebUI,WebUIOmniboxAimPopup,OmniboxAimPopup,WebUIOmniboxFullPopup,AimEnabled,OmniboxPopupAim,ContextualSearchbox,Composebox",
                "--lang=en-US,en",
                "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "about:blank",
            ]

            os.makedirs(cfg.data_dir, exist_ok=True)
            log_name = "chromium.log" if self.index == 0 else f"chromium_shard{self.index}.log"
            try:
                if self._log:
                    self._log.close()
            except Exception:
                pass
            self._log = open(os.path.join(cfg.data_dir, log_name), "ab", buffering=0)
            cwd_dir = cfg.home_dir if (cfg.home_dir and os.path.isdir(cfg.home_dir)) else None
            popen_kw = {}
            if os.name == "nt":
                popen_kw["creationflags"] = (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
                                             | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
            self.proc = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT,
                                         env=env, cwd=cwd_dir, **popen_kw)
            last = None
            for _ in range(90):
                try:
                    v = http_json(self.debug_url(), timeout=2)
                    self.browser = CDP(v["webSocketDebuggerUrl"], timeout=180)
                    self.active_contexts = 0
                    self.last_active_at = time.time()
                    self.started_at = self.last_active_at
                    log.info("🚀 [Multi-Chrome] Đã khởi động Chrome Shard #%d trên CDP :%d (profile: %s)",
                             self.index, self.cdp_port, os.path.basename(self.profile_dir))
                    return
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    time.sleep(0.5 if self.index > 0 else 1.0)
            raise MuseGenerationError(f"Chromium Shard #{self.index} khởi động thất bại: {last}")

    def create_context_and_target(self, bc_params: dict) -> tuple[str, str]:
        with self.lock:
            if not self.browser:
                raise CDPError(f"Chrome Shard #{self.index} chưa kết nối CDP")
            res_bc = self.browser.send("Target.createBrowserContext", bc_params)
            bc_id = res_bc["result"]["browserContextId"]
            try:
                res_tgt = self.browser.send("Target.createTarget", {"url": "about:blank", "browserContextId": bc_id})
                target_id = res_tgt["result"]["targetId"]
            except Exception:
                try:
                    self.browser.send("Target.disposeBrowserContext", {"browserContextId": bc_id})
                except Exception:
                    pass
                raise
            self.active_contexts += 1
            self.last_active_at = time.time()
            return bc_id, target_id

    def dispose_context(self, bc_id: str, target_id: str | None = None) -> None:
        if target_id:
            self.detach_static_cache(target_id)
        with self.lock:
            self.active_contexts = max(0, self.active_contexts - 1)
            self.last_active_at = time.time()
            if self.browser and bc_id:
                try:
                    self.browser.send("Target.disposeBrowserContext", {"browserContextId": bc_id}, timeout=10)
                except CDPError as exc:
                    log.debug("disposeBrowserContext #%d (%s): %s", self.index, bc_id[:8], exc)
                    if "đã ngắt" in str(exc):
                        self.browser = None
                        self.active_contexts = 0
                except Exception as exc:  # noqa: BLE001
                    log.debug("disposeBrowserContext #%d (%s): %s", self.index, bc_id[:8], exc)

    def purge_orphan_contexts(self, keep_bc_ids: set[str], force_all: bool = False) -> int:
        """Tự động quét và hủy mọi BrowserContext mồ côi trên Chrome Shard (không nằm trong pool và
        không có target đang attached) để chống rò rỉ renderer/RAM khi chạy dài ngày hoặc sau restart."""
        disposed = 0
        with self.lock:
            if not self.browser:
                return 0
            try:
                res_bc = self.browser.send("Target.getBrowserContexts", timeout=10)
                ctxs = list((res_bc.get("result") or {}).get("browserContextIds") or [])
                attached_bcs: set[str] = set()
                if not force_all and ctxs:
                    res_t = self.browser.send("Target.getTargets", timeout=10)
                    for t in (res_t.get("result") or {}).get("targetInfos") or []:
                        if t.get("attached") and t.get("browserContextId"):
                            attached_bcs.add(t["browserContextId"])
                for bc in ctxs:
                    if not force_all and (bc in keep_bc_ids or bc in attached_bcs):
                        continue
                    try:
                        self.browser.send("Target.disposeBrowserContext", {"browserContextId": bc}, timeout=10)
                        disposed += 1
                    except CDPError as exc:
                        if "đã ngắt" in str(exc):
                            self.browser = None
                            self.active_contexts = 0
                            return disposed
                    except Exception:  # noqa: BLE001
                        pass
                # Đồng bộ lại bộ đếm active_contexts theo đúng số context thật trên Chrome
                self.active_contexts = max(0, len(ctxs) - disposed)
            except CDPError as exc:
                if "đã ngắt" in str(exc):
                    self.browser = None
                    self.active_contexts = 0
            except Exception:  # noqa: BLE001
                pass
        return disposed

    def stop(self) -> None:
        import sys
        with self.start_lock:
            if self._static_cache is not None:
                try:
                    self._static_cache.close()
                except Exception:
                    pass
                self._static_cache = None
            if self.browser is not None:
                try:
                    self.browser.close()
                except Exception:
                    pass
                self.browser = None
            if self.proc is not None:
                pid = self.proc.pid
                try:
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                                       capture_output=True, timeout=5)
                    else:
                        self.proc.terminate()
                        self.proc.wait(timeout=5)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
                self.proc = None
            if self._log is not None:
                try:
                    self._log.close()
                except Exception:
                    pass
                self._log = None
            self.active_contexts = 0


class MuseEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tabs_per_chrome = max(12, min(60, int(getattr(cfg, "tabs_per_chrome", 25) or 25)))
        cfg_shards = int(getattr(cfg, "chrome_instances", 0) or 0)
        self.max_chrome_instances = (
            max(1, min(12, cfg_shards)) if cfg_shards > 0 else _auto_chrome_instances(self.tabs_per_chrome)
        )
        self._shards_lock = threading.Lock()
        primary = _ChromeShard(0, int(cfg.cdp_port), cfg.profile_dir)
        self._shards: list[_ChromeShard] = [primary]
        self.proc: subprocess.Popen | None = None
        self.browser: CDP | None = None
        self.page: CDP | None = None
        self.current_acc_id: str | None = None
        self._last_http_renew: dict[str, float] = {}
        self._log = None
        # Giữ tương thích ngược với caller/test cũ: _browser_lock trỏ vào khóa của Shard #0
        self._browser_lock = primary.lock
        # Khóa: mã TK (ô 0) hoặc "mãTK#i" (ô i) khi 1 TK chạy nhiều video cùng lúc — xem _slot_keys
        self._session_pool: dict[str, "MuseWorkerSession"] = {}
        self.max_jobs_per_account = 1
        self._pool_lock = threading.Lock()
        self._inflight_bc_ids: set[str] = set()
        self._last_orphan_sweep_ts = 0.0
        self._watchdog_started = False
        self.proc_started_at = time.time()
        self.browser_ttl_seconds = int(getattr(cfg, "browser_ttl_seconds", 1800))
        self.browser_max_tasks = int(getattr(cfg, "browser_max_tasks", 5))
        cfg_idle = int(getattr(cfg, "browser_max_idle_sessions", 0) or 0)
        self.browser_max_idle_sessions = cfg_idle if cfg_idle > 0 else _auto_max_idle_sessions()
        self.browser_idle_timeout_seconds = max(30, int(getattr(cfg, "browser_idle_timeout_seconds", 120)))
        os.makedirs(cfg.profile_dir, exist_ok=True)

    def _ensure_health_watchdog(self) -> None:
        """Luồng nền tự động dọn tab rảnh và BrowserContext mồ côi mỗi 120s (chạy kể cả khi UI tắt/nhàn rỗi)."""
        with self._pool_lock:
            if self._watchdog_started:
                return
            self._watchdog_started = True

        def _loop():
            while True:
                time.sleep(120.0)
                try:
                    self.evict_idle_sessions()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.purge_orphan_contexts(min_interval_s=90.0)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(target=_loop, daemon=True, name="chrome-health-watchdog").start()

    def purge_orphan_contexts(self, min_interval_s: float = 120.0) -> int:
        """Quét toàn bộ Chrome Shard đang chạy để hủy BrowserContext mồ côi (attached=False & ngoài pool)."""
        now = time.time()
        if min_interval_s > 0 and (now - getattr(self, "_last_orphan_sweep_ts", 0.0)) < min_interval_s:
            return 0
        self._last_orphan_sweep_ts = now
        with self._pool_lock:
            keep = {s.bc_id for s in self._session_pool.values() if getattr(s, "bc_id", None)}
            keep |= set(getattr(self, "_inflight_bc_ids", ()))
        with self._shards_lock:
            shards = [s for s in self._shards if s.is_running()]
        total = 0
        for sh in shards:
            try:
                n = sh.purge_orphan_contexts(keep_bc_ids=keep, force_all=False)
                if n:
                    total += n
                    log.info("🧹 [Auto-GC] Đã hủy %d BrowserContext mồ côi trên Chrome Shard #%d (:%d)",
                             n, sh.index, sh.cdp_port)
            except Exception:  # noqa: BLE001
                pass
        return total

    # ---------------- 浏览器生命周期 (Multi-Chrome Pool) ----------------
    def _debug_url(self):
        return self._shards[0].debug_url()

    def _sync_primary_refs(self):
        s0 = self._shards[0]
        self.proc = s0.proc
        self.browser = s0.browser
        self._log = s0._log

    def start(self):
        self._ensure_health_watchdog()
        s0 = self._shards[0]
        if s0.is_running():
            self._sync_primary_refs()
            return
        # Chỉ dọn Chrome mồ côi khi chưa có shard nào khác đang chạy
        any_other_running = any(s.is_running() for s in self._shards[1:])
        s0.start(self.cfg, allow_orphan_kill=not any_other_running, kill_fn=self.kill_orphaned_chromes)
        self._sync_primary_refs()

    def _acquire_shard_for_new_session(self) -> _ChromeShard:
        """Chọn tiến trình Chrome ít tải nhất; tự mở thêm Chrome Shard mới (lazy-start) khi các Chrome hiện tại
        đã đạt ~80% sức chứa (~32 tab/Chrome) để tránh nghẽn IPC/CPU trên 1 Chrome duy nhất."""
        self.start()
        scale_at = max(10, int(self.tabs_per_chrome * 0.75))
        shard_to_start: _ChromeShard | None = None
        with self._shards_lock:
            running = [s for s in self._shards if s.is_running()]
            best = min(running, key=lambda s: (s.active_contexts, s.index)) if running else self._shards[0]
            if best.active_contexts >= scale_at and len(self._shards) < self.max_chrome_instances:
                # Ưu tiên khởi động lại shard đã khai báo nhưng đang dừng trước, rồi mới tạo shard mới
                stopped = next((s for s in self._shards if not s.is_running()), None)
                if stopped is not None:
                    shard_to_start = stopped
                else:
                    idx = len(self._shards)
                    port = int(self.cfg.cdp_port) + idx
                    prof = os.path.join(self.cfg.profile_root, f"generate_shard{idx}")
                    shard_to_start = _ChromeShard(idx, port, prof)
                    self._shards.append(shard_to_start)
            elif best.active_contexts >= scale_at:
                stopped = next((s for s in self._shards if not s.is_running()), None)
                if stopped is not None:
                    shard_to_start = stopped

        if shard_to_start is not None:
            try:
                shard_to_start.start(self.cfg, allow_orphan_kill=False)
                if shard_to_start.index == 0:
                    self._sync_primary_refs()
            except Exception as exc:  # noqa: BLE001
                log.warning("⚠️ [Multi-Chrome] Không mở thêm được Chrome Shard #%d (%s) -> dùng tạm shard hiện có",
                            shard_to_start.index, exc)

        with self._shards_lock:
            running = [s for s in self._shards if s.is_running()]
            if not running:
                running = [self._shards[0]]
            return min(running, key=lambda s: (s.active_contexts, s.index))

    def shard_stats(self) -> dict:
        """Thống kê toàn bộ các tiến trình Chrome trong Multi-Chrome Pool."""
        with self._shards_lock:
            items = [
                {
                    "index": s.index,
                    "port": s.cdp_port,
                    "running": s.is_running(),
                    "contexts": s.active_contexts,
                }
                for s in self._shards
            ]
        running_n = sum(1 for x in items if x["running"])
        return {
            "max_shards": self.max_chrome_instances,
            "running_shards": running_n,
            "tabs_per_chrome": self.tabs_per_chrome,
            "total_capacity": self.max_chrome_instances * self.tabs_per_chrome,
            "shards": items,
        }

    def kill_orphaned_chromes(self):
        """Quét và tiêu diệt triệt để tất cả tiến trình Chrome mồ côi (zombie) thuộc về MuseAI để không chiếm RAM."""
        import sys
        if sys.platform == "win32":
            try:
                cmd = (
                    f"Get-CimInstance Win32_Process -Filter \"Name = 'chrome.exe'\" | "
                    f"Where-Object {{ $_.CommandLine -like '*muse2api-profiles*' -or $_.CommandLine -like '*{self.cfg.cdp_port}*' }} | "
                    f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}"
                )
                subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                               capture_output=True, timeout=8)
            except Exception as e:
                log.warning("Dọn dẹp chrome mồ côi thất bại: %s", e)

    def stop(self):
        """Dừng toàn bộ phiên làm việc và đóng sạch sẽ toàn bộ cây tiến trình Chromium của mọi Shard."""
        self.close_all_sessions()
        if self.page:
            try:
                self.page.close()
            except Exception:
                pass
            self.page = None
        with self._shards_lock:
            shards = list(self._shards)
        for s in shards:
            try:
                s.stop()
            except Exception:
                pass
        self.browser = None
        self.proc = None
        self._log = None
        # Dọn dẹp dứt điểm các tiến trình con còn sót lại
        self.kill_orphaned_chromes()

    # ---------------- 页面 ----------------
    def _open_page(self):
        import requests
        try:
            pages = requests.get(f"http://127.0.0.1:{self.cfg.cdp_port}/json/list", timeout=3).json()
            for p in pages:
                if p.get("type") == "page":
                    pid = p.get("id")
                    if pid:
                        requests.get(f"http://127.0.0.1:{self.cfg.cdp_port}/json/close/{pid}", timeout=2)
        except Exception:
            pass

        tgt = requests.put(
            f"http://127.0.0.1:{self.cfg.cdp_port}/json/new?about:blank",
            timeout=10).json()
        page = CDP(tgt["webSocketDebuggerUrl"], timeout=180)
        # Chỉ bật Page (cần cho script chống phát hiện). KHÔNG bật Network/Runtime: code không dùng sự kiện của chúng,
        # mà trang Muse đẩy về liên tục (khung websocket, request...) -> mỗi lệnh CDP phải giải mã cả đống sự kiện
        # tồn đọng, làm app ngốn CPU khi chạy nhiều luồng. Cookie / evaluate / screenshot không cần các domain này.
        page.send("Page.enable")
        page.send("Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS})
        page.send("Browser.setDownloadBehavior",
                  {"behavior": "allow", "downloadPath": self.cfg.download_dir})
        return page

    @staticmethod
    def renew_session_http(cookies: dict, expires: dict | None = None,
                           wake_vm: bool = True, proxy_url: str | None = None) -> dict:
        """Trực tiếp gọi muse.ai/api/session để gia hạn cookie và đánh thức VM."""
        import requests
        cur_cookies = dict(cookies or {})
        cur_exp = dict(expires or {})
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/thread/new",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v),
        }
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        try:
            r = requests.get("https://muse.ai/api/session", headers=headers,
                             timeout=15, allow_redirects=False, proxies=proxies)
        except requests.RequestException as exc:
            # 不回显请求内容：异常可能包含带凭据的代理 URL。
            raise MuseGenerationError(
                f"/api/session lỗi kết nối mạng ({type(exc).__name__}); hãy kiểm tra mạng/proxy của máy chủ rồi thử lại") from None
        if r.status_code == 401:
            raise MuseAuthError("Xác thực phiên thất bại (/api/session HTTP 401), hãy đăng nhập lại trên trang chính thức rồi nhập lại cookie")
        if r.status_code != 200:
            hint = ("Truy cập bị từ chối, hãy kiểm tra IP ra/khu vực/giới hạn truy cập của máy chủ; không thể kết luận cookie đã hỏng"
                    if r.status_code == 403 else "Yêu cầu tới máy chủ gốc chưa thành công, hãy thử lại sau và kiểm tra mạng máy chủ")
            raise MuseGenerationError(f"/api/session HTTP {r.status_code}: {hint}")
        try:
            sj = r.json()
        except ValueError:
            raise MuseGenerationError("/api/session HTTP 200 trả về không phải JSON; chưa xác nhận được trạng thái phiên") from None
        for c in r.cookies:
            if c.value:
                cur_cookies[c.name] = c.value
            if c.expires:
                cur_exp[c.name] = int(float(c.expires))
        if not isinstance(sj, dict) or sj.get("status") != "assigned":
            if not cur_cookies.get("hatch_vml") or sj.get("status") in ("unauthenticated", "logged_out", "unauthorized", None):
                raise MuseAuthError("Thiếu cookie máy ảo (hatch_vml) hoặc chưa hoàn tất đăng nhập (/api/session không trả về phiên assigned) — cần lấy lại cookie mới")
            raise MuseGenerationError("/api/session HTTP 200 không trả về phiên assigned; hãy kiểm tra trạng thái tài khoản/không gian làm việc trên trang chính thức")
        vm_id = sj.get("vm_id")
        vm_state = sj.get("vm_state")
        wake_ok = False
        if wake_vm and vm_id and vm_state != "DISABLED":
            try:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cur_cookies.items() if v)
                rw = requests.post("https://muse.ai/api/hatch/vm/wake", headers=headers, json={
                    "vm_id": vm_id,
                    "retry_count": 0,
                    "connect_attempt_id": str(uuid.uuid4()),
                }, timeout=10, proxies=proxies)
                wake_ok = rw.status_code == 200
            except Exception:
                pass
        return {
            "ok": sj.get("status") == "assigned",
            "status": sj.get("status"),
            "vm_id": vm_id,
            "vm_state": vm_state,
            "wake_ok": wake_ok,
            "cookies": cur_cookies,
            "cookies_exp": cur_exp,
        }

    def _apply_cookies(self, page: CDP, cookies: dict, expires: dict | None = None):
        """注入 cookie。彻底清空旧账号 cookie 保证隔离，且绝不传入过去时间的 expires 防止 Chromium 丢弃 hatch_vml。"""
        try:
            page.send("Network.clearBrowserCookies")
        except Exception:
            pass
        now = time.time()
        for name, value in cookies.items():
            if not value:
                continue
            exp = (expires or {}).get(name)
            try:
                exp_val = float(exp) if exp and float(exp) > now + 3600 else (now + 7 * 86400)
            except (TypeError, ValueError):
                exp_val = now + 7 * 86400
            for dom in (".muse.ai", "muse.ai"):
                params = {
                    "name": name,
                    "value": value,
                    "domain": dom,
                    "path": "/",
                    "secure": True,
                    "expires": exp_val,
                }
                try:
                    page.send("Network.setCookie", params)
                except Exception:  # noqa: BLE001
                    pass

    def read_cookies(self, page: CDP | None = None) -> dict[str, dict]:
        """从当前页面读回 cookie（**包含 httpOnly**，这是网页 JS 做不到的）。

        返回 {name: {"value":..., "expires": unix秒 或 -1}}。
        用途：muse.ai 在访问时会续期部分 cookie，生成完读回来写进账号池，
        账号就不容易过期。
        """
        target_page = page or self.page
        if not target_page:
            return {}
        try:
            msg = target_page.send("Network.getCookies",
                                   {"urls": [self.cfg.site_url]}, timeout=20)
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict] = {}
        for c in (msg.get("result", {}).get("cookies") or []):
            name = c.get("name")
            if not name:
                continue
            try:
                exp = int(float(c.get("expires", -1)))
            except (TypeError, ValueError):
                exp = -1
            out[name] = {"value": c.get("value", ""), "expires": exp}
        return out

    def _wait_ws_ready(self, page: CDP, timeout: float = 15.0) -> bool:
        """等待 muse.ai 页面完成 React hydration 且不再处于 Connecting... 状态。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st = page.js("""(function(){
                    if (document.readyState !== 'complete') return 'loading';
                    var btns = Array.from(document.querySelectorAll('button'));
                    var cont = btns.find(function(b){
                        var t = (b.innerText || '').trim().toLowerCase();
                        return t === 'continue' || t === 'tiếp tục' || t === 'get started';
                    });
                    if (cont) cont.click();
                    if (!document.querySelector('textarea')) return 'no-ta';
                    var h = document.querySelector('[data-hatch-shell-hydration-state]');
                    if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return 'hydrating';
                    var b = document.body ? (document.body.innerText || '') : '';
                    if (b.indexOf('Connecting...') !== -1) return 'connecting';
                    return 'ready';
                })()""")
                if st == "ready":
                    return True
            except Exception:
                pass
            time.sleep(0.08)
        return False

    def reset_thread(self, for_chat: bool = False):
        """关闭残留弹窗并确保处于干净会话且 WebSocket 已就绪。
        对于纯文本对话（for_chat=True），若当前热页面无附件、无卡死且气泡数较少，直接复用现有热连接以实现 2s 级秒回。"""
        if not self.page:
            return
        try:
            needs_nav = self.page.js("""(function(forChat){
                var btns = Array.from(document.querySelectorAll('button'));
                var cont = btns.find(function(b){
                    var t = (b.innerText || '').trim().toLowerCase();
                    return t === 'continue' || t === 'tiếp tục' || t === 'get started';
                });
                if (cont) cont.click();

                var d = document.querySelector('[role="dialog"]');
                if (d) {
                    var b = d.querySelector('button[aria-label*="close" i], button');
                    if (b) b.click();
                }
                var scope = document.querySelector('main,[class*="chat-scroll"],[class*="hatch-chat-scroll"]') || document.body;
                var bubbleCount = scope ? scope.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length : 0;
                var hasAtts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]').length > 0;
                var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                    || document.querySelector('button[aria-label*="Stop" i]')
                    || document.querySelector('button[aria-label*="停止"]'));
                var bodyTxt = document.body ? (document.body.innerText || '') : '';
                var hasStuck = bodyTxt.indexOf('Still sending') !== -1 || bodyTxt.indexOf('Connecting...') !== -1;
                if (hasStop || hasStuck || hasAtts) return true;
                if (forChat) {
                    return bubbleCount >= 24;
                }
                return (window.location.pathname !== '/thread/new') || bubbleCount > 0;
            })(%s)""" % ("true" if for_chat else "false"))
            if needs_nav:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                t_end = time.time() + 10.0
                while time.time() < t_end:
                    time.sleep(0.08)
                    ready = self.page.js("""(function(){
                        return document.readyState === 'complete'
                            && !!document.querySelector('textarea')
                            && document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]').length === 0;
                    })()""")
                    if ready:
                        break
                self._wait_ws_ready(self.page, timeout=12.0)
        except Exception:
            pass

    def ensure_page(self, cookies: dict, expires: dict | None = None, account_id: str | None = None):
        if self.page is not None and (account_id is None or getattr(self, "current_acc_id", None) == account_id):
            try:
                if self.page.js("!!document.querySelector('textarea')"):
                    return self.page
            except Exception:
                pass
        if self.page:
            try:
                self.page.close()
            except Exception:
                pass
            self.page = None
        # 仅当距离上次 HTTP 续签超过 10 分钟时才在主链路调用 /api/session，避免每次切号重复阻塞
        last_map = getattr(self, "_last_http_renew", None)
        if last_map is None:
            last_map = {}
            self._last_http_renew = last_map
        now_ts = time.time()
        if not account_id or (now_ts - last_map.get(account_id, 0) > 600):
            try:
                renewed = self.renew_session_http(cookies, expires, wake_vm=True)
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if account_id:
                    last_map[account_id] = now_ts
            except MuseAuthError:
                raise
            except Exception as e:
                log.warning("Gia hạn trước /api/session thất bại (vẫn thử tải bằng trình duyệt): %s", e)

        page = self._open_page()
        self._apply_cookies(page, cookies, expires)
        page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        for _ in range(self.cfg.login_wait * 2):
            time.sleep(0.15)
            try:
                if page.js("!!document.querySelector('textarea')"):
                    self.page = page
                    self.current_acc_id = account_id
                    self._wait_ws_ready(page, timeout=15.0)
                    return page
            except Exception:
                pass
        try:
            if page.js("!!document.querySelector('textarea')"):
                self.page = page
                self.current_acc_id = account_id
                self._wait_ws_ready(page, timeout=15.0)
                return page
        except Exception:  # noqa: BLE001
            pass
        # 区分「会话失效（被踢回登录页）」和「页面加载卡住」，错误提示才能对症
        try:
            body = (page.js("document.body.innerText.slice(0,1200)") or "").lower()
        except Exception:  # noqa: BLE001
            body = ""
        page.close()
        if re.search(r"log in|sign in|create an account|登录|use another account", body):
            raise MuseAuthError("Phiên đã bị muse.ai đăng xuất (có thể do đăng nhập nơi khác hoặc bị kiểm soát rủi ro), "
                                "hãy nhập lại cookie bằng tiện ích trình duyệt")
        raise MuseGenerationError("Trang muse.ai tải quá thời gian (không thấy ô chat), hãy kiểm tra mạng máy chủ rồi thử lại; chưa xác nhận phiên đã hỏng")

    def refresh(self, cookies: dict, expires: dict | None = None):
        if self.page:
            self.page.close()
            self.page = None
        return self.ensure_page(cookies, expires)

    # ---------------- 额度查询（Settings 面板） ----------------
    # muse.ai 的额度在底部 Settings 菜单 → Settings 项 → 设置面板的
    # General → Usage 区块里，形如：
    #   Free plan
    #   Weekly limit resets on Sep 30
    #   1% used
    #   Additional tokens / Never expires / 0% used (2B tokens left)
    def _get_ui_input_lock(self) -> threading.Lock:
        lock = getattr(self, "_ui_input_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._ui_input_lock = lock
        return lock

    def _click_point(self, x: int, y: int, page=None):
        p = page or self.page
        # Tab worker (Browser Context riêng) cần được đưa lên trước + di chuột thì menu mới nhận cú bấm
        # (headless nên không làm nhảy cửa sổ nào trên màn hình).
        # Khoá nhẹ quanh cửa sổ bringToFront+click (~0.15s) để 10-20 luồng Reset/Quota song song trên cùng
        # Chrome shard không cướp focus của nhau giữa mouseMoved và mousePressed.
        with self._get_ui_input_lock():
            try:
                p.send("Page.bringToFront")
            except Exception:  # noqa: BLE001
                pass
            p.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            time.sleep(0.15)
            for t in ("mousePressed", "mouseReleased"):
                p.send("Input.dispatchMouseEvent",
                       {"type": t, "x": x, "y": y,
                        "button": "left", "clickCount": 1})

    _CLICK_JS = (
        "(function(){var sel=%s;"
        "var b=[...document.querySelectorAll(sel)]"
        ".filter(function(x){return x.offsetParent!==null;})[0];"
        "if(!b)return null;var r=b.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    def quota(self, cookies: dict, expires: dict | None = None) -> dict:
        """打开 Settings 面板读额度。返回结构化 dict；读不到时 raise。"""
        self.ensure_page(cookies, expires)
        return self._read_quota(self.page)

    def quota_worker(self, cookies: dict, expires: dict | None = None, account_id: str | None = None) -> dict:
        """Đọc hạn mức bằng một phiên worker RIÊNG (Browser Context mới, đi qua proxy cố định của tài khoản),
        đóng phiên ngay sau khi đọc xong. Không dùng chung trình duyệt chính và không chiếm phiên của luồng render."""
        sess = self.create_worker_session(cookies, expires=expires, account_id=account_id, timeout=90)
        try:
            return self._read_quota(sess.page)
        finally:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

    _MENU_ITEM_JS = (
        "(function(){"
        "var els=[...document.querySelectorAll('div,span,li,[role=menuitem],button')]"
        ".filter(function(e){var t=(e.textContent||'').trim();return e.offsetParent!==null"
        "&&(t==='Settings'||t==='Cài đặt')"
        "&&e.getAttribute('aria-label')!=='Settings'&&e.getAttribute('aria-label')!=='Cài đặt'"
        "&&e.children.length<=3;});"
        "if(!els.length)return null;"
        "var el=els[els.length-1];var r=el.getBoundingClientRect();"
        "return JSON.stringify({x:Math.round(r.x+r.width/2),"
        "y:Math.round(r.y+r.height/2)});})()")

    def _read_quota(self, p) -> dict:
        time.sleep(1)

        # 1)+2) Bấm nút Settings / Cài đặt rồi tìm mục "Settings" / "Cài đặt" trong menu bật ra.
        # Qua proxy trang tải chậm: nút có sẵn nhưng giao diện chưa gắn xong sự kiện -> bấm lại tối đa 4 lần.
        menu_pt = None
        for attempt in range(4):
            raw = p.js(self._CLICK_JS % json.dumps('button[aria-label="Settings"], button[aria-label="Cài đặt"]'))
            if not raw:
                time.sleep(2.0)
                continue
            pt = json.loads(raw)
            self._click_point(pt["x"], pt["y"], p)
            for _ in range(8):  # chờ menu hiện tối đa ~4s
                time.sleep(0.5)
                raw = p.js(self._MENU_ITEM_JS)
                if raw:
                    menu_pt = json.loads(raw)
                    break
            if menu_pt:
                break
            time.sleep(1.5)
        if not menu_pt:
            raise MuseGenerationError("Menu Settings không hiện ra (đã thử 4 lần)")
        self._click_point(menu_pt["x"], menu_pt["y"], p)
        time.sleep(3.0)

        # 3) 读设置面板文本
        txt = ""
        for _ in range(16):  # qua proxy bảng Usage tải chậm: chờ tối đa ~20s
            txt = p.js(
                "(function(){var d=document.querySelector('[role=dialog],[aria-modal=true]');"
                "return d?(d.innerText||''):'';})()") or ""
            if any(k in txt for k in ("% used", "used (", "tokens left", "Đã dùng", "còn ", "Gói miễn phí")):
                break
            time.sleep(1.2)

        # 4) 关闭面板（Escape）
        for t in ("keyDown", "keyUp"):
            p.send("Input.dispatchKeyEvent",
                   {"type": t, "key": "Escape", "code": "Escape",
                    "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27})
        time.sleep(0.5)

        return self._parse_quota(txt)

    @staticmethod
    def _parse_quota(txt: str) -> dict:
        """从设置面板文本解析额度字段（支持英文与越南语界面）。"""
        lines = [ln.strip() for ln in (txt or "").split("\n") if ln.strip()]
        out: dict = {"raw": "\n".join(lines[:40])}
        # 计划名：Free plan / xxx plan / Gói miễn phí
        for ln in lines:
            if re.match(r"^(?:.+?\s*plan|Gói\s+.+)$", ln, re.I):
                out["plan"] = ln
                break
        # Weekly limit resets on Sep 30 / Giới hạn hàng tuần sẽ đặt lại vào 17 tháng 10
        m = re.search(r"(?:Weekly limit resets? on|Giới hạn hàng tuần sẽ đặt lại vào)\s+(.+)", txt or "", re.I)
        if m:
            out["weekly_reset"] = m.group(1).strip()
        # 周用量：第一个 "N% used" 或 "Đã dùng N%"
        m = re.search(r"(?:(\d+)%\s*used|Đã\s*dùng\s*(\d+)%)", txt or "", re.I)
        if m:
            out["weekly_used_pct"] = int(m.group(1) or m.group(2))
        # 额外代币："0% used (2B tokens left)" 或 "Đã dùng 100% (còn 0 token)"
        m = re.search(r"(?:(\d+)%\s*used|Đã\s*dùng\s*(\d+)%)\s*\(([^)]+)\)", txt or "", re.I)
        if m:
            out["extra_used_pct"] = int(m.group(1) or m.group(2))
            out["extra_left"] = m.group(3).strip()
        if re.search(r"Never expires|Không bao giờ hết hạn", txt or "", re.I):
            out["extra_expires"] = "never"
        out["found"] = bool(out.get("plan") or "weekly_used_pct" in out)
        return out

    # ---------------- Reset Muse (Settings -> Data controls -> Reset Muse) ----------------
    def reset_muse_worker(
        self,
        cookies: dict,
        expires: dict | None = None,
        account_id: str | None = None,
        agent_name: str = "Muse",
        timeout: int = 90,
        reset_wait_timeout: int = 95,
    ) -> dict:
        """Mở phiên worker riêng (đi qua proxy cố định của TK), vào trang chủ muse.ai ->
        Settings -> Data controls -> Reset Muse -> nhập 'Muse' -> bấm Reset và chờ về trang chủ trắng tinh.
        Trả về {"ok": True, "url": ..., "agent_name": ..., "cookies": ...} hoặc raise lỗi chi tiết."""
        sess = self.create_worker_session(
            cookies=cookies,
            expires=expires,
            account_id=account_id,
            timeout=timeout,
            ttl_seconds=300,
            max_tasks=1,
        )
        try:
            return self._perform_reset_muse(
                sess.page,
                agent_name=agent_name,
                reset_wait_timeout=reset_wait_timeout,
            )
        finally:
            try:
                sess.close()
            except Exception:  # noqa: BLE001
                pass

    def _perform_reset_muse(self, p: CDP, agent_name: str = "Muse", reset_wait_timeout: int = 95) -> dict:
        """Thực thi chuỗi Reset Muse trên trang CDP đã đăng nhập bằng cookie."""
        # 1) Về trang chủ https://muse.ai/ và chờ React hydrate + hiện nút Settings
        try:
            cur_path = p.js("location.pathname") or ""
        except Exception:
            cur_path = ""
        if cur_path != "/":
            p.send("Page.navigate", {"url": "https://muse.ai/"})

        t_home = time.time() + 45.0
        hydrated = False
        while time.time() < t_home:
            time.sleep(0.6)
            try:
                raw = p.js(
                    "(function(){"
                    "var t=(document.body&&document.body.innerText)||'';"
                    "if(/Muse is disconnected|disconnected Muse to protect/i.test(t))return JSON.stringify({err:'disconnected'});"
                    "if(/(^|[.])instagram[.]com$/i.test(location.hostname)||/redirect-cycle/i.test(location.href))return JSON.stringify({err:'login'});"
                    "var h=document.querySelector('[data-hatch-shell-hydration-state]');"
                    "var hyd=h?h.getAttribute('data-hatch-shell-hydration-state'):null;"
                    "var sb=[...document.querySelectorAll('button[aria-label=\"Settings\"],button[aria-label=\"Cài đặt\"]')]"
                    ".filter(function(x){return x.offsetParent!==null;})[0];"
                    "return JSON.stringify({hyd:hyd,hasSb:!!sb,hasTa:!!document.querySelector('textarea'),url:location.href});"
                    "})()"
                )
                st = _parse_js_json(raw)
            except Exception:
                continue
            if st.get("err") == "disconnected":
                err = MuseAccountDisconnectedError(
                    'Muse đã ngắt kết nối TK này ("Muse is disconnected") — không thể Reset Muse')
                err.kind = "disconnected"
                raise err
            if st.get("err") == "login":
                err = MuseAccountDisconnectedError(
                    "Phiên TK hết hạn: Muse yêu cầu đăng nhập lại — cần lấy cookie mới")
                err.kind = "login"
                raise err
            if st.get("hasSb") and st.get("hasTa") and st.get("hyd") in (None, "hydrated"):
                hydrated = True
                break
        if not hydrated:
            raise MuseGenerationError("Trang chủ muse.ai chưa tải xong hoặc chưa hydrate nút Settings")
        time.sleep(0.8)

        # 2) Bấm nút Settings góc trái dưới -> chọn mục Settings trong menu bật ra
        menu_pt = None
        for _ in range(5):
            raw_sb = p.js(
                "(function(){"
                "var b=[...document.querySelectorAll('button[aria-label=\"Settings\"],button[aria-label=\"Cài đặt\"]')]"
                ".filter(function(x){return x.offsetParent!==null;})[0];"
                "if(!b)return null;var r=b.getBoundingClientRect();"
                "return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});})()"
            )
            if isinstance(raw_sb, str):
                sb_pt = json.loads(raw_sb)
                self._click_point(sb_pt["x"], sb_pt["y"], p)
            for _ in range(8):
                time.sleep(0.45)
                raw_mi = p.js(
                    "(function(){"
                    "var e=[...document.querySelectorAll('[role=menuitem]')]"
                    ".find(function(x){return x.offsetParent!==null&&/^(Settings|Cài đặt)/i.test((x.innerText||'').trim());});"
                    "if(!e){"
                    "  var els=[...document.querySelectorAll('div,span,li,button')].filter(function(x){"
                    "    var t=(x.textContent||'').trim();"
                    "    return x.offsetParent!==null&&(t==='Settings'||t==='Cài đặt')"
                    "      &&x.getAttribute('aria-label')!=='Settings'&&x.getAttribute('aria-label')!=='Cài đặt'"
                    "      &&x.children.length<=3;});"
                    "  e=els.length?els[els.length-1]:null;"
                    "}"
                    "if(!e)return null;var r=e.getBoundingClientRect();"
                    "return JSON.stringify({x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)});})()"
                )
                if isinstance(raw_mi, str):
                    menu_pt = json.loads(raw_mi)
                    break
            if menu_pt:
                break
            time.sleep(1.2)
        if not menu_pt:
            raise MuseGenerationError("Không mở được menu Settings trên trang chủ Muse")
        self._click_point(menu_pt["x"], menu_pt["y"], p)

        # 3) Chọn "Data controls" / "Kiểm soát dữ liệu" trong Settings modal.
        # Lưu ý: Muse hiển thị bản khung skeleton trước trong khi tải chunk Settings thật (~815KB qua proxy),
        # nút skeleton có onClick rỗng nên cần lặp bấm tới khi data-active="true" hoặc panel Data controls hiện ra.
        dc_opened = False
        t_dc = time.time() + 30.0
        while time.time() < t_dc:
            time.sleep(1.0)
            raw_dc = p.js(
                "(function(){"
                "var dlgs=[...document.querySelectorAll('[role=dialog],[aria-modal=true]')];"
                "var d=dlgs.length?dlgs[dlgs.length-1]:null;"
                "if(!d)return JSON.stringify({open:false});"
                "var dc=[...d.querySelectorAll('button,[role=tab],a')].find(function(x){"
                "  return x.offsetParent!==null&&/^(Data controls|Data control|Kiểm soát dữ liệu|Quản lý dữ liệu)$/i.test((x.innerText||'').trim());});"
                "var active=dc?dc.getAttribute('data-active'):null;"
                "var txt=d.innerText||'';"
                "var hasPanel=/Your privacy is important|Export your information|Import memory|Permanently deletes your|Reset Muse|Đặt lại Muse/i.test(txt);"
                "var r=dc?dc.getBoundingClientRect():null;"
                "return JSON.stringify({open:true,active:active,hasPanel:hasPanel,"
                "pt:r?{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}:null});})()"
            )
            st_dc = _parse_js_json(raw_dc)
            if st_dc.get("active") == "true" or st_dc.get("hasPanel"):
                dc_opened = True
                break
            if st_dc.get("pt"):
                self._click_point(st_dc["pt"]["x"], st_dc["pt"]["y"], p)
        if not dc_opened:
            raise MuseGenerationError("Không chuyển được sang mục Data controls trong Settings")

        # 4) Tìm và bấm "Reset Muse" (nút màu đỏ span.text-text-destructive nằm trong div[role=button]).
        # QUAN TRỌNG: tìm span.text-text-destructive TRƯỚC rồi leo lên closest('[role=button],button') để
        # không bấm nhầm div bọc ngoài; đồng thời lặp bấm tới khi gatewayUrl sẵn sàng và hộp thoại xác nhận bật ra.
        confirm_dlg = None
        t_rm = time.time() + 30.0
        while time.time() < t_rm:
            raw_conf = p.js(
                "(function(){"
                "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                "var cd=[...dlgs].reverse().find(function(d){"
                "  var inp=d.querySelector('input:not([type=file]):not([type=hidden])');"
                "  if(!inp||inp.offsetParent===null)return false;"
                "  var t=d.innerText||'';"
                "  return /cannot be undone|permanently delete|agent.?s name|confirm the reset|reset|không thể hoàn tác|đặt lại/i.test(t);"
                "});"
                "if(cd){"
                "  var inp=cd.querySelector('input:not([type=file]):not([type=hidden])');"
                "  var ir=inp.getBoundingClientRect();"
                "  var txt=cd.innerText||'';"
                "  var lines=txt.split('\\n').map(function(s){return s.trim();}).filter(Boolean);"
                "  return JSON.stringify({confirmOpen:true,title:lines[0]||'',text:txt.slice(0,500),"
                "    placeholder:inp.placeholder||'',"
                "    inp:{x:Math.round(ir.x+ir.width/2),y:Math.round(ir.y+ir.height/2)}});"
                "}"
                "var sd=dlgs.length?dlgs[dlgs.length-1]:null;"
                "if(!sd)return JSON.stringify({confirmOpen:false,found:false});"
                "var sp=[...sd.querySelectorAll('span.text-text-destructive,[class*=\"destructive\"]')].find(function(e){"
                "  if(e.offsetParent===null)return false;"
                "  var t=(e.innerText||'').trim();"
                "  return /^(reset\\s+\\S+|đặt lại\\s+\\S+)$/i.test(t)&&t.length<40;});"
                "if(!sp){"
                "  sp=[...sd.querySelectorAll('button,[role=button]')].find(function(e){"
                "    if(e.offsetParent===null)return false;"
                "    var t=(e.innerText||'').trim();"
                "    return /^(reset\\s+\\S+|đặt lại\\s+\\S+)$/i.test(t)&&t.length<40;});"
                "}"
                "if(!sp)return JSON.stringify({confirmOpen:false,found:false});"
                "var row=sp.closest('[role=button],button')||sp;"
                "try{row.scrollIntoView({block:'center'});}catch(e){}"
                "var r=row.getBoundingClientRect();"
                "return JSON.stringify({confirmOpen:false,found:true,txt:(sp.innerText||'').trim(),"
                "  pt:{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}});})()"
            )
            st_rm = _parse_js_json(raw_conf)
            if st_rm.get("confirmOpen"):
                confirm_dlg = st_rm
                break
            if st_rm.get("found") and st_rm.get("pt"):
                self._click_point(st_rm["pt"]["x"], st_rm["pt"]["y"], p)
                time.sleep(0.7)
                # Dự phòng click DOM trực tiếp trên div[role=button] nếu dialog chưa hiện
                p.js(
                    "(function(){"
                    "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                    "if(dlgs.some(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])');}))return;"
                    "var sd=dlgs[dlgs.length-1];if(!sd)return;"
                    "var sp=[...sd.querySelectorAll('span.text-text-destructive,[class*=\"destructive\"]')].find(function(e){"
                    "  return e.offsetParent!==null&&/^(reset\\s+\\S+|đặt lại\\s+\\S+)$/i.test((e.innerText||'').trim());});"
                    "var row=sp?(sp.closest('[role=button],button')||sp):null;"
                    "if(row)row.click();})()"
                )
            time.sleep(0.7)
        if not confirm_dlg:
            raise MuseGenerationError("Không tìm thấy nút 'Reset Muse' hoặc hộp thoại xác nhận không bật ra")

        # 5) Nhập đúng chuỗi xác nhận (Muse có 2 mẫu hộp thoại: yêu cầu nhập "Muse"/tên agent HOẶC nhập "Reset")
        # rồi bấm nút Reset đỏ khi nút đã mở khoá.
        expected_name = (agent_name or "Muse").strip() or "Muse"
        dlg_text = str(confirm_dlg.get("text") or "")
        ph_txt = str(confirm_dlg.get("placeholder") or "").strip()
        title_txt = str(confirm_dlg.get("title") or "").strip()
        candidates: list[str] = []
        # Ưu tiên từ nằm trong ngoặc kép kiểu: Type “Reset” below to confirm / Type "Muse" below
        m_quoted = re.search(r"Type\s+[“\"']([^”\"']{1,30})[”\"']", dlg_text, re.I)
        if m_quoted:
            candidates.append(m_quoted.group(1).strip())
        # Placeholder ngắn 1-2 từ (vd: "Reset" hoặc "Muse", tránh câu gợi ý dài kiểu "Enter your agent's name...")
        if ph_txt and len(ph_txt) <= 20 and len(ph_txt.split()) <= 2 and not re.search(r"enter|type|nhập", ph_txt, re.I):
            candidates.append(ph_txt)
        candidates.append(expected_name)
        m_title = re.match(r"^(?:Reset|Đặt lại)\s+(.+)$", title_txt, re.I)
        if m_title:
            candidates.append(m_title.group(1).strip())
        candidates.append("Reset")
        # Lọc trùng giữ nguyên thứ tự ưu tiên
        uniq_cands: list[str] = []
        for c in candidates:
            if c and c not in uniq_cands:
                uniq_cands.append(c)

        reset_btn_pt = None
        used_name = expected_name
        for cand in uniq_cands:
            inp_pt = confirm_dlg.get("inp") or {}
            with self._get_ui_input_lock():
                try:
                    p.send("Page.bringToFront")
                except Exception:  # noqa: BLE001
                    pass
                if inp_pt:
                    p.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": inp_pt["x"], "y": inp_pt["y"]})
                    time.sleep(0.1)
                    for t in ("mousePressed", "mouseReleased"):
                        p.send("Input.dispatchMouseEvent",
                               {"type": t, "x": inp_pt["x"], "y": inp_pt["y"], "button": "left", "clickCount": 1})
                p.js(
                    "(function(){"
                    "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                    "var cd=[...dlgs].reverse().find(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])');});"
                    "if(!cd)return;var inp=cd.querySelector('input:not([type=file]):not([type=hidden])');inp.focus();inp.select();})()"
                )
                time.sleep(0.1)
                for t in ("keyDown", "keyUp"):
                    p.send("Input.dispatchKeyEvent", {"type": t, "modifiers": 2, "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65})
                for t in ("keyDown", "keyUp"):
                    p.send("Input.dispatchKeyEvent", {"type": t, "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
                p.send("Input.insertText", {"text": cand})
            time.sleep(0.35)
            chk = _parse_js_json(p.js(
                "(function(val){"
                "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                "var cd=[...dlgs].reverse().find(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])');});"
                "if(!cd)return JSON.stringify({open:false});"
                "var inp=cd.querySelector('input:not([type=file]):not([type=hidden])');"
                "if((inp.value||'')!==val){"
                "  var setter=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;"
                "  setter.call(inp,val);inp.dispatchEvent(new Event('input',{bubbles:true}));inp.dispatchEvent(new Event('change',{bubbles:true}));"
                "}"
                "var btn=[...cd.querySelectorAll('button,[role=button]')].find(function(b){"
                "  return b.offsetParent!==null&&/^(reset|đặt lại)$/i.test((b.innerText||'').trim());});"
                "if(!btn)return JSON.stringify({open:true,val:inp.value,btnFound:false});"
                "var dis=!!btn.disabled||btn.getAttribute('aria-disabled')==='true';"
                "var r=btn.getBoundingClientRect();"
                "return JSON.stringify({open:true,val:inp.value,btnFound:true,disabled:dis,"
                "  pt:{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}});})(%s)" % json.dumps(cand)
            ))
            if chk.get("btnFound") and not chk.get("disabled") and chk.get("pt"):
                reset_btn_pt = chk["pt"]
                used_name = cand
                break
            time.sleep(0.4)
            chk2 = _parse_js_json(p.js(
                "(function(){"
                "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                "var cd=[...dlgs].reverse().find(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])');});"
                "if(!cd)return JSON.stringify({btnFound:false});"
                "var btn=[...cd.querySelectorAll('button,[role=button]')].find(function(b){"
                "  return b.offsetParent!==null&&/^(reset|đặt lại)$/i.test((b.innerText||'').trim());});"
                "if(!btn)return JSON.stringify({btnFound:false});"
                "var dis=!!btn.disabled||btn.getAttribute('aria-disabled')==='true';"
                "var r=btn.getBoundingClientRect();"
                "return JSON.stringify({btnFound:true,disabled:dis,pt:{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2)}});})()"
            ))
            if chk2.get("btnFound") and not chk2.get("disabled") and chk2.get("pt"):
                reset_btn_pt = chk2["pt"]
                used_name = cand
                break

        if not reset_btn_pt:
            raise MuseGenerationError(f"Nút Reset vẫn bị khoá sau khi thử nhập {uniq_cands}")

        self._click_point(reset_btn_pt["x"], reset_btn_pt["y"], p)
        time.sleep(0.8)

        # 6) Chờ quá trình Reset hoàn tất và quay về trang chủ trắng tinh
        deadline = time.time() + max(30, int(reset_wait_timeout))
        click_ts = time.time()
        dialogs_closed_at = 0.0
        clean_since = 0.0
        re_navigated = False
        final_url = "https://muse.ai/"
        retried_reset_click = False

        while time.time() < deadline:
            time.sleep(1.0)
            try:
                raw_st = p.js(
                    "(function(){"
                    "var url=location.href, path=location.pathname;"
                    "var body=(document.body&&document.body.innerText)||'';"
                    "if(/Muse is disconnected|disconnected Muse to protect/i.test(body))return JSON.stringify({err:'disconnected'});"
                    "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')]"
                    "  .filter(function(d){return d.offsetParent!==null;});"
                    "var resetDlg=dlgs.find(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])')&&/reset|đặt lại|cannot be undone/i.test(d.innerText||'');});"
                    "var settingsDlg=dlgs.find(function(d){return /Data controls|Kiểm soát dữ liệu|Settings|Cài đặt/i.test(d.innerText||'');});"
                    "var resetting=/Resetting|Đang đặt lại|Setting up|Provisioning|Connecting\\.\\.\\.|Replacing/i.test(body);"
                    "var ta=document.querySelector('textarea');"
                    "var hasTa=!!(ta&&ta.offsetParent!==null);"
                    "var userBubbles=document.querySelectorAll('[class*=\"chat-user-bubble\"],[data-testid*=\"user-message\"]').length;"
                    "var freshWelcome=/Before we get started|personal agent, not just a regular assistant|what.?s your name/i.test(body);"
                    "var connected=/\\bConnected\\b|Đã kết nối/i.test(body);"
                    "var dlgErr='';"
                    "if(resetDlg){"
                    "  var errEl=[...resetDlg.querySelectorAll('[role=alert],[class*=\"destructive\"],[class*=\"error\"]')]"
                    "    .find(function(e){return /failed|error|unable|try again|lỗi|không thể/i.test(e.innerText||'');});"
                    "  if(errEl)dlgErr=(errEl.innerText||'').trim().slice(0,180);"
                    "}"
                    "return JSON.stringify({url:url,path:path,ready:document.readyState,"
                    "  hasResetDlg:!!resetDlg,hasSettingsDlg:!!settingsDlg,resetting:resetting,"
                    "  hasTa:hasTa,userBubbles:userBubbles,freshWelcome:freshWelcome,connected:connected,dlgErr:dlgErr});})()"
                )
                st = _parse_js_json(raw_st)
            except Exception:
                # Trang đang reload / điều hướng lại sau reset -> tiếp tục chờ
                clean_since = 0.0
                continue

            if st.get("err") == "disconnected":
                err = MuseAccountDisconnectedError('Muse ngắt kết nối TK trong lúc Reset ("Muse is disconnected")')
                err.kind = "disconnected"
                raise err
            if st.get("dlgErr"):
                raise MuseGenerationError(f"Muse từ chối Reset: {st['dlgErr']}")

            if st.get("hasResetDlg"):
                # Nếu sau 2.5s nút Reset vẫn chưa chạy (chưa đóng / chưa hiện Resetting), thử click DOM thêm 1 lần
                if not retried_reset_click and not st.get("resetting") and (time.time() - click_ts) >= 2.5:
                    retried_reset_click = True
                    try:
                        p.js(
                            "(function(){"
                            "var dlgs=[...document.querySelectorAll('[role=dialog],[role=alertdialog],[aria-modal=true]')];"
                            "var cd=[...dlgs].reverse().find(function(d){return !!d.querySelector('input:not([type=file]):not([type=hidden])');});"
                            "if(!cd)return;"
                            "var btn=[...cd.querySelectorAll('button,[role=button]')].find(function(b){"
                            "  return b.offsetParent!==null&&!b.disabled&&/^(reset|đặt lại)$/i.test((b.innerText||'').trim());});"
                            "if(btn)btn.click();})()"
                        )
                    except Exception:
                        pass
                clean_since = 0.0
                continue

            if st.get("hasSettingsDlg"):
                clean_since = 0.0
                continue

            if dialogs_closed_at == 0.0:
                dialogs_closed_at = time.time()

            if st.get("resetting"):
                clean_since = 0.0
                continue

            on_home = (st.get("path") in ("/", ""))
            if not on_home and not re_navigated and (time.time() - dialogs_closed_at) >= 12.0:
                re_navigated = True
                try:
                    p.send("Page.navigate", {"url": "https://muse.ai/"})
                except Exception:
                    pass
                clean_since = 0.0
                continue

            is_clean_home = (
                on_home
                and st.get("hasTa")
                and int(st.get("userBubbles") or 0) == 0
                and (st.get("freshWelcome") or st.get("connected") or (time.time() - dialogs_closed_at) >= 6.0)
            )
            if is_clean_home:
                if clean_since == 0.0:
                    clean_since = time.time()
                if st.get("freshWelcome") or (time.time() - clean_since) >= 2.0:
                    final_url = st.get("url") or "https://muse.ai/"
                    live_cookies = self.read_cookies(p)
                    return {
                        "ok": True,
                        "url": final_url,
                        "agent_name": used_name,
                        "fresh_welcome": bool(st.get("freshWelcome")),
                        "cookies": live_cookies,
                    }
            else:
                clean_since = 0.0

        raise MuseGenerationError(f"Hết thời gian chờ ({reset_wait_timeout}s) sau khi bấm Reset — trang chủ trắng chưa xuất hiện")

    # ---------------- 附件（生成结果） ----------------
    _ATT_JS = (
        "(function(){"
        "var list = []; var seen = new Set();"
        "function addEl(el, tid){"
        "  if(!el || seen.has(el)) return;"
        "  seen.add(el);"
        "  if(el.closest('form, [class*=chat-user-bubble], [class*=\"group/msg\"]')) return;"
        "  var v = el.querySelector('video') || (el.tagName === 'VIDEO' ? el : null);"
        "  var img = el.querySelector('img') || (el.tagName === 'IMG' ? el : null);"
        "  var isVid = (tid || '').includes('video') || !!v;"
        "  var primary = isVid ? (v || img) : (img || v);"
        "  var vSrc = v ? (v.currentSrc || v.src || (v.querySelector('source') && v.querySelector('source').src) || '') : '';"
        "  var iSrc = img ? (img.currentSrc || img.src || '') : '';"
        "  var src = isVid ? (vSrc || iSrc) : (iSrc || vSrc);"
        "  if(src && !seen.has(src)){"
        "    seen.add(src);"
        "    list.push({"
        "      tid: tid || el.getAttribute('data-testid') || (isVid ? 'video' : 'image'),"
        "      hasVideo: !!v,"
        "      hasImg: !!img,"
        "      src: src,"
        "      vSrc: vSrc,"
        "      iSrc: iSrc,"
        "      w: primary ? (primary.videoWidth || primary.naturalWidth || 0) : 0,"
        "      h: primary ? (primary.videoHeight || primary.naturalHeight || 0) : 0"
        "    });"
        "  }"
        "}"
        "document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]').forEach(function(a){ addEl(a, a.getAttribute('data-testid')); });"
        "document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img, div[class*=\"hatch-agent-bubble-bg\"] video').forEach(function(m){"
        "  var s = m.currentSrc || m.src || (m.querySelector && m.querySelector('source') && m.querySelector('source').src) || '';"
        "  if(s && !s.includes('avatar') && !s.includes('emoji')) addEl(m.parentElement || m, 'agent-media');"
        "});"
        "return JSON.stringify(list);"
        "})()"
    )

    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001
            return []

    # ---------------- 发送 ----------------
    # 检查「文字真的进了输入框 + Send 按钮真的被渲染出来」。
    # 两个条件缺一不可：Send 按钮只有 React state 里有文字才会渲染 ——
    # 它在，就说明 React 真的收到了输入（不是 DOM value 被改了而已）。
    _SEND_STATE_JS = (
        "(function(){var ta=document.querySelector('textarea');"
        "var b=[...document.querySelectorAll('button,[role=button]')]"
        ".find(function(x){return /send/i.test(x.getAttribute('aria-label')||'');});"
        "return JSON.stringify({v:ta?ta.value:'',btn:b?(b.disabled?2:1):0});})()"
    )

    def _send(self, prompt: str):
        # 1. 确保 textarea 滚动到视口中央并获得真实焦点
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("Không tìm thấy ô nhập chat")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        # 触发 React 18 原型 setter 以及 input/change 事件以同步发送按钮状态
        # （对于 DeepSeek/Codex 等 100KB+ 超长上下文，直接走原型 setter 仅需 <1s，避免 Input.insertText 逐字注入卡死）
        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        # 等待发送按钮就绪并点击
        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self.page.js(
                "(function(){var b=[...document.querySelectorAll('button,[role=button]')]"
                ".filter(function(x){return x.offsetParent!==null;})"
                ".find(function(x){return /发送|send/i.test(x.getAttribute('aria-label')||'')"
                "||/发送|send/i.test(x.getAttribute('data-testid')||'')"
                "||/send/i.test(x.innerText||'');});"
                "if(!b)return 'no-button';"
                "if(b.disabled)return 'disabled';"
                "b.click();return 'clicked';})()")
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            # 兜底：Ctrl+Enter 或普通 Enter
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    # ---------------- 等待生成 ----------------
    def _last_attachment(self) -> dict | None:
        atts = self.attachments()
        return atts[-1] if atts else None

    def _scroll_bottom(self):
        """滚到聊天底部。muse.ai 的聊天滚动容器是内层 div（不是 document），
        虚拟列表按滚动位置渲染节点 —— 不滚到底，新消息根本不在 DOM 里。"""
        try:
            # 滚动容器查找带缓存（见模块级 _SCROLLER_JS），避免每次全量扫描 DOM
            self.page.js(_SCROLL_BOTTOM_JS)
        except Exception:  # noqa: BLE001
            pass

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None) -> dict | None:
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_txt, txt_stable_since = "", 0.0
        fallback_since = 0.0
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("Máy khách đã ngắt kết nối, dừng tác vụ tạo")
            time.sleep(0.6)
            self._scroll_bottom()
            atts = self.attachments()
            # 按期望类型挑选候选：视频请求优先挑带 video 的附件；
            # 若无匹配（muse 有时先渲染封面静帧），先记下图片兜底，
            # 再给视频节点一段宽限期，避免把封面 img 误当成品返回。
            att = None
            fallback_att = None
            if atts:
                def _score(a):
                    tid = (a.get("tid") or "").lower()
                    has_video = bool(a.get("hasVideo"))
                    if expect == "video":
                        return 2 if (has_video or "video" in tid) else 1
                    return 2 if (("image" in tid) or (not has_video)) else 1
                best = max(atts, key=_score)
                if _score(best) >= 2:
                    att = best
                else:
                    fallback_att = atts[-1]
            # Task video KHÔNG nhận ảnh bìa làm kết quả (xem bản MuseWorkerSession._wait_attachment).
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                tid = att.get("tid") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                has_video = att.get("hasVideo", False)
                is_fallback = att is fallback_att and att is not None and not (
                    has_video or "video" in (tid or "").lower()
                ) and expect == "video"
                if is_fallback:
                    want = True  # 宽限期已过，接受图片兜底结果
                elif expect == "video":
                    # Chỉ nhận khi đã có NGUỒN video thật; thẻ gắn nhãn "video" mà mới có ảnh bìa thì chờ tiếp.
                    want = bool(v_src) or src.lower().split("?", 1)[0].endswith((".mp4", ".webm", ".mov"))
                else:
                    want = ("image" in tid) or (not has_video)
                check_src = v_src if (expect == "video" and v_src) else src
                if check_src and check_src not in baseline_sources and want:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
            elapsed = time.time() - t_start
            if on_progress:
                prog = min(92, int(25 + elapsed * 1.0))
                try:
                    on_progress(prog)
                except Exception:
                    pass
            try:
                st_raw = self.page.js("""(function(){
                    var bs=[].slice.call(document.querySelectorAll('div[class*="hatch-chat-groupable-bubble"]'))
                        .filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});
                    var lastTxt = bs.length ? (bs[bs.length-1].textContent||'').trim() : '';
                    var hasStop = !!(document.querySelector('[data-testid="hatch-composer-stop-button"]')
                        || document.querySelector('button[aria-label*="Stop" i]')
                        || document.querySelector('button[aria-label*="停止"]'));
                    var allGroups = [].slice.call(document.querySelectorAll('[class*="group/msg"]'));
                    var uGroups = allGroups.filter(function(g){return g.querySelector('[class*="chat-user-bubble"]');});
                    var lastUser = uGroups.length ? uGroups[uGroups.length-1] : null;
                    var lastUserIdx = lastUser ? allGroups.indexOf(lastUser) : -1;
                    var afterUserTxt = (lastUserIdx >= 0 ? allGroups.slice(lastUserIdx + 1) : [])
                        .map(function(g){return (g.textContent||'').trim();}).join('\\n');
                    var alertTxt = [].slice.call(document.querySelectorAll('[role="alert"],[data-sonner-toast]'))
                        .map(function(el){return (el.textContent||'').trim();}).join('\\n');
                    var attNodes = [].slice.call(document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]'))
                        .filter(function(a){return !a.closest('form, [class*=chat-user-bubble], [class*="group/msg"]');}).length;
                    var tail = (afterUserTxt + '\\n' + alertTxt).trim().slice(-700);
                    return JSON.stringify({cnt: bs.length, txt: lastTxt, stop: hasStop, tail: tail, att_nodes: attNodes});
                })()""")
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            tail = st.get("tail") or ""
            cur_cnt = st.get("cnt") or 0
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            has_pending_att = (st.get("att_nodes") or 0) > base_att_cnt
            active_agent_txt = cur_txt if cur_cnt > base_agent_cnt else ""
            combined_txt = f"{active_agent_txt}\n{tail}".strip()
            if combined_txt and re.search(r"đã\s*hết\s*mức\s*sử\s*dụng|out\s*of\s*usage|out\s*of\s*credits|token\s*limit|0\s*tokens?\s*left", combined_txt, re.I):
                raise MuseGenerationError("Tài khoản đã hết sạch 100% Token (0 tokens left — chờ ngày reset tuần)")
            if combined_txt and _QUOTA_EXHAUSTED_RE.search(combined_txt):
                raise MuseGenerationError("Tài khoản đã hết hạn ngạch tạo video 24h (Muse báo hết quota)")
            if combined_txt and _REGION_BLOCKED_RE.search(combined_txt):
                raise MuseGenerationError("Khu vực/Proxy không hỗ trợ tạo video (403 Region Blocked)")
            if combined_txt and _VM_IMAGE_PATH_ERR_RE.search(combined_txt):
                raise MuseGenerationError("Máy ảo Muse đọc sai đường dẫn ảnh tham chiếu — đổi sang tài khoản khác")
            # Sidebar/stale connection text does not prove this generation failed.
            # The caller's generation deadline remains the bounded timeout.
            # 快速失败：如果助手已经完成了纯文字回复（无 Stop 按钮且无新附件）
            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and len(atts) <= base_att_cnt and not has_pending_att:
                is_outage = is_service_outage_text(cur_txt)
                is_media_report = (not is_outage) and _is_media_report_text(cur_txt)
                now_ts = time.time()
                if cur_txt == last_txt:
                    if txt_stable_since == 0.0:
                        txt_stable_since = now_ts
                else:
                    last_txt, txt_stable_since = cur_txt, now_ts
                need_stable_s = 6.0 if is_outage else (45.0 if is_media_report else 12.0)
                if txt_stable_since > 0.0 and (now_ts - txt_stable_since) >= need_stable_s and elapsed > 8.0:
                    if is_outage:
                        raise MuseGenerationError(f"Dịch vụ tạo video Muse.ai đang lỗi/quá tải tạm thời: {cur_txt[:120]}")
                    raise MuseGenerationError(f"Mô hình không sinh video, chỉ phản hồi văn bản: {cur_txt[:120]}")
            else:
                txt_stable_since = 0.0
        return None

    # ---------------- 取字节 ----------------
    # 单次整块 base64 版本：保留供测试/外部工具兼容使用。
    # 生产路径（extract_bytes）已改为 http(s) 先走 Python 直连、再走 _cdp_extract_media 分块读取。
    _EXTRACT_JS = r"""
    (async function(src, expect){
      try{
        var u = src;
        if(!u) return JSON.stringify({ok:false,err:'no-media-src'});
        var r = await fetch(u);
        if(!r.ok) return JSON.stringify({ok:false,err:'media-http-'+r.status});
        var b = await r.blob();
        var b64 = await new Promise(function(resolve, reject){
          var reader = new FileReader();
          reader.onloadend = function(){
            var res = reader.result || '';
            var comma = res.indexOf(',');
            resolve(comma >= 0 ? res.slice(comma + 1) : res);
          };
          reader.onerror = function(e){ reject(e); };
          reader.readAsDataURL(b);
        });
        return JSON.stringify({ok:true, mime:b.type||'', size:b.size, url:u, b64:b64});
      }catch(e){
        return JSON.stringify({ok:false, err:String(e)});
      }
    })(%s, %s)
    """

    # ---------------- 文本 / 代码对话 ----------------
    _AGENT_TEXT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "for(var i=bs.length-1;i>=0;i--){"
        "var cs=bs[i].className||'';"
        "if(/hatch-agent-bubble-bg/.test(cs))return bs[i].innerText||'';}"
        "return '';})()"
    )
    _USER_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/chat-user-bubble/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    _AGENT_COUNT_JS = (
        "(function(){"
        "var bs=[].slice.call(document.querySelectorAll("
        "'div[class*=\"hatch-chat-groupable-bubble\"]'));"
        "var n=0;for(var i=0;i<bs.length;i++){"
        "if(/hatch-agent-bubble-bg/.test(bs[i].className||''))n++;}"
        "return String(n);})()"
    )
    # chat_stream 轮询间隔：原 0.06s 每次都要跑一遍 DOM 查询，CPU 占用高；0.15s 仍足够流畅
    _CHAT_POLL_INTERVAL = 0.15
    _POLL_CHAT_JS = (
        "(function(){"
        # 滚到底：滚动容器带缓存，只在缓存失效时才全量扫描（见模块级 _SCROLLER_JS）
        + _SCROLLER_JS +
        "var scope=document.querySelector('main,[class*=\"chat-scroll\"],[class*=\"hatch-chat-scroll\"]')||document.body;"
        "var bs=[].slice.call(scope.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var nonEmpty=bs.filter(function(b){return ((b.innerText||'').trim().length)>0;});"
        "var txt=nonEmpty.length?(nonEmpty[nonEmpty.length-1].innerText||'').trim():'';"
        "var stop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "return JSON.stringify({cnt:nonEmpty.length,total:bs.length,txt:txt,stop:stop});})()"
    )

    def _agent_text(self) -> str:
        """最后一个助手气泡的文本（取不到就返回空串）。"""
        try:
            return (self.page.js(self._AGENT_TEXT_JS) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self._AGENT_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _user_count(self) -> int:
        try:
            return int(self.page.js(self._USER_COUNT_JS) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _poll_chat(self) -> tuple[int, str, bool]:
        try:
            raw = self.page.js(self._POLL_CHAT_JS)
            if raw:
                d = json.loads(raw)
                return int(d.get("cnt") or 0), (d.get("txt") or "").strip(), bool(d.get("stop"))
        except Exception:
            pass
        return 0, "", False

    def chat_stream(self, cookies: dict, prompt: str, expires: dict | None = None,
                    timeout: int | None = None, account_id: str | None = None,
                    stop_event=None):
        """发一条消息，流式 yield 增量文本。"""
        timeout = int(timeout or getattr(self.cfg, "chat_timeout", 300))
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=True)
        base_agent, base_text, _ = self._poll_chat()
        self._send(prompt)

        t_sent = time.time()
        deadline = t_sent + timeout
        first_token_deadline = min(deadline, t_sent + 40.0)
        sent, last, stable = "", None, 0
        got_first = False

        # 1. 等待助手生成并开始吐字（每 _CHAT_POLL_INTERVAL 采样一次，捕获到首批增量文字瞬间 yield 出去）
        while time.time() < first_token_deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(self._CHAT_POLL_INTERVAL)
            cnt, cur, has_stop = self._poll_chat()
            if not cur or (cnt <= base_agent and cur == base_text):
                if time.time() - t_sent > 14.0:
                    try:
                        tail = self.page.js("document.body.innerText.slice(-500)") or ""
                    except Exception:
                        tail = ""
                    if "Still sending" in tail or "Connecting..." in tail:
                        raise MuseGenerationError("Kết nối VM đám mây quá thời gian (Still sending)")
                continue

            delta = cur[len(sent):] if cur.startswith(sent) else cur
            if delta:
                sent = cur
                yield delta
                last = cur
                got_first = True
                break

        if not got_first:
            raise MuseGenerationError("Hết thời gian chờ trợ lý trả lời chữ đầu tiên")

        # 2. 持续捕获增量文本
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(self._CHAT_POLL_INTERVAL)
            cnt, cur, has_stop = self._poll_chat()
            if not cur:
                continue

            if cur != last:
                delta = cur[len(sent):] if cur.startswith(sent) else cur
                if delta:
                    sent = cur
                    yield delta
                last, stable = cur, 0
            else:
                stable += 1
                # Stop 按钮消失说明前端生成彻底结束，连续 3 次（约 0.45s）无新文本即正常退出
                if not has_stop and stable >= 3:
                    return
                # Stop 按钮仍在时绝不过早截断（模型思考、代码块或网络抖动），允许等待至 stable >= 32（约 5s）防卡死
                if has_stop and stable >= 32:
                    return

        raise MuseGenerationError("Hết thời gian chờ trợ lý trả lời")

    def chat(self, cookies: dict, prompt: str, expires: dict | None = None,
             timeout: int | None = None, account_id: str | None = None) -> str:
        """发一条消息，返回完整回复文本（非流式）。"""
        out = ""
        for chunk in self.chat_stream(cookies, prompt, expires, timeout, account_id=account_id):
            out += chunk
        return out

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        # http(s)：先用 Python 直连（带浏览器里该 URL 的 cookie），避免大文件整块 base64 走 CDP
        if src and src.startswith(("http://", "https://")):
            data, mime, url = self._direct_python_download(src)
            if data:
                return data, mime, url
        # blob:/data: 或直连失败：经 CDP 分块读取
        last = "không rõ"
        for _ in range(retries):
            try:
                info = _cdp_extract_media(self.page, src)
            except Exception as exc:  # noqa: BLE001
                info = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}
            if info.get("ok"):
                return info["data"], info.get("mime", ""), info.get("url", "")
            last = info.get("err", "không rõ")
            time.sleep(2)
        raise MuseGenerationError(f"Không lấy lại được kết quả tạo: {last}")

    def _direct_python_download(self, url: str) -> tuple[bytes | None, str, str]:
        """Tải trực tiếp byte media từ URL qua Python requests (bỏ qua CORS trình duyệt)."""
        if not url or not url.startswith(("http://", "https://")):
            return None, "", ""
        proxies = None
        forwarder_port = getattr(self, "forwarder_port", None)
        if forwarder_port:
            proxies = {
                "http": f"http://127.0.0.1:{forwarder_port}",
                "https": f"http://127.0.0.1:{forwarder_port}",
            }
        try:
            cookie_header = _page_cookie_header(getattr(self, "page", None), url)
            content, info = _http_download_media(url, proxies, cookie_header, timeout=60)
            if content:
                log.info("📥 [Direct Python Download] Đã tải %d bytes thành công từ %s", len(content), url[:80])
                return content, info, url
            log.info("Direct python download bỏ qua %s: %s", url[:80], info)
        except Exception as e:
            log.warning("Direct python download error for %s: %s", url[:80], e)
        return None, "", ""

    # ---------------- 下载兜底 ----------------
    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        before = set(os.listdir(self.cfg.download_dir))
        clicked = self.page.js("""(function(src){
            var media = [...document.querySelectorAll('img,video')]
                .find(m => {
                    var s = m.currentSrc || m.src || '';
                    return s === src || (src && s && (s.includes(src) || src.includes(s)));
                });
            var node = media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if (!node && media) {
                node = media.closest('[class*="group/widget-presentation"]') || media.parentElement;
            }
            if (!node) {
                var atts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]');
                if (atts.length) node = atts[atts.length - 1];
            }
            if (!node) return 'none';
            var b = [...node.querySelectorAll('button,[role=button]')]
                .find(x => {
                    var al = (x.getAttribute('aria-label') || '').toLowerCase();
                    var tit = (x.getAttribute('title') || '').toLowerCase();
                    var txt = (x.innerText || '').toLowerCase();
                    var tid = (x.getAttribute('data-testid') || '').toLowerCase();
                    return /下载|保存|download|save/.test(al) || /download|save/.test(tit) || /download|save/.test(txt) || /download/.test(tid);
                });
            if (!b) {
                b = [...node.querySelectorAll('button,[role=button]')].find(x => {
                    return x.querySelector('svg path[d*="M"], svg') && /down|save|arrow/i.test(x.innerHTML);
                });
            }
            if (!b) return 'none';
            b.click(); return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked == "none":
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            new = [f for f in (set(os.listdir(self.cfg.download_dir)) - before)
                   if not f.endswith(".crdownload")]
            if new:
                p = os.path.join(self.cfg.download_dir, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(self.cfg.download_dir, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    @staticmethod
    def _normalize_image(img: str) -> tuple[str, str]:
        """将各种形态的图片输入归一为 (base64_str, mime_type)。"""
        if not img:
            return "", "image/png"
        img = str(img).strip()
        if img.startswith("data:"):
            parts = img.split(",", 1)
            mime = "image/png"
            if ";" in parts[0]:
                mime = parts[0].split(";")[0].replace("data:", "").strip()
            return (parts[1].strip() if len(parts) > 1 else ""), mime
        if img.startswith("http://") or img.startswith("https://"):
            # SSRF 防护：只允许解析到公网地址的 URL（重定向的每一跳也会校验）
            why = _check_public_http_url(img)
            if why:
                log.warning("Từ chối tải ảnh tham chiếu từ xa (%s)", why)
                return "", "image/png"
            try:
                req = urllib.request.Request(img, headers={"User-Agent": "Mozilla/5.0"})
                import ssl_ctx  # thêm bộ CA certifi: máy có kho chứng chỉ Windows thiếu gốc vẫn tải được ảnh
                opener = urllib.request.build_opener(_SafeRedirectHandler, ssl_ctx.https_handler())
                with opener.open(req, timeout=20) as resp:
                    mime = resp.headers.get_content_type() or "image/png"
                    if not mime.startswith("image/"):
                        log.warning("URL ảnh tham chiếu trả về không phải ảnh (%s), đã bỏ qua", mime)
                        return "", "image/png"
                    # 多读 1 字节用来判断是否超限，避免把超大文件整个读进内存
                    data = resp.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                    if len(data) > MAX_REFERENCE_IMAGE_BYTES:
                        log.warning("Ảnh tham chiếu vượt quá %d MB, đã bỏ qua", MAX_REFERENCE_IMAGE_BYTES >> 20)
                        return "", "image/png"
                    return base64.b64encode(data).decode("ascii"), mime
            except Exception as e:
                log.warning("Tải ảnh tham chiếu từ xa thất bại: %s", e)
                return "", "image/png"
        # 不再接受服务器本地文件路径：任何持有 API key 的调用方都能借此读取本机任意文件
        # （.env、accounts.json…）并上传到 muse.ai。本地图片请由客户端转成 data URL 再提交。
        if len(img) < 4096 and os.path.exists(img):
            log.warning("Từ chối dùng tệp cục bộ của máy chủ làm ảnh tham chiếu: %s", os.path.basename(img))
            return "", "image/png"
        return img, "image/png"

    def _clear_attachments(self):
        """清除聊天输入框里遗留的附件缩略图（兼容中/英文 UI）。"""
        try:
            self.page.js(
                "(function(){"
                "var btns=Array.from(document.querySelectorAll('button[aria-label]')).filter(function(b){"
                "var al=b.getAttribute('aria-label')||'';"
                "return /remove\\s*attachment|移除附件|删除附件|移除|删除/i.test(al);"
                "});"
                "btns.forEach(function(b){b.click();});"
                "Array.from(document.querySelectorAll('input[type=\"file\"]')).forEach(function(inp){inp.value='';});"
                "return btns.length;"
                "})()")
            time.sleep(0.3)
        except Exception:
            pass

    def _attach_image(self, image_data: str):
        """将参考图通过 DataTransfer 附加到输入框，杜绝使用旧历史图片。"""
        if not image_data:
            return
        b64, mime = self._normalize_image(image_data)
        if not b64:
            raise MuseGenerationError("Đọc ảnh tham chiếu thất bại, đã dừng tạo")

        self._clear_attachments()

        _INJECT_JS = """
        (function(b64, mime) {
            try {
                var byteChars = atob(b64);
                var byteNumbers = new Array(byteChars.length);
                for (var i = 0; i < byteChars.length; i++) {
                    byteNumbers[i] = byteChars.charCodeAt(i);
                }
                var byteArray = new Uint8Array(byteNumbers);
                var blob = new Blob([byteArray], {type: mime});
                var ext = mime.split('/')[1] || 'png';
                if (ext === 'jpeg') ext = 'jpg';
                var file = new File([blob], 'reference_image.' + ext, {type: mime});
                // 现网 composer 里可能有多个 file input；优先取位于 composer 内的那个
                var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                if (!inputs.length) return JSON.stringify({ok: false, err: 'no-file-input'});
                var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                var composer = ov ? ov.closest('form') : null;
                var input = null;
                if (composer) {
                    input = inputs.find(function(x){ return composer.contains(x); }) || null;
                }
                if (!input) {
                    // 退而求其次：取不在对话气泡里的那个 input
                    input = inputs.find(function(x){
                        return !x.closest('[class*=chat-user-bubble], [class*="group/msg"]');
                    }) || inputs[0];
                }
                // 有些版本 accept 为空，补上 image/* 让页面接受本次 File
                if (!input.getAttribute('accept')) input.setAttribute('accept', 'image/*');
                var dt = new DataTransfer();
                dt.items.add(file);
                input.files = dt.files;
                input.dispatchEvent(new Event('change', {bubbles: true}));
                input.dispatchEvent(new Event('input', {bubbles: true}));
                return JSON.stringify({ok: true});
            } catch(e) {
                return JSON.stringify({ok: false, err: String(e)});
            }
        })(%s, %s)
        """
        try:
            raw_res = self.page.js(_INJECT_JS % (json.dumps(b64), json.dumps(mime)))
            res_obj = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
            if not res_obj.get("ok"):
                raise MuseGenerationError("Đính kèm ảnh tham chiếu thất bại, đã dừng tạo")
        except Exception as e:
            raise MuseGenerationError("Đính kèm ảnh tham chiếu thất bại, đã dừng tạo") from e

        # 等待输入框附件确认；历史图片不能证明本次上传成功。
        # 现网 UI 已切中文：确认按钮 aria-label = "附加文件"/"移除附件"；
        # 同时兼容英文（Remove attachment / Attach file），并以 composer 内缩略图兜底。
        deadline = time.time() + 15.0
        while time.time() < deadline:
            has_attached = self.page.js(
                """(function(){
                var btns = Array.from(document.querySelectorAll('button[aria-label]'));
                var hasRemove = btns.some(function(b){
                    return /remove\\s*attachment|移除附件|删除附件/i.test(b.getAttribute('aria-label') || '');
                });
                if (hasRemove) return 'remove';
                // 兜底：composer 内出现附件缩略图（img/video）
                var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                var composer = ov ? (ov.closest('form') || ov.parentElement.parentElement.parentElement) : null;
                if (composer) {
                    var media = composer.querySelectorAll('img, video');
                    if (media.length > 0) return 'thumb';
                }
                return '';
                })()"""
            )
            if has_attached:
                break
            time.sleep(0.3)
        else:
            raise MuseGenerationError("Chưa xác nhận tải ảnh tham chiếu, đã dừng tạo")
        time.sleep(0.5)
    # ---------------- 主流程 ----------------
    def generate(self, cookies: dict, prompt: str, expect: str = "image",
                 timeout: int = 240, expires: dict | None = None, account_id: str | None = None,
                 on_progress=None, reference_image: str | None = None,
                 stop_event=None) -> dict:
        self.ensure_page(cookies, expires, account_id=account_id)
        self.reset_thread(for_chat=False)
        self._scroll_bottom()
        if reference_image:
            self._attach_image(reference_image)
        else:
            self._clear_attachments()
        atts_before = self.attachments()
        baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)}
        base = atts_before[-1] if atts_before else {}
        baseline_src = base.get("src") or ""
        base_agent_cnt = self._agent_count()
        if self._send(prompt) not in ("clicked", "enter-sent"):
            raise MuseGenerationError("Chưa xác nhận đã gửi prompt, đã dừng tạo")
        att = self._wait_attachment(
            baseline_src, timeout, expect, on_progress=on_progress,
            base_agent_cnt=base_agent_cnt, base_att_cnt=len(atts_before),
            stop_event=stop_event, baseline_sources=baseline_sources
        )
        if not att:
            self._debug_dump("no-attachment")
            raise MuseGenerationError("Hết thời gian chờ tạo, chưa có kết quả mới")

        os.makedirs(self.cfg.media_dir, exist_ok=True)
        data = mime = url = None
        candidates = []
        if expect == "video" and att.get("vSrc"):
            candidates.append(att["vSrc"])
        if att.get("src") and att.get("src") not in candidates:
            candidates.append(att["src"])
        # Ảnh (iSrc) chỉ là kết quả với task ảnh; với video nó là ảnh bìa -> không bao giờ tải.
        if expect != "video" and att.get("iSrc") and att.get("iSrc") not in candidates:
            candidates.append(att["iSrc"])

        selected_src = candidates[0] if candidates else ""
        for candidate_src in candidates:
            try:
                data, mime, url = self.extract_bytes(candidate_src, expect=expect)
                if data:
                    selected_src = candidate_src
                    break
            except Exception:
                pass

        if not data:
            self._debug_dump("extract-fail")
            for candidate_src in candidates:
                data, mime, url = self._direct_python_download(candidate_src)
                if data:
                    selected_src = candidate_src
                    break

        if data:
            ext = self._pick_ext(mime, url, expect)
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(self.cfg.media_dir, name)
            with open(dst, "wb") as f:
                f.write(data)
            return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                    "kind": "video" if ext in (".mp4", ".webm", ".mov") else "image",
                    "via": "blob", "attachment": att.get("tid"),
                    "w": att.get("w"), "h": att.get("h")}

        path = self._download_fallback(selected_src)
        if not path:
            raise MuseGenerationError("Video đã render xong trên Muse.ai nhưng không thể tải file về bộ nhớ")
        ext = os.path.splitext(path)[1].lower() or ".bin"
        name = f"{uuid.uuid4().hex}{ext}"
        dst = os.path.join(self.cfg.media_dir, name)
        shutil.move(path, dst)
        return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                "kind": "video" if ext in (".mp4", ".webm", ".mov") else "image",
                "via": "download", "attachment": att.get("tid"),
                "w": att.get("w"), "h": att.get("h")}

    @staticmethod
    def _pick_ext(mime: str, url: str, expect: str) -> str:
        m = (mime or "").lower()
        for key, ext in (("mp4", ".mp4"), ("webm", ".webm"), ("png", ".png"),
                         ("jpeg", ".jpg"), ("jpg", ".jpg"), ("webp", ".webp"),
                         ("gif", ".gif")):
            if key in m:
                return ext
        for e in (".mp4", ".webm", ".png", ".jpg", ".webp"):
            if e in (url or "").lower():
                return e
        return ".mp4" if expect == "video" else ".png"

    def _debug_dump(self, tag: str):
        try:
            info = self.page.js(
                "JSON.stringify({atts:[...document.querySelectorAll('" + ATT_SEL + "')]"
                ".map(function(a){var m=a.querySelector('img,video');return {"
                "tid:a.getAttribute('data-testid'),"
                "src:m?(m.currentSrc||m.src||'').slice(0,60):''};}),"
                "buttons:[...document.querySelectorAll('button,[role=button]')]"
                ".filter(b=>b.offsetParent!==null)"
                ".map(b=>b.getAttribute('aria-label')||b.innerText.trim().slice(0,20))"
                ".filter(Boolean).slice(-40),"
                "tail:document.body.innerText.slice(-500)})")
            with open(os.path.join(self.cfg.data_dir, f"debug-{tag}.json"), "w",
                      encoding="utf-8") as f:
                f.write(str(info))
        except Exception:  # noqa: BLE001
            pass

    def create_worker_session(self, cookies: dict, expires: dict | None = None,
                              account_id: str | None = None, timeout: int = 75,
                              ttl_seconds: int = 1800, max_tasks: int = 5) -> "MuseWorkerSession":
        """Khởi tạo một phiên làm việc độc lập (Isolated Browser Context) cho 1 worker thread qua HomeProxy.
        Mỗi worker có Cookie riêng, WebSocket riêng, Proxy riêng và Anti-Detect Stealth Script."""
        self.start()
        now_ts = time.time()

        forwarder_port = None
        proxy_str = None
        if account_id:
            proxy_required = False
            try:
                import proxy_manager
                if proxy_manager.is_proxy_enabled():
                    proxy_required = True
                    proxy_str = proxy_manager.ensure_alive_proxy_for_account(account_id)
                    if proxy_str:
                        forwarder_port = proxy_manager.start_local_forwarder(proxy_str)
                        log.info("🌐 [Worker/HomeProxy] Tài khoản %s gắn Proxy cố định: %s (Forwarder 127.0.0.1:%d)", account_id, proxy_str, forwarder_port)
                else:
                    log.info("⚡ [Worker/Direct] Chế độ KHÔNG FAKE IP: Chạy kết nối trực tiếp cho TK %s", account_id)
            except Exception as pe:
                log.warning("Không thể cấu hình proxy cho TK %s: %s", account_id, pe)
            if proxy_required and not forwarder_port:
                # Tuyệt đối không rơi sang Direct IP gốc VN khi chế độ Fake IP/VPN đang bật (tránh 403 Region Blocked hàng loạt)
                raise MuseVMUnavailableError(
                    "Proxy/VPN đang bật nhưng tạm không có tunnel sống — chặn chạy Direct IP gốc"
                )

        if not account_id or not cookies.get("hatch_vml") or (now_ts - self._last_http_renew.get(account_id, 0) > 600):
            try:
                renew_proxy = f"http://127.0.0.1:{forwarder_port}" if forwarder_port else None
                renewed = self.renew_session_http(cookies, expires, wake_vm=not BROWSER_MANAGES_VM,
                                                  proxy_url=renew_proxy)
                if renewed.get("cookies"):
                    cookies = renewed["cookies"]
                if renewed.get("cookies_exp"):
                    expires = renewed["cookies_exp"]
                if account_id:
                    self._last_http_renew[account_id] = now_ts
            except MuseAuthError:
                raise
            except Exception as e:
                log.warning("Lỗi làm mới session http (%s): %s", account_id, e)
                if not cookies.get("hatch_vml"):
                    raise MuseAuthError("Thiếu cookie máy ảo (hatch_vml) và không lấy được phiên từ /api/session — cần lấy lại cookie mới") from e

        shard = self._acquire_shard_for_new_session()
        bc_params = {}
        if forwarder_port:
            bc_params = {
                "proxyServer": f"http://127.0.0.1:{forwarder_port}",
                "proxyBypassList": "localhost;127.0.0.1"
            }
        try:
            bc_id, target_id = shard.create_context_and_target(bc_params)
        except Exception as cdp_exc:
            # Nếu 1 tiến trình Chrome Shard bị rớt kết nối CDP, tự khởi động lại đúng shard đó 1 lần
            log.warning("♻️ [Multi-Chrome] Chrome Shard #%d mất kết nối CDP (%s) -> khởi động lại shard",
                        shard.index, cdp_exc)
            shard.stop()
            shard.start(self.cfg, allow_orphan_kill=False)
            if shard.index == 0:
                self._sync_primary_refs()
            bc_id, target_id = shard.create_context_and_target(bc_params)

        log.info("🛡️ [Worker/Session] Đã tạo Browser Context #%s trên Chrome #%d (:%d) cho TK %s (Proxy: %s, Forwarder: %s, TTL: %ds, Max Tasks: %d)",
                 bc_id, shard.index, shard.cdp_port, account_id, proxy_str or "Direct", forwarder_port or "None", ttl_seconds, max_tasks)

        with self._pool_lock:
            self._inflight_bc_ids.add(bc_id)

        ws_url = f"ws://127.0.0.1:{shard.cdp_port}/devtools/page/{target_id}"
        page: CDP | None = None
        try:
            page = CDP(ws_url, timeout=180)
            # Chỉ bật Page (cần cho script chống phát hiện). KHÔNG bật Network/Runtime: code không dùng sự kiện của chúng,
            # mà trang Muse đẩy về liên tục (khung websocket, request...) -> mỗi lệnh CDP phải giải mã cả đống sự kiện
            # tồn đọng, làm app ngốn CPU khi chạy nhiều luồng. Cookie / evaluate / screenshot không cần các domain này.
            page.send("Page.enable")
            page.send("Page.addScriptToEvaluateOnNewDocument", {"source": STEALTH_JS})
            page.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": self.cfg.download_dir})
            # Gắn bộ đệm RAM+đĩa cho /_next/static/* & /images/* TRƯỚC khi điều hướng để không tải lặp 3.5MB/tab qua VPN
            shard.attach_static_cache(
                target_id,
                proxy_url=f"http://127.0.0.1:{forwarder_port}" if forwarder_port else None,
            )

            if BROWSER_MANAGES_VM:
                browser_cookies = {k: v for k, v in cookies.items() if k not in _BROWSER_SKIP_COOKIES}
                log.info("🧪 [Worker/VM] TK %s: trình duyệt tự kết nối VM (không bơm hatch_gw, không wake từ Python)", account_id)
            else:
                browser_cookies = cookies
            self._apply_cookies(page, browser_cookies, expires)
            page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        except Exception:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            shard.dispose_context(bc_id, target_id=target_id)
            with self._pool_lock:
                self._inflight_bc_ids.discard(bc_id)
            raise

        ready = False
        t_start_nav = time.time()
        t_deadline = t_start_nav + timeout
        early_err: Exception | None = None
        wrong_seen_at = 0.0
        hydrating_since = 0.0
        try:
            while time.time() < t_deadline:
                time.sleep(0.25)
                try:
                    st = page.js(
                        "(function(){"
                        "var ta=document.querySelector('textarea');"
                        "if(ta){"
                        "  var inp=document.querySelector('input[type=\"file\"]');"
                        "  var el=inp||ta;"
                        "  var ks=Object.keys(el);"
                        "  for(var i=0;i<ks.length;i++){if(ks[i].indexOf('__react')===0)return 'ready';}"
                        "  if(document.readyState==='complete')return 'ready';"
                        "  return 'hydrating';"
                        "}"
                        "var t=(document.body&&document.body.innerText)||'';"
                        "if(/Muse is disconnected|disconnected Muse to protect/i.test(t))return 'disconnected';"
                        "if(/(^|[.])instagram[.]com$/i.test(location.hostname)||/redirect-cycle/i.test(location.href))return 'login';"
                        "if(document.readyState==='complete'&&/log in|sign in|create an account|continue with instagram|登录/i.test(t))return 'login';"
                        "if(/Something went wrong/i.test(t))return 'wrong';"
                        "return '';})()"
                    ) or ""
                    if st == "ready":
                        ready = True
                        break
                    if st == "hydrating":
                        if hydrating_since == 0.0:
                            hydrating_since = time.time()
                        elif (time.time() - hydrating_since) >= 20.0:
                            # Dự phòng nếu Muse đổi framework không còn khóa __react*
                            ready = True
                            break
                        continue
                    if st == "disconnected":
                        err = MuseAccountDisconnectedError(
                            'Muse đã ngắt kết nối TK này ("Muse is disconnected" — Muse khoá bảo vệ, cần gửi ticket cho Muse để mở lại)')
                        err.kind = "disconnected"
                        early_err = err
                        break
                    if st == "login" and (time.time() - t_start_nav) >= 2.5:
                        err = MuseAccountDisconnectedError(
                            'Phiên TK hết hạn: Muse yêu cầu đăng nhập lại (Instagram/Login) — cần lấy cookie mới cho TK này')
                        err.kind = "login"
                        early_err = err
                        break
                    if st == "wrong":
                        if wrong_seen_at == 0.0:
                            wrong_seen_at = time.time()
                        elif (time.time() - wrong_seen_at) >= 3.0:
                            err = MuseAccountDisconnectedError(
                                'Trang Muse của TK này báo "Something went wrong / Try again" (phiên TK hỏng hoặc bị Muse cản)')
                            err.kind = "wrong"
                            early_err = err
                            break
                    else:
                        wrong_seen_at = 0.0
                except Exception:
                    pass
        except Exception:
            try:
                page.close()
            except Exception:
                pass
            shard.dispose_context(bc_id, target_id=target_id)
            with self._pool_lock:
                self._inflight_bc_ids.discard(bc_id)
            raise

        if not ready:
            try:
                page.close()
            except Exception:
                pass
            shard.dispose_context(bc_id, target_id=target_id)
            with self._pool_lock:
                self._inflight_bc_ids.discard(bc_id)
            if early_err is not None:
                raise early_err
            raise MuseVMUnavailableError("Khởi tạo trang muse.ai cho worker thất bại hoặc timeout")

        sess = MuseWorkerSession(self, bc_id, target_id, page, account_id,
                                 proxy_str=proxy_str, forwarder_port=forwarder_port,
                                 ttl_seconds=ttl_seconds, max_tasks=max_tasks, shard=shard)
        sess.open_seconds = round(max(0.0, time.time() - t_start_nav), 2)
        with self._pool_lock:
            self._inflight_bc_ids.discard(bc_id)
        return sess

    def _pool_condition(self) -> threading.Condition:
        """与 _pool_lock 绑定的 Condition（懒创建，兼容未走 __init__ 的测试替身）。"""
        cond = getattr(self, "_pool_cond", None)
        if cond is None:
            cond = threading.Condition(self._pool_lock)
            self._pool_cond = cond
        if getattr(self, "_creating", None) is None:
            self._creating = set()
        return cond

    def _slot_keys(self, account_id: str) -> list[str]:
        """Khóa pool cho các phiên của 1 TK: ô 0 = mã TK (như cũ), ô i = "mãTK#i" — tối đa max_jobs_per_account ô."""
        n = max(1, int(getattr(self, "max_jobs_per_account", 1) or 1))
        return [account_id] + [f"{account_id}#{i}" for i in range(1, n)]

    def _free_slot(self, account_id: str) -> str | None:
        """(Gọi trong _pool_lock) Ô rảnh của TK: ưu tiên ô có phiên rảnh để dùng lại, sau đó ô trống để tạo mới."""
        empty = None
        for k in self._slot_keys(account_id):
            if k in self._creating:
                continue
            s = self._session_pool.get(k)
            if s is None:
                empty = empty or k
            elif not s.in_use:
                return k
        return empty

    def acquire_session(self, account_id: str, cookies: dict, expires: dict | None = None, timeout: int = 75) -> "MuseWorkerSession":
        """Lấy Browser Session còn hạn TTL từ pool hoặc tạo phiên mới toanh qua HomeProxy.

        并发约定：
          * _pool_lock 内只做字典快照/标记，任何 CDP / 代理探测等慢 I/O 都在锁外执行；
          * 被取出的 session 标记 in_use=True，release 时清除 —— 同一页面绝不会被两个请求同时驱动；
          * 同一账号同一时刻只允许一个线程创建 session（_creating），其它线程等待其完成/释放；
          * 等待超过 timeout 仍被占用时，创建一个不入池的临时 session（release 时直接关闭）。
        """
        cond = self._pool_condition()
        wait_deadline = time.time() + max(5, int(timeout or 0))
        with cond:
            while True:
                key = self._free_slot(account_id)
                if key is not None:
                    break
                remaining = wait_deadline - time.time()
                if remaining <= 0:
                    break
                cond.wait(min(remaining, 1.0))
            existing = self._session_pool.get(key) if key is not None else None
            if key is None:
                mode = "ephemeral"
            elif existing is not None:
                existing.in_use = True
                mode = "reuse"
            else:
                self._creating.add(key)
                mode = "create"

        if mode == "reuse":
            reused = False
            try:
                if not existing.is_expired() and existing.is_alive():
                    age = int(time.time() - existing.created_at)
                    log.info("⚡ [Session Pool] Tái sử dụng session còn hạn TTL cho TK %s (Tuổi: %ds/%ds, Task: %d/%d)",
                             account_id, age, existing.ttl_seconds, existing.task_count, existing.max_tasks)
                    existing.reset_thread(for_chat=False)
                    existing.last_used_at = time.time()
                    existing.task_count += 1
                    reused = True
                    return existing
                age = int(time.time() - existing.created_at)
                log.info("♻️ [TTL Expiry] Session của TK %s đã hết hạn TTL (Tuổi: %ds/%ds, Tasks: %d/%d) -> Tự động hủy và tạo phiên sạch mới qua HomeProxy để tránh bị phát hiện!",
                         account_id, age, existing.ttl_seconds, existing.task_count, existing.max_tasks)
            finally:
                if not reused:
                    # 过期/失活：移出池并直接转入「创建中」，避免别的线程在间隙里抢到旧 session
                    with cond:
                        existing.in_use = False
                        if self._session_pool.get(key) is existing:
                            self._session_pool.pop(key, None)
                        self._creating.add(key)
                        cond.notify_all()
            try:
                existing.close()
            except Exception:  # noqa: BLE001
                pass
            mode = "create"

        if mode == "ephemeral":
            log.warning("⏳ [Session Pool] Session của TK %s đang bận quá %ds -> tạo phiên tạm thời (không đưa vào pool)",
                        account_id, max(5, int(timeout or 0)))
            session = self.create_worker_session(
                cookies=cookies,
                expires=expires,
                account_id=account_id,
                timeout=timeout,
                ttl_seconds=self.browser_ttl_seconds,
                max_tasks=self.browser_max_tasks
            )
            session.task_count += 1
            session.in_use = True
            session.pooled = False
            return session

        # mode == "create"：本线程持有该账号的创建权
        # Dọn bớt tab rảnh vượt ngưỡng trước khi mở tab mới để không phình hàng trăm tab zombie khi chạy Chia đều
        try:
            self.evict_idle_sessions()
        except Exception:  # noqa: BLE001
            pass
        try:
            session = self.create_worker_session(
                cookies=cookies,
                expires=expires,
                account_id=account_id,
                timeout=timeout,
                ttl_seconds=self.browser_ttl_seconds,
                max_tasks=self.browser_max_tasks
            )
        except BaseException:
            with cond:
                self._creating.discard(key)
                cond.notify_all()
            raise
        session.task_count += 1
        session.in_use = True
        session.pool_key = key
        stale = None
        with cond:
            self._creating.discard(key)
            old = self._session_pool.get(key)
            if old is not None and old is not session:
                if old.in_use:
                    old.close_requested = True
                else:
                    stale = old
            self._session_pool[key] = session
            cond.notify_all()
        if stale is not None:
            try:
                stale.close()
            except Exception:  # noqa: BLE001
                pass
        return session

    def release_session(self, session: "MuseWorkerSession", error: bool = False):
        """Trả session về Pool hoặc giải phóng ngay nếu có lỗi / hết TTL."""
        if not session or not session.account_id:
            if session:
                session.close()
            return
        cond = self._pool_condition()
        # 慢 I/O（代理探测 / CDP 存活检查）放在锁外
        expired = False
        alive = True
        close_requested = getattr(session, "close_requested", False)
        pooled = getattr(session, "pooled", True)
        if not error and not close_requested and pooled:
            expired = session.is_expired()
            alive = (not expired) and session.is_alive()
        key = getattr(session, "pool_key", None) or session.account_id
        # Ô vượt quá số video cùng lúc / TK hiện tại (vừa giảm cài đặt) -> đóng luôn, không giữ tab thừa
        over_limit = key not in self._slot_keys(session.account_id)
        close_it = error or close_requested or not pooled or expired or not alive or over_limit
        if not close_it:
            # Còn giữ trong pool: dừng video vừa sinh (đang tự phát lặp) và điều hướng ngầm về /thread/new
            # trước khi trả về, lúc phiên vẫn in_use nên tác vụ sau dùng được ngay không tốn 2-4s tải trang.
            session.pause_media()
            session.pre_navigate_new_thread()
        with cond:
            session.in_use = False
            session.last_used_at = time.time()
            cur = self._session_pool.get(key)
            if not close_it and getattr(session, "close_requested", False):
                close_it = True  # 检查期间被要求关闭
            if not close_it and cur is not None and cur is not session:
                close_it = True  # 槽位已被新 session 占用，旧的直接关闭
            if close_it:
                if cur is session:
                    self._session_pool.pop(key, None)
            else:
                self._session_pool[key] = session
            cond.notify_all()
        if close_it:
            log.log(logging.DEBUG if error else logging.INFO,
                    "♻️ [TTL/Release] Giải phóng phiên của TK %s (Lỗi: %s, Hết hạn: %s, Tasks: %d)",
                    session.account_id, error, expired, session.task_count)
            session.close()
        else:
            try:
                self.evict_idle_sessions()
            except Exception:  # noqa: BLE001
                pass

    def evict_idle_sessions(
        self,
        max_idle: int | None = None,
        idle_ttl_s: float | None = None,
        async_close: bool = True,
    ) -> int:
        """Đóng bớt các tab Chrome đang rảnh (LRU + quá hạn rảnh) để chống tràn RAM/CPU khi chạy nhiều TK
        ở chế độ Chia đều luân phiên. Tuyệt đối không động vào phiên đang in_use."""
        limit = max(0, int(self.browser_max_idle_sessions if max_idle is None else max_idle))
        idle_ttl = max(0.0, float(self.browser_idle_timeout_seconds if idle_ttl_s is None else idle_ttl_s))
        now = time.time()
        cond = self._pool_condition()
        evicted: list["MuseWorkerSession"] = []
        with cond:
            keep_idle: list[tuple[str, "MuseWorkerSession"]] = []
            for k, s in list(self._session_pool.items()):
                if getattr(s, "in_use", False):
                    continue
                expired_idle = (
                    getattr(s, "is_closed", False)
                    or (now - s.created_at) >= s.ttl_seconds
                    or s.task_count >= s.max_tasks
                    or (idle_ttl > 0 and (now - s.last_used_at) >= idle_ttl)
                )
                if expired_idle:
                    self._session_pool.pop(k, None)
                    evicted.append(s)
                else:
                    keep_idle.append((k, s))
            if len(keep_idle) > limit:
                keep_idle.sort(key=lambda item: getattr(item[1], "last_used_at", 0.0))
                overflow = len(keep_idle) - limit
                for k, s in keep_idle[:overflow]:
                    self._session_pool.pop(k, None)
                    evicted.append(s)
            if evicted:
                cond.notify_all()

        if evicted:
            def _close_batch(batch):
                for s in batch:
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass

            log.info("🧹 [Pool LRU] Đóng %d tab Chrome rảnh để giải phóng RAM/CPU (giữ tối đa %d tab ấm)",
                     len(evicted), limit)
            if async_close and len(evicted) > 2:
                threading.Thread(target=_close_batch, args=(evicted,), daemon=True, name="pool-evict").start()
            else:
                _close_batch(evicted)

        # Định kỳ (mỗi 120s) tự quét và hủy BrowserContext mồ côi trên các Chrome Shard
        try:
            self.purge_orphan_contexts(min_interval_s=120.0)
        except Exception:  # noqa: BLE001
            pass

        # Tự tắt các Chrome Shard phụ (#1, #2...) nếu rảnh trắng quá 5 phút (hoặc chạy >6h khi rảnh trắng) để trả RAM
        idle_shards: list[_ChromeShard] = []
        with self._pool_lock:
            referenced_shards = {getattr(s, "shard", None) for s in self._session_pool.values()}
            has_inflight = bool(getattr(self, "_inflight_bc_ids", None))
        with self._shards_lock:
            for sh in self._shards[1:]:
                if not sh.is_running() or sh.active_contexts > 0 or sh in referenced_shards or has_inflight:
                    continue
                idle_for = now - sh.last_active_at
                uptime = (now - sh.started_at) if sh.started_at > 0 else 0.0
                if idle_for >= 300.0 or (uptime >= 21600.0 and idle_for >= 60.0):
                    idle_shards.append(sh)
        for sh in idle_shards:
            try:
                log.info("🧹 [Multi-Chrome] Tắt Chrome Shard #%d (rảnh / quá 6h) để giải phóng RAM", sh.index)
                sh.stop()
            except Exception:  # noqa: BLE001
                pass
        return len(evicted)

    def close_session_for_account(self, account_id: str):
        """Hủy phiên trình duyệt đang chạy của tài khoản (dùng khi xoay proxy hoặc đổi cookie).

        正在被使用的 session 不会被强行关闭：标记 close_requested，在 release 时关闭。"""
        cond = self._pool_condition()
        idle = []
        with cond:
            for k in [k for k in self._session_pool if k == account_id or k.startswith(f"{account_id}#")]:
                s = self._session_pool.pop(k)
                if s.in_use:
                    s.close_requested = True
                else:
                    idle.append(s)
            cond.notify_all()
        for s in idle:
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass

    def close_all_sessions(self):
        """Hủy tất cả các phiên trình duyệt đang chạy trong pool.

        空闲 session 立即关闭；使用中的标记 close_requested，在 release 时关闭。"""
        cond = self._pool_condition()
        with cond:
            idle = []
            for s in list(self._session_pool.values()):
                if s.in_use:
                    s.close_requested = True
                else:
                    idle.append(s)
            self._session_pool.clear()
            cond.notify_all()
        for s in idle:
            try:
                s.close()
            except Exception:
                pass

    def get_warm_idle_account_ids(self) -> set[str]:
        """Trả về nhanh tập account_id đang có Browser Context rảnh còn hạn TTL trong pool (không chạm CDP)."""
        now = time.time()
        warm: set[str] = set()
        with self._pool_lock:
            for slot_key, s in self._session_pool.items():
                if getattr(s, "in_use", False) or getattr(s, "is_closed", False):
                    continue
                if (now - s.created_at) >= s.ttl_seconds or s.task_count >= s.max_tasks:
                    continue
                aid = s.account_id or slot_key.split("#", 1)[0]
                if aid:
                    warm.add(aid)
        return warm

    def active_session_counts(self) -> tuple[int, int]:
        """Trả về (tổng số Browser Context trong pool, số phiên đang in_use)."""
        with self._pool_lock:
            total = len(self._session_pool)
            in_use = sum(1 for s in self._session_pool.values() if getattr(s, "in_use", False))
        return total, in_use

    def creating_session_count(self) -> int:
        """Số phiên trình duyệt đang đồng thời khởi tạo (mở trang mới)."""
        with self._pool_lock:
            return len(getattr(self, "_creating", None) or ())

    def get_pool_status(self) -> list[dict]:
        """Trả về thông tin chi tiết các session và thời gian TTL còn lại."""
        now = time.time()
        out = []
        # 锁内只做快照，is_expired（代理探测）/ is_alive（CDP）放到锁外
        with self._pool_lock:
            snapshot = list(self._session_pool.items())
        for aid, s in snapshot:
            age = int(now - s.created_at)
            ttl_left = max(0, s.ttl_seconds - age)
            in_use = bool(getattr(s, "in_use", False))
            out.append({
                "account_id": s.account_id or aid,
                "slot": aid,
                "age_seconds": age,
                "ttl_seconds": s.ttl_seconds,
                "ttl_remaining_seconds": ttl_left,
                "tasks_completed": s.task_count,
                "max_tasks": s.max_tasks,
                "proxy": s.proxy_str,
                "is_expired": s.is_expired(),
                # 使用中的页面不去打 CDP（会与正在执行的任务抢同一连接），按未关闭视为存活
                "is_alive": (not s.is_closed) if in_use else s.is_alive(),
                "in_use": in_use,
            })
        return out


# Prompt hiện "Delivery not confirmed" liên tục quá số giây này thì coi như VM của tài khoản không kết nối được.
UNDELIVERED_GRACE_SECONDS = 35
# Sau khi gửi bao lâu mà trang vẫn ở /thread/new và agent chưa trả lời thì coi là prompt không tới được VM.
STUCK_NEW_THREAD_SECONDS = 65
# Khi đã sang /thread/<id> mà không còn nút Stop và không có video mới quá số giây này thì coi là VM bị treo ngầm.
STUCK_INACTIVE_SECONDS = 90
# Khoảng cách tối thiểu (giây) giữa 2 luồng cùng 1 tài khoản khi nạp ảnh tham chiếu & gửi prompt lên máy ảo Muse
# để tránh 2 tab cùng ghi vào /home/hatch/workspace/ và gọi sub-agent cùng lúc gây nghẽn/treo VM.
SAME_ACCOUNT_SEND_DELAY = 18.0
_ACC_SEND_META_LOCK = threading.Lock()
_ACC_SEND_LOCKS: dict[str, threading.Lock] = {}
_ACC_LAST_SEND_TS: dict[str, float] = {}

# Nhận diện đầy đủ các thông báo hết hạn mức 24h / hết quota tạo video (tiếng Trung, Việt, Anh, Tagalog và Scheduled task)
_QUOTA_EXHAUSTED_RE = re.compile(
    r"额度不足|积分不足|达到上限|配额已用完|额度已用完|"
    r"(?:视频|生成|今日|每日|日)[^\n]{0,20}(?:额度|配额|限额)[^\n]{0,25}(?:用完|耗尽|上限|限制|未恢复|没恢复|恢复)|"
    r"(?:额度|配额|限额)[^\n]{0,20}(?:已用完|耗尽|未恢复|没恢复|还没恢复|恢复后)|"
    r"(?:用完|耗尽|达到)[^\n]{0,25}(?:视频|生成)[^\n]{0,15}(?:额度|配额|上限|限制)|"
    r"每日[^\n]{0,20}(?:视频|配额|额度)[^\n]{0,20}(?:用完|耗尽|上限|限制)|"
    r"24\s*小时[^\n]{0,25}(?:视频|配额|额度|限额)[^\n]{0,20}(?:用完|耗尽|上限|限制|未恢复|没恢复)|"
    r"触达\s*429\s*限流|429[^\n]{0,20}(?:限流|额度|配额|quota|limit|giới hạn|hạn mức)|"
    r"(?:记入|加入)排队[^\n]{0,35}(?:额度|恢复后|自动生成)|"
    r"单次自动重试|今晚[^\n]{0,20}自动重试|one-time auto-retry|"
    r"đã\s*hết\s*mức\s*sử\s*dụng|out\s*of\s*usage|"
    r"hết\s*(?:hạn\s*mức|hạn\s*ngạch|mức\s*sử\s*dụng|quota|lượt\s*(?:tạo|video))|"
    r"(?:đạt|chạm|vượt|lỗi|báo)\s*giới\s*hạn\s*(?:(?:tạo\s*)?video|24\s*giờ|24h|hàng\s*ngày)|"
    r"giới\s*hạn\s*(?:tạo\s*)?video\s*(?:trong\s*)?(?:24\s*(?:giờ|h)|hàng\s*ngày|trong\s*ngày)|"
    r"(?:hạn\s*mức|hạn\s*ngạch|giới\s*hạn|quota)[^\n]{0,55}(?:đã\s*hết|vẫn\s*đang\s*hết|đang\s*hết|cạn\s*kiệt|chưa\s*khôi\s*phục|vượt\s*quá)|"
    r"trong\s*24\s*giờ\s*qua[^\n]{0,30}(?:đã\s*hết|đang\s*hết)|"
    r"(?:đã\s*xếp\s*hàng|đưa\s*vào\s*danh\s*sách\s*chờ|thêm\s*vào\s*danh\s*sách\s*chờ|đã\s*vào\s*hàng\s*đợi)[^\n]{0,80}(?:retry|thử\s*lại|hạn\s*mức|quota|đang\s*nợ|video)?|"
    r"out of credits|token limit|quota exceeded|limit reached|"
    r"video_daily_budget_exhausted|daily_budget_exhausted|"
    r"video\s*budget\s*is\s*(?:still\s*)?exhausted|budget\s*window\s*resets|pagkatapos\s*ng\s*budget\s*reset|"
    r"(?:added\s*to|queued\s*for|in)\s*the\s*retry\s*(?:run|batch)|batch\s*retry\s*(?:at|after)|videos?\s*owed\s*in\s*total|video\s*\d+\s*of\s*\d+\s*owed|"
    r"24-hour video (?:generation )?(?:limit|quota)|daily video (?:generation )?(?:limit|quota)|"
    r"video (?:generation )?quota[^\n]{0,30}(?:exhausted|maxed out|reached|used up|limit)|"
    r"quota is (?:still )?maxed out|naabot na[^\n]{0,30}video limit|"
    r"Scheduled task[\s\S]{0,120}(?:视频|额度|配额|video|quota|tomorrow|will finish|will generate|Scheduled:)|"
    r"已为你设置好定时任务[^\n]{0,40}(?:额度|配额)|"
    # Các câu Muse trả lời bằng chữ khi hết hạn mức 24h (thu thập từ log thật 20/10) — trước đây lọt thành "chỉ phản hồi văn bản"
    r"(?:hạn\s*mức|quota|giới\s*hạn|ngân\s*sách|dung\s*lượng)[^\n]{0,40}(?:video|24\s*(?:giờ|h)|trong\s*ngày|hàng\s*ngày)[^\n]{0,45}"
    r"(?:cạn|hết|đầy|chưa\s*(?:mở|reset|hồi|khôi\s*phục|được\s*làm\s*mới)|đã\s*dùng\s*hết)|"
    r"hết\s*(?:giới\s*hạn|lượt)|chạm\s*(?:tới\s*|đến\s*)?giới\s*hạn|"
    r"video\s*limit|(?:daily\s*)?video\s*budget|"
    r"(?:lỗi|báo|error|code|mã)\s*:?\s*429|429\s*(?:ulit|error|lỗi)|"
    # Agent đã tự lập hàng chờ / lịch chạy lại (vì nó biết TK hết hạn mức) -> không tạo video, chỉ ghi nhận
    r"(?:vào|trong|ở|joining)\s*(?:the\s*)?(?:[\d:]+\s*)?(?:hàng\s*(?:chờ|đợi)|danh\s*sách\s*chờ|retry)|retry\s*run|lượt\s*chạy\s*lại|"
    r"chạy\s*lại\s*lúc|thử\s*lại\s*(?:toàn\s*bộ\s*)?lúc|xếp\s*thứ\s*\d|auto-queue|"
    r"(?:^|\n)\s*#\d{3,4}\s*(?:đã\s*nhận|nhận|received)",
    re.I,
)

# Nhận diện lỗi IP/Proxy hoặc gốc tài khoản bị chặn khu vực (403 Region Blocked / video_not_available)
_REGION_BLOCKED_RE = re.compile(
    r"(?:isn't|is\s+not|not)\s+available(?:\s+for\s+this\s+account)?\s+in\s+(?:your|its|this)\s+(?:country|region)|"
    r"video_not_available|"
    r"region(?:al)?\s*(?:restriction|block)|"
    r"区域不可用|地区不可用|国家或地区不可用|"
    r"không\s*(?:khả\s*dụng|được\s*hỗ\s*trợ|hỗ\s*trợ)\s*(?:tại|ở)\s*(?:quốc\s*gia|khu\s*vực|vùng)|"
    r"(?:tính\s*năng\s*(?:tạo|sinh)\s*video|video)[^\n]{0,50}(?:không\s*khả\s*dụng|chưa\s*hỗ\s*trợ)[^\n]{0,30}(?:quốc\s*gia|khu\s*vực)|"
    r"(?:giới\s*hạn|hạn\s*chế|chặn)\s*(?:khu\s*vực|vùng\s*địa\s*lý|quốc\s*gia)|"
    r"403[^\n]{0,30}(?:区域|地区|region|country|khu vực|quốc gia|downstream)",
    re.I,
)

# Nhận diện lỗi máy ảo Muse tìm sai đường dẫn ảnh tham chiếu (/home/user/ thay vì /home/hatch/workspace/)
_VM_IMAGE_PATH_ERR_RE = re.compile(
    r"(?:图片|参考图|文件)路径[^\n]{0,15}(?:写错|不存在|找不到|错误)|"
    r"找不到你刚上传的参考图|无法读取[^\n]{0,15}参考图|"
    r"không\s*tìm\s*thấy\s*(?:ảnh\s*tham\s*chiếu|tệp\s*ảnh|đường\s*dẫn\s*ảnh)|"
    r"reference\s*image\s*(?:path\s*)?(?:not\s*found|does\s*not\s*exist)",
    re.I,
)

# Nhận diện lỗi dịch vụ tạo video tạm thời từ chính máy chủ Muse.ai (502/503/504, quá tải, không khả dụng...)
# -> KHÔNG do tài khoản cũng KHÔNG do sản phẩm: không phạt TK nghỉ 30p-4h, không trừ điểm TK, trả SP về pending.
_SERVICE_OUTAGE_RE = re.compile(
    r"(?:dịch\s*vụ|hệ\s*thống|công\s*cụ|máy\s*chủ|bên|phía)\s*(?:(?:tạo|làm|sinh)\s*)?video[^\n]{0,60}"
    r"(?:đang\s*lỗi|gặp\s*lỗi|báo\s*lỗi|lỗi\s*phía|quá\s*tải|không\s*khả\s*dụng|tạm\s*thời|ngừng|sự\s*cố|50[0234])|"
    r"(?:lỗi\s*hệ\s*thống|lỗi\s*máy\s*chủ|lỗi\s*tạm\s*thời|lỗi\s*phía\s*(?:máy\s*chủ|dịch\s*vụ|hệ\s*thống)|"
    r"đang\s*quá\s*tải|tạm\s*thời\s*không\s*khả\s*dụng|"
    r"(?:báo\s*)?lỗi\s*50[0234]|báo\s*50[0234]|HTTP\s*50[0234]|\(50[0234]\)|"
    r"502\s*Bad\s*Gateway|503\s*Service\s*Unavailable|504\s*Gateway\s*Timeout|"
    r"Runway\s*vẫn\s*chưa\s*kết\s*nối)|"
    r"video\s*(?:service|generation|backend|server|tool)[^\n]{0,50}"
    r"(?:returned\s*an\s*error|error|unavailable|overloaded|down|failed|50[0234]|temporarily)|"
    r"(?:service|server)\s*(?:is\s*)?(?:currently\s*|temporarily\s*)?(?:unavailable|overloaded|experiencing\s*(?:issues|errors))|"
    r"视频(?:服务|生成服务|系统)[^\n]{0,25}(?:故障|不可用|过载|繁忙|错误|50[0234])|"
    r"chưa\s*tạo\s*được\s*video\s*lúc\s*này|video\s*chưa\s*tạo\s*được(?:\s*lúc\s*này|\s*lần\s*này|,?\s*hệ\s*thống|,?\s*dịch\s*vụ)",
    re.I,
)


_NOT_TEMP_ERR_RE = re.compile(
    r"không\s+phải\s+(?:là\s+)?(?:lỗi|sự\s*cố)\s*tạm\s*thời|"
    r"not\s+(?:a\s+)?temporary\s+(?:error|issue|outage)",
    re.I,
)


def is_quota_exhausted_text(txt: str) -> bool:
    return bool(txt and _QUOTA_EXHAUSTED_RE.search(txt))


def is_service_outage_text(txt: str) -> bool:
    if not txt or _QUOTA_EXHAUSTED_RE.search(txt):
        return False
    cleaned = _NOT_TEMP_ERR_RE.sub("", txt)
    return bool(_SERVICE_OUTAGE_RE.search(cleaned))

# Nhận diện phản hồi văn bản kiểu "video đã tạo xong / đính kèm bên dưới" để chờ thẻ <video> kịp dựng trên Chrome
# khi chạy nhiều luồng (tránh cắt nhầm video vừa render xong thành lỗi "chỉ phản hồi văn bản").
_MEDIA_REPORT_RE = re.compile(
    r"\.(?:webp|png|jpe?g|mp4|webm|mov)|imagine_media|deliverable|generated\s+.*(?:image|video)|"
    r"verified\s+generated|artifact|\bdone\b|is\s+ready|delivered|passed\s+QC|"
    r"created\s+(?:your|the)\s+video|video\s+(?:is\s+ready|has\s+been\s+(?:created|generated))|"
    r"đã\s+(?:tạo\s+|làm\s+|xuất\s+|render\s+)?xong|tạo\s+xong\s+video|xong\s+rồi|"
    r"hoàn\s+(?:tất|thiện|thành)|đã\s+sẵn\s+sàng|đính\s+kèm\s+bên\s+dưới|"
    r"video\s+(?:\d+\s*(?:s|giây)|dọc|ngang|quảng\s+cáo|review|sản\s+phẩm|của\s+bạn)|"
    r"已生成|已完成|视频已|已为您生成",
    re.I,
)
_MEDIA_NEG_RE = re.compile(
    r"không\s*(?:thể|làm|tạo|nhận\s*được)|từ\s*chối|vi\s*phạm|xin\s*lỗi|"
    r"can'?t|cannot|unable\s+to|declined|against\s+(?:our|the)\s+polic|sorry|"
    r"无法|不能|做不了|抱歉",
    re.I,
)


def _is_media_report_text(txt: str) -> bool:
    if not txt:
        return False
    return bool(_MEDIA_REPORT_RE.search(txt)) and not bool(_MEDIA_NEG_RE.search(txt))


class MuseWorkerSession:
    """Phiên chạy độc lập của một Worker Thread trên Browser Context riêng biệt qua HomeProxy,
    hỗ trợ quản lý vòng đời TTL (Time-To-Live) và số lượng task tối đa để tránh bị phát hiện."""
    def __init__(self, engine: MuseEngine, bc_id: str, target_id: str, page: CDP,
                 account_id: str | None, proxy_str: str | None = None, forwarder_port: int | None = None,
                 ttl_seconds: int = 1800, max_tasks: int = 5, shard: _ChromeShard | None = None):
        self.engine = engine
        self.cfg = engine.cfg
        self.shard = shard
        self.bc_id = bc_id
        self.target_id = target_id
        self.page = page
        self.account_id = account_id
        self.proxy_str = proxy_str
        self.forwarder_port = forwarder_port
        self.created_at = time.time()
        self.last_used_at = time.time()
        self.task_count = 0
        self.ttl_seconds = ttl_seconds
        self.max_tasks = max_tasks
        self.is_closed = False
        self.in_use = False
        self.pooled = True
        self.pool_key = account_id  # ô trong pool (gán lại khi acquire_session tạo phiên)
        self.close_requested = False

    def is_expired(self) -> bool:
        """Kiểm tra session đã quá hạn TTL (thời gian sống) hoặc vượt quá số task cho phép chưa."""
        if self.is_closed:
            return True
        now = time.time()
        if (now - self.created_at) >= self.ttl_seconds:
            return True
        if self.task_count >= self.max_tasks:
            return True
        if self.account_id:
            try:
                import proxy_manager
                if not proxy_manager.is_proxy_enabled():
                    # Đã TẮT proxy mà phiên vẫn đi qua proxy -> mở lại phiên chạy trực tiếp
                    if self.proxy_str:
                        return True
                else:
                    # Đã BẬT proxy (phiên đang chạy trực tiếp) hoặc proxy của TK đã đổi -> mở lại qua proxy đúng
                    p = proxy_manager.ensure_alive_proxy_for_account(self.account_id)
                    if p and p != self.proxy_str:
                        return True
            except Exception:
                pass
        return False

    def is_alive(self) -> bool:
        if self.is_closed:
            return False
        try:
            # Nếu phiên vừa được pre_navigate_new_thread() điều hướng về /thread/new qua proxy chậm,
            # đợi tối đa 6s cho textarea kịp render thay vì vội kết luận phiên chết và hủy Browser Context.
            for _ in range(20):
                st = self.page.js(
                    "(function(){"
                    "if(document.querySelector('textarea'))return 'ok';"
                    "var h=location.href||'';"
                    "if(h.indexOf('muse.ai')===-1)return 'dead';"
                    "var t=(document.body&&document.body.innerText)||'';"
                    "if(/Muse is disconnected|Something went wrong|log in|sign in/i.test(t))return 'dead';"
                    "return 'loading';})()",
                    timeout=5,
                )
                if st == "ok":
                    return True
                if st == "dead":
                    return False
                time.sleep(0.3)
            return False
        except Exception:
            return False

    def pre_navigate_new_thread(self):
        """Điều hướng ngầm về /thread/new ngay khi vừa xong việc để tác vụ kế tiếp không phải chờ tải trang."""
        if self.is_closed:
            return
        try:
            self._clear_attachments()
            self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
        except Exception:
            pass

    def reset_thread(self, for_chat: bool = False):
        """Làm sạch trang và đảm bảo quay về trạng thái sẵn sàng cho tác vụ tiếp theo."""
        try:
            self._clear_attachments()
            already_clean = False
            if not for_chat:
                try:
                    already_clean = bool(self.page.js(
                        "location.pathname === '/thread/new' && document.readyState === 'complete' && "
                        "!!document.querySelector('textarea') && "
                        "!document.querySelector('[class*=\"chat-user-bubble\"]')"
                    ))
                except Exception:
                    already_clean = False
            if not already_clean:
                self.page.send("Page.navigate", {"url": "https://muse.ai/thread/new"})
                t_end = time.time() + 10.0
                while time.time() < t_end:
                    time.sleep(0.15)
                    if self.page.js("!!document.querySelector('textarea')"):
                        break
        except Exception:
            pass

    def close(self):
        """Đóng trang và hủy hoàn toàn Browser Context trên đúng Chrome Shard để giải phóng RAM triệt để."""
        if self.is_closed:
            return
        self.is_closed = True
        try:
            self.page.close()
        except Exception:
            pass
        shard = getattr(self, "shard", None)
        try:
            if shard is not None:
                shard.dispose_context(self.bc_id, target_id=self.target_id)
            else:
                with self.engine._browser_lock:
                    self.engine.browser.send('Target.disposeBrowserContext', {'browserContextId': self.bc_id})
        except Exception:
            pass


    def attachments(self) -> list[dict]:
        try:
            raw = self.page.js(self.engine._ATT_JS)
            return json.loads(raw) if raw else []
        except Exception:
            return []

    def _scroll_bottom(self):
        try:
            # Bản có cache vùng cuộn (window.__m2aScroller) — không quét toàn bộ DOM mỗi lần gọi.
            self.page.js(_SCROLL_BOTTOM_JS)
        except Exception:
            pass

    _PAUSE_MEDIA_JS = (
        "(function(){var n=0;document.querySelectorAll('video,audio').forEach(function(m){"
        "try{m.pause();m.removeAttribute('src');"
        "m.querySelectorAll('source').forEach(function(s){s.remove();});m.load();n++;}catch(e){}});"
        "return n;})()"
    )

    def pause_media(self):
        """Dừng và tháo nguồn mọi video/audio trên trang. Video Muse vừa sinh ra tự phát lặp và bị giải mã
        bằng CPU (đã tắt GPU) suốt thời gian phiên nằm chờ trong pool -> tốn CPU vô ích."""
        if self.is_closed:
            return
        try:
            self.page.js(self._PAUSE_MEDIA_JS, timeout=5)
        except Exception:
            pass

    def _agent_count(self) -> int:
        try:
            return int(self.page.js(self.engine._AGENT_COUNT_JS) or 0)
        except Exception:
            return 0

    def _clear_attachments(self):
        try:
            self.page.js(
                "(function(){"
                "var btns=Array.from(document.querySelectorAll('button[aria-label]')).filter(function(b){"
                "var al=b.getAttribute('aria-label')||'';"
                "return /remove\\s*attachment|移除附件|删除附件|移除|删除/i.test(al);"
                "});"
                "btns.forEach(function(b){b.click();});"
                "Array.from(document.querySelectorAll('input[type=\"file\"]')).forEach(function(inp){inp.value='';});"
                "return btns.length;"
                "})()")
            time.sleep(0.3)
        except Exception:
            pass

    _USER_MSG_STATE_JS = (
        "(function(){var g=[].slice.call(document.querySelectorAll('[class*=\"group/msg\"]'))"
        ".filter(function(x){return x.querySelector('[class*=\"chat-user-bubble\"]');});"
        "var last=g.length?g[g.length-1]:null;"
        "return JSON.stringify({n:g.length,imgs:last?last.querySelectorAll('img').length:0});})()"
    )

    def _user_msg_state(self) -> tuple[int, int]:
        """(số tin nhắn của người dùng trên trang, số ảnh trong tin nhắn cuối)."""
        try:
            st = json.loads(self.page.js(self._USER_MSG_STATE_JS) or "{}")
            return int(st.get("n") or 0), int(st.get("imgs") or 0)
        except Exception:
            return -1, -1

    def _ensure_sent_with_image(self, base_user_msgs: int, wait_seconds: float = 20.0):
        """Tin nhắn vừa gửi phải kèm ảnh tham chiếu. Nếu bong bóng tin nhắn mới hiện ra mà không có ảnh thì Muse
        sẽ trả lời "không nhận được ảnh" sau 1-4 phút -> báo lỗi ngay để đổi tài khoản."""
        if base_user_msgs < 0:
            return
        deadline = time.time() + wait_seconds
        n = imgs = 0
        while time.time() < deadline:
            n, imgs = self._user_msg_state()
            if n > base_user_msgs and imgs > 0:
                return
            time.sleep(0.5)
        if n > base_user_msgs and imgs == 0:
            raise MuseGenerationError("Prompt đã gửi nhưng KHÔNG kèm ảnh tham chiếu (upload ảnh chưa xong) — đổi sang tài khoản khác")

    _DISCONNECTED_JS = ("(function(){var t=(document.body&&document.body.innerText)||'';"
                        "if(/Muse is disconnected|disconnected Muse to protect/i.test(t))return 'disconnected';"
                        "if(/Something went wrong/i.test(t)&&!document.querySelector('textarea'))return 'wrong';"
                        "if(/(^|[.])instagram[.]com$/i.test(location.hostname)||/redirect-cycle/i.test(location.href))return 'login';"
                        "if(document.readyState==='complete'&&!document.querySelector('input[type=\"file\"]')&&/log in|sign in|create an account|continue with instagram|登录/i.test(t))return 'login';"
                        "return '';})()")

    def _raise_if_disconnected(self):
        """Trang TK đang ở màn hình lỗi của Muse -> báo lỗi riêng để app cho TK nghỉ (không giao việc tiếp):
        - 'Muse is disconnected' = Muse khoá bảo vệ TK (nghỉ 6 giờ).
        - Trang chuyển sang instagram.com / redirect-cycle = phiên đăng nhập TK hết hạn, cần lấy cookie mới (khoá TK).
        - 'Something went wrong / Try again' và không còn ô soạn tin = phiên TK hỏng (cookie cũ / Muse cản), nghỉ 1 giờ.
          Màn hình này có thể chớp nhoáng ở TK tốt nên kiểm tra lại sau 2 giây rồi mới kết luận."""
        def _kind():
            try:
                return str(self.page.js(self._DISCONNECTED_JS) or "")
            except Exception:  # noqa: BLE001
                return ""
        kind = _kind()
        if kind == "wrong":
            time.sleep(2.0)
            kind = _kind()
        if kind == "disconnected":
            err = MuseAccountDisconnectedError(
                'Muse đã ngắt kết nối TK này ("Muse is disconnected" — Muse khoá bảo vệ, cần gửi ticket cho Muse để mở lại)')
            err.kind = "disconnected"
            raise err
        if kind == "login":
            err = MuseAccountDisconnectedError(
                'Phiên TK hết hạn: Muse chuyển sang đăng nhập Instagram (redirect-cycle) — cần lấy cookie mới cho TK này')
            err.kind = "login"
            raise err
        if kind == "wrong":
            err = MuseAccountDisconnectedError(
                'Trang Muse của TK này báo "Something went wrong / Try again" (phiên TK hỏng hoặc bị Muse cản — thử đăng nhập lại để lấy cookie mới)')
            err.kind = "wrong"
            raise err

    @staticmethod
    def _normalize_attach_bytes(b64: str, mime: str) -> tuple[bytes, str, str]:
        """Giải mã ảnh tham chiếu và tự chuyển WebP/AVIF sang JPEG chuẩn để Muse.ai không âm thầm bỏ qua ảnh."""
        raw = base64.b64decode(b64)
        cur_mime = (mime or "image/jpeg").lower().strip()
        is_webp = (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP") or ("webp" in cur_mime)
        is_avif = (len(raw) >= 12 and raw[4:8] == b"ftyp") or ("avif" in cur_mime) or ("heic" in cur_mime)
        if is_webp or is_avif or cur_mime not in ("image/jpeg", "image/jpg", "image/png"):
            try:
                from PIL import Image
                with Image.open(io.BytesIO(raw)) as im:
                    if im.mode not in ("RGB",):
                        im = im.convert("RGB")
                    out_buf = io.BytesIO()
                    im.save(out_buf, format="JPEG", quality=92)
                    conv = out_buf.getvalue()
                    if len(conv) > 100:
                        raw = conv
                        cur_mime = "image/jpeg"
                        b64 = base64.b64encode(raw).decode("ascii")
            except Exception:
                pass
        if cur_mime == "image/jpg":
            cur_mime = "image/jpeg"
        return raw, cur_mime, b64

    def _cdp_set_file_input(self, file_path: str) -> tuple[bool, str]:
        """Gắn tệp ảnh qua CDP DOM.setFileInputFiles (native Chromium, isTrusted=true, không qua JS DataTransfer)."""
        _FIND_INPUT_JS = """(function(){
            var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
            if (!inputs.length) return null;
            var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
            var composer = (ov && ov.closest('form')) || document.querySelector('form:has(textarea)') || null;
            var input = null;
            if (composer) {
                input = inputs.find(function(x){ return composer.contains(x); }) || null;
            }
            if (!input) {
                input = inputs.find(function(x){
                    return !x.closest('[class*=chat-user-bubble], [class*="group/msg"]');
                }) || inputs[0];
            }
            if (input) {
                if (!input.getAttribute('accept')) input.setAttribute('accept', 'image/*');
                try { input.value = ''; } catch(_) {}
            }
            return input;
        })()"""
        try:
            ev = self.page.send(
                "Runtime.evaluate",
                {"expression": _FIND_INPUT_JS, "returnByValue": False},
                timeout=10,
            )
            res = ev.get("result", {}).get("result", {})
            oid = res.get("objectId")
            if not oid:
                return False, "no-file-input"
            try:
                desc = self.page.send("DOM.describeNode", {"objectId": oid}, timeout=10)
                bid = (desc.get("result", {}).get("node") or {}).get("backendNodeId")
                if not bid:
                    return False, "no-backend-node-id"
                self.page.send(
                    "DOM.setFileInputFiles",
                    {"backendNodeId": int(bid), "files": [os.path.abspath(file_path)]},
                    timeout=15,
                )
                return True, "cdp"
            finally:
                try:
                    self.page.send("Runtime.releaseObject", {"objectId": oid}, timeout=5)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            return False, f"cdp-err:{type(exc).__name__}:{str(exc)[:80]}"

    def _attach_image(self, image_data: str):
        b64, mime = self.engine._normalize_image(image_data)
        if not b64:
            # Không có ảnh mà prompt lại ghi "dựa trên ảnh vừa tải lên" -> Muse trả lời "không nhận được ảnh",
            # phí 1-4 phút. Dừng ngay để đổi tài khoản / báo lỗi rõ ràng.
            raise MuseGenerationError("Không đọc được ảnh tham chiếu, đã dừng trước khi gửi prompt")
        try:
            raw_bytes, mime, b64 = self._normalize_attach_bytes(b64, mime)
        except Exception as exc:  # noqa: BLE001
            raise MuseGenerationError(f"Không giải mã được ảnh tham chiếu ({exc}), đã dừng trước khi gửi prompt") from exc
        if len(raw_bytes) < 100:
            raise MuseGenerationError("Ảnh tham chiếu rỗng/hỏng (<100B), đã dừng trước khi gửi prompt")

        ext_clean = "png" if "png" in mime else "jpg"
        tmp_attach_dir = os.path.join(self.cfg.data_dir, "tmp_attach")
        tmp_attach_path = ""
        try:
            os.makedirs(tmp_attach_dir, exist_ok=True)
            tmp_attach_path = os.path.join(
                tmp_attach_dir,
                f"ref_{os.getpid()}_{uuid.uuid4().hex[:12]}.{ext_clean}",
            )
            with open(tmp_attach_path, "wb") as tf:
                tf.write(raw_bytes)
        except OSError:
            tmp_attach_path = ""

        _INJECT_JS = """
        (function(b64, mime) {
            try {
                var byteChars = atob(b64);
                var byteNumbers = new Array(byteChars.length);
                for (var i = 0; i < byteChars.length; i++) {
                    byteNumbers[i] = byteChars.charCodeAt(i);
                }
                var byteArray = new Uint8Array(byteNumbers);
                var blob = new Blob([byteArray], {type: mime});
                var ext = mime.split('/')[1] || 'png';
                if (ext === 'jpeg') ext = 'jpg';
                var fname = 'reference_image_' + Date.now() + '_' + Math.floor(Math.random() * 10000) + '.' + ext;
                var file = new File([blob], fname, {type: mime});
                var inputs = Array.from(document.querySelectorAll('input[type="file"]'));
                if (!inputs.length) return JSON.stringify({ok: false, err: 'no-file-input'});
                var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                var composer = (ov && ov.closest('form')) || document.querySelector('form:has(textarea)') || null;
                var input = null;
                if (composer) {
                    input = inputs.find(function(x){ return composer.contains(x); }) || null;
                }
                if (!input) {
                    input = inputs.find(function(x){
                        return !x.closest('[class*=chat-user-bubble], [class*="group/msg"]');
                    }) || inputs[0];
                }
                if (!input.getAttribute('accept')) input.setAttribute('accept', 'image/*');
                try { input.value = ''; } catch(_) {}
                var dt = new DataTransfer();
                dt.items.add(file);
                input.files = dt.files;
                input.dispatchEvent(new Event('change', {bubbles: true}));
                input.dispatchEvent(new Event('input', {bubbles: true}));
                return JSON.stringify({ok: true});
            } catch(e) {
                return JSON.stringify({ok: false, err: String(e)});
            }
        })(%s, %s)
        """
        _PASTE_INJECT_JS = """
        (function(b64, mime) {
            try {
                var byteChars = atob(b64);
                var byteNumbers = new Array(byteChars.length);
                for (var i = 0; i < byteChars.length; i++) byteNumbers[i] = byteChars.charCodeAt(i);
                var blob = new Blob([new Uint8Array(byteNumbers)], {type: mime});
                var ext = mime.split('/')[1] || 'png';
                if (ext === 'jpeg') ext = 'jpg';
                var file = new File([blob], 'paste_ref_' + Date.now() + '.' + ext, {type: mime});
                var target = document.querySelector('textarea, [contenteditable="true"]');
                if (!target) return JSON.stringify({ok: false, err: 'no-composer'});
                target.focus();
                var dt = new DataTransfer();
                dt.items.add(file);
                var evt = new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: dt});
                target.dispatchEvent(evt);
                return JSON.stringify({ok: true});
            } catch(e) {
                return JSON.stringify({ok: false, err: String(e)});
            }
        })(%s, %s)
        """
        _ATTACHED_JS = """(function(){
            var btns = Array.from(document.querySelectorAll('button[aria-label]'));
            var hasRemove = btns.some(function(b){
                return /remove\\s*attachment|移除附件|删除附件/i.test(b.getAttribute('aria-label') || '');
            });
            if (hasRemove) return 'remove';
            var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
            var ta = document.querySelector('textarea');
            var composer = (ov && ov.closest('form'))
                || (ta && ta.closest('form'))
                || (ov && ov.parentElement && ov.parentElement.parentElement && ov.parentElement.parentElement.parentElement)
                || null;
            if (composer) {
                var media = composer.querySelectorAll('img, video');
                if (media.length > 0) return 'thumb';
                if (composer.querySelector('[role="progressbar"],[aria-busy="true"],[class*="animate-spin"],[class*="uploading" i]')) return 'uploading';
            }
            return '';
            })()"""

        def _wait_attached(seconds: float) -> str:
            deadline = time.time() + seconds
            while time.time() < deadline:
                got = self.page.js(_ATTACHED_JS)
                if got:
                    return got
                time.sleep(0.3)
            return ""

        try:
            # Phiên vừa mở: DOM ô soạn tin có rồi nhưng React có thể chưa hydrate xong -> sự kiện 'change' bị bỏ qua,
            # ảnh không bao giờ hiện. Chờ input[type=file] đã gắn React (__react*) hoặc readyState==='complete',
            # ưu tiên CDP DOM.setFileInputFiles (trusted native event), dự phòng JS DataTransfer và ClipboardEvent('paste').
            ready_deadline = time.time() + 22.0
            while time.time() < ready_deadline:
                self._raise_if_disconnected()
                try:
                    if self.page.js(
                        "(function(){"
                        "var inp=document.querySelector('input[type=\"file\"]');"
                        "var ta=document.querySelector('textarea');"
                        "if(!inp||!ta)return false;"
                        "var ks=Object.keys(inp);"
                        "for(var i=0;i<ks.length;i++){if(ks[i].indexOf('__react')===0)return true;}"
                        "return document.readyState==='complete';"
                        "})()"
                    ):
                        break
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.25)
            attached = ""
            last_method = ""
            methods_tried: list[str] = []
            for attempt, wait_s in enumerate((7.0, 9.0, 12.0), 1):
                inject_err = ""
                cdp_ok = False
                if tmp_attach_path and attempt in (1, 2):
                    cdp_ok, cdp_msg = self._cdp_set_file_input(tmp_attach_path)
                    last_method = cdp_msg
                    methods_tried.append(cdp_msg)
                    if not cdp_ok and cdp_msg == "no-file-input":
                        inject_err = "no-file-input"
                if not cdp_ok and not inject_err:
                    last_method = "js-dt"
                    methods_tried.append("js-dt")
                    try:
                        raw_res = self.page.js(_INJECT_JS % (json.dumps(b64), json.dumps(mime)))
                        res_obj = json.loads(raw_res) if isinstance(raw_res, str) else raw_res
                        if not res_obj.get("ok"):
                            inject_err = str(res_obj.get("err") or "unknown")
                    except Exception as e:  # noqa: BLE001
                        inject_err = f"{type(e).__name__}: {e}"[:120]
                if inject_err:
                    self._raise_if_disconnected()
                    if "no-file-input" in inject_err:
                        for _ in range(12):
                            time.sleep(1.0)
                            self._raise_if_disconnected()
                    raise MuseGenerationError(f"Đính kèm ảnh tham chiếu thất bại, đã dừng tạo ({inject_err})")
                attached = _wait_attached(wait_s)
                if attached:
                    if attempt > 1:
                        log.info("📎 TK %s: ảnh tham chiếu hiện ra ở lần đưa thứ %d (%s/%s)",
                                 self.account_id, attempt, last_method, attached)
                    break
                if attempt == 2:
                    # Dự phòng ClipboardEvent('paste') nếu cả CDP lẫn change event chưa kịp kích hoạt React
                    methods_tried.append("paste")
                    try:
                        self.page.js(_PASTE_INJECT_JS % (json.dumps(b64), json.dumps(mime)))
                        attached = _wait_attached(5.0)
                        if attached:
                            log.info("📎 TK %s: ảnh tham chiếu hiện ra qua dự phòng paste (%s)", self.account_id, attached)
                            break
                    except Exception:
                        pass
            if not attached:
                self._raise_if_disconnected()
                try:
                    diag = self.page.js(
                        "(function(){var inp=document.querySelector('input[type=\"file\"]');"
                        "var hyd=inp?Object.keys(inp).some(function(k){return k.indexOf('__react')===0;}):false;"
                        "return JSON.stringify({url:location.href,rs:document.readyState,hydrated:hyd,"
                        "inps:document.querySelectorAll('input[type=\"file\"]').length,"
                        "ta:!!document.querySelector('textarea'),"
                        "scripts:document.scripts.length,"
                        "res:performance.getEntriesByType('resource').length});})()"
                    )
                except Exception:
                    diag = "?"
                log.warning("📎 [Attach Fail] TK %s (%s, %dB, %s): diag=%s",
                            self.account_id, mime, len(raw_bytes), ",".join(methods_tried) or last_method, diag)
                raise MuseGenerationError("Ảnh tham chiếu chưa đính kèm được vào ô soạn tin sau 3 lần thử, đã dừng trước khi gửi prompt")

            # Ảnh xem trước hiện ra ngay khi chọn file, nhưng upload lên Muse có thể chưa xong (nhất là qua proxy).
            # Chờ (tối đa 45s) cho các dấu hiệu "đang tải" trong ô soạn tin biến mất rồi mới gửi.
            busy_deadline = time.time() + 45.0
            while time.time() < busy_deadline:
                try:
                    busy = self.page.js(
                        """(function(){
                        var ov = document.querySelector('[data-testid="hatch-composer-placeholder-overlay"]');
                        var ta = document.querySelector('textarea');
                        var c = (ov && ov.closest('form')) || (ta && ta.closest('form'))
                            || (ov && ov.parentElement && ov.parentElement.parentElement && ov.parentElement.parentElement.parentElement) || null;
                        if (!c) return false;
                        return !!c.querySelector('[role="progressbar"],[aria-busy="true"],[class*="animate-spin"],[class*="uploading" i]');
                        })()""")
                except Exception:
                    busy = False
                if not busy:
                    break
                time.sleep(0.5)
            time.sleep(0.5)
        finally:
            if tmp_attach_path:
                try:
                    if os.path.isfile(tmp_attach_path):
                        os.remove(tmp_attach_path)
                except OSError:
                    pass

    def _send(self, prompt: str):
        try:
            self.page.js("""(function(){
                var ta = document.querySelector('textarea');
                if (ta) {
                    ta.scrollIntoView({block: 'center', inline: 'nearest'});
                    ta.focus();
                }
            })()""")
        except Exception:
            pass
        time.sleep(0.1)

        rect = self.page.js(
            "(function(){var t=document.querySelector('textarea');if(!t)return null;"
            "var r=t.getBoundingClientRect();"
            "return JSON.stringify({x:Math.round(r.left+r.width/2),"
            "y:Math.round(r.top+r.height/2)});})()")
        if not rect:
            raise MuseGenerationError("Không tìm thấy ô nhập chat")
        c = json.loads(rect)
        for t in ("mousePressed", "mouseReleased"):
            self.page.send("Input.dispatchMouseEvent",
                           {"type": t, "x": c["x"], "y": c["y"],
                            "button": "left", "clickCount": 1})
        time.sleep(0.1)

        _SETTER_JS = (
            "(function(t){var ta=document.querySelector('textarea');"
            "if(!ta) return 0;"
            "ta.focus();"
            "var s=Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype,'value').set;"
            "s.call(ta,t);"
            "ta.dispatchEvent(new Event('input',{bubbles:true}));"
            "ta.dispatchEvent(new Event('change',{bubbles:true}));"
            "return (ta.value||'').length;})(%s)")
        val_len = self.page.js(_SETTER_JS % json.dumps(prompt)) or 0
        if not val_len and len(prompt) < 500:
            self.page.send("Input.insertText", {"text": prompt})
            self.page.js(_SETTER_JS % json.dumps(prompt))

        clicked = "no-button"
        t_deadline = time.time() + 3.0
        while time.time() < t_deadline:
            res = self.page.js(
                "(function(){var b=[...document.querySelectorAll('button,[role=button]')]"
                ".filter(function(x){return x.offsetParent!==null;})"
                ".find(function(x){return /发送|send/i.test(x.getAttribute('aria-label')||'')"
                "||/发送|send/i.test(x.getAttribute('data-testid')||'')"
                "||/send/i.test(x.innerText||'');});"
                "if(!b)return 'no-button';"
                "if(b.disabled)return 'disabled';"
                "b.click();return 'clicked';})()")
            if res == "clicked":
                clicked = "clicked"
                break
            time.sleep(0.08)

        if clicked != "clicked":
            for combo in ({"modifiers": 1}, {}):
                for t in ("keyDown", "char", "keyUp"):
                    params = {"type": t, "key": "Enter", "code": "Enter",
                              "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                              "modifiers": combo.get("modifiers", 0)}
                    if t == "char":
                        params["text"] = "\r"
                        params["unmodifiedText"] = "\r"
                    self.page.send("Input.dispatchKeyEvent", params)
                time.sleep(1.0)
                try:
                    if self.page.js("!(document.querySelector('textarea')||{value:''}).value"):
                        clicked = "enter-sent"
                        break
                except Exception:
                    pass
        time.sleep(0.3)
        return clicked

    def _diagnose_stuck(self, reason: str):
        """Ghi lại trạng thái trang + ảnh chụp màn hình khi prompt kẹt, để biết tin nhắn có thật sự được gửi không."""
        try:
            raw = self.page.js(
                "(function(){var ta=document.querySelector('textarea');"
                "var btns=[].slice.call(document.querySelectorAll('button,[role=button]'))"
                ".filter(function(x){return x.offsetParent!==null;})"
                ".map(function(x){return (x.getAttribute('aria-label')||x.getAttribute('data-testid')||(x.innerText||'')).slice(0,40)"
                "+(x.disabled?' [disabled]':'');}).slice(0,30);"
                "var users=document.querySelectorAll('[class*=\"chat-user-bubble\"]').length;"
                "return JSON.stringify({url:location.href,lang:document.documentElement.lang,"
                "viewport:innerWidth+'x'+innerHeight,textarea_len:ta?(ta.value||'').length:-1,"
                "user_bubbles:users,buttons:btns,body_tail:(document.body?document.body.innerText:'').slice(-400)});})()")
        except Exception as exc:  # noqa: BLE001
            raw = f"js-error: {exc}"
        shot = ""
        try:
            d = os.path.join(self.engine.cfg.data_dir, "stuck_debug")
            os.makedirs(d, exist_ok=True)
            tag = f"{self.account_id}-{int(time.time())}"
            r = self.page.send("Page.captureScreenshot", {"format": "jpeg", "quality": 60}, timeout=15)
            data = (r.get("result") or {}).get("data")
            if data:
                shot = os.path.join(d, tag + ".jpg")
                with open(shot, "wb") as f:
                    f.write(base64.b64decode(data))
            # Giữ tối đa 30 ảnh gần nhất để không đầy ổ đĩa
            files = sorted((os.path.join(d, x) for x in os.listdir(d)), key=os.path.getmtime)
            for old in files[:-30]:
                try:
                    os.remove(old)
                except OSError:
                    pass
        except Exception:  # noqa: BLE001
            pass
        log.warning("🔎 [Stuck Debug] TK %s (%s) state=%s screenshot=%s", self.account_id, reason, raw, shot or "n/a")

    # Gộp cuộn đáy + lấy danh sách attachment + trạng thái chat trong 1 lần gọi CDP duy nhất,
    # dùng textContent thay cho innerText để KHÔNG kích hoạt layout reflow toàn trang trên 80-100 tab.
    _WORKER_WAIT_POLL_JS = (
        "(function(){"
        + _SCROLLER_JS +
        "var list=[];var seen=new Set();"
        "function addEl(el,tid){"
        "if(!el||seen.has(el))return;"
        "seen.add(el);"
        "if(el.closest('form,[class*=chat-user-bubble],[class*=\"group/msg\"]'))return;"
        "var v=el.querySelector('video')||(el.tagName==='VIDEO'?el:null);"
        "var img=el.querySelector('img')||(el.tagName==='IMG'?el:null);"
        "var isVid=(tid||'').indexOf('video')!==-1||!!v;"
        "var primary=isVid?(v||img):(img||v);"
        "var vSrc=v?(v.currentSrc||v.src||(v.querySelector('source')&&v.querySelector('source').src)||''):'';"
        "var iSrc=img?(img.currentSrc||img.src||''):'';"
        "var src=isVid?(vSrc||iSrc):(iSrc||vSrc);"
        "if(src&&!seen.has(src)){"
        "seen.add(src);"
        "list.push({tid:tid||el.getAttribute('data-testid')||(isVid?'video':'image'),"
        "hasVideo:!!v,hasImg:!!img,src:src,vSrc:vSrc,iSrc:iSrc,"
        "w:primary?(primary.videoWidth||primary.naturalWidth||0):0,"
        "h:primary?(primary.videoHeight||primary.naturalHeight||0):0});}}"
        "var attEls=document.querySelectorAll('[data-testid^=\"hatch-chat-attachment-presentation-\"]');"
        "var attNodes=0;"
        "for(var i=0;i<attEls.length;i++){"
        "var a=attEls[i];"
        "if(!a.closest('form,[class*=chat-user-bubble],[class*=\"group/msg\"]'))attNodes++;"
        "addEl(a,a.getAttribute('data-testid'));}"
        "var mediaEls=document.querySelectorAll('div[class*=\"hatch-agent-bubble-bg\"] img,div[class*=\"hatch-agent-bubble-bg\"] video');"
        "for(var j=0;j<mediaEls.length;j++){"
        "var m=mediaEls[j];"
        "var ms=m.currentSrc||m.src||(m.querySelector&&m.querySelector('source')&&m.querySelector('source').src)||'';"
        "if(ms&&ms.indexOf('avatar')===-1&&ms.indexOf('emoji')===-1)addEl(m.parentElement||m,'agent-media');}"
        "var bs=[].slice.call(document.querySelectorAll('div[class*=\"hatch-chat-groupable-bubble\"]'))"
        ".filter(function(b){return /hatch-agent-bubble-bg/.test(b.className||'');});"
        "var lastTxt=bs.length?(bs[bs.length-1].textContent||'').trim():'';"
        "var hasStop=!!(document.querySelector('[data-testid=\"hatch-composer-stop-button\"]')"
        "||document.querySelector('button[aria-label*=\"Stop\" i]')"
        "||document.querySelector('button[aria-label*=\"停止\"]'));"
        "var allGroups=[].slice.call(document.querySelectorAll('[class*=\"group/msg\"]'));"
        "var groups=allGroups.filter(function(g){return g.querySelector('[class*=\"chat-user-bubble\"]');});"
        "var lastUser=groups.length?groups[groups.length-1]:null;"
        "var lastUserIdx=lastUser?allGroups.indexOf(lastUser):-1;"
        "var afterUserTxt=(lastUserIdx>=0?allGroups.slice(lastUserIdx+1):[])"
        ".map(function(g){return (g.textContent||'').trim();}).join('\\n');"
        "var alertTxt=[].slice.call(document.querySelectorAll('[role=\"alert\"],[data-sonner-toast]'))"
        ".map(function(el){return (el.textContent||'').trim();}).join('\\n');"
        "var tail=(afterUserTxt+'\\n'+alertTxt).trim().slice(-700);"
        "var outRe=/đã\\s*hết\\s*mức\\s*sử\\s*dụng|out\\s*of\\s*usage/i;"
        "var outOfUsage=outRe.test(tail)||outRe.test(lastTxt);"
        "window.__m2aPollTick=(window.__m2aPollTick||0)+1;"
        "if(!outOfUsage){"
        "var dlg=document.querySelector('[role=\"dialog\"]');"
        "if(dlg&&outRe.test(dlg.textContent||''))outOfUsage=true;"
        "else if((!hasStop||(window.__m2aPollTick%4===0))&&document.body&&outRe.test(document.body.textContent||''))outOfUsage=true;}"
        "var undelivered=!!(lastUser&&/Delivery not confirmed/i.test(lastUser.textContent||''));"
        "var ta=document.querySelector('textarea');"
        "var taLen=ta?(ta.value||'').trim().length:0;"
        "return JSON.stringify({atts:list,cnt:bs.length,txt:lastTxt,stop:hasStop,tail:tail,"
        "out_of_usage:outOfUsage,undelivered:undelivered,"
        "new_thread:location.pathname==='/thread/new',"
        "user_cnt:groups.length,ta_len:taLen,att_nodes:attNodes});})()"
    )

    def _wait_poll_interval(self, elapsed: float = 0.0, has_stop: bool = False, has_pending_att: bool = False) -> float:
        """Tự giãn nhịp poll theo TỔNG số luồng đang chạy (giảm tranh Python GIL/CDP) và giai đoạn render:
        - 8s đầu hoặc đang chờ gắn video xong (!has_stop / có att_nodes): poll nhanh 1.0–1.6s.
        - Đang render giữa chừng (has_stop=True, elapsed>=8s): giãn 1.6s -> 2.3s -> 3.2s (+ jitter ±0.25s tránh đồng bộ đánh thức)."""
        try:
            _total, active = self.engine.active_session_counts()
        except Exception:
            active = 0
        shard = getattr(self, "shard", None)
        shard_load = int(getattr(shard, "active_contexts", 0) or 0) if shard is not None else active
        eff_load = max(active, shard_load)

        if has_stop and elapsed >= 8.0 and not has_pending_att:
            if eff_load >= 60:
                base = 3.2
            elif eff_load >= 25:
                base = 2.3
            else:
                base = 1.6
        elif elapsed < 8.0 or has_pending_att:
            base = 1.4 if eff_load >= 60 else (1.1 if eff_load >= 25 else 0.8)
        else:
            base = 1.8 if eff_load >= 60 else (1.35 if eff_load >= 25 else 0.95)
        return max(0.5, base + random.uniform(-0.22, 0.22))

    def _wait_attachment(self, baseline_src: str, timeout: int, expect: str,
                         on_progress=None, base_agent_cnt: int = 0,
                         base_att_cnt: int = 0, stop_event=None, baseline_sources=None) -> dict | None:
        baseline_sources = set(baseline_sources or ()) | {baseline_src}
        deadline = time.time() + timeout
        t_start = time.time()
        stable_src, stable_n = "", 0
        last_txt, txt_stable_since = "", 0.0
        fallback_since = 0.0
        undelivered_since = 0.0
        last_active_ts = time.time()
        last_seen_cnt = base_agent_cnt
        last_seen_txt = ""
        last_seen_att_nodes = base_att_cnt
        resent_once = False
        prev_has_stop = False
        prev_has_pending_att = False
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                raise MuseGenerationError("Máy khách đã ngắt kết nối, dừng tác vụ tạo")
            time.sleep(self._wait_poll_interval(time.time() - t_start, prev_has_stop, prev_has_pending_att))
            try:
                st_raw = self.page.js(self._WORKER_WAIT_POLL_JS)
                st = json.loads(st_raw) if st_raw else {}
            except Exception:
                st = {}
            atts = st.get("atts") if isinstance(st.get("atts"), list) else self.attachments()
            att = None
            fallback_att = None
            if atts:
                def _score(a):
                    tid = (a.get("tid") or "").lower()
                    has_video = bool(a.get("hasVideo"))
                    if expect == "video":
                        return 2 if (has_video or "video" in tid) else 1
                    return 2 if (("image" in tid) or (not has_video)) else 1
                best = max(atts, key=_score)
                if _score(best) >= 2:
                    att = best
                else:
                    fallback_att = atts[-1]
            # Task video KHÔNG BAO GIỜ nhận ảnh làm kết quả: Muse hiện ảnh bìa (khung hình đầu) trước, video tới
            # sau — nhất là khi đi qua proxy chậm. Trước đây sau 15s sẽ "vồ" ảnh bìa này, bị loại vì không phải
            # video và video thật bị bỏ phí. Cứ chờ đến khi có thẻ <video> hoặc hết timeout.
            if att:
                src = att.get("src") or ""
                v_src = att.get("vSrc") or ""
                tid = att.get("tid") or ""
                w = att.get("w", 0) or 0
                h = att.get("h", 0) or 0
                has_video = att.get("hasVideo", False)
                is_fallback = att is fallback_att and att is not None and not (
                    has_video or "video" in (tid or "").lower()
                ) and expect == "video"
                if is_fallback:
                    want = True
                elif expect == "video":
                    # Chỉ nhận khi đã có NGUỒN video thật; thẻ gắn nhãn "video" mà mới có ảnh bìa thì chờ tiếp.
                    want = bool(v_src) or src.lower().split("?", 1)[0].endswith((".mp4", ".webm", ".mov"))
                else:
                    want = ("image" in tid) or (not has_video)
                check_src = v_src if (expect == "video" and v_src) else src
                if check_src and check_src not in baseline_sources and want:
                    if w > 0 and h > 0:
                        return att
                    if check_src == stable_src:
                        stable_n += 1
                    else:
                        stable_src, stable_n = check_src, 0
                    if stable_n >= 1:
                        return att
            elapsed = time.time() - t_start
            if on_progress:
                prog = min(92, int(25 + elapsed * 1.0))
                try:
                    on_progress(prog)
                except Exception:
                    pass
            tail = st.get("tail") or ""
            cur_cnt = st.get("cnt") or 0
            cur_txt = st.get("txt") or ""
            has_stop = bool(st.get("stop"))
            cur_att_nodes = int(st.get("att_nodes") or 0)
            has_pending_att = cur_att_nodes > base_att_cnt
            prev_has_stop = has_stop
            prev_has_pending_att = has_pending_att

            active_agent_txt = cur_txt if cur_cnt > base_agent_cnt else ""
            combined_txt = f"{active_agent_txt}\n{tail}".strip()
            if st.get("out_of_usage") or (combined_txt and re.search(r"đã\s*hết\s*mức\s*sử\s*dụng|out\s*of\s*usage|out\s*of\s*credits|token\s*limit|0\s*tokens?\s*left", combined_txt, re.I)):
                raise MuseGenerationError("Tài khoản đã hết sạch 100% Token (0 tokens left — chờ ngày reset tuần)")
            if combined_txt and _QUOTA_EXHAUSTED_RE.search(combined_txt):
                raise MuseGenerationError("Tài khoản đã hết hạn ngạch tạo video 24h (Muse báo hết quota)")
            if combined_txt and _REGION_BLOCKED_RE.search(combined_txt):
                raise MuseGenerationError("Khu vực/Proxy không hỗ trợ tạo video (403 Region Blocked)")
            if combined_txt and _VM_IMAGE_PATH_ERR_RE.search(combined_txt):
                raise MuseGenerationError("Máy ảo Muse đọc sai đường dẫn ảnh tham chiếu — đổi sang tài khoản khác")

            if has_stop or cur_cnt != last_seen_cnt or cur_txt != last_seen_txt or len(atts) > base_att_cnt or cur_att_nodes > last_seen_att_nodes:
                last_active_ts = time.time()
                last_seen_cnt = cur_cnt
                last_seen_txt = cur_txt
                last_seen_att_nodes = max(last_seen_att_nodes, cur_att_nodes)

            # Prompt kẹt "Delivery not confirmed / Connecting...": VM của tài khoản chưa kết nối được nên tin nhắn
            # chưa hề tới Muse. Trước đây phải chờ mù hết timeout (10 phút); giờ quá ngưỡng thì báo lỗi để
            # _run_generation đóng phiên này và chuyển sang tài khoản khác ngay.
            no_reply = cur_cnt <= base_agent_cnt and len(atts) <= base_att_cnt
            if st.get("undelivered") and not has_stop and no_reply:
                if undelivered_since == 0.0:
                    undelivered_since = time.time()
                elif time.time() - undelivered_since >= UNDELIVERED_GRACE_SECONDS:
                    raise MuseVMUnavailableError(
                        f"Prompt chưa tới được máy ảo Muse sau {UNDELIVERED_GRACE_SECONDS}s "
                        f"(Delivery not confirmed / Connecting...) — đổi sang tài khoản khác")
            else:
                undelivered_since = 0.0

            # Nếu sau 12s vẫn ở /thread/new và chữ còn nằm trong textarea (nút Send bị kẹt nhịp đầu do proxy chậm),
            # tự bấm gửi lại 1 lần để cứu ngay tác vụ mà không phải chờ hết 65s.
            if not resent_once and st.get("new_thread") and no_reply and not has_stop and elapsed >= 12.0:
                if (st.get("ta_len") or 0) > 0 or (st.get("user_cnt") or 0) == 0:
                    resent_once = True
                    try:
                        self.page.js(
                            "(function(){var b=[...document.querySelectorAll('button,[role=button]')]"
                            ".filter(function(x){return x.offsetParent!==null && !x.disabled;})"
                            ".find(function(x){return /发送|send/i.test(x.getAttribute('aria-label')||'')"
                            "||/发送|send/i.test(x.getAttribute('data-testid')||'')"
                            "||/send/i.test(x.innerText||'');});"
                            "if(b){b.click();return 'reclicked';}return 'none';})()")
                    except Exception:
                        pass

            # Tín hiệu sớm hơn: prompt tới được Muse thì trang chuyển sang /thread/<id> và agent trả lời. Kẹt ở
            # /thread/new mà không có trả lời quá ngưỡng = VM không nhận prompt (chữ đỏ chỉ hiện sau ~5 phút).
            if st.get("new_thread") and no_reply and elapsed >= STUCK_NEW_THREAD_SECONDS:
                try:
                    self._diagnose_stuck("stuck /thread/new")
                except Exception:  # noqa: BLE001 — chẩn đoán lỗi cũng không được chặn việc đổi TK
                    pass
                raise MuseVMUnavailableError(
                    f"Prompt chưa tới được máy ảo Muse sau {STUCK_NEW_THREAD_SECONDS}s "
                    f"(vẫn ở /thread/new, agent chưa trả lời) — đổi sang tài khoản khác")

            # Đã sang /thread/<id> nhưng nút Stop biến mất và không có hoạt động mới quá STUCK_INACTIVE_SECONDS -> VM treo ngầm
            if not st.get("new_thread") and not has_stop and len(atts) <= base_att_cnt:
                if time.time() - last_active_ts >= STUCK_INACTIVE_SECONDS:
                    raise MuseVMUnavailableError(
                        f"Máy ảo Muse ngừng phản hồi quá {STUCK_INACTIVE_SECONDS}s trên thread "
                        f"(không còn nút Stop và chưa sinh video) — đổi sang tài khoản khác")

            # Phát hiện sớm khi mô hình chỉ trả lời bằng văn bản (không có Stop button và không có video/thẻ đính kèm sinh ra)
            if cur_cnt > base_agent_cnt and cur_txt and not has_stop and len(atts) <= base_att_cnt and not has_pending_att:
                is_outage = is_service_outage_text(cur_txt)
                is_media_report = (not is_outage) and _is_media_report_text(cur_txt)
                now_ts = time.time()
                if cur_txt == last_txt:
                    if txt_stable_since == 0.0:
                        txt_stable_since = now_ts
                else:
                    last_txt, txt_stable_since = cur_txt, now_ts
                need_stable_s = 6.0 if is_outage else (45.0 if is_media_report else 12.0)
                if txt_stable_since > 0.0 and (now_ts - txt_stable_since) >= need_stable_s and elapsed > 8.0:
                    if is_outage:
                        raise MuseGenerationError(f"Dịch vụ tạo video Muse.ai đang lỗi/quá tải tạm thời: {cur_txt[:120]}")
                    raise MuseGenerationError(f"Mô hình không sinh video, chỉ phản hồi văn bản: {cur_txt[:120]}")
            else:
                txt_stable_since = 0.0
        return None

    def extract_bytes(self, src: str, expect: str = "image", retries: int = 4):
        # Link http(s): tải thẳng bằng Python, không phải mã hóa cả video thành base64 rồi đẩy qua CDP.
        if src and src.startswith(("http://", "https://")):
            data, mime, url = self._direct_python_download(src)
            if data:
                return data, mime, url
        # blob:/data: hoặc tải thẳng lỗi: đọc trong trang theo từng khối 8MB thay vì 1 chuỗi base64 khổng lồ.
        last = "?"
        for _ in range(retries):
            try:
                info = _cdp_extract_media(self.page, src)
            except Exception as exc:  # noqa: BLE001
                info = {"ok": False, "err": f"{type(exc).__name__}: {str(exc)[:150]}"}
            if info.get("ok"):
                return info["data"], info.get("mime", ""), info.get("url", "")
            last = info.get("err", "?")
            time.sleep(1.0)
        log.warning("Worker extract_bytes thất bại: %s", last)
        return None, None, None

    def _direct_python_download(self, url: str) -> tuple[bytes | None, str, str]:
        """Tải trực tiếp byte media qua Python (kèm cookie của trang + proxy của phiên), có giới hạn dung lượng
        và từ chối trang HTML/JSON lỗi để không lưu nhầm thành video."""
        if not url or not url.startswith(("http://", "https://")):
            return None, "", ""
        proxies = None
        if self.forwarder_port:
            proxies = {
                "http": f"http://127.0.0.1:{self.forwarder_port}",
                "https": f"http://127.0.0.1:{self.forwarder_port}",
            }
        try:
            content, info = _http_download_media(url, proxies, _page_cookie_header(self.page, url), timeout=60)
            if content:
                log.info("📥 [Worker Direct Python Download] Đã tải %d bytes từ %s (Proxy Forwarder: %s)",
                         len(content), url[:80], self.forwarder_port)
                return content, info, url
            log.info("Worker direct download bỏ qua %s: %s", url[:80], info)
        except Exception as e:  # noqa: BLE001
            log.warning("Worker direct python download error for %s: %s", url[:80], e)
        return None, "", ""

    def _download_fallback(self, src: str, timeout: int = 180) -> str | None:
        before = set(os.listdir(self.cfg.download_dir))
        clicked = self.page.js("""(function(src){
            var media = [...document.querySelectorAll('img,video')]
                .find(m => {
                    var s = m.currentSrc || m.src || '';
                    return s === src || (src && s && (s.includes(src) || src.includes(s)));
                });
            var node = media && media.closest('[data-testid^="hatch-chat-attachment-presentation-"]');
            if (!node && media) {
                node = media.closest('[class*="group/widget-presentation"]') || media.parentElement;
            }
            if (!node) {
                var atts = document.querySelectorAll('[data-testid^="hatch-chat-attachment-presentation-"]');
                if (atts.length) node = atts[atts.length - 1];
            }
            if (!node) return 'none';
            var b = [...node.querySelectorAll('button,[role=button]')]
                .find(x => {
                    var al = (x.getAttribute('aria-label') || '').toLowerCase();
                    var tit = (x.getAttribute('title') || '').toLowerCase();
                    var txt = (x.innerText || '').toLowerCase();
                    var tid = (x.getAttribute('data-testid') || '').toLowerCase();
                    return /下载|保存|download|save/.test(al) || /download|save/.test(tit) || /download|save/.test(txt) || /download/.test(tid);
                });
            if (!b) {
                b = [...node.querySelectorAll('button,[role=button]')].find(x => {
                    return x.querySelector('svg path[d*="M"], svg') && /down|save|arrow/i.test(x.innerHTML);
                });
            }
            if (!b) return 'none';
            b.click(); return 'ok';
        })(%s)""" % json.dumps(src))
        if clicked == "none":
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(1.5)
            new = [f for f in (set(os.listdir(self.cfg.download_dir)) - before)
                   if not f.endswith(".crdownload")]
            if new:
                p = os.path.join(self.cfg.download_dir, max(
                    new, key=lambda f: os.path.getmtime(os.path.join(self.cfg.download_dir, f))))
                if os.path.getsize(p) > 0:
                    return p
        return None

    def generate(self, prompt: str, expect: str = "video", timeout: int = 240,
                 on_progress=None, reference_image: str | None = None, stop_event=None) -> dict:
        try:
            if self.page.js("/đã\\s*hết\\s*mức\\s*sử\\s*dụng|out\\s*of\\s*usage/i.test((document.body&&document.body.innerText)||'')"):
                raise MuseGenerationError("Tài khoản đã hết sạch 100% Token (0 tokens left — chờ ngày reset tuần)")
        except MuseGenerationError:
            raise
        except Exception:
            pass

        aid = self.account_id or "__default__"
        with _ACC_SEND_META_LOCK:
            acc_lock = _ACC_SEND_LOCKS.setdefault(aid, threading.Lock())

        with acc_lock:
            last_ts = _ACC_LAST_SEND_TS.get(aid, 0.0)
            gap = time.time() - last_ts
            if gap < SAME_ACCOUNT_SEND_DELAY:
                wait_s = SAME_ACCOUNT_SEND_DELAY - gap
                log.info("⏳ [Chống nghẽn VM] Luồng cùng TK %s chờ %.1fs (cách luồng trước %.0fs) trước khi nạp ảnh & gửi prompt...",
                         aid, wait_s, SAME_ACCOUNT_SEND_DELAY)
                wait_end = time.time() + wait_s
                while time.time() < wait_end:
                    if stop_event is not None and stop_event.is_set():
                        raise MuseGenerationError("Tác vụ đã bị hủy bởi người dùng")
                    time.sleep(min(0.5, max(0.05, wait_end - time.time())))
                try:
                    if self.page.js("/đã\\s*hết\\s*mức\\s*sử\\s*dụng|out\\s*of\\s*usage/i.test((document.body&&document.body.innerText)||'')"):
                        raise MuseGenerationError("Tài khoản đã hết sạch 100% Token (0 tokens left — chờ ngày reset tuần)")
                except MuseGenerationError:
                    raise
                except Exception:
                    pass

            self._scroll_bottom()
            if reference_image:
                self._attach_image(reference_image)
            else:
                self._clear_attachments()
            atts_before = self.attachments()
            baseline_sources = {a.get(k) for a in atts_before for k in ("src", "vSrc", "iSrc") if a.get(k)}
            base = atts_before[-1] if atts_before else {}
            baseline_src = base.get("src") or ""
            base_agent_cnt = self._agent_count()
            base_user_msgs, _ = self._user_msg_state()

            if self._send(prompt) not in ("clicked", "enter-sent"):
                raise MuseGenerationError("Chưa xác nhận đã gửi prompt, đã dừng tạo")

            if reference_image:
                self._ensure_sent_with_image(base_user_msgs)

            _ACC_LAST_SEND_TS[aid] = time.time()

        att = self._wait_attachment(
            baseline_src, timeout, expect, on_progress=on_progress,
            base_agent_cnt=base_agent_cnt, base_att_cnt=len(atts_before),
            stop_event=stop_event, baseline_sources=baseline_sources
        )
        if not att:
            raise MuseGenerationError("Hết thời gian chờ tạo, chưa có kết quả mới")

        os.makedirs(self.cfg.media_dir, exist_ok=True)
        candidates = []
        if expect == "video" and att.get("vSrc"):
            candidates.append(att["vSrc"])
        if att.get("src") and att.get("src") not in candidates:
            candidates.append(att["src"])
        # Ảnh (iSrc) chỉ là kết quả với task ảnh; với video nó là ảnh bìa -> không bao giờ tải.
        if expect != "video" and att.get("iSrc") and att.get("iSrc") not in candidates:
            candidates.append(att["iSrc"])

        data = mime = url = None
        selected_src = candidates[0] if candidates else ""
        for candidate_src in candidates:
            try:
                data, mime, url = self.extract_bytes(candidate_src, expect=expect)
                if data:
                    selected_src = candidate_src
                    break
            except Exception:
                pass

        if not data:
            for candidate_src in candidates:
                data, mime, url = self._direct_python_download(candidate_src)
                if data:
                    selected_src = candidate_src
                    break

        if data:
            ext = self.engine._pick_ext(mime, url, expect)
            name = f"{uuid.uuid4().hex}{ext}"
            dst = os.path.join(self.cfg.media_dir, name)
            with open(dst, "wb") as f:
                f.write(data)
            return {"path": dst, "filename": name, "size": len(data), "ext": ext, "mime": mime,
                    "kind": "video" if ext in (".mp4", ".webm", ".mov") else "image",
                    "via": "blob", "attachment": att.get("tid"),
                    "w": att.get("w"), "h": att.get("h")}

        path = self._download_fallback(selected_src)
        if not path and len(candidates) > 1:
            path = self._download_fallback(candidates[1])
        if not path:
            raise MuseGenerationError("Video đã render xong trên Muse.ai nhưng không thể tải file về bộ nhớ")
        ext = os.path.splitext(path)[1].lower() or ".bin"
        name = f"{uuid.uuid4().hex}{ext}"
        dst = os.path.join(self.cfg.media_dir, name)
        shutil.move(path, dst)
        return {"path": dst, "filename": name, "size": os.path.getsize(dst), "ext": ext, "mime": "",
                "kind": "video" if ext in (".mp4", ".webm", ".mov") else "image",
                "via": "download", "attachment": att.get("tid"),
                "w": att.get("w"), "h": att.get("h")}


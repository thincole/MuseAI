"""Shared RAM + Disk static asset cache for Chrome CDP BrowserContexts.

Each `Target.createBrowserContext` in Multi-Chrome Pool creates an isolated incognito context
with an empty HTTP cache. Loading `https://muse.ai/thread/new` pulls ~193 immutable Next.js
chunks (~3.43 MB) plus static images and trackers. Under 45-150 concurrent workers routed
through VPN, re-downloading identical immutable JS/CSS chunks saturates the VPN tunnel
(2.7+ GB per 20 minutes) and delays React hydration past attach timeouts.

This module attaches a lightweight secondary CDP session (`Target.attachToTarget` with
`flatten=True`) on a dedicated browser WebSocket per `_ChromeShard`, intercepts ONLY
public static asset URLs (`/_next/static/*`, `/images/*`) and known analytics trackers,
fetches cache misses ONCE (singleflight, direct ISP with proxy fallback), and fulfills
all subsequent BrowserContexts from RAM in <0.5 ms with zero VPN traffic.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import requests
import websocket

from cdp import http_json

log = logging.getLogger("muse2api")

FETCH_PATTERNS = [
    {"urlPattern": "https://muse.ai/_next/static/*", "requestStage": "Request"},
    {"urlPattern": "https://muse.ai/images/*", "requestStage": "Request"},
    {"urlPattern": "https://connect.facebook.net/*", "requestStage": "Request"},
    {"urlPattern": "https://www.facebook.com/tr*", "requestStage": "Request"},
    {"urlPattern": "https://muse.ai/_vercel/speed-insights/*", "requestStage": "Request"},
]

_NOOP_SUBSTRINGS = (
    "connect.facebook.net/",
    "www.facebook.com/tr",
    "muse.ai/_vercel/speed-insights/",
)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MAX_RAM_BYTES = 96 << 20        # 96 MB max pre-encoded base64 in RAM
MAX_SINGLE_ASSET_BYTES = 8 << 20  # 8 MB cap per asset
DISK_TTL_SECONDS = 14 * 86400   # prune disk cache entries older than 14 days
_DIRECT_BACKOFF_SECONDS = 300.0


def _is_noop_url(url: str) -> bool:
    u = (url or "").lower()
    return any(sub in u for sub in _NOOP_SUBSTRINGS)


def _noop_content_type(url: str) -> str:
    u = (url or "").lower().split("?", 1)[0]
    if u.endswith(".js") or "fbevents" in u or "signals/config" in u or "script.js" in u:
        return "application/javascript; charset=utf-8"
    return "text/plain; charset=utf-8"


class MuseStaticCache:
    """Process-wide thread-safe L1 RAM + L2 Disk cache with singleflight download."""

    def __init__(self, cache_dir: str):
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)

        self._lock = threading.Lock()
        # url -> (content_type, body_b64, raw_len)
        self._ram: OrderedDict[str, tuple[str, str, int]] = OrderedDict()
        self._ram_bytes = 0
        self._inflight: dict[str, threading.Event] = {}

        # Separate persistent HTTP pools for direct ISP vs fallback proxy
        self._direct_session = requests.Session()
        self._direct_session.trust_env = False
        adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self._direct_session.mount("https://", adapter)
        self._direct_session.mount("http://", adapter)

        self._proxy_session = requests.Session()
        self._proxy_session.trust_env = False
        padapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self._proxy_session.mount("https://", padapter)
        self._proxy_session.mount("http://", padapter)

        self._direct_fail_streak = 0
        self._direct_blocked_until = 0.0

        # Metrics
        self.hits = 0
        self.disk_hits = 0
        self.misses = 0
        self.noop_hits = 0
        self.continues = 0
        self.bytes_saved = 0
        self._last_log_hits = 0

        threading.Thread(target=self._prune_old_disk_files, daemon=True, name="static-cache-prune").start()

    def _disk_path(self, url: str) -> str:
        key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return os.path.join(self.cache_dir, f"{key}.cache")

    def _prune_old_disk_files(self) -> None:
        cutoff = time.time() - DISK_TTL_SECONDS
        try:
            with os.scandir(self.cache_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".cache"):
                        continue
                    try:
                        if entry.stat().st_mtime < cutoff:
                            os.remove(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass

    def _put_ram_unlocked(self, url: str, ct: str, b64: str, raw_len: int) -> None:
        old = self._ram.pop(url, None)
        if old is not None:
            self._ram_bytes -= len(old[1])
        self._ram[url] = (ct, b64, raw_len)
        self._ram_bytes += len(b64)
        while self._ram_bytes > MAX_RAM_BYTES and len(self._ram) > 1:
            _, evicted = self._ram.popitem(last=False)
            self._ram_bytes -= len(evicted[1])

    def get_ram_fast(self, url: str) -> tuple[str, str] | None:
        """Fast-path L1 RAM lookup without touching disk or network."""
        with self._lock:
            item = self._ram.get(url)
            if item is None:
                return None
            self._ram.move_to_end(url)
            self.hits += 1
            self.bytes_saved += item[2]
            if self.hits - self._last_log_hits >= 1000:
                self._last_log_hits = self.hits
                log.info(
                    "⚡ [StaticCache] hits=%d (disk=%d) misses=%d noop=%d cont=%d | saved=%.1f MB VPN | ram=%d files (%.1f MB)",
                    self.hits, self.disk_hits, self.misses, self.noop_hits, self.continues,
                    self.bytes_saved / (1024 * 1024), len(self._ram), self._ram_bytes / (1024 * 1024),
                )
            return item[0], item[1]

    def _load_disk(self, url: str) -> tuple[str, str, int] | None:
        path = self._disk_path(url)
        try:
            with open(path, "rb") as f:
                head = f.readline()
                if not head:
                    return None
                meta = json.loads(head.decode("utf-8"))
                if meta.get("url") != url:
                    return None
                raw = f.read()
                if not raw:
                    return None
                ct = str(meta.get("ct") or "application/octet-stream")
                b64 = base64.b64encode(raw).decode("ascii")
                return ct, b64, len(raw)
        except Exception:  # noqa: BLE001
            return None

    def _save_disk(self, url: str, ct: str, raw: bytes) -> None:
        path = self._disk_path(url)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            header = (json.dumps({"url": url, "ct": ct}, separators=(",", ":")) + "\n").encode("utf-8")
            with open(tmp, "wb") as f:
                f.write(header)
                f.write(raw)
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    def _download(self, url: str, proxy_url: str | None = None) -> tuple[str, bytes] | None:
        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "*/*",
            "Referer": "https://muse.ai/",
        }
        now = time.monotonic()
        use_direct = now >= self._direct_blocked_until

        if use_direct:
            try:
                resp = self._direct_session.get(url, headers=headers, timeout=(6.0, 12.0))
                if resp.status_code == 200 and 0 < len(resp.content) <= MAX_SINGLE_ASSET_BYTES:
                    self._direct_fail_streak = 0
                    ct = resp.headers.get("Content-Type") or "application/octet-stream"
                    return ct, resp.content
                # Non-200 HTTP response from origin (e.g. 404/403): don't mark direct as blocked unless 403/5xx
                if resp.status_code in (403, 429, 502, 503, 504):
                    self._direct_fail_streak += 1
                    if self._direct_fail_streak >= 3:
                        self._direct_blocked_until = time.monotonic() + _DIRECT_BACKOFF_SECONDS
            except Exception:  # noqa: BLE001
                self._direct_fail_streak += 1
                if self._direct_fail_streak >= 3:
                    self._direct_blocked_until = time.monotonic() + _DIRECT_BACKOFF_SECONDS

        if proxy_url:
            try:
                proxies = {"http": proxy_url, "https": proxy_url}
                resp = self._proxy_session.get(url, headers=headers, proxies=proxies, timeout=(8.0, 18.0))
                if resp.status_code == 200 and 0 < len(resp.content) <= MAX_SINGLE_ASSET_BYTES:
                    ct = resp.headers.get("Content-Type") or "application/octet-stream"
                    return ct, resp.content
            except Exception:  # noqa: BLE001
                pass
        return None

    def get_or_fetch(self, url: str, proxy_url: str | None = None) -> tuple[str, str] | None:
        """Resolve asset from RAM -> Disk -> Singleflight HTTP download."""
        fast = self.get_ram_fast(url)
        if fast is not None:
            return fast

        with self._lock:
            item = self._ram.get(url)
            if item is not None:
                self._ram.move_to_end(url)
                self.hits += 1
                self.bytes_saved += item[2]
                return item[0], item[1]
            ev = self._inflight.get(url)
            if ev is None:
                ev = threading.Event()
                self._inflight[url] = ev
                owner = True
            else:
                owner = False

        if not owner:
            ev.wait(timeout=20.0)
            return self.get_ram_fast(url)

        try:
            # Try L2 disk cache first before network
            disk_item = self._load_disk(url)
            if disk_item is not None:
                ct, b64, raw_len = disk_item
                with self._lock:
                    self._put_ram_unlocked(url, ct, b64, raw_len)
                    self.disk_hits += 1
                    self.hits += 1
                    self.bytes_saved += raw_len
                return ct, b64

            fetched = self._download(url, proxy_url=proxy_url)
            if fetched is None:
                with self._lock:
                    self.continues += 1
                return None

            ct, raw = fetched
            b64 = base64.b64encode(raw).decode("ascii")
            self._save_disk(url, ct, raw)
            with self._lock:
                self._put_ram_unlocked(url, ct, b64, len(raw))
                self.misses += 1
            return ct, b64
        finally:
            with self._lock:
                self._inflight.pop(url, None)
            ev.set()

    def stats(self) -> dict:
        with self._lock:
            return {
                "hits": self.hits,
                "disk_hits": self.disk_hits,
                "misses": self.misses,
                "noop_hits": self.noop_hits,
                "continues": self.continues,
                "bytes_saved": self.bytes_saved,
                "ram_entries": len(self._ram),
                "ram_bytes": self._ram_bytes,
            }


_GLOBAL_CACHE_LOCK = threading.Lock()
_GLOBAL_CACHE: MuseStaticCache | None = None
_MISS_EXECUTOR: ThreadPoolExecutor | None = None


def get_global_static_cache(data_dir: str) -> MuseStaticCache:
    global _GLOBAL_CACHE
    with _GLOBAL_CACHE_LOCK:
        if _GLOBAL_CACHE is None:
            _GLOBAL_CACHE = MuseStaticCache(os.path.join(data_dir, "muse_static_cache"))
        return _GLOBAL_CACHE


def _get_miss_executor() -> ThreadPoolExecutor:
    global _MISS_EXECUTOR
    with _GLOBAL_CACHE_LOCK:
        if _MISS_EXECUTOR is None:
            _MISS_EXECUTOR = ThreadPoolExecutor(max_workers=12, thread_name_prefix="static-cache")
        return _MISS_EXECUTOR


class ShardStaticCache:
    """Dedicated secondary browser CDP WebSocket per Chrome shard serving cached static assets."""

    def __init__(self, cdp_port: int, cache: MuseStaticCache):
        self.cdp_port = int(cdp_port)
        self.cache = cache
        self._ws: websocket.WebSocket | None = None
        self._connect_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._mid = 100
        self._stop = False
        self._reader_thread: threading.Thread | None = None
        self._session_proxy: dict[str, str | None] = {}
        self._target_to_sid: dict[str, str] = {}

    def _ensure_connected(self) -> bool:
        if self._stop:
            return False
        if self._ws is not None and self._reader_thread is not None and self._reader_thread.is_alive():
            return True
        with self._connect_lock:
            if self._stop:
                return False
            if self._ws is not None and self._reader_thread is not None and self._reader_thread.is_alive():
                return True
            self._close_ws_unlocked()
            try:
                ver = http_json(f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=3.0)
                ws_url = ver.get("webSocketDebuggerUrl")
                if not ws_url:
                    return False
                ws = websocket.create_connection(
                    ws_url,
                    origin=f"http://127.0.0.1:{self.cdp_port}",
                    timeout=1.5,
                    skip_utf8_validation=True,
                )
                try:
                    ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                self._ws = ws
                t = threading.Thread(
                    target=self._reader_loop,
                    args=(ws,),
                    daemon=True,
                    name=f"cdp-static-{self.cdp_port}",
                )
                self._reader_thread = t
                t.start()
                return True
            except Exception as exc:  # noqa: BLE001
                log.debug("StaticCache connect failed on :%d: %s", self.cdp_port, exc)
                return False

    def _close_ws_unlocked(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        with self._pending_lock:
            for ev, _ in self._pending.values():
                ev.set()
            self._pending.clear()
        self._session_proxy.clear()
        self._target_to_sid.clear()

    def _send_cmd(self, method: str, params: dict | None = None,
                  session_id: str | None = None, wait: bool = False, timeout: float = 4.0) -> dict | None:
        ws = self._ws
        if ws is None:
            return None
        ev: threading.Event | None = None
        box: list | None = None
        with self._send_lock:
            if self._ws is not ws:
                return None
            self._mid += 1
            mid = self._mid
            payload: dict = {"id": mid, "method": method, "params": params or {}}
            if session_id:
                payload["sessionId"] = session_id
            if wait:
                ev = threading.Event()
                box = [None]
                with self._pending_lock:
                    self._pending[mid] = (ev, box)
            try:
                ws.send(json.dumps(payload))
            except Exception:  # noqa: BLE001
                if wait:
                    with self._pending_lock:
                        self._pending.pop(mid, None)
                return None
        if not wait:
            return None
        ev.wait(timeout=timeout)
        with self._pending_lock:
            self._pending.pop(mid, None)
        return box[0] if box else None

    def _fulfill(self, session_id: str, request_id: str, content_type: str, body_b64: str) -> None:
        self._send_cmd(
            "Fetch.fulfillRequest",
            {
                "requestId": request_id,
                "responseCode": 200,
                "responseHeaders": [
                    {"name": "Content-Type", "value": content_type},
                    {"name": "Cache-Control", "value": "public, max-age=31536000, immutable"},
                ],
                "body": body_b64,
            },
            session_id=session_id,
            wait=False,
        )

    def _continue(self, session_id: str, request_id: str) -> None:
        self._send_cmd("Fetch.continueRequest", {"requestId": request_id}, session_id=session_id, wait=False)

    def _handle_miss_async(self, session_id: str, request_id: str, url: str, proxy_url: str | None) -> None:
        try:
            res = self.cache.get_or_fetch(url, proxy_url=proxy_url)
            if res is not None:
                self._fulfill(session_id, request_id, res[0], res[1])
            else:
                self._continue(session_id, request_id)
        except Exception:  # noqa: BLE001
            self._continue(session_id, request_id)

    def _reader_loop(self, ws: websocket.WebSocket) -> None:
        pool = _get_miss_executor()
        while not self._stop and self._ws is ws:
            try:
                raw = ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
            except (websocket.WebSocketTimeoutException, socket.timeout):
                continue
            except Exception:  # noqa: BLE001
                break

            mid = msg.get("id")
            if mid is not None:
                with self._pending_lock:
                    entry = self._pending.get(mid)
                if entry is not None:
                    ev, box = entry
                    box[0] = msg
                    ev.set()
                continue

            method = msg.get("method")
            if method == "Fetch.requestPaused":
                sid = msg.get("sessionId")
                params = msg.get("params") or {}
                rid = params.get("requestId")
                req = params.get("request") or {}
                url = req.get("url") or ""
                http_method = (req.get("method") or "GET").upper()
                if not sid or not rid:
                    continue
                if http_method != "GET":
                    self._continue(sid, rid)
                    continue
                if _is_noop_url(url):
                    self.cache.noop_hits += 1
                    self._fulfill(sid, rid, _noop_content_type(url), "")
                    continue
                # Fast-path L1 RAM hit (~0.05 ms, inline)
                hit = self.cache.get_ram_fast(url)
                if hit is not None:
                    self._fulfill(sid, rid, hit[0], hit[1])
                    continue
                # Cache miss: fetch on background pool so reader loop never stalls
                proxy_url = self._session_proxy.get(sid)
                try:
                    pool.submit(self._handle_miss_async, sid, rid, url, proxy_url)
                except Exception:  # noqa: BLE001
                    self._continue(sid, rid)
            elif method == "Target.detachedFromTarget":
                params = msg.get("params") or {}
                sid = params.get("sessionId")
                tid = params.get("targetId")
                if sid:
                    self._session_proxy.pop(sid, None)
                if tid and self._target_to_sid.get(tid) == sid:
                    self._target_to_sid.pop(tid, None)

        with self._connect_lock:
            if self._ws is ws:
                self._close_ws_unlocked()

    def attach_target(self, target_id: str, proxy_url: str | None = None) -> bool:
        """Attach Fetch static cache interceptor to a newly created target BEFORE Page.navigate."""
        if not target_id or not self._ensure_connected():
            return False
        res = self._send_cmd(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            wait=True,
            timeout=3.0,
        )
        sid = (res or {}).get("result", {}).get("sessionId")
        if not sid:
            return False
        self._session_proxy[sid] = proxy_url
        self._target_to_sid[target_id] = sid
        en = self._send_cmd(
            "Fetch.enable",
            {"patterns": FETCH_PATTERNS},
            session_id=sid,
            wait=True,
            timeout=3.0,
        )
        if not en or "error" in en:
            self._session_proxy.pop(sid, None)
            self._target_to_sid.pop(target_id, None)
            return False
        return True

    def detach_target(self, target_id: str) -> None:
        """Gỡ session Fetch khỏi target trước khi đóng BrowserContext để không giữ renderer."""
        if not target_id:
            return
        sid = self._target_to_sid.pop(target_id, None)
        if not sid:
            return
        self._session_proxy.pop(sid, None)
        try:
            self._send_cmd("Fetch.disable", {}, session_id=sid, wait=False)
            self._send_cmd("Target.detachFromTarget", {"sessionId": sid}, wait=False)
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        self._stop = True
        with self._connect_lock:
            self._close_ws_unlocked()

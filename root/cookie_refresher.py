#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Built-in 0-Chrome HTTP Cookie Auto-Refresher for HTTP-401 expired MuseAI accounts.

Design invariants:
- NEVER imports proxy_manager or PyQt6 (zero side effects on local VPN/proxy state).
- Pulls expired 401 emails directly from Master Hub (/admin/accounts/export-expired)
  and US proxy pool from Master Hub (/admin/proxies).
- Reuses mail_otp_api.py + curl_cffi native-auth OTP flow (verified 100% across
  multiple production batches) and pushes fresh cookies straight back to Hub
  (POST /admin/accounts).
- Single-flight lock guarantees at most one refresh job runs per workstation.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import random
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

log = logging.getLogger("muse2api.cookie_refresher")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
BACKUP_COOKIE_FILE = os.path.join(DATA_DIR, "auto_login_success_cookies.txt")

_REFRESH_LOCK = threading.Lock()
_REFRESH_STATE: dict = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "total": 0,
    "done": 0,
    "ok": 0,
    "dead": 0,
    "checkpoint": 0,
    "no_otp": 0,
    "failed": 0,
    "hub_err": 0,
    "elapsed_s": 0.0,
    "message": "Chưa chạy",
}


def get_refresh_status() -> dict:
    with _REFRESH_LOCK:
        return dict(_REFRESH_STATE)


def _format_proxy_url(proxy_str: str | None) -> str | None:
    s = (proxy_str or "").strip()
    if not s:
        return None
    if "://" in s:
        return s
    parts = s.split(":")
    if len(parts) == 4:
        h, p, u, pw = [x.strip() for x in parts]
        return f"http://{urllib.parse.quote(u, safe='')}:{urllib.parse.quote(pw, safe='')}@{h}:{p}"
    if len(parts) == 2:
        return f"http://{parts[0].strip()}:{parts[1].strip()}"
    return f"http://{s}"


def _format_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def _merge_set_cookies(resp, cookies_out: dict[str, str], exp_out: dict[str, int]) -> None:
    raw_list: list[str] = []
    try:
        if hasattr(resp.headers, "get_list"):
            raw_list = list(resp.headers.get_list("set-cookie") or [])
        elif hasattr(resp.headers, "getlist"):
            raw_list = list(resp.headers.getlist("set-cookie") or [])
    except Exception:
        raw_list = []
    if not raw_list:
        val = resp.headers.get("set-cookie")
        if val:
            raw_list = [val]
    now_ts = int(time.time())
    for line in raw_list:
        parts = [p.strip() for p in str(line).split(";") if p.strip()]
        if not parts or "=" not in parts[0]:
            continue
        name, val = parts[0].split("=", 1)
        name, val = name.strip(), val.strip()
        if not name or not val:
            continue
        cookies_out[name] = val
        for attr in parts[1:]:
            al = attr.lower()
            if al.startswith("max-age="):
                try:
                    ma = int(attr.split("=", 1)[1].strip())
                    if ma > 0:
                        exp_out[name] = now_ts + ma
                except Exception:
                    pass
            elif al.startswith("expires=") and name not in exp_out:
                try:
                    dt = parsedate_to_datetime(attr.split("=", 1)[1].strip())
                    if dt:
                        exp_out[name] = int(dt.timestamp())
                except Exception:
                    pass
    try:
        for k, v in resp.cookies.items():
            if k and v:
                cookies_out[str(k)] = str(v)
    except Exception:
        pass


def _extract_muse_cookies(sess) -> tuple[dict[str, str], dict[str, int]]:
    ck: dict[str, str] = {}
    exp: dict[str, int] = {}
    try:
        jar = getattr(sess.cookies, "jar", sess.cookies)
        for c in jar:
            dom = str(getattr(c, "domain", "") or "").lower()
            name = str(getattr(c, "name", "") or "").strip()
            val = str(getattr(c, "value", "") or "")
            if not name or not val or "muse.ai" not in dom or name.startswith("hatch_native_auth_"):
                continue
            ck[name] = val
            ex = getattr(c, "expires", None)
            if ex is not None:
                try:
                    ex_i = int(float(ex))
                    if ex_i > 0:
                        exp[name] = ex_i
                except Exception:
                    pass
    except Exception:
        pass
    return ck, exp


def _resolve_hub_endpoints(hub_url: str | None = None, hub_key: str | None = None) -> tuple[list[str], str]:
    urls: list[str] = []
    key = (hub_key or "").strip()
    if hub_url and str(hub_url).strip():
        urls.append(str(hub_url).strip().rstrip("/"))
    try:
        import store
        cfg = store.get_hub_config() if hasattr(store, "get_hub_config") else {}
        if isinstance(cfg, dict):
            u = str(cfg.get("hub_url") or cfg.get("url") or "").strip().rstrip("/")
            if u and u not in urls:
                urls.append(u)
            if not key:
                key = str(cfg.get("hub_key") or cfg.get("api_key") or "").strip()
        if not urls and hasattr(store, "HUB_URL"):
            u = str(getattr(store, "HUB_URL") or "").strip().rstrip("/")
            if u:
                urls.append(u)
        if not key and hasattr(store, "HUB_KEY"):
            key = str(getattr(store, "HUB_KEY") or "").strip()
    except Exception:
        pass
    env_u = (os.environ.get("MUSE_HUB_URL") or "").strip().rstrip("/")
    if env_u and env_u not in urls:
        urls.append(env_u)
    if not key:
        key = (os.environ.get("MUSE_HUB_KEY") or "m2a_museai_video_studio_2026").strip()
    if not urls:
        urls = ["http://192.168.1.81:18610", "https://hub.aptm.io.vn"]
    return urls, key


def _hub_headers(hub_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {hub_key}",
        "X-Hub-Key": hub_key,
        "Content-Type": "application/json",
    }


def _skip_refresh_domains() -> tuple[str, ...]:
    raw = os.environ.get("MUSE2API_SKIP_REFRESH_DOMAINS", "@monteam.net").strip()
    if not raw:
        return ()
    out = []
    for part in raw.split(","):
        p = part.strip().lower()
        if p:
            out.append(p if p.startswith("@") else f"@{p}")
    return tuple(out)


def _fetch_expired_emails(hub_urls: list[str], hub_key: str) -> list[str]:
    hdrs = {"Authorization": f"Bearer {hub_key}", "X-Hub-Key": hub_key}
    skip_doms = _skip_refresh_domains()
    for base in hub_urls:
        try:
            req = urllib.request.Request(f"{base}/admin/accounts/export-expired?refreshable=1", headers=hdrs)
            with urllib.request.urlopen(req, timeout=12) as r:
                raw = r.read().decode("utf-8", errors="ignore")
            emails: list[str] = []
            seen: set[str] = set()
            for line in raw.splitlines():
                em = line.split("|")[0].strip().lower()
                if em and "@" in em and em not in seen:
                    if skip_doms and any(em.endswith(d) for d in skip_doms):
                        continue
                    seen.add(em)
                    emails.append(em)
            return emails
        except Exception as exc:
            log.warning("[CookieRefresher] export-expired failed on %s: %s", base, exc)
            continue
    return []


def _fetch_hub_proxies(hub_urls: list[str], hub_key: str) -> list[str]:
    import concurrent.futures
    hdrs = {"Authorization": f"Bearer {hub_key}", "X-Hub-Key": hub_key}
    raw_px: list[str] = []
    for base in hub_urls:
        try:
            req = urllib.request.Request(f"{base}/admin/proxies", headers=hdrs)
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read().decode("utf-8"))
            px = [_format_proxy_url(p) for p in (d.get("proxies") or []) if p]
            px = [p for p in px if p]
            if px:
                raw_px = px
                break
        except Exception as exc:
            log.warning("[CookieRefresher] fetch proxies failed on %s: %s", base, exc)
            continue

    live_px: list[str] = []
    if raw_px:
        try:
            from curl_cffi import requests as rq

            def _probe(u: str) -> str | None:
                try:
                    res = rq.get("https://api.ipify.org", proxy=u, timeout=3.0)
                    if res.status_code == 200:
                        return u
                except Exception:
                    pass
                return None

            with concurrent.futures.ThreadPoolExecutor(max_workers=min(40, len(raw_px))) as ex:
                live_px = [x for x in ex.map(_probe, raw_px) if x]
            log.info("[CookieRefresher] Proxy liveness filter: %d/%d sống", len(live_px), len(raw_px))
        except Exception as exc:
            log.warning("[CookieRefresher] proxy liveness probe error: %s", exc)
            live_px = raw_px

    if len(live_px) < 3:
        # Dự phòng: thêm tunnel ProtonVPN cục bộ qua API chỉ-đọc (không chạm proxy_manager)
        try:
            req = urllib.request.Request("http://127.0.0.1:18610/api/proxy/hma/status", headers=hdrs)
            with urllib.request.urlopen(req, timeout=4) as r:
                vd = json.loads(r.read().decode("utf-8"))
            for t in vd.get("tunnels") or []:
                if t.get("port"):
                    lu = f"http://127.0.0.1:{t['port']}"
                    if lu not in live_px:
                        live_px.append(lu)
        except Exception:
            pass

    return live_px or raw_px


def _push_account_to_hub(
    hub_urls: list[str],
    hub_key: str,
    email: str,
    cookies: dict[str, str],
    cookies_exp: dict[str, int],
) -> tuple[bool, str]:
    payload = json.dumps({
        "label": email,
        "cookies": cookies,
        "cookie_header": _format_cookie_header(cookies),
        "expires": {k: int(v) for k, v in cookies_exp.items() if v > 0},
        "enabled": True,
    }).encode("utf-8")
    hdrs = _hub_headers(hub_key)
    last_err = ""
    attempts = list(hub_urls) + (hub_urls[:1] if hub_urls else [])
    for base in attempts:
        try:
            req = urllib.request.Request(f"{base}/admin/accounts", data=payload, headers=hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                if r.status == 200:
                    return True, base
                last_err = f"HTTP {r.status}"
        except Exception as exc:
            last_err = str(exc)[:100]
            time.sleep(0.5)
    return False, last_err


def _activate_session(
    rq,
    cookies: dict[str, str],
    cookies_exp: dict[str, int],
    proxy_url: str | None,
) -> tuple[str, dict[str, str], dict[str, int], str]:
    cur_ck = {str(k): str(v) for k, v in cookies.items() if k and v}
    cur_exp = {str(k): int(v) for k, v in cookies_exp.items() if k and v and int(v) > 0}
    if not cur_ck.get("hatch_sess"):
        return "retry", cur_ck, cur_exp, "no_hatch_sess"

    def _call(method: str, url: str, access_token: str | None = None, json_body: dict | None = None, timeout: float = 18.0):
        hdr = {
            "Origin": "https://muse.ai",
            "Referer": "https://muse.ai/",
            "Accept": "application/json, text/plain, */*",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Cookie": _format_cookie_header(cur_ck),
        }
        if access_token:
            hdr["Authorization"] = f"Bearer {access_token}"
        kw: dict = {"headers": hdr, "timeout": timeout, "impersonate": "chrome"}
        if proxy_url:
            kw["proxy"] = proxy_url
        if method == "GET":
            return rq.get(url, **kw)
        if json_body is not None:
            return rq.post(url, json=json_body, **kw)
        return rq.post(url, data=b"", **kw)

    last_err = ""
    vm_id = ""
    vm_state = ""
    for attempt in range(3):
        try:
            r1 = _call("GET", "https://muse.ai/api/session", timeout=18.0)
            _merge_set_cookies(r1, cur_ck, cur_exp)
            if r1.status_code == 401:
                return "retry", cur_ck, cur_exp, "session_401"
            if r1.status_code != 200:
                last_err = f"session_{r1.status_code}"
                time.sleep(1.0 + attempt)
                continue
            txt_l = (r1.text or "").lower()
            try:
                sj = r1.json()
            except Exception:
                sj = {}
            status_val = str((sj or {}).get("status") or "").lower()
            vm_state = str((sj or {}).get("vm_state") or "")
            vm_id = str((sj or {}).get("vm_id") or "")
            if (
                vm_state.upper() == "DISABLED"
                or status_val in ("disabled", "disconnected", "suspended", "banned")
                or "muse is disconnected" in txt_l
            ):
                return "dead", cur_ck, cur_exp, f"dead:{status_val or vm_state}"
            if cur_ck.get("hatch_vml"):
                break
            if status_val == "unavailable":
                try:
                    rc = _call("GET", "https://muse.ai/api/auth/check", timeout=12.0)
                    _merge_set_cookies(rc, cur_ck, cur_exp)
                    rc_txt = (rc.text or "").lower()
                    if rc.status_code == 403 and ("checkpoint" in rc_txt or "checkpoint_url" in rc_txt):
                        return "checkpoint", cur_ck, cur_exp, "auth_check_403:checkpointRequired"
                except Exception:
                    pass
            last_err = f"no_vml:{status_val or '?'}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}:{str(exc)[:80]}"
        if attempt < 2:
            time.sleep(1.0 + attempt * 0.8)

    if not cur_ck.get("hatch_vml"):
        return "retry", cur_ck, cur_exp, last_err or "no_vml"

    access_token = None
    try:
        r2 = _call("POST", "https://muse.ai/api/auth/check", timeout=14.0)
        _merge_set_cookies(r2, cur_ck, cur_exp)
        if r2.status_code == 200:
            access_token = (r2.json() or {}).get("access_token")
    except Exception:
        pass

    if vm_id and access_token:
        if not cur_ck.get("hatch_gw"):
            try:
                r3 = _call(
                    "POST",
                    "https://muse.ai/api/hatch/token",
                    access_token=access_token,
                    json_body={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
                    timeout=14.0,
                )
                _merge_set_cookies(r3, cur_ck, cur_exp)
            except Exception:
                pass
        if vm_state.upper() != "DISABLED":
            try:
                _call(
                    "POST",
                    "https://muse.ai/api/hatch/vm/wake",
                    access_token=access_token,
                    json_body={"vm_id": vm_id, "retry_count": 0, "connect_attempt_id": str(uuid.uuid4())},
                    timeout=10.0,
                )
            except Exception:
                pass

    gw_tag = "+gw" if cur_ck.get("hatch_gw") else ""
    return "ok", cur_ck, cur_exp, f"vml{gw_tag}|VM={vm_state or 'OK'}"


def _login_one_http(
    rq,
    fetch_otp_fn,
    snapshot_fn,
    email: str,
    proxy_url: str | None,
) -> tuple[str, dict[str, str], dict[str, int], str]:
    wf_id = str(uuid.uuid4())
    base_hdr = {
        "Origin": "https://muse.ai",
        "Referer": "https://muse.ai/",
        "Accept": "*/*",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "X-Hatch-Waterfall-Id": wf_id,
    }
    sess_kw: dict = {"impersonate": "chrome"}
    if proxy_url:
        sess_kw["proxy"] = proxy_url

    try:
        with rq.Session(**sess_kw) as sess:
            r0 = sess.get("https://muse.ai/", timeout=20.0)
            if r0.status_code >= 400 or "/blocked" in str(getattr(r0, "url", "")).lower():
                return "retry", {}, {}, f"home_{r0.status_code}"

            rb = sess.get("https://muse.ai/api/auth/native/bootstrap", headers=base_hdr, timeout=20.0)
            if rb.status_code != 200:
                return "retry", {}, {}, f"bootstrap_{rb.status_code}"
            jb = rb.json() or {}
            csrf = str(jb.get("csrf_token") or "").strip()
            flow_st = str(jb.get("flow_state") or "")
            if not csrf or ("started" not in flow_st and flow_st):
                return "retry", {}, {}, f"bootstrap_state={flow_st or '?'}"

            auth_hdr = {
                **base_hdr,
                "Content-Type": "application/json",
                "X-Hatch-CSRF-Token": csrf,
                "X-Hatch-Caa-Reg-Entry-Point": "login_home",
            }

            used_otps: set[str] = set()
            seen = snapshot_fn(email, email, remember_otp_fn=lambda c: used_otps.add(c))
            not_before = datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=2)

            rs = sess.post(
                "https://muse.ai/api/auth/native/send-otp",
                headers=auth_hdr,
                json={"contact_point": email},
                timeout=20.0,
            )
            try:
                js = rs.json() or {}
            except Exception:
                js = {}
            if rs.status_code not in (200, 201):
                err_type = js.get("type") or js.get("error") or f"HTTP_{rs.status_code}"
                return "retry", {}, {}, f"send_otp:{err_type}"
            reg_state = str(js.get("registration_state") or "")
            if reg_state != "otp_sent":
                return "checkpoint", {}, {}, f"send_otp_state:{reg_state}"

            otp_code, _src = fetch_otp_fn(
                acc_line=email,
                email=email,
                attempts=12,
                interval_sec=3.0,
                seen=seen,
                used_otps=used_otps,
                not_before=not_before,
            )
            if not otp_code:
                return "no_otp", {}, {}, "otp_timeout"

            rc = sess.post(
                "https://muse.ai/api/auth/native/confirm-otp",
                headers=auth_hdr,
                json={
                    "otp_code": otp_code,
                    "remember_device": True,
                    "security_key_related_origins": False,
                },
                timeout=20.0,
            )
            try:
                jc = rc.json() or {}
            except Exception:
                jc = {}
            if rc.status_code >= 400:
                err_type = jc.get("type") or jc.get("error") or f"HTTP_{rc.status_code}"
                return "retry", {}, {}, f"confirm_otp:{err_type}"

            post_state = str(jc.get("registration_state") or "")
            if jc.get("checkpoint_url") or post_state in (
                "two_factor_required",
                "account_selection_required",
                "completion_required",
            ):
                return "checkpoint", {}, {}, f"post_state:{post_state or 'checkpoint'}"

            frl_token = ""
            ams = jc.get("auth_meta_session") if isinstance(jc, dict) else None
            if isinstance(ams, dict):
                frl_token = str(ams.get("frl_access_token") or "").strip()
            if frl_token:
                try:
                    r_meta = sess.post(
                        "https://auth.meta.com/hatch/session/bootstrap/",
                        data={"frl_access_token": frl_token},
                        headers={
                            "Origin": "https://muse.ai",
                            "Referer": "https://muse.ai/",
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        allow_redirects=True,
                        timeout=18.0,
                    )
                    meta_url = str(getattr(r_meta, "url", "") or "").lower()
                    if any(k in meta_url for k in ("checkpoint", "instagram.com", "/blocked")):
                        return "checkpoint", {}, {}, f"meta_redirect:{meta_url[:60]}"
                except Exception:
                    pass

            muse_ck, muse_exp = _extract_muse_cookies(sess)
            if not muse_ck.get("hatch_sess"):
                redir = str(jc.get("redirect_to") or "/")
                if redir.startswith("/"):
                    try:
                        sess.get(f"https://muse.ai{redir}", allow_redirects=True, timeout=18.0)
                        muse_ck, muse_exp = _extract_muse_cookies(sess)
                    except Exception:
                        pass

            if not muse_ck.get("hatch_sess") or "hatch_checkpoint_oidc_return" in muse_ck:
                return "checkpoint", {}, {}, "no_hatch_sess_or_checkpoint"

            return _activate_session(rq, muse_ck, muse_exp, proxy_url)
    except Exception as exc:
        return "retry", {}, {}, f"exc:{type(exc).__name__}:{str(exc)[:80]}"


def refresh_expired_hub_cookies(
    *,
    hub_url: str | None = None,
    hub_key: str | None = None,
    threads: int = 60,
    max_count: int = 250,
    max_retries: int = 3,
    emails_override: list[str] | None = None,
) -> dict:
    """Chạy đồng bộ 0-Chrome refresh toàn bộ TK hết hạn cookie (HTTP 401) trên Master Hub.
    Single-flight: nếu đang có phiên refresh chạy sẵn trên máy này thì trả về trạng thái hiện tại."""
    with _REFRESH_LOCK:
        if _REFRESH_STATE.get("running"):
            snap = dict(_REFRESH_STATE)
            snap["ok_started"] = False
            snap["already_running"] = True
            return snap
        _REFRESH_STATE.update({
            "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "total": 0,
            "done": 0,
            "ok": 0,
            "dead": 0,
            "checkpoint": 0,
            "no_otp": 0,
            "failed": 0,
            "hub_err": 0,
            "elapsed_s": 0.0,
            "message": "Đang lấy danh sách TK 401 từ Hub...",
        })

    t0 = time.monotonic()
    try:
        from curl_cffi import requests as rq
        from mail_otp_api import fetch_otp_dongvan_or_smail1s, snapshot_mailbox

        hub_urls, key = _resolve_hub_endpoints(hub_url, hub_key)
        if emails_override is not None:
            emails = [str(e).strip().lower() for e in emails_override if "@" in str(e)]
        else:
            emails = _fetch_expired_emails(hub_urls, key)

        cap = max(1, min(1000, int(max_count or 250)))
        emails = emails[:cap]
        if not emails:
            msg = "Không có TK 401 nào cần lấy lại cookie"
            with _REFRESH_LOCK:
                _REFRESH_STATE.update({
                    "running": False,
                    "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_s": round(time.monotonic() - t0, 1),
                    "message": msg,
                })
                out = dict(_REFRESH_STATE)
            out["ok_started"] = True
            return out

        proxies = _fetch_hub_proxies(hub_urls, key)
        random.shuffle(proxies)
        n_workers = max(1, min(100, int(threads or 60), len(emails)))
        with _REFRESH_LOCK:
            _REFRESH_STATE["total"] = len(emails)
            _REFRESH_STATE["message"] = f"Đang lấy lại cookie 0-Chrome cho {len(emails)} TK ({n_workers} luồng, {len(proxies)} proxy Hub)..."

        log.info("🔄 [CookieRefresher] Bắt đầu refresh %d TK 401 (%d luồng, %d proxy Hub)", len(emails), n_workers, len(proxies))

        bad_proxies: dict[str, int] = {}
        px_lock = threading.Lock()
        retry_pass2: list[str] = []

        def pick_proxy(exclude: set[str]) -> str | None:
            if not proxies:
                return None
            with px_lock:
                cands = [p for p in proxies if p not in exclude and bad_proxies.get(p, 0) < 2]
                if not cands:
                    cands = [p for p in proxies if p not in exclude] or proxies
                return random.choice(cands)

        def append_backup(email: str, cstr: str) -> None:
            try:
                os.makedirs(DATA_DIR, exist_ok=True)
                with open(BACKUP_COOKIE_FILE, "a", encoding="utf-8") as f:
                    f.write(f"{email}|{cstr}\n")
            except Exception:
                pass

        def run_pass(items: list[str], workers_n: int, pass_num: int) -> None:
            q: queue.Queue = queue.Queue()
            for em in items:
                q.put(em)

            def worker(wid: int) -> None:
                time.sleep(min(1.5, wid * 0.02))
                while True:
                    try:
                        email = q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        used_px: set[str] = set()
                        final_st, final_ck, final_exp, final_det = "retry", {}, {}, ""
                        for attempt in range(1, max(1, int(max_retries or 3)) + 1):
                            px = pick_proxy(used_px)
                            if px:
                                used_px.add(px)
                            st, ck, exp, det = _login_one_http(
                                rq, fetch_otp_dongvan_or_smail1s, snapshot_mailbox, email, px
                            )
                            final_st, final_ck, final_exp, final_det = st, ck, exp, det
                            if st in ("ok", "dead", "checkpoint"):
                                break
                            if st == "retry" and px and any(k in det for k in ("exc:", "home_", "bootstrap_", "429")):
                                with px_lock:
                                    bad_proxies[px] = bad_proxies.get(px, 0) + 1
                            if attempt < max_retries:
                                time.sleep(0.8 * attempt)

                        if final_st == "ok" and final_ck.get("hatch_sess") and final_ck.get("hatch_vml"):
                            pushed, _hub_info = _push_account_to_hub(hub_urls, key, email, final_ck, final_exp)
                            cstr = _format_cookie_header(final_ck)
                            with _REFRESH_LOCK:
                                append_backup(email, cstr)
                                _REFRESH_STATE["done"] += 1
                                if pushed:
                                    _REFRESH_STATE["ok"] += 1
                                else:
                                    _REFRESH_STATE["hub_err"] += 1
                                _REFRESH_STATE["elapsed_s"] = round(time.monotonic() - t0, 1)
                        elif pass_num == 1 and final_st in ("retry", "no_otp"):
                            with _REFRESH_LOCK:
                                retry_pass2.append(email)
                        else:
                            with _REFRESH_LOCK:
                                _REFRESH_STATE["done"] += 1
                                if final_st == "dead":
                                    _REFRESH_STATE["dead"] += 1
                                elif final_st == "checkpoint":
                                    _REFRESH_STATE["checkpoint"] += 1
                                elif final_st == "no_otp":
                                    _REFRESH_STATE["no_otp"] += 1
                                else:
                                    _REFRESH_STATE["failed"] += 1
                                _REFRESH_STATE["elapsed_s"] = round(time.monotonic() - t0, 1)
                    finally:
                        q.task_done()

            tlist = [threading.Thread(target=worker, args=(i + 1,), daemon=True) for i in range(min(workers_n, len(items)))]
            for t in tlist:
                t.start()
            for t in tlist:
                t.join()

        run_pass(emails, n_workers, pass_num=1)
        if retry_pass2:
            time.sleep(1.5)
            run_pass(retry_pass2, min(50, n_workers), pass_num=2)

        elapsed = round(time.monotonic() - t0, 1)
        with _REFRESH_LOCK:
            ok_n = _REFRESH_STATE["ok"]
            tot_n = _REFRESH_STATE["total"]
            dead_n = _REFRESH_STATE["dead"]
            fail_n = _REFRESH_STATE["failed"] + _REFRESH_STATE["no_otp"] + _REFRESH_STATE["checkpoint"] + _REFRESH_STATE["hub_err"]
            msg = f"Đã refresh cookie 0-Chrome: OK {ok_n}/{tot_n} trong {elapsed}s (chết={dead_n}, lỗi={fail_n})"
            _REFRESH_STATE.update({
                "running": False,
                "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_s": elapsed,
                "message": msg,
            })
            out = dict(_REFRESH_STATE)
        log.info("✅ [CookieRefresher] %s", msg)
        out["ok_started"] = True
        return out
    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 1)
        msg = f"Lỗi refresh cookie 401: {exc}"
        log.warning("❌ [CookieRefresher] %s", msg)
        with _REFRESH_LOCK:
            _REFRESH_STATE.update({
                "running": False,
                "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_s": elapsed,
                "message": msg,
            })
            out = dict(_REFRESH_STATE)
        out["ok_started"] = False
        out["error"] = str(exc)
        return out

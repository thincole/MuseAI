
- **Nguồn phân tích:** `c:\Users\Admin\Downloads\httpshub.aptm.io.vn\index.html` (574 dòng, 34.260 bytes)
- **Phạm vi:** Kiểm toán tĩnh toàn bộ mã nguồn HTML/CSS/JavaScript cục bộ.

---

## 1. Tổng Quan & Nhận Diện Trang Admin

- **Không tồn tại trang admin tách biệt** (không có thẻ `<a href>`, `<iframe>`, redirect hoặc route `/admin/login` trong mã nguồn).
- **Chính `index.html` là giao diện Admin Dashboard** (`MuseAI Account Hub — Samsung Master · 24/7`, dòng 6 & 43), được phục vụ trực tiếp ở root.
- Toàn bộ đường dẫn `/admin/*` và `/api/hub/*` trong file là **backend REST API endpoints** (JSON hoặc tải file).
- Dashboard tự động làm mới toàn bộ dữ liệu khi mở trang (`refreshAll()`, dòng 569) và lặp mỗi **5 giây** (`setInterval`, dòng 570) đối với `loadStatus()`, `loadRemoteNodes()`, `loadAutoHeal()`.

---

## 2. Cơ Chế Xác Thực (Authentication)

| Cơ chế | Dòng mã | Chi tiết |
|---|---|---|
| Ô nhập key trên UI | L45–46 | `<input id="apiKey" type="password" placeholder="Hub Key...">`, nút `saveKey()`. |
| Lưu phía trình duyệt | L199, L213 | Lưu plaintext trong `localStorage.getItem('muse_hub_key')`. |
| Header API chuẩn | L214, L217 | Gửi qua HTTP header `X-Hub-Key: <key>` cùng `Content-Type: application/json`. |
| Endpoint không cần key | L200 | `GET /api/hub/config` gọi `fetch('/api/hub/config')` trực tiếp, không đính kèm `X-Hub-Key`. |
| Truyền key qua Query String | L296, L319 | Hai tính năng xuất file dùng `window.open(...?key=<encoded_key>, '_blank')`. |

---

## 3. Bản Đồ Toàn Bộ API Endpoints

### 3.1. Nhóm Hub Core (`/api/hub/*`)

| Method | Endpoint | Dòng | Request Payload / Query | Trường Response được UI đọc |
|---|---|---|---|---|
| `GET` | `/api/hub/config` | L200 | Không có (không gửi `X-Hub-Key`) | `hub_title`, `hub_badge` (nếu khớp `/#2\|team\s*2\|hub\s*2/i` đổi màu badge vàng, L208) |
| `GET` | `/api/hub/status` | L225 | Header `X-Hub-Key` | `total_accounts`, `alive_accounts`, `available_slots`, `total_slots`, `active_leases_count`, `cooldown_accounts`, `cookie_expired_accounts`, `dead_accounts`, `hub_proxy_enabled`, `hub_proxy_count`, `max_slots_per_account`, `account_dispatch_mode`, `connected_clients` (`{ [id]: { ip, active_seconds_ago, total_leases, success_count, error_count } }`) |
| `POST` | `/api/hub/import` | L313 | `{ batch: "<email\|cookie mỗi dòng>", enabled: true }` | `added_count` |
| `GET` | `/api/hub/export` | L319 | `?format=txt\|json&alive_only=false&key=<key>` | File tải trực tiếp (`window.open`) |

### 3.2. Nhóm Quản Trị Tài Khoản (`/admin/accounts/*`)

| Method | Endpoint | Dòng | Request Payload / Query | Trường Response được UI đọc |
|---|---|---|---|---|
| `GET` | `/admin/accounts` | L257 | `?page=<n>&page_size=60&filter=<flt>&q=<query>` | `page`, `total`, `accounts[]` (`id`, `label`, `cookie_count`, `enabled`, `lock_kind`, `muse_locked`, `cooldown_remaining`, `quota_exhausted`, `success_count`, `use_count`, `quality_rate`, `busy_slots`, `note`) |
| `PATCH` | `/admin/accounts/{id}` | L281 | `{ enabled: bool }` hoặc `{ muse_locked: false, clear_cooldown: true }` | JSON OK |
| `DELETE` | `/admin/accounts/{id}` | L282 | — | JSON OK |
| `POST` | `/admin/accounts/clear-quality` | L283 | — | `cleared` |
| `POST` | `/admin/accounts/reset-all` | L284 | — | `reset_count` |
| `POST` | `/admin/accounts/bulk-enable` | L285 | `{ enabled: true \| false }` | `count` |
| `POST` | `/admin/accounts/bulk-delete` | L289 | `{ mode: "dead" \| "exhausted" }` | `deleted_count`, `protected_cookie_expired` |
| `GET` | `/admin/accounts/export-expired` | L296 | `?key=<key>` | File tải danh sách TK 401 (`window.open`) |
| `POST` | `/admin/accounts/refresh-expired` | L300 | `{ threads: 60, max_count: 250 }` | `message` |

**Các giá trị `filter` hỗ trợ (L170–178):**
`all`, `alive`, `busy`, `cooldown`, `cookie_expired`, `dead`, `locked`, `exhausted`, `disabled`.

### 3.3. Nhóm Cấu Hình Hub & Kho Proxy (`/admin/settings`, `/admin/proxies`)

| Method | Endpoint | Dòng | Request Payload | Trường Response được UI đọc |
|---|---|---|---|---|
| `POST` | `/admin/settings` | L307 | `{ max_jobs_per_account: 1\|2, dispatch_mode: "even"\|"smart"\|"concentrate" }` | JSON OK |
| `GET` | `/admin/proxies` | L322 | — | `enabled`, `count`, `proxies[]` (chuỗi `host:port:user:pass`, `http://...`, `socks5://...`) |
| `POST` | `/admin/proxies` | L334 | `{ enabled: bool, proxies: "<multiline string>" }` | `enabled`, `count` |

### 3.4. Nhóm Điều Khiển Máy Trạm Từ Xa (`/admin/remote/*`)

| Method | Endpoint | Dòng | Request Payload | Trường Response được UI đọc |
|---|---|---|---|---|
| `GET` | `/admin/remote/nodes` | L351 | — | `nodes[]` (`client_id`, `version`, `ip`, `last_seen_ago_s`, `online`, `remote_ready`, `ui_connected`, `active_leases`, `auto_heal_active`, `ui_state` [`running`, `threads`, `completed`, `claimed_count`, `failed`], `capacity` [`goodput_vpm`, `in_flight`, `proxy_mode`, `proxy_count`, `save_running`, `cpu_pct`, `ram_available_gb`, `ffmpeg_active`, `ffmpeg_limit`, `disk_free_app_gb`]), `recent_results[]` (`acked_at`, `client_id`, `action`, `ok`, `message`) |
| `POST` | `/admin/remote/command` | L454 | `{ client_id: "<id>\|ALL", action: "<action>", params: {...}, wait_ms: 8000\|12000\|16000, auto_start?: {...} }` | `acks` (`{ [cid]: { client_id, ok, message } }`), `targets[]` |

#### Danh sách đầy đủ `action` của Fleet Control (L63–65, L404–413, L433–451)

| Action | Tham số `params` / `auto_start` | `wait_ms` | Mô tả theo UI |
|---|---|---|---|
| `load_products` | `{}` | 12000 | Tải danh sách sản phẩm |
| `start_batch` | `{ auto_load: true, skip_check_clips: true, threads?: <n> }` | 12000 | Bắt đầu chạy batch (có thể gửi tới `ALL`) |
| `stop_batch` | `{}` hoặc `{ force: true }` | 12000 | Dừng bình thường hoặc dừng gấp (`⚡ Gấp`) |
| `set_threads` | `{ threads: <1..1500> }` | 12000 | Đổi số luồng chạy trên máy trạm |
| `reconnect_vpn` | `{}` | 12000 | Kết nối lại VPN cục bộ |
| `cleanup_disk` | `{}` | 12000 | Dọn dẹp ổ đĩa |
| `restart_app` | `auto_start?: { auto_load: true, skip_check_clips: true, threads?: <n> }` | 8000 | Khởi động lại ứng dụng MuseAI |
| `upgrade_and_restart` | `auto_start?: { auto_load: true, skip_check_clips: true, threads?: <n> }` | 16000 | Cập nhật mã từ GitHub và khởi động lại (hỗ trợ `ALL`) |
| `shutdown_app` | `{}` | 12000 | Tắt hẳn MuseAI trên máy trạm (cần mở lại thủ công/SSH) |

### 3.5. Nhóm Watchdog Auto-Heal & Cảnh Báo (`/admin/autoheal/*`)

| Method | Endpoint | Dòng | Request Payload | Trường Response được UI đọc |
|---|---|---|---|---|
| `GET` | `/admin/autoheal` | L469 | — | `config` (`enabled`, `telegram_chat_id`, `telegram_bot_token_set`, `telegram_bot_token_masked`, `bark_key_set`, `bark_key_masked`, `bark_sound`, `min_alive_accounts`, `zero_vpm_minutes`, `max_restarts_per_hour`, `min_disk_gb`), `logs[]` (`ts`, `client_id`, `rule`, `action`, `bark_sent`, `tg_sent`, `message`) |
| `POST` | `/admin/autoheal/config` | L521 | `{ enabled, telegram_chat_id, min_alive_accounts, zero_vpm_minutes, max_restarts_per_hour, min_disk_gb, telegram_bot_token?, bark_key?, bark_sound? }` | JSON OK |
| `POST` | `/admin/autoheal/config` | L529 | `{ node_toggle: { client_id, enabled } }` | JSON OK |
| `POST` | `/admin/autoheal/test-telegram` | L541 | `{ discover: bool, telegram_bot_token?, telegram_chat_id? }` | `chat_id` |
| `POST` | `/admin/autoheal/test-bark` | L556 | `{ critical: bool, bark_key?, bark_sound? }` | `sound` |

**Giá trị mặc định trên UI (L94–97, L102–105):**
- `bark_sound`: `alarm`, `calypso`, `minuet`, `bell`
- `min_alive_accounts`: `120` | `zero_vpm_minutes`: `6` | `max_restarts_per_hour`: `2` | `min_disk_gb`: `3`

---

## 4. Các Domain, URL & Chuỗi Tham Chiếu Khác Trong Mã Nguồn

| Nội dung | Dòng | Loại |
|---|---|---|
| `https://api.day.app/KEY` | L92 | Placeholder URL dịch vụ push Bark (iPhone) |
| `phoenix.tunproxy.net:46719:user:pass` | L143 | Placeholder định dạng proxy US |
| `user@domain.com\|hatch_sess=...; hatch_vml=...` | L154 | Placeholder định dạng cookie tài khoản (tên cookie `hatch_sess`, `hatch_vml`) |
| `https://static.cloudflareinsights.com/beacon.min.js/vce701823e78c4301a35b7e07294d87301792088814092` | L572 | Script Cloudflare Web Analytics (`token: e2951a0093c54ce78be3d57f64ce946d`, `spa: 2`) |

---

## 5. Dấu Vân Tay Công Nghệ (Tech Stack Fingerprint)

1. **Backend khả năng cao là FastAPI / Starlette (Python):**
   - Cách đọc thông báo lỗi `d.detail || d.error` (L219) khớp mặc định `HTTPException` của FastAPI (`{"detail": "..."}`).
   - Toàn bộ payload & response chuẩn `snake_case`.
   - Lưu ý vận hành: nếu FastAPI chưa cấu hình `docs_url=None, redoc_url=None, openapi_url=None`, các đường dẫn `/docs`, `/redoc`, `/openapi.json` sẽ công khai toàn bộ lược đồ API (bao gồm cả endpoint nội bộ dành cho worker).
2. **CDN / Reverse Proxy:** Cloudflare (xác nhận qua Cloudflare Insights beacon tại L572).
3. **Worker Node:** Ứng dụng chạy trên Windows (`update.bat`, L380), phiên bản đề cập `v1.3.16` (L374) và `v1.3.17+` (chế độ Hybrid Proxy/ProtonVPN, L141), có FFmpeg (`ffmpeg_active`/`ffmpeg_limit`, L394), hỗ trợ SSH và cập nhật mã nguồn từ GitHub (L434–435).

---

## 6. Các Điểm Yếu Bảo Mật Phát Hiện Từ Phân Tích Tĩnh

### 6.1. Stored DOM XSS tại nhiều sink `innerHTML` (Nguy cơ lộ `muse_hub_key`)
Hàm `escHtml()` được định nghĩa ở L340 nhưng **bị bỏ quên** ở hai bảng chính và **dùng sai ngữ cảnh** ở bảng máy trạm:
1. **`loadStatus()` (L248):** `id` (`client_id`) và `c.ip` từ `/api/hub/status` được nội suy thô vào `innerHTML`:
   ```js
   `<tr><td><b>${id}</b></td><td>${c.ip||'-'}</td>...`
   ```
   Bất kỳ node nào đăng ký `client_id` độc hại (hoặc giả mạo IP header nếu backend tin `X-Forwarded-For`) đều có thể thực thi JS trong trình duyệt admin và đọc `localStorage.getItem('muse_hub_key')`.
2. **`loadAccounts()` (L267–276):** `a.label`, `a.id`, `a.note` chèn trực tiếp vào `innerHTML` không escape (`title` chỉ replace dấu `"` còn nội dung ô `<td>${a.note||'-'}</td>` để nguyên; `a.id` nằm trực tiếp trong `onclick="patchAcc('${a.id}',...)"` và `delAcc('${a.id}')`).
3. **`loadRemoteNodes()` (L390, L401, L404–413) — Lỗi thoát ngữ cảnh HTML-vs-JS:**
   ```js
   onclick="sendFleetCmd('${escHtml(cid)}','load_products')"
   ```
   Trình duyệt giải mã HTML entity trong thuộc tính HTML (`&#39;` -> `'`) **trước** khi truyền chuỗi vào JS engine, do đó `cid` chứa dấu `'` vẫn thoát khỏi chuỗi JS bất chấp `escHtml()`.

### 6.2. Rò rỉ Master Key qua Query String & `localStorage`
- **Query string leak (L296, L319):** `window.open('/admin/accounts/export-expired?key=' + k)` và `window.open('/api/hub/export?...&key=' + k)` làm lộ `X-Hub-Key` trong lịch sử trình duyệt, log reverse proxy/Cloudflare và header `Referer`.
- **Một khóa tĩnh duy nhất toàn quyền (Single Point of Failure):** Một `muse_hub_key` kiểm soát toàn bộ việc xuất cookie, đọc credential kho proxy (`/admin/proxies`) và thực thi lệnh `ALL` xuống toàn bộ dàn máy (`upgrade_and_restart`, `shutdown_app`).

### 6.3. Bề mặt SSRF tiềm ẩn qua `bark_key`
- L92, L518, L551–556 cho phép truyền URL đầy đủ (`Bark Key hoặc URL https://api.day.app/KEY`) vào `/admin/autoheal/config` và `/admin/autoheal/test-bark`. Nếu phía server không giới hạn cứng host `api.day.app` và chặn dải IP private/loopback/metadata (`127.0.0.0/8`, `169.254.169.254`, `10.0.0.0/8`...), có nguy cơ SSRF từ server Hub.

### 6.4. Lộ toàn bộ giao diện & cấu trúc vận hành khi chưa xác thực
- File HTML trang quản trị trả về trực tiếp cho mọi request không xác thực, đồng thời `/api/hub/config` mở public, làm lộ toàn bộ danh sách API nội bộ và cơ chế điều khiển dàn máy.

---

## 7. Khuyến Nghị Khắc Phục (Hardening Checklist)

1. **Bảo vệ tầng biên mạng:** Đặt Cloudflare Access (Zero Trust) hoặc IP allowlist trước `/` và toàn bộ `/admin/*`; tắt `/docs`, `/redoc`, `/openapi.json` trên FastAPI production.
2. **Vá triệt để DOM XSS:**
   - Thay `innerHTML` bằng `document.createElement` + `textContent`, hoặc escape toàn bộ trường (`id`, `ip`, `label`, `note`, `cid`).
   - Loại bỏ hoàn toàn inline handler (`onclick="..."`, `oninput="..."`); chuyển sang `data-*` attribute kết hợp event delegation (`addEventListener`).
3. **Bỏ truyền key trên URL:** Đổi `exportExpired()` và `exportAccs()` sang `fetch()` kèm header `X-Hub-Key` (hoặc dùng session cookie `HttpOnly; Secure; SameSite=Strict`) rồi tải file qua `URL.createObjectURL(blob)`.
4. **Chặn SSRF ở Bark:** Backend chỉ nhận mã key thuần khớp `^[A-Za-z0-9_-]+$` và tự ghép cố định tiền tố `https://api.day.app/`.
5. **Phân tách quyền (RBAC / Scoped Keys):** Tách riêng key giám sát chỉ đọc (status/nodes) khỏi key thao tác nhạy cảm (`export`, `proxies`, `remote/command`).

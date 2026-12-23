# Nâng cấp MuseAI: chat, ảnh, video KHÔNG cần Chrome (giao thức Noise)

Tài liệu cho người phát triển MuseAI (Muse2API). Mọi số liệu dưới đây đều đo thật trên máy chủ Linux 6 nhân
ở Singapore, tháng 12/2026, với vài trăm tài khoản Muse free.

## 1. Tóm tắt

- **Video và ảnh của Muse KHÔNG dựng trên máy mình.** Agent của tài khoản gọi công cụ tạo video/ảnh của Meta,
  rồi tự cắt/ghép bằng ffmpeg **trong máy ảo của tài khoản** và lưu vào `workspace/imagine_media/`.
  Chrome của MuseAI chỉ gửi câu lệnh, chờ thẻ `<video>` rồi bóc byte.
- **Khoảng 1 nhân CPU mỗi video là do Chrome vẽ trang React và tự giải mã video**, không phải do dựng video.
- Web muse.ai nói chuyện với máy ảo qua **WebSocket mã hoá Noise** (`wss://hatch.metaaivm.com/v1/noise`).
  Ta gọi thẳng giao thức đó bằng Python, không cần trình duyệt.

| | Đường Chrome hiện tại | Đường Noise |
|---|---|---|
| CPU mỗi video | 60–200 CPU-giây (~1 nhân suốt lúc chờ) | **0,12–0,23 CPU-giây** |
| Chat | Khoá 1 luồng cho cả máy (`GEN_LOCK`), ~6 câu/phút | **Song song**: 6 phiên cùng lúc trên 1 tk đều OK |
| Ảnh | Bản xem trước 498 px (trừ khi vá thêm) | **Bản gốc**: 16:9 = 2048×1152, 1:1 = 1600×1600 |
| Video | 1280×720 / 720×1280 | Như nhau: h264 24 fps + AAC, đúng số giây xin |
| Chat chen giữa video | Làm treo video (dùng chung 1 Chrome) | Độc lập, không ảnh hưởng nhau |
| Máy 6 nhân gánh được | 3–6 video cùng lúc | **28 video cùng lúc** từ 1 IP: 0 lỗi 429 (chưa thử cao hơn) |

**Hệ quả:** số luồng không còn bị CPU giới hạn. Giới hạn còn lại chỉ là **số tài khoản** (ví token, trần video
24 giờ) và giới hạn mở kết nối theo IP (xem §6).

## 2. Kết quả đo

| Việc | Thời gian | Ghi chú |
|---|---|---|
| Chat | 6–16 s (câu dài 8.000 ký tự ~18 s) | Tk chỉ có cookie `hatch_sess` vẫn chạy |
| Ảnh t2i | 20–44 s | Bản gốc WebP 79–839 KB |
| Ảnh có ảnh tham chiếu | ~34 s | |
| Video 5/8/10 s | 45–104 s, trung vị ~75 s | Đúng số giây xin; 15 s cũng được (agent sinh thêm rồi nối, ~173 s, tốn gấp đôi) |
| 4 video cùng lúc trên **1 tk** | 118–136 s | Vẫn OK |
| Tải tệp kết quả về | 0,4–1,4 s | Video 2–8 MB |

**Ví token (để tính số tài khoản cần):**
- 1 video ≈ **2,5 % ví tuần** của tk free, tức ~39 video/tk/tuần.
- 1 ảnh ≈ **0,17–0,25 %**.
- Chat ~13 lượt / 1 % (câu vào ~6.000 ký tự).
- **Trần video 24 giờ ≈ 35 video/tk** (cửa sổ trượt). Chạm trần thì Muse trả câu
  "你的账号在过去 24 小时内的视频生成额度已经用完了…".
- Tk đã dùng hết 100 % ví tuần vẫn chạy được, khi đó trừ vào "token cộng thêm" (~2,6M token/video).

## 3. Cài đặt

```bash
pip install -r requirements.txt
```

`requirements.txt` cài `muse-cli` của nikships (MIT) ở **commit 65a8e24** — đã thử với commit này.
Nếu không cài qua pip được, `git clone` repo và đặt `src/` vào `PYTHONPATH`.

Thử nhanh 1 tk lấy từ `accounts.json` của MuseAI (không in cookie):

```bash
python kiem_thu_nhanh.py data/accounts.json <đầu id tk> chat
python kiem_thu_nhanh.py data/accounts.json <đầu id tk> anh 16:9
python kiem_thu_nhanh.py data/accounts.json <đầu id tk> video 16:9 8
```

Kết quả mẫu đã chạy:

```
CHAT OK 15.8s: Thủ đô của Việt Nam là Hà Nội.
ANH OK 22.2s: 2048x1152 webp 372294 byte
VIDEO OK 69.4s: 2180252 byte   (ffprobe: h264 1280x720 + aac, 8.0 s)
```

## 4. Giao thức (đọc kèm `noise_backend.py`)

**4.1 Lấy token** (HTTPS, header giả Chrome bằng `curl_cffi`, chỉ cần cookie `hatch_*`, tối thiểu `hatch_sess`):
1. `GET https://muse.ai/api/session` trả về `vm_id`. Không có `vm_id`:
   - `status` = `unauthenticated` / `logged_out` / `signed_out` nghĩa là cookie chết;
   - trường hợp khác là máy ảo chưa sẵn, thử lại.
2. `POST https://muse.ai/api/auth/check` trả về `access_token`.
3. `POST https://muse.ai/api/hatch/token` với body `{"vmAddress": "wss://<vm_id>.metaaivm.com/", "vmName": "<vm_id>"}`
   trả về `token`.
4. Token sống ~15 phút, nên cache theo tài khoản.

**4.2 Mở WebSocket:** `Gateway(cookie, vm_id=..., access_token=..., hatch_token=...)` của muse-cli lo bắt tay Noise.

**4.3 Một việc = một phiên mới:**
```
session.start   {"method": "/api/session/start", "params": {"origin": "fresh", "lifecycle": "persistent"}}  -> session_id
chat.stream     {"items": [...], "node_id": <hex ngẫu nhiên>, "capabilities": {}, "session_id": sid}      (gửi, không chờ)
chat.history    {"limit": N, "session_id": sid}      hỏi lại mỗi 0,6 s (chat) / 2 s (ảnh) / 3 s (video)
chat.cancel     {"session_id": sid}                  LUÔN gọi khi xong (agent hay chạy tiếp ngầm, tốn ví)
session.delete  {"method": "/api/session/delete", "session_id": sid}
```

**4.4 Định dạng `items`:**
```
{"type": "text", "text": "..."}
{"type": "image", "mime_type": "image/png", "data_base64": "...", "filename": "a.png"}   # ảnh tham chiếu
```

**4.5 Đọc kết quả trong `chat_events`** (sắp xếp theo `seq`):
- **Chat xong** khi có sự kiện `message.assistant` mà `payload.status` có giá trị. Lúc đang viết dở thì chưa có `status`.
  Lấy chữ ở `payload.display_text` (hoặc `content`).
- **Ảnh/video xong** khi có `payload.data.images[i]` hoặc `payload.data.videos[i]`:
  - có `path` = `sandbox://workspace/imagine_media/<tên>`;
  - có `byte_len`, `variants.original`;
  - không có `missing`.
- **Tải tệp gốc:**
  - ảnh: `gw.download_file(mục)`;
  - video: `gw.request_to(f, "media.raw", route={"method": "media.raw", "http": "GET", "path": media_path(mục)})`.
  - Tên miền `<vm>.metaaivm.com` không phân giải được từ ngoài, nên **phải tải qua đường hầm**.
- **"Chỉ trả văn bản":** đã có câu trả lời xong mà 15 s (ảnh) / 60 s (video) không thêm sự kiện nào, vẫn không có
  tệp. Phân loại câu đó (hàm `phan_loai_van_ban`):

| Câu Muse trả | Loại | Nên làm |
|---|---|---|
| "…24 小时内的视频生成额度已经用完…" | `het_han_muc` | Cho tk nghỉ video ~1 giờ |
| "该账号所在区域暂不支持视频生成" | `vung` | Tk bị chặn vùng: bỏ khỏi việc video |
| "过载 / 繁忙 / 故障…" | `qua_tai` | Nghỉ tk ~30 phút |
| Câu khác | `tu_choi` | **Thử 1 tk khác trước khi báo khách**: agent có TRÍ NHỚ chéo phiên, tk từng lỗi có thể từ chối oan |

## 5. Gắn vào MuseAI (đề xuất, tối thiểu sửa)

Giữ nguyên toàn bộ API, store, đăng nhập và keepalive hiện có. Chỉ thêm một "đường chạy" mới:

1. Chép `noise_backend.py` vào `root/` và thêm muse-cli vào `requirements`.
2. **Chat** (`/v1/chat/completions`, `/v1/responses`): thay phần lái Chrome bằng
   `noise_backend.hoi_chu(cookie, prompt_da_ghep, anh=...)`.
   - **Bỏ `GEN_LOCK` cho đường này**: chạy song song được.
   - Chọn tk bằng bộ chọn có sẵn; `cookie = noise_backend.cookie_tu_tai_khoan(acc)`.
3. **Ảnh** (`/v1/images/tasks`, `/v1/images/generations`, `/v1/images/edits`):
   - **dùng lại `build_image_prompt`** (giữ câu chữ đang chạy tốt) rồi gọi `tao_anh(cookie, prompt, anh_tham_chieu)`;
   - lưu `KetQuaAnh.data` vào thư mục media sẵn có;
   - `n` ảnh thì gọi n lượt song song.
4. **Video** (`/v1/videos`): **dùng lại `build_video_prompt`** (câu tiếng Trung: Muse cắt đúng số giây và đúng
   khung). Gọi `tao_video(cookie, prompt, duong_luu, anh_tham_chieu)` trong luồng nền của task. Trạng thái task giữ
   nguyên `queued/processing/completed/failed`.
5. **Công tắc + lùi:**
   - thêm cấu hình `ENGINE_MODE = noise | chrome | noise_roi_chrome`. Nên mặc định `noise_roi_chrome`: Noise lỗi
     loại `tam`/`het_gio` thì chạy lại bằng Chrome;
   - Chrome vẫn cần cho **đăng nhập lấy cookie**, **keepalive đúc `hatch_vml`** và **đọc hạn mức**.
6. **Một tk = một agent:** đừng cho cùng 1 tk vừa chạy Chrome vừa chạy Noise cùng lúc. Agent trả lời lẫn nhau và
   có thể từ chối. Nên đếm "đang chạy" theo tk chung cho cả hai đường.
7. **Trần mỗi tk** (gợi ý): video ≤ 2–4 cùng lúc/tk, chat ≤ 6/tk, ảnh ≤ 2/tk.
   - Tự đếm video OK/24 giờ mỗi tk và dừng trước ~35.
   - Ưu tiên tk ít video 24 giờ nhất, rồi tk ví tuần thấp nhất.

## 6. Những chỗ dễ vấp (đã gặp thật)

1. **Gói tin > 65.535 byte hỏng.** muse-cli gửi mỗi yêu cầu thành 1 thông điệp Noise, nên ảnh tham chiếu hoặc
   prompt dài báo `NoiseInvalidMessage`. `noise_backend.py` đã vá: chia khung theo
   `chunk_id/chunk_index/total_chunks`, máy chủ ghép được.
2. **429 "gateway refused" khi mở nhiều WebSocket dồn dập từ 1 IP.** Đo: 200 lượt dồn cùng lúc thì 23 lần 429,
   rơi vào nhiều tk khác nhau, nghĩa là giới hạn **theo IP**. Cách xử lý:
   - giới hạn số bắt tay đồng thời (`MUSE_WS_OPEN_CONC`, mặc định 48);
   - thử lại 1 lần có giãn cách.
   - Đã chạy ổn 28 video + ~30 chat cùng lúc.
3. **401/403 lẻ không có nghĩa là cookie chết.** Chỉ kết luận khi gặp **2 lần liền**. 503 "Connection reset" là
   lỗi mạng tạm; thư viện muse-cli coi mọi mã khác 200 là lỗi đăng nhập, nên `noise_backend.py` tự lấy token.
4. **Luôn `chat.cancel` + `session.delete`.** Thiếu cancel thì agent có lúc trả "Tôi sẽ tạo video…" rồi vẫn làm
   tiếp ngầm, tốn ví. Thiếu delete thì danh sách hội thoại phình ra.
5. **Agent nhớ chéo phiên.** Prompt cũ có thể bị nhắc lại ("video con chó lúc nãy"), và tk từng gặp sự cố có thể
   từ chối. Với tk dùng chung nhiều người, coi chừng lộ prompt.
6. **Câu tiếng Anh cho video vẫn ra, nhưng không tự cắt** (xin 8 s ra 10 s). Giữ câu tiếng Trung của
   `build_video_prompt`.
7. **Chặn vùng:** Muse chỉ mở ở Mỹ, Canada, Singapore, Úc, Anh. IP Việt Nam bị 403. Tk từng chạy qua VPN Mỹ vẫn
   chạy được từ IP Singapore.
8. **Tk mới mua chỉ có `hatch_sess`:** chat/ảnh/video Noise vẫn chạy được. `hatch_vml` chỉ cần cho đường Chrome
   (keepalive của MuseAI đúc).
9. **Lượt đầu trên tk mới hay hết giờ.** Máy ảo khởi động lần đầu chậm. Lượt sau thì bình thường.

## 7. Các tệp trong thư mục

| Tệp | Là gì |
|---|---|
| `HUONG-DAN-NANG-CAP.md` | Tài liệu này |
| `noise_backend.py` | Module tham chiếu: token, WebSocket, phiên, chat, ảnh, video, phân loại lỗi. Không phụ thuộc gì của MuseAI |
| `kiem_thu_nhanh.py` | Thử 1 tk lấy từ `accounts.json` |
| `requirements.txt` | Phụ thuộc |

Thư mục **không chứa tài khoản, cookie, khoá hay địa chỉ máy chủ** nào.

Tham khảo: muse-cli của nikships (`docs/PROTOCOL.md`, `src/muse_cli/routes.json`) có mô tả thêm các lệnh Noise
khác (`fs.list`, `fs.thumbnail`…).

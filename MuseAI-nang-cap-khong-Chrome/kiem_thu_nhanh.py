"""Thử nhanh đường Noise trên 1 tài khoản có sẵn trong store của MuseAI. KHÔNG in cookie/token.

    python kiem_thu_nhanh.py <accounts.json> <id hoặc đầu id tài khoản> chat
    python kiem_thu_nhanh.py <accounts.json> <id> anh   [16:9|9:16|1:1]
    python kiem_thu_nhanh.py <accounts.json> <id> video [16:9|9:16] [giây]

Lưu ý: ảnh tốn ~0,2 % ví tuần, video ~2,5 % ví tuần của tài khoản. Nên thử trên tài khoản đang TẮT bên MuseAI
(một tài khoản không nên vừa chạy Chrome vừa chạy Noise cùng lúc: mỗi tk chỉ có 1 agent).
"""
import json
import sys
import time

import noise_backend as nb


def main():
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(2)
    duong, tien_to, viec = sys.argv[1], sys.argv[2], sys.argv[3]
    a = json.load(open(duong, encoding="utf-8"))
    a = a.get("accounts", a) if isinstance(a, dict) else a
    acc = next((x for x in a if str(x.get("id", "")).startswith(tien_to)), None)
    if not acc:
        sys.exit("khong thay tai khoan")
    ck = nb.cookie_tu_tai_khoan(acc)
    if not ck:
        sys.exit("tai khoan khong co cookie hatch_sess")
    t0 = time.time()
    try:
        if viec == "chat":
            tl = nb.hoi_chu(ck, "Trả lời đúng 1 câu: thủ đô của Việt Nam là gì?")
            print(f"CHAT OK {time.time() - t0:.1f}s:", tl[:200])
        elif viec == "anh":
            ti_le = sys.argv[4] if len(sys.argv) > 4 else "16:9"
            kq = nb.tao_anh(ck, f"Tạo ảnh mới từ văn bản: một con mèo cam ngồi trên bậu cửa sổ, nắng sớm. "
                                f"Khung hình tỉ lệ {ti_le}.")
            ten = f"thu_anh.{kq.dinh_dang}"
            open(ten, "wb").write(kq.data)
            print(f"ANH OK {kq.giay}s: {kq.rong}x{kq.cao} {kq.dinh_dang} {len(kq.data)} byte -> {ten}")
        elif viec == "video":
            ti_le = sys.argv[4] if len(sys.argv) > 4 else "16:9"
            giay = int(sys.argv[5]) if len(sys.argv) > 5 else 8
            huong = ("生成一个16:9横屏宽屏视频（16:9 widescreen landscape video" if ti_le == "16:9" else
                     "生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，720x1280")
            prompt = (f"全新文生视频创作（纯文本全新生成，严禁参考任何历史图片或上下文）：{huong}，时长严格为 {giay} 秒）："
                      f"一只橘猫在窗台上伸懒腰，清晨阳光")
            kq = nb.tao_video(ck, prompt, "thu_video.mp4")
            print(f"VIDEO OK {kq.giay}s: {kq.kich_thuoc} byte -> {kq.duong}")
        else:
            sys.exit("viec = chat | anh | video")
    except nb.MuseLoi as e:
        print(f"LOI loai={e.loai} sau {time.time() - t0:.1f}s: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()

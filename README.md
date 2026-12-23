# Hermes Zalo OA Plugin (Official Account)

Plugin nối **Zalo Official Account** vào [Hermes Agent](https://github.com/) qua **Open API chính thức** của Zalo: tin đến bằng **webhook**, tin đi bằng `POST /v3.0/oa/message/cs`.

Vì chạy trên Open API chính thức, kênh này hoàn toàn hợp lệ: không QR, không proxy dân cư, không sợ mất số. Đổi lại, OA **không được nhắn tự do**.

---

## Luật gửi tin của OA — đọc trước khi cài

| | |
|---|---|
| Trong **48 giờ** kể từ tương tác cuối của khách | tin Tư vấn **miễn phí** |
| Ngoài 48 giờ, còn trong **7 ngày** | vẫn gửi được nhưng **Zalo tính phí** |
| Quá **7 ngày** | OpenAPI **không gửi được** (lỗi `-230`/`-232`) |
| Khung **22h–6h** | Zalo chặn gửi (lỗi `-234`) |

"Tương tác" gồm: nhắn tin cho OA, quan tâm OA, gọi thoại tới OA, bình luận bài viết, bấm menu/CTA/widget.

Vì vậy plugin có **sổ theo dõi cửa sổ** (`consultation_window.json`) và **mặc định CHẶN mọi tin ngoài khung 48h** — không ai muốn phát hiện mình đốt tiền lúc nhận hoá đơn. Chấp nhận trả phí thì bật:

```bash
ZALO_OA_ALLOW_PAID_WINDOW=true
```

Hệ quả cho các tính năng chủ động (nhắc lịch, follow-up, cron): khách im quá 7 ngày là **không** với tới được nữa, kể cả chịu trả tiền. Muốn nhắn ngoài luồng đó phải dùng ZNS Template Message (đăng ký + duyệt + trả phí) — plugin này **chưa** làm.

---

## Trả lời khách gửi hỏng → báo người trực

Zalo đôi khi từ chối câu trả lời (vd `-200 Send message failed`) — plugin gửi lại
không trích dẫn, gateway gửi lại bản text thuần, vẫn hỏng thì khách bị bỏ lửng.
Plugin báo ngay một người trực để trả lời tay trong OA Manager:

```
Cảnh báo ⚠️ OA <tên OA>: KHÔNG gửi được trả lời cho khách <tên> (mã ..<6 số cuối uid>) lúc HH:MM dd/mm.
Lỗi Zalo: -200 Send message failed
Khách nhắn: «<tin cuối của khách, tối đa 200 ký tự>»
Bot định trả lời: «<tối đa 300 ký tự>»
Vào OA Manager trả lời tay cho khách.
```

- Báo cho mọi tin tới **khách** (không phải chủ OA) hỏng hẳn: lỗi Zalo, chặn
  ngoài cửa sổ 48h, ảnh/tệp gateway gửi kèm câu trả lời. Không báo cho câu bảo
  trì, lời chào, tin bị bộ lọc bỏ có chủ đích, hay tool `oa_send_*` (agent nhận
  lỗi và tự trả lời khách).
- Chờ 20 giây rồi mới báo: bản gửi lại của gateway lọt thì huỷ. Mỗi khách tối
  đa một cảnh báo / 10 phút. Giờ theo giờ Việt Nam.
- Kênh báo — `ZALO_OA_ALERT_TO`: danh sách cách nhau dấu phẩy, thử lần lượt,
  kênh đầu tiên báo được là xong (các kênh sau chỉ là đường lùi). Mỗi mục là:

  | Mục | Gửi tới |
  |---|---|
  | `zalo-personal` | home channel của `zalo-personal` (cấu hình gateway, rồi `ZALO_PERSONAL_HOME_CHANNEL`) |
  | `zalo-personal:<chat_id>` | chat/nhóm đó trên `zalo-personal` |
  | `oa:owner` | `ZALO_OA_OWNER_UID` qua chính OA (chủ OA phải còn trong cửa sổ 48h) |
  | `email:<addr>[;<addr2>…]` | email qua SMTP (xem dưới), nhiều người nhận cách nhau `;` |

  Bỏ trống = `zalo-personal,oa:owner`. `off` = tắt, chỉ ghi log. Mục không
  hiểu bị bỏ qua (có log); không còn mục nào hợp lệ thì dùng mặc định. Kênh
  không với tới (chưa cài, thiếu cấu hình, gửi lỗi, bộ lọc bên `zalo-personal`
  bỏ tin) thì thử mục sau; hết mục thì chỉ log. Ví dụ:
  `ZALO_OA_ALERT_TO=email:truc@example.com,oa:owner`.
- Kênh email: SMTP cổng 587 + STARTTLS (kiểm chứng chỉ), thư text thuần UTF-8,
  tiêu đề `[Cảnh báo] OA <tên>: không gửi được trả lời cho khách <tên|mã ..xxxxxx>`,
  thân = câu cảnh báo ở trên; mỗi lần gửi tối đa ~30 giây.

  | Biến | Ý nghĩa |
  |---|---|
  | `ZALO_OA_ALERT_SMTP_HOST` | máy chủ SMTP (bắt buộc) |
  | `ZALO_OA_ALERT_SMTP_PORT` | mặc định `587` |
  | `ZALO_OA_ALERT_SMTP_USER` | tài khoản đăng nhập SMTP (bắt buộc) |
  | `ZALO_OA_ALERT_SMTP_PASSWORD_FILE` | đường dẫn file chứa mật khẩu (chmod 600), đọc lúc gửi, bỏ dấu xuống dòng cuối |
  | `ZALO_OA_ALERT_SMTP_PASSWORD` | mật khẩu trực tiếp — chỉ dùng khi KHÔNG đặt `…_PASSWORD_FILE` |
  | `ZALO_OA_ALERT_SMTP_FROM` | người gửi, vd `Tên OA <no-reply@example.com>` (bắt buộc) |

  Thiếu host/user/mật khẩu/from thì bỏ kênh email (một dòng log) và thử mục
  sau. Log lỗi SMTP chỉ có lớp lỗi + mã/thông điệp SMTP, không bao giờ có mật
  khẩu hay nội dung thư.
- Log mỗi lần hỏng (không chứa chữ của khách), để dò nguyên nhân sau:
  `[zalo-oa] gửi hỏng chat=..123456 code=-200 msg=Send message failed quote_thu=True kenh_bao=zalo-personal`
  (`quote_thu=True` = đã thử trích dẫn rồi gửi lại không trích dẫn).

---

## Câu hệ thống của Hermes không bao giờ tới khách

Tin báo bận ("↪ Redirected current run…", "⚡ Interrupting current task…"), báo lỗi lượt ("Your request was not
processed…"), trả lời lệnh… là câu tiếng Anh của Hermes, không phải câu trả lời của bot. `hermes_notices.py` dựng
bộ mẫu từ CHÍNH bản Hermes đang chạy — mọi câu trong `locales/en.yaml` (+ ngôn ngữ đang bật) thuộc các nhóm có thể
ra chat, và mọi hằng chuỗi của `agent/turn_failure_copy.py` — nên nâng cấp Hermes không cần sửa regex. Trong
`send()` (chat không phải chủ OA): phần khớp mẫu bị xoá; còn câu trả lời tiếng Việt thì gửi phần đó, không còn gì
thì bỏ tin, riêng tin báo "chưa xử lý" thay bằng câu tiếng Việt mời nhắn lại (`notices.recovery` trong persona).
Câu dưới 12 chữ cái Latin không vào bộ mẫu để không bắt nhầm câu thật. Test `tests/test_hermes_notices.py`
quét toàn bộ catalog của bản Hermes cài trên máy (chạy trên VPS/testenv).

## Ảnh khách gửi → đưa lên landing

Khách gửi ảnh trong chat OA rồi bảo "cho ảnh này lên web": agent gọi
`oa_upload_recent_image_to_landing(slug, count=1..5)`. Plugin đọc ảnh từ sổ ảnh
gần nhất của chính chat đó, thu nhỏ, rồi đẩy thẳng sang MCP
(`landing_upload_image`) — base64 KHÔNG bao giờ đi qua model. Trả về
`image_ref` (`asset://…`, trang mẫu TinoPage) hoặc `image_url` (trang tự thiết kế).

Thay ảnh một mục trên trang mẫu TinoPage: agent gọi `landing_map(slug)` chọn mục rồi
truyền `vi_tri={page, index, path?}` (count=1) — MCP kiểm ô `format:image` rồi tự gắn
ảnh và đăng lại. Mục có nhiều ô ảnh thì kết quả trả `o_anh` để hỏi khách ảnh nào.

Cần `TINO_LANDING_BRIDGE_URL` + `TINO_LANDING_BRIDGE_KEY`. Thiếu thì tool báo
lỗi cấu hình để agent biết đường báo kỹ thuật.

Vì sao không dùng tool của plugin Zalo cá nhân: tên nó bắt đầu bằng `zalo_` nên
hook `pre_tool_call` bên đó chặn mọi phiên không phải `zalo-personal` — xem
`oa_tools.py`. Bí đường, agent từng lấy đường dẫn cục bộ
(`/opt/data/zalo-oa/media/….jpg` — Hermes gợi ý cho `vision_analyze`) nhét
thẳng vào `landing_update`, và trang xuất bản ra `<img src="/opt/data/…">`,
404 với mọi người xem. Mô tả tool nói rõ điều cấm này.

---

## Không có gì (so với plugin Zalo cá nhân)

Kết bạn / quét nhóm / nhắn người lạ · nhóm chat thường (OA chỉ có nhóm GMF) · "đang soạn tin" · thả cảm xúc · phễu marketing. Đây là giới hạn của nền tảng OA, không phải thiếu sót của plugin.

---

## Yêu cầu

- **Hermes Agent** đang chạy (plugin nền tảng — `kind: platform`).
- **App trên [developers.zalo.me](https://developers.zalo.me)** đã liên kết Official Account.
- **Domain HTTPS công khai** trỏ về máy chạy Hermes (Zalo gọi webhook vào — tunnel tạm không dùng cho production được).
- Python 3.9+ và (khuyến nghị) **Pillow** — thiếu Pillow thì ảnh > 1MB không nén được và Zalo sẽ từ chối.

---

## Cài đặt

1. **Chép plugin** vào thư mục plugins của Hermes, ví dụ `/opt/data/plugins/zalo-oa/`.

2. **Khai báo env** (xem `.env.example`). Chú ý **hai bí mật khác nhau**:
   - `ZALO_OA_APP_SECRET` — App Secret, dùng **ký OAuth**;
   - `ZALO_OA_SECRET_KEY` — OA Secret Key, dùng **xác thực chữ ký webhook**.

   Hoán đổi hai cái này là triệu chứng "OAuth ok nhưng webhook luôn 401" (hoặc ngược lại).

3. **Reverse proxy** cho cổng webhook (mặc định `127.0.0.1:3939`):

   ```nginx
   location /webhooks/zalo-oa { proxy_pass http://127.0.0.1:3939; }
   location /oauth/           { proxy_pass http://127.0.0.1:3939; }
   ```

   Plugin **không tự làm TLS** — chỉ nghe HTTP trên loopback, TLS do proxy lo.

4. **Khai báo webhook** trên developers.zalo.me: `https://<domain>/webhooks/zalo-oa`, bật các sự kiện `user_send_*`, `follow`, `unfollow`.

5. **Cấp quyền OAuth**: mở `https://<domain>/oauth/start` bằng trình duyệt, đăng nhập tài khoản quản trị OA, xác nhận. Token được lưu vào `<session_dir>/oa_tokens.json` và tự làm mới.

6. Kiểm tra: `curl https://<domain>/health` → `{"status":"ok","oa_id":"..."}`.

---

## Lệnh của chủ OA

Đặt `ZALO_OA_OWNER_UID` = `user_id` của bạn khi nhắn vào chính OA (xem log `[zalo-oa] webhook` hoặc `/bot status`). Sau đó nhắn cho OA:

```
/bot status              — trạng thái kết nối, hạn token, webhook, cờ tin mất phí
/bot window <user_id>    — cửa sổ 48h/7 ngày của một khách cụ thể
/bot baotri <câu>        — BẬT bảo trì, khách nhắn tới nhận câu này (1 lần / 15 phút)
/bot baotri off          — TẮT bảo trì
```

Câu bảo trì mặc định không gắn tên riêng; muốn đổi giọng theo persona thì tạo `<session_dir>/oa_persona.json`:

```json
{ "notices": { "maintenance": "Dạ shop đang bảo trì, tí nữa em rep liền ạ" } }
```

---

## Sổ tay lỗi

| Mã | Nghĩa | Làm gì |
|---|---|---|
| `-32` | rate limit | tự thử lại (3 lần, backoff) |
| `-100` | `attachment_id` hết hạn | tự upload lại ở lần thử sau |
| `-213` | khách chưa quan tâm OA | không gửi được, chờ khách tương tác |
| `-230` / `-232` | quá 7 ngày không tương tác | chỉ còn đường ZNS |
| `-234` | khung giờ đêm 22h–6h | đợi sáng |
| `-244` | khách chặn loại tin này | tôn trọng, đừng gửi tiếp |

Webhook luôn 401 → sai `ZALO_OA_SECRET_KEY`, hoặc có tầng nào đó (proxy/WAF) **sửa body** trước khi tới plugin: chữ ký ký trên **raw body**, đổi một khoảng trắng là hỏng.

Mất quyền sau một lần refresh lỗi → refresh token **dùng một lần**; xem `<session_dir>/oa_tokens.prev.json` rồi mở lại `/oauth/start`.

---

## Cấu trúc

```
adapter.py       — adapter Hermes: vòng đời, tin đến/đi, lệnh owner
oa_client.py     — OAuth + Open API (gửi tin, upload ảnh/file, profile)
oa_webhook.py    — HTTP server, xác thực chữ ký, bóc sự kiện
oa_window.py     — sổ cửa sổ tư vấn 48h/7 ngày
oa_media.py      — nén ảnh dưới trần ~1MB, tải media inbound có chặn dung lượng
oa_tools.py      — tool cho agent: gửi file/ảnh ra, đưa ảnh khách gửi lên landing
oa_send_alert.py — báo người trực khi trả lời khách gửi hỏng hẳn
oa_landing_bridge.py — cầu ảnh → landing (đọc file an toàn, thu nhỏ, upload)
outbound_scrub.py — chặn rò rỉ vận hành/tên model ra khách, markdown → plain
hermes_notices.py — chặn MỌI câu hệ thống của Hermes (sinh mẫu từ catalog + câu báo lỗi của bản Hermes đang chạy)
message_filtering.py, image_resize.py  — dùng chung với plugin Zalo cá nhân
```

Test: `python3 -m unittest discover -s tests -t .` (không cần mạng, không cần Zalo).

---

## Ghi công

Danh sách endpoint, công thức chữ ký webhook và bảng mã lỗi được đối chiếu với [`diendh/zca-bridge`](https://github.com/diendh/zca-bridge) (Apache-2.0), thư mục `src/zalo-oa` — tài liệu chính thức của Zalo không liệt kê đủ phần mã lỗi.

Quy tắc gửi tin lấy từ [tài liệu vận hành Zalo OA](https://oa.zalo.me/home/documents/guides/tong-quan-cac-loai-tin-nhan-tren-zalo-official-account-_3651713298729094511) (bản hiệu lực 01/01/2026).

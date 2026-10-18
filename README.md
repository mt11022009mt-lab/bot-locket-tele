# 📸 Locket Camera Telegram Bot

Bot Telegram cho phép bạn đăng **ảnh & video** trực tiếp từ máy tính hoặc điện thoại lên **Locket Camera** chỉ bằng 1 thao tác gửi tin nhắn qua Telegram, sử dụng thư viện SDK `locketlam`.

---

## ✨ Tính năng chính

- 🚀 **Gửi ảnh/video là đăng ngay:** Chỉ cần kéo thả hoặc gửi ảnh/video vào chat Telegram, kèm caption tùy thích.
- 🔥 **Tự động nhận diện Emoji biểu cảm:** Nếu caption bắt đầu bằng icon (ví dụ: `🔥 Đi chơi nè`), bot tự động gán icon đó thành huy hiệu trên Locket!
- 🔐 **Bảo mật nhiều lớp:**
  - Tự động xóa tin nhắn chứa mật khẩu khi bạn dùng lệnh `/login`.
  - Hỗ trợ biến `ALLOWED_USER_IDS` để ngăn chặn người lạ dùng ké bot hoặc quậy tài khoản.
- 🔄 **Giữ phiên thông minh:** Tự lưu session vào `locket_session.json`, tự động làm mới JWT token ngầm của Firebase, không lo bị văng đăng nhập.
- 👥 **Quản lý tiện lợi:** Lệnh `/me` xem info tài khoản, `/friends` xem danh sách bạn bè Locket.

---

## 🛠️ Hướng dẫn cài đặt & Chạy Bot

### Bước 1: Tạo Bot Telegram & Lấy Token
1. Mở ứng dụng Telegram, tìm bot **[@BotFather](https://t.me/BotFather)**.
2. Gõ `/newbot`, sau đó đặt tên và username cho bot theo hướng dẫn của BotFather.
3. BotFather sẽ trả về một chuỗi **HTTP API Token** (dạng `123456789:ABCdefGHI...`). Hãy sao chép lại token này.

*(Tùy chọn bảo mật)*: Tìm bot **[@userinfobot](https://t.me/userinfobot)** trên Telegram, nhấn `/start` để lấy **Id** dạng số của bạn (ví dụ `123456789`).

---

### Bước 2: Cài đặt thư viện

Mở terminal trong thư mục này và chạy:

```bash
pip install -r requirements.txt
```

---

### Bước 3: Cấu hình file `.env`

Tạo một file có tên `.env` (hoặc copy từ `.env.example`) với nội dung:

```env
# Token lấy từ @BotFather
TELEGRAM_BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrSTUvwxYZ

# (Khuyến nghị) Điền ID Telegram của bạn để chỉ một mình bạn có quyền ra lệnh cho bot
ALLOWED_USER_IDS=123456789

# (Tùy chọn) Điền tài khoản Locket nếu muốn bot tự đăng nhập ngay khi bật
LOCKET_EMAIL=
LOCKET_PASSWORD=
```

---

### Bước 4: Khởi động Bot

Chạy lệnh:

```bash
python bot.py
```

Khi thấy thông báo:
```text
✅ Bot đã sẵn sàng nhận tin nhắn! Đang chạy chế độ Polling...
```
Nghĩa là bot đã hoạt động thành công!

---

## 📱 Cách sử dụng trong Telegram

1. Nhắn `/start` cho bot vừa tạo.
2. Nếu chưa điền email/pass trong `.env`, dùng lệnh:
   ```text
   /login email_locket@gmail.com mat_khau
   ```
   *(Tin nhắn này sẽ tự động biến mất ngay lập tức để giữ an toàn cho mật khẩu của bạn)*.
3. **Đăng ảnh:** Gửi một tấm ảnh vào bot, gõ caption (ví dụ: `Cà phê sáng ☕`).
4. **Đăng video:** Gửi video ngắn (< 20MB) vào bot.
5. **Kiểm tra thông tin:** Nhắn `/me` hoặc `/friends` để xem danh sách bạn bè.

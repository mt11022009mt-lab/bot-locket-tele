# Antigravity Remote Telegram Bot

Bot Telegram 24/7 trên **Render** kết hợp **Windows Local Worker** để:
1. **Giám sát & Vận hành Live Services (24/7 trên Render):**
   - `/status` — Kiểm tra trạng thái live của Bot Zalo (`zalo-link-guard-netf.onrender.com/health`), ShopByBrays Web (`shopbybrays.vercel.app`), Supabase (`shopmmo`), và trạng thái Online/Offline của máy Windows.
   - `/wake` — Gửi request đánh thức toàn bộ services.
2. **Giao việc từ xa cho Antigravity trên máy Windows:**
   - Nhắn tin bất kỳ hoặc `/do <yêu cầu>` — Đẩy việc vào hàng đợi; Windows Worker nhận việc và chạy `codex exec` trực tiếp trong repo mục tiêu rồi gửi kết quả + `git status` về Telegram.
   - `/zalo <yêu cầu>`, `/web <yêu cầu>`, `/tele <yêu cầu>`, `/mess <yêu cầu>` — Giao việc thẳng vào từng dự án.
   - `/cmd <lệnh>` — Chạy lệnh PowerShell trực tiếp trên máy Windows.
   - `/projects`, `/use <tên>` — Đổi dự án mặc định.
   - `/tasks`, `/cancel <id>` — Xem và hủy task.

## Cấu hình trên Render
- `BOT_TOKEN` (hoặc `TELEGRAM_BOT_TOKEN`): Token từ `@BotFather`.
- `ALLOWED_USER_IDS`: Telegram User ID của bạn (nhắn `/myid` cho bot để lấy). **Bắt buộc** phải có để bảo mật.
- *(Tùy chọn)* `BRIDGE_SECRET`: Nếu bỏ trống, hệ thống tự dẫn xuất secret chung từ Bot Token.

## Chạy Worker trên máy Windows
Mở [run_worker.bat](run_worker.bat) (hoặc chạy `python worker.py`) trên máy Windows để kết nối với Render và nhận việc tự động.

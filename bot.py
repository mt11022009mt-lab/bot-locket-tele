import asyncio
import json
import logging
import os
import sys
import time
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from bridge_server import start_bridge_server
from config import (
    BASE_DIR,
    PORT,
    RENDER_URL,
    get_allowed_user_ids,
    get_bot_token,
    get_bridge_secret,
)
from status_checker import check_all_services
from task_store import TaskStore

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

LOG_FILE = BASE_DIR / "bot.log"
log_handlers: list[logging.Handler] = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
if sys.stdout is not None:
    log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    format="%(asctime)s - [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
    handlers=log_handlers,
)
logger = logging.getLogger("AntigravityBot")

TELEGRAM_BOT_TOKEN = get_bot_token()
ALLOWED_USER_IDS = get_allowed_user_ids()
BRIDGE_SECRET = get_bridge_secret()

STORE = TaskStore(state_file=BASE_DIR / "tasks_state.json")

_main_loop: Optional[asyncio.AbstractEventLoop] = None
_bot_app: Optional[Application] = None
_agy_sessions_cache: dict[int, list[dict]] = {}
_files_cache: dict[int, list[dict]] = {}
_pending_input_mode: dict[int, str] = {}  # chat_id -> "agy" | "shell" | "getfile"

LEGACY_BUTTON_TEXTS = {
    "❌ Hủy thao tác",
    "🔑 Đăng nhập Locket",
    "👤 Thông tin tài khoản",
    "👥 Danh sách bạn bè",
    "📸 Hướng dẫn đăng bài",
    "🚪 Đăng xuất",
    "🔄 Đánh thức Services",
    "❓ Hướng dẫn",
    "⚙️ Tiến trình AI",
}


def is_authorized(user_id: int) -> bool:
    """Bảo mật: bắt buộc phải có ALLOWED_USER_IDS mới cho điều khiển."""
    if not ALLOWED_USER_IDS:
        return False
    return user_id in ALLOWED_USER_IDS


def split_message(text: str, max_len: int = 3800) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def get_main_keyboard() -> ReplyKeyboardMarkup:
    keyboard = [
        ["🤖 Antigravity", "📊 Trạng thái Live"],
        ["📚 Bài tập Onluyen", "📊 Quota Antigravity"],
        ["📥 Lấy File về Tele", "📸 Chụp màn hình"],
        ["💻 Hệ thống"],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def build_system_menu_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Đánh thức Zalo & Web", callback_data="sys:wake"),
                InlineKeyboardButton("📦 Git Status", callback_data="sys:git_status"),
            ],
            [
                InlineKeyboardButton("🔔 Đồng bộ Anti (Bật/Tắt)", callback_data="sys:agy_sync"),
                InlineKeyboardButton("⌨️ Chạy lệnh Shell", callback_data="sys:shell_ask"),
            ],
            [
                InlineKeyboardButton("🟢 Hủy tắt máy", callback_data="sys:abort_shutdown"),
                InlineKeyboardButton("🔴 Tắt máy tính...", callback_data="sys:shutdown_ask"),
            ],
        ]
    )


def build_files_menu_markup(files: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for idx, f in enumerate(files[:8]):
        label = f"📄 {f.get('name', 'file')[:28]} ({f.get('time', '')})"
        buttons.append([InlineKeyboardButton(label, callback_data=f"file:get:{idx}")])
    buttons.append([InlineKeyboardButton("⌨️ Nhập đường dẫn file khác", callback_data="file:ask")])
    return InlineKeyboardMarkup(buttons)


def build_agy_view_markup(short_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📌 Theo dõi phiên này", callback_data=f"agy:follow:{short_id}"
                )
            ],
            [
                InlineKeyboardButton("⬅️ Quay lại 5 phiên", callback_data="agy:list"),
                InlineKeyboardButton("➕ Tạo phiên chat New", callback_data="agy:new"),
            ],
        ]
    )


def build_agy_menu_markup(sessions: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for s in sessions[:5]:
        label = f"💬 {s.get('title', 'Phiên chat')[:30]} ({s.get('updated_at', '')})"
        buttons.append(
            [InlineKeyboardButton(label, callback_data=f"agy:view:{s['short_id']}")]
        )
    buttons.append(
        [
            InlineKeyboardButton("➕ Phiên New", callback_data="agy:new"),
            InlineKeyboardButton("✍️ Nhắn vào Anti", callback_data="agy:prompt"),
        ]
    )
    buttons.append(
        [InlineKeyboardButton("📸 Chụp Anti", callback_data="agy:screen")]
    )
    return InlineKeyboardMarkup(buttons)


async def deny_unauthorized(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else "?"
    if not ALLOWED_USER_IDS:
        msg = (
            f"🔒 Bot chưa cấu hình ALLOWED_USER_IDS.\n"
            f"ID của bạn là: {uid}\n"
            f"Hãy thêm ALLOWED_USER_IDS={uid} vào biến môi trường Render và file .env rồi thử lại."
        )
    else:
        msg = f"⛔ Bạn không có quyền điều khiển bot này. (ID: {uid})"
    if update.message:
        await update.message.reply_text(msg)


def format_progress_text(task: dict) -> str:
    tid = task["id"]
    elapsed = ""
    if task.get("started_at"):
        elapsed = f" ({round(time.time() - task['started_at'])}s)"
    lines = task.get("progress_lines") or []
    header = (
        f"⚙️ Task #{tid} đang chạy{elapsed}...\n"
        f"Yêu cầu: {task['prompt'][:160]}\n"
    )
    if not lines:
        return header + "\n📌 Đang xử lý...\n• Đang khởi động..."
    recent = "\n".join(f"• {ln}" for ln in lines[-10:])
    return f"{header}\n📌 Đang xử lý:\n{recent}"


async def update_progress_message(task: dict) -> None:
    if not _bot_app:
        return
    msg_id = task.get("progress_msg_id")
    if not msg_id:
        return
    text = format_progress_text(task)
    try:
        await _bot_app.bot.edit_message_text(
            chat_id=task["chat_id"],
            message_id=msg_id,
            text=text[:4000],
        )
    except BadRequest as exc:
        if "Message is not modified" not in str(exc):
            logger.debug("Không sửa được progress msg %s: %s", msg_id, exc)
    except Exception as exc:
        logger.debug("Lỗi update progress msg %s: %s", msg_id, exc)


async def send_task_result(task: dict) -> None:
    if not _bot_app:
        return
    chat_id = task["chat_id"]
    tid = task["id"]
    status = task["status"]
    kind = task["kind"]
    duration = ""
    if task.get("started_at") and task.get("finished_at"):
        secs = round(task["finished_at"] - task["started_at"], 1)
        duration = f" ({secs}s)"

    icon = "✅" if status == "done" else ("🚫" if status == "cancelled" else "❌")
    if kind == "agy_list" and status == "done":
        try:
            sessions = json.loads(task.get("output") or "[]")
        except Exception:
            sessions = []
        _agy_sessions_cache[chat_id] = sessions
        text = (
            "🤖 ANTIGRAVITY — 5 PHIÊN CHAT GẦN NHẤT\n"
            "Bấm vào từng phiên để xem nội dung & 📌 Theo dõi phiên đó:"
            if sessions
            else "🤖 Chưa tìm thấy lịch sử phiên chat Antigravity nào."
        )
        markup = build_agy_menu_markup(sessions)
        msg_id = task.get("progress_msg_id")
        try:
            if msg_id:
                await _bot_app.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=text,
                    reply_markup=markup,
                )
            else:
                await _bot_app.bot.send_message(
                    chat_id=chat_id, text=text, reply_markup=markup
                )
        except Exception as exc:
            logger.error("Lỗi gửi menu Antigravity: %s", exc)
        return

    if kind == "list_files" and status == "done":
        try:
            files = json.loads(task.get("output") or "[]")
        except Exception:
            files = []
        _files_cache[chat_id] = files
        text = (
            "📥 CHỌN FILE MUỐN TẢI VỀ TELEGRAM\n(8 file mới sửa/tạo gần nhất trong workspace):"
            if files
            else "📥 Chưa tìm thấy file nào trong workspace."
        )
        markup = build_files_menu_markup(files)
        msg_id = task.get("progress_msg_id")
        try:
            if msg_id:
                await _bot_app.bot.edit_message_text(
                    chat_id=chat_id, message_id=msg_id, text=text, reply_markup=markup
                )
            else:
                await _bot_app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except Exception as exc:
            logger.error("Lỗi gửi menu file: %s", exc)
        return

    header = f"{icon} Task #{tid} [{kind}] -> {status.upper()}{duration}\n"
    header += f"Yêu cầu: {task['prompt'][:160]}\n"
    header += "-" * 32 + "\n"

    body = task.get("output") or task.get("error") or "(Không có output)"
    full_text = header + body

    for chunk in split_message(full_text):
        try:
            await _bot_app.bot.send_message(chat_id=chat_id, text=chunk)
        except Exception as exc:
            logger.error("Không gửi được kết quả task %s về Telegram: %s", tid, exc)


def on_task_progress_from_thread(task: dict) -> None:
    if _main_loop and _bot_app:
        asyncio.run_coroutine_threadsafe(update_progress_message(task), _main_loop)


def on_task_finished_from_thread(task: dict) -> None:
    if _main_loop and _bot_app:
        asyncio.run_coroutine_threadsafe(send_task_result(task), _main_loop)


# -------------------------------------------------------------
# COMMAND HANDLERS
# -------------------------------------------------------------


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else "?"
    await update.message.reply_text(f"🆔 Telegram User ID của bạn: {uid}")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    worker = STORE.get_worker_status()
    w_state = "🟢 Online" if worker["online"] else "🔴 Offline"

    text = (
        "🤖 ANTIGRAVITY REMOTE CONTROL\n\n"
        f"• Máy Windows Worker: {w_state}\n\n"
        "Cách dùng nhanh:\n"
        "• Nhắn thẳng yêu cầu bất kỳ → bắn thẳng vào cửa sổ Antigravity IDE đang mở.\n"
        "• Nút 🤖 Antigravity → xem 5 phiên chat gần nhất, 📌 theo dõi phiên để nhận câu trả lời về Telegram.\n"
        "• /status → check live Bot Zalo (TK2), Web BR-34 & máy Windows.\n"
        "• /cmd <lệnh> → chạy lệnh PowerShell trên máy Windows.\n"
        "• /shutdown → tắt máy tính từ xa (có xác nhận)."
    )
    await update.message.reply_text(text, reply_markup=get_main_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    text = (
        "📖 HƯỚNG DẪN SỬ DỤNG\n\n"
        "1. Giám sát dịch vụ (24/7 trên Render):\n"
        "• /status — Check live Bot Zalo (Render TK2), Web BR-34 & Worker\n"
        "• /wake — Gọi đánh thức Bot Zalo & Web BR-34\n\n"
        "2. Làm việc với Antigravity IDE (máy Windows):\n"
        "• Nhắn tin bất kỳ hoặc gửi ảnh/file (kèm caption) — bắn THẲNG vào cửa sổ Antigravity đang mở\n"
        "• Nút 🤖 Antigravity (hoặc /anti) — Xem 5 phiên chat gần nhất\n"
        "• Trong từng phiên: bấm 📌 Theo dõi phiên này → CHỈ câu trả lời của phiên đó được đẩy về Telegram\n"
        "• ➕ Phiên New — Tạo phiên mới và tự động theo dõi phiên đó\n"
        "• /agysync [on|off] — Bật/tắt tự đẩy câu trả lời Antigravity về Telegram\n"
        "• /getfile <đường_dẫn> — Tải file từ máy Windows về Telegram\n"
        "• /screen — Chụp ảnh màn hình máy Windows gửi về Telegram\n"
        "• /cmd <lệnh> — Chạy lệnh PowerShell trực tiếp (vd: /cmd git status)\n\n"
        "3. Điều khiển máy & Hàng đợi:\n"
        "• /tasks — Xem 10 task gần nhất\n"
        "• /cancel <id> — Hủy task đang chờ/chạy\n"
        "• /shutdown — Tắt máy tính Windows từ xa (có xác nhận)\n"
        "• /abortshutdown — Hủy lệnh tắt máy nếu bấm nhầm\n"
        "• /myid — Xem Telegram User ID"
    )
    await update.message.reply_text(text, reply_markup=get_main_keyboard())


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    wait_msg = await update.message.reply_text("⏳ Đang kiểm tra trạng thái...")
    results = await check_all_services()
    worker = STORE.get_worker_status()

    lines = ["📊 TRẠNG THÁI HỆ THỐNG LIVE\n"]
    for item in results:
        icon = "🟢" if item["ok"] else "🔴"
        lines.append(f"{icon} {item['label']}\n   └ {item['detail']} ({item['latency_ms']}ms)")

    lines.append("")
    if worker["online"]:
        cur = f" | Đang chạy #{worker['current_task_id']}" if worker["current_task_id"] else " | Rảnh"
        lines.append(
            f"🟢 💻 Windows Worker ({worker['hostname']})\n"
            f"   └ Ping cách đây {worker['seconds_ago']}s{cur}"
        )
    else:
        last = f"lần cuối {worker['seconds_ago']}s trước" if worker["seconds_ago"] is not None else "chưa kết nối"
        lines.append(
            f"🔴 💻 Windows Worker\n"
            f"   └ Offline ({last}) — Chạy run_worker.bat trên máy để nhận việc"
        )

    lines.append(
        f"\n📦 Hàng đợi: {worker['pending_count']} chờ | {worker['running_count']} đang chạy"
    )
    await wait_msg.edit_text("\n".join(lines))


async def wake_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    wait_msg = await update.message.reply_text("🔔 Đang gửi tín hiệu đánh thức...")
    results = await check_all_services(timeout=25.0)
    lines = ["🔔 KẾT QUẢ ĐÁNH THỨC SERVICES\n"]
    for item in results:
        icon = "🟢" if item["ok"] else "🔴"
        lines.append(f"{icon} {item['label']}: {item['detail']} ({item['latency_ms']}ms)")
    await wait_msg.edit_text("\n".join(lines))


async def files_menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    worker = STORE.get_worker_status()
    if not worker["online"]:
        await update.message.reply_text(
            "🔴 Máy Windows Worker đang Offline — chưa quét được file từ máy.",
            reply_markup=get_main_keyboard(),
        )
        return
    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind="list_files",
        project="scratch",
        prompt="Liệt kê 8 file mới nhất trong workspace",
    )
    sent = await update.message.reply_text("⏳ Đang quét các file mới nhất trên máy Windows...")
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def system_menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    worker = STORE.get_worker_status()
    w_state = "🟢 Online" if worker["online"] else "🔴 Offline"
    await update.message.reply_text(
        f"💻 BẢNG ĐIỀU KHIỂN HỆ THỐNG\n• Windows Worker: {w_state}\n\nChọn thao tác nhanh bên dưới:",
        reply_markup=build_system_menu_markup(),
    )


async def legacy_button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    _pending_input_mode.pop(update.effective_chat.id, None)
    await update.message.reply_text(
        "🔄 Nút này đã được bỏ — đã cập nhật menu nút bấm mới cho sếp!",
        reply_markup=get_main_keyboard(),
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_authorized(query.from_user.id):
        await query.answer("Không có quyền!", show_alert=True)
        return

    data = query.data or ""
    if data == "sys:wake":
        await query.answer("Đang đánh thức...")
        results = await check_all_services(timeout=25.0)
        lines = ["🔔 KẾT QUẢ ĐÁNH THỨC SERVICES\n"]
        for item in results:
            icon = "🟢" if item["ok"] else "🔴"
            lines.append(f"{icon} {item['label']}: {item['detail']} ({item['latency_ms']}ms)")
        await query.edit_message_text("\n".join(lines), reply_markup=build_system_menu_markup())
    elif data == "sys:git_status":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="shell",
            project="scratch",
            prompt="Get-ChildItem -Directory | ForEach-Object { if (Test-Path (Join-Path $_.FullName '.git')) { Write-Output ('=== ' + $_.Name + ' ==='); git -C $_.FullName status -s } }",
        )
        await query.answer("Đang check Git Status...")
        await query.edit_message_text(f"📦 Đã gửi lệnh kiểm tra Git Status (Task #{task['id']})...")
    elif data == "sys:help":
        await query.answer()
        await query.edit_message_text(
            "📖 HƯỚNG DẪN NHANH\n"
            "• 🤖 Antigravity: xem 5 phiên chat gần nhất, 📌 theo dõi phiên, nhắn thẳng vào Anti.\n"
            "• 📊 Trạng thái Live: check Bot Zalo TK2, Web BR-34 & máy Windows.\n"
            "• 📸 Chụp màn hình: xem màn hình máy Windows ngay lập tức.\n"
            "• Nhắn chữ bất kỳ / gửi ảnh-file: bắn thẳng vào cửa sổ Antigravity.\n"
            "• /cmd <lệnh>: chạy PowerShell trên máy.",
            reply_markup=build_system_menu_markup(),
        )
    elif data == "sys:abort_shutdown":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="shell",
            project="scratch",
            prompt="shutdown /a",
        )
        await query.answer("Đã gửi lệnh hủy tắt máy!")
        await query.edit_message_text(f"🟢 Đã gửi lệnh hủy tắt máy (`shutdown /a`, Task #{task['id']}).")
    elif data == "sys:agy_sync":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="agy_sync",
            project="scratch",
            prompt="toggle",
        )
        await query.answer("Đang đổi trạng thái đồng bộ...")
        await query.edit_message_text(f"🔔 Đã gửi lệnh Bật/Tắt đồng bộ câu trả lời Antigravity -> Telegram (Task #{task['id']})...")
    elif data == "sys:shutdown_ask":
        worker = STORE.get_worker_status()
        w_note = "🟢 Worker đang Online" if worker["online"] else "🔴 Worker đang Offline"
        buttons = [
            [InlineKeyboardButton("❌ Không, giữ máy bật", callback_data="sys:shutdown_cancel")],
            [InlineKeyboardButton("⚠️ ĐÚNG, TẮT MÁY (15s)", callback_data="sys:shutdown_confirm")],
        ]
        await query.answer()
        await query.edit_message_text(
            f"⚠️ XÁC NHẬN TẮT MÁY WINDOWS?\n({w_note})\n\nBấm nút đỏ bên dưới mới thực sự tắt máy:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    elif data == "sys:shutdown_confirm":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="shell",
            project="scratch",
            prompt="shutdown /s /t 15",
        )
        worker = STORE.get_worker_status()
        note = (
            "⏳ Worker đang Online — máy sẽ tắt sau 15 giây khi nhận lệnh!"
            if worker["online"]
            else "📥 Worker đang Offline — lệnh đã xếp hàng."
        )
        await query.answer("Đã gửi lệnh tắt máy!")
        await query.edit_message_text(
            f"🔴 Đã xác nhận TẮT MÁY TÍNH (Task #{task['id']})\n"
            f"{note}\n"
            f"Nếu bấm nhầm trong lúc đếm ngược, gõ ngay /abortshutdown"
        )
    elif data == "sys:shutdown_cancel":
        await query.answer("Đã hủy")
        await query.edit_message_text("❌ Đã hủy thao tác tắt máy.")
    elif data.startswith("agy:view:"):
        short_id = data.split(":", 2)[2]
        chat_id = query.message.chat_id
        sessions = _agy_sessions_cache.get(chat_id, [])
        found = next((s for s in sessions if s.get("short_id") == short_id), None)
        if not found:
            await query.answer("Không tìm thấy phiên (hãy tải lại danh sách)", show_alert=True)
            return
        await query.answer()
        msgs = found.get("messages") or []
        lines = [
            f"💬 Phiên: {found.get('title', '')}",
            f"ID: {found.get('id', short_id)} | Cập nhật: {found.get('updated_at', '')}",
            "-" * 30,
        ]
        if not msgs:
            lines.append("(Chưa có tin nhắn hiển thị)")
        else:
            for m in msgs:
                prefix = "👤 Bạn" if m.get("role") == "user" else "🤖 Anti"
                lines.append(f"{prefix}: {m.get('text', '')}")
        markup = build_agy_view_markup(short_id)
        await query.edit_message_text("\n".join(lines)[:4000], reply_markup=markup)
    elif data.startswith("agy:follow:"):
        short_id = data.split(":", 2)[2]
        chat_id = query.message.chat_id
        sessions = _agy_sessions_cache.get(chat_id, [])
        found = next((s for s in sessions if s.get("short_id") == short_id), None)
        if not found:
            await query.answer("Không tìm thấy phiên (hãy tải lại danh sách)", show_alert=True)
            return
        full_id = str(found.get("id") or short_id)
        task = STORE.enqueue(
            chat_id=chat_id,
            user_id=query.from_user.id,
            kind="agy_follow",
            project="scratch",
            prompt=full_id,
        )
        await query.answer("Đã ghim theo dõi phiên này!")
        await query.edit_message_text(
            f"📌 Đã gửi lệnh THEO DÕI phiên `{short_id}` (Task #{task['id']}).\n"
            f"Chỉ câu trả lời của phiên này được đẩy về Telegram — các phiên khác không gây loạn."
        )
    elif data == "agy:list":
        chat_id = query.message.chat_id
        sessions = _agy_sessions_cache.get(chat_id, [])
        await query.answer()
        if sessions:
            await query.edit_message_text(
                "🤖 ANTIGRAVITY — 5 PHIÊN CHAT GẦN NHẤT\n"
                "Bấm vào từng phiên để xem nội dung & 📌 Theo dõi phiên đó:",
                reply_markup=build_agy_menu_markup(sessions),
            )
        else:
            task = STORE.enqueue(
                chat_id=chat_id,
                user_id=query.from_user.id,
                kind="agy_list",
                project="scratch",
                prompt="Lấy 5 lịch sử chat Antigravity gần nhất",
            )
            STORE.set_progress_msg_id(task["id"], query.message.message_id)
            await query.edit_message_text("⏳ Đang tải 5 phiên chat Antigravity gần nhất...")
    elif data == "agy:new":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="agy_new",
            project="scratch",
            prompt="Tạo phiên chat mới trên Antigravity",
        )
        await query.answer("Đã gửi lệnh tạo phiên chat New!")
        await query.edit_message_text(
            f"➕ Đã gửi lệnh tạo phiên chat mới (Task #{task['id']}).\n"
            f"Worker sẽ mở phiên mới trên Antigravity và TỰ ĐỘNG theo dõi phiên này — "
            f"câu trả lời đầu tiên sẽ được đẩy về đây!"
        )
    elif data == "sys:shell_ask":
        _pending_input_mode[query.message.chat_id] = "shell"
        await query.answer("Gõ lệnh PowerShell!")
        await query.edit_message_text(
            "⌨️ Sếp hãy gõ lệnh PowerShell muốn chạy trên máy Windows:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "file:ask":
        _pending_input_mode[query.message.chat_id] = "getfile"
        await query.answer("Gõ tên/đường dẫn file!")
        await query.edit_message_text(
            "📄 Sếp hãy gõ đường dẫn hoặc tên file muốn tải về Telegram:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data.startswith("file:get:"):
        idx_str = data.split(":", 2)[2]
        files = _files_cache.get(query.message.chat_id, [])
        if not idx_str.isdigit() or int(idx_str) >= len(files):
            await query.answer("Danh sách cũ, hãy bấm lại Lấy File về Tele", show_alert=True)
            return
        chosen = files[int(idx_str)]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="getfile",
            project="scratch",
            prompt=chosen["path"],
        )
        await query.answer(f"Đang gửi {chosen['name']}...")
        await query.edit_message_text(f"📤 Đang tải file `{chosen['rel']}` gửi về Telegram (Task #{task['id']})...")
    elif data == "task:cancel_menu":
        active = [t for t in STORE.list_recent(10) if t["status"] in ("pending", "running")]
        if not active:
            await query.answer("Không có task nào đang chờ/chạy.")
            await query.edit_message_text("ℹ️ Hiện không còn task nào đang chờ hoặc chạy.")
            return
        btns = [
            [
                InlineKeyboardButton(
                    f"🛑 Hủy #{t['id']} [{t['status']}]: {t['prompt'][:25]}",
                    callback_data=f"task:cancel:{t['id']}",
                )
            ]
            for t in active
        ]
        await query.answer()
        await query.edit_message_text(
            "Chọn task muốn hủy:",
            reply_markup=InlineKeyboardMarkup(btns),
        )
    elif data.startswith("task:cancel:"):
        tid = data.split(":", 2)[2]
        task = STORE.cancel(tid)
        await query.answer("Đã xử lý hủy!")
        if task:
            await query.edit_message_text(f"🚫 Task #{tid} -> trạng thái: {task['status']}")
        else:
            await query.edit_message_text(f"⚠️ Không tìm thấy task #{tid}")
    elif data == "input:cancel":
        _pending_input_mode.pop(query.message.chat_id, None)
        await query.answer("Đã hủy")
        await query.edit_message_text("❌ Đã hủy chế độ nhập.")
    elif data == "agy:prompt":
        _pending_input_mode[query.message.chat_id] = "agy"
        await query.answer("Gõ nội dung gửi vào Anti!")
        await query.edit_message_text(
            "✍️ Sếp hãy gõ tin nhắn tiếp theo để gửi THẲNG vào cửa sổ Antigravity đang mở:",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "agy:screen":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="screen",
            project="scratch",
            prompt="Chụp màn hình Antigravity",
        )
        await query.answer("Đang chụp màn hình...")
        await query.edit_message_text(f"📸 Đang chụp màn hình gửi về Telegram (Task #{task['id']})...")
    elif data == "onluyen:check":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="onluyen_check",
            project="scratch",
            prompt="Kiểm tra bài tập cần làm trên Onluyen",
        )
        await query.answer("Đang check Onluyen...")
        await query.edit_message_text(f"🔍 Đang mở Chrome quét bài tập cần làm trên Onluyen (Task #{task['id']})...")
    elif data == "onluyen:solve":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="onluyen_solve",
            project="scratch",
            prompt="Mở bài tập Onluyen và chạy Tự Động Điền Siêu Tốc",
        )
        await query.answer("Đang chạy giải bài!")
        await query.edit_message_text(f"⚡ Đang mở bài chưa làm trên Onluyen và kích hoạt Onluyen AI (Task #{task['id']})...")


async def enqueue_and_reply(
    update: Update,
    *,
    kind: str,
    prompt: str,
    attachments: Optional[list[dict[str, str]]] = None,
) -> None:
    prompt = prompt.strip()
    if not prompt:
        await update.message.reply_text("⚠️ Bạn chưa nhập nội dung yêu cầu.")
        return

    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind=kind,
        project="scratch",
        prompt=prompt,
        attachments=attachments,
    )
    worker = STORE.get_worker_status()
    if worker["online"]:
        note = "⏳ Máy Windows đang Online — sẽ bắn vào Antigravity và cập nhật tại đây!"
    else:
        note = "📥 Máy Windows đang Offline — đã xếp hàng, bật máy lên là tự làm ngay!"

    attach_note = f"\n📎 Đính kèm: {len(attachments)} file" if attachments else ""
    sent = await update.message.reply_text(
        f"📝 Đã tạo Task #{task['id']} [{kind}]{attach_note}\n"
        f"Yêu cầu: {prompt[:200]}\n"
        f"{note}"
    )
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def open_agy_menu(update: Update) -> None:
    worker = STORE.get_worker_status()
    if not worker["online"]:
        await update.message.reply_text(
            "🔴 Máy Windows Worker đang Offline — chưa lấy được lịch sử chat từ máy."
        )
        return
    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind="agy_list",
        project="scratch",
        prompt="Lấy 5 lịch sử chat Antigravity gần nhất",
    )
    sent = await update.message.reply_text("⏳ Đang tải 5 phiên chat Antigravity gần nhất...")
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def agy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    prompt = " ".join(context.args) if context.args else ""
    if not prompt.strip():
        return await open_agy_menu(update)
    await enqueue_and_reply(update, kind="agy_send", prompt=prompt)


async def anti_menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    await open_agy_menu(update)


async def screen_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    await enqueue_and_reply(update, kind="screen", prompt="Chụp màn hình máy Windows")


async def quota_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    await enqueue_and_reply(update, kind="agy_quota", prompt="Mở bảng Quota Antigravity")


async def onluyen_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    buttons = [
        [InlineKeyboardButton("🔍 Check bài cần làm", callback_data="onluyen:check")],
        [InlineKeyboardButton("⚡ Tự động giải bài (Tool AI)", callback_data="onluyen:solve")],
    ]
    await update.message.reply_text(
        "📚 ONLUYEN AUTO — Chọn thao tác:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def agysync_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = context.args[0].lower().strip() if context.args else "toggle"
    if arg not in ("on", "off", "toggle"):
        await update.message.reply_text("Cách dùng: /agysync [on|off]")
        return
    await enqueue_and_reply(update, kind="agy_sync", prompt=arg)


async def getfile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    path_str = " ".join(context.args).strip() if context.args else ""
    if not path_str:
        await update.message.reply_text("Cách dùng: /getfile <đường_dẫn_file_trên_máy>\nVí dụ: /getfile zalo-link-guard/bot.log")
        return
    await enqueue_and_reply(update, kind="getfile", prompt=path_str)


async def cmd_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    cmd_text = " ".join(context.args) if context.args else ""
    await enqueue_and_reply(update, kind="shell", prompt=cmd_text)


async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    tasks = STORE.list_recent(10)
    if not tasks:
        await update.message.reply_text("📭 Chưa có task nào.")
        return

    icons = {
        "pending": "🕒",
        "running": "⚙️",
        "done": "✅",
        "failed": "❌",
        "cancelled": "🚫",
    }
    lines = ["📋 10 TASK GẦN NHẤT\n"]
    for t in tasks:
        ic = icons.get(t["status"], "•")
        lines.append(
            f"{ic} #{t['id']} [{t['kind']}] {t['status']} — {t['prompt'][:60]}"
        )
    await update.message.reply_text("\n".join(lines))


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    if not context.args:
        await update.message.reply_text("Cách dùng: /cancel <task_id>")
        return
    tid = context.args[0].lstrip("#").strip()
    task = STORE.cancel(tid)
    if not task:
        await update.message.reply_text(f"⚠️ Không tìm thấy task #{tid}")
        return
    await update.message.reply_text(f"🚫 Task #{tid} -> trạng thái: {task['status']}")


async def shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    worker = STORE.get_worker_status()
    w_note = "🟢 Worker đang Online" if worker["online"] else "🔴 Worker đang Offline"
    buttons = [
        [InlineKeyboardButton("🔴 Xác nhận TẮT MÁY (15s)", callback_data="sys:shutdown_confirm")],
        [InlineKeyboardButton("❌ Hủy", callback_data="sys:shutdown_cancel")],
    ]
    await update.message.reply_text(
        f"⚠️ BẠN CHẮC CHẮN MUỐN TẮT MÁY WINDOWS?\n({w_note})",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def abort_shutdown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    await enqueue_and_reply(
        update,
        kind="shell",
        prompt="shutdown /a",
    )


async def cancel_input_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    _pending_input_mode.pop(update.effective_chat.id, None)
    await update.message.reply_text("❌ Đã hủy chế độ nhập.", reply_markup=get_main_keyboard())


async def free_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id
    mode = _pending_input_mode.pop(chat_id, None)
    if mode == "shell":
        await enqueue_and_reply(update, kind="shell", prompt=text)
        return
    if mode == "getfile":
        await enqueue_and_reply(update, kind="getfile", prompt=text)
        return
    # Mặc định (kể cả chế độ nhập "agy"): bắn thẳng vào cửa sổ Antigravity IDE
    await enqueue_and_reply(update, kind="agy_send", prompt=text)


def extract_attachment(message) -> Optional[dict[str, str]]:
    if message.document:
        doc = message.document
        return {
            "file_id": doc.file_id,
            "file_name": doc.file_name or f"doc_{doc.file_unique_id}",
        }
    if message.photo:
        ph = message.photo[-1]
        return {
            "file_id": ph.file_id,
            "file_name": f"photo_{ph.file_unique_id}.jpg",
        }
    if message.video:
        vid = message.video
        return {
            "file_id": vid.file_id,
            "file_name": vid.file_name or f"video_{vid.file_unique_id}.mp4",
        }
    if message.audio:
        aud = message.audio
        return {
            "file_id": aud.file_id,
            "file_name": aud.file_name or f"audio_{aud.file_unique_id}.mp3",
        }
    if message.voice:
        v = message.voice
        return {
            "file_id": v.file_id,
            "file_name": f"voice_{v.file_unique_id}.ogg",
        }
    return None


async def file_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    attachment = extract_attachment(update.message)
    if not attachment:
        return

    caption = (update.message.caption or "").strip()
    if caption:
        # Ảnh/file kèm caption: tải về _tele_uploads rồi gửi đường dẫn + caption thẳng vào ô chat Antigravity
        await enqueue_and_reply(
            update,
            kind="agy_send",
            prompt=caption,
            attachments=[attachment],
        )
    else:
        await enqueue_and_reply(
            update,
            kind="download",
            prompt=f"Tải file {attachment['file_name']} về máy",
            attachments=[attachment],
        )


async def post_init_callback(app: Application) -> None:
    global _main_loop, _bot_app
    _main_loop = asyncio.get_running_loop()
    _bot_app = app
    commands = [
        BotCommand("start", "Làm mới bàn phím nút bấm điều khiển"),
    ]
    await app.bot.set_my_commands(commands)
    for uid in ALLOWED_USER_IDS:
        try:
            await app.bot.send_message(
                chat_id=uid,
                text="🔄 Bot đã cập nhật menu mới: bỏ chế độ chạy ngầm, mọi tin nhắn bắn THẲNG vào Antigravity IDE!\n"
                     "Vào 🤖 Antigravity → chọn phiên → 📌 Theo dõi phiên này để nhận câu trả lời về Telegram.",
                reply_markup=get_main_keyboard(),
            )
        except Exception as exc:
            logger.debug("Không gửi được bàn phím mới cho %s: %s", uid, exc)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception:", exc_info=context.error)


def build_application() -> Application:
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init_callback).build()

    app.add_handler(CommandHandler("myid", myid_command))
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("wake", wake_command))
    app.add_handler(CommandHandler("agy", agy_command))
    app.add_handler(CommandHandler("anti", anti_menu_command))
    app.add_handler(CommandHandler("agysync", agysync_command))
    app.add_handler(CommandHandler("getfile", getfile_command))
    app.add_handler(CommandHandler("screen", screen_command))
    app.add_handler(CommandHandler("quota", quota_command))
    app.add_handler(CommandHandler("onluyen", onluyen_command))
    app.add_handler(CommandHandler("cmd", cmd_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("shutdown", shutdown_command))
    app.add_handler(CommandHandler("abortshutdown", abort_shutdown_command))
    app.add_handler(CommandHandler("cancelinput", cancel_input_command))

    app.add_handler(CallbackQueryHandler(callback_router))

    app.add_handler(MessageHandler(filters.Regex("^🤖 Antigravity$"), anti_menu_command))
    app.add_handler(MessageHandler(filters.Regex("^📊 Trạng thái Live$"), status_command))
    app.add_handler(MessageHandler(filters.Regex("^📚 Bài tập Onluyen$"), onluyen_command))
    app.add_handler(MessageHandler(filters.Regex("^📊 Quota Antigravity$"), quota_command))
    app.add_handler(MessageHandler(filters.Regex("^📥 Lấy File về Tele$"), files_menu_command))
    app.add_handler(MessageHandler(filters.Regex("^📸 Chụp màn hình$"), screen_command))
    app.add_handler(MessageHandler(filters.Regex("^💻 Hệ thống$"), system_menu_command))

    # Chặn các nút bấm cũ (kể cả ⚙️ Tiến trình AI đã bỏ) để không bị đẩy nhầm vào AI
    app.add_handler(MessageHandler(filters.Text(LEGACY_BUTTON_TEXTS), legacy_button_handler))

    app.add_handler(
        MessageHandler(
            filters.Document.ALL | filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE,
            file_message_handler,
        )
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text_handler))
    app.add_error_handler(global_error_handler)
    return app


def on_telegram_update_from_thread(data: dict) -> None:
    if _main_loop and _bot_app:
        upd = Update.de_json(data, _bot_app.bot)
        asyncio.run_coroutine_threadsafe(_bot_app.process_update(upd), _main_loop)


async def run_webhook_mode(webhook_base: str) -> None:
    app = build_application()
    await app.initialize()
    await app.start()
    await post_init_callback(app)
    webhook_url = f"{webhook_base.rstrip('/')}/telegram-webhook"
    await app.bot.set_webhook(
        url=webhook_url,
        secret_token=BRIDGE_SECRET or None,
        drop_pending_updates=False,
    )
    logger.info("Bot Telegram đang chạy chế độ WEBHOOK tại %s", webhook_url)
    try:
        await asyncio.Event().wait()
    finally:
        await app.stop()
        await app.shutdown()


def run_bot() -> None:
    webhook_base = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not webhook_base and os.getenv("RENDER"):
        webhook_base = RENDER_URL

    if webhook_base:
        asyncio.run(run_webhook_mode(webhook_base))
        return

    app = build_application()
    logger.info("Bot Telegram đã sẵn sàng (Polling)...")
    app.run_polling(drop_pending_updates=False)


def main() -> None:
    logger.info("=" * 60)
    logger.info("🚀 KHỞI ĐỘNG ANTIGRAVITY REMOTE TELEGRAM BOT")
    logger.info("=" * 60)

    start_bridge_server(
        port=PORT,
        store=STORE,
        bridge_secret=BRIDGE_SECRET,
        on_task_finished=on_task_finished_from_thread,
        on_task_progress=on_task_progress_from_thread,
        on_telegram_update=on_telegram_update_from_thread,
        webhook_secret=BRIDGE_SECRET,
    )

    if not TELEGRAM_BOT_TOKEN:
        logger.error("Thiếu TELEGRAM_BOT_TOKEN / BOT_TOKEN trong biến môi trường!")
        sys.exit(1)

    while True:
        try:
            run_bot()
            logger.warning("run_bot() dừng, khởi động lại sau 3 giây...")
            time.sleep(3)
        except KeyboardInterrupt:
            logger.info("Bot dừng bởi người dùng.")
            break
        except Exception as exc:
            err_str = str(exc)
            if "Conflict" in err_str or "getUpdates" in err_str:
                logger.error("⚠️ 409 Conflict: Có instance khác đang chạy. Thử lại sau 10s...")
                time.sleep(10)
            else:
                logger.error("Bot lỗi (%s), thử lại sau 5s...", exc, exc_info=True)
                time.sleep(5)


if __name__ == "__main__":
    main()

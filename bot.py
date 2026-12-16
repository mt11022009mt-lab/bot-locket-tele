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
    WebAppInfo,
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
# Chặn httpx/httpcore ghi URL chứa Bot Token vào log
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("AntigravityBot")

TELEGRAM_BOT_TOKEN = get_bot_token()
ALLOWED_USER_IDS = get_allowed_user_ids()
BRIDGE_SECRET = get_bridge_secret()

STORE = TaskStore(state_file=BASE_DIR / "tasks_state.json")

_main_loop: Optional[asyncio.AbstractEventLoop] = None
_bot_app: Optional[Application] = None
_agy_sessions_cache: dict[int, list[dict]] = {}
_files_cache: dict[int, list[dict]] = {}
_windows_cache: dict[int, list[dict]] = {}
_grid_elements_cache: dict[int, list[dict]] = {}
_pending_input_mode: dict[int, str] = {}  # chat_id -> "agy" | "shell" | "getfile" | "pc_*"
_media_group_buffers: dict[str, dict] = {}  # media_group_id -> {chat_id, user_id, caption, attachments, task}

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
        ["🖥️ Điều khiển PC", "📸 Chụp màn hình"],
        ["📚 Bài tập Onluyen", "📊 Quota Antigravity"],
        ["📥 Lấy File về Tele", "💻 Hệ thống"],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def build_pc_control_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🕹️ Chạm màn hình Live", callback_data="pc:live_start"),
                InlineKeyboardButton("⏹️ Tắt Live", callback_data="pc:live_stop"),
            ],
            [
                InlineKeyboardButton("🚀 Mở App / Web", callback_data="pc:open_menu"),
                InlineKeyboardButton("🎯 Lưới & Click", callback_data="pc:grid"),
            ],
            [
                InlineKeyboardButton("🪟 Cửa sổ đang mở", callback_data="pc:windows"),
                InlineKeyboardButton("🖱️ Click tên / ô...", callback_data="pc:click_ask"),
            ],
            [
                InlineKeyboardButton("⌨️ Gõ chữ...", callback_data="pc:type_ask"),
                InlineKeyboardButton("🎹 Bấm phím...", callback_data="pc:key_ask"),
            ],
            [
                InlineKeyboardButton("⚡ Chuỗi tự động", callback_data="pc:macro_ask"),
                InlineKeyboardButton("📊 CPU / RAM / Pin", callback_data="pc:stats"),
            ],
            [
                InlineKeyboardButton("🔊 +", callback_data="pc:vol:up"),
                InlineKeyboardButton("🔉 -", callback_data="pc:vol:down"),
                InlineKeyboardButton("🔇 Mute", callback_data="pc:vol:mute"),
                InlineKeyboardButton("🔒 Khóa máy", callback_data="pc:lock"),
            ],
        ]
    )


def build_quick_apps_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🌐 Chrome", callback_data="pc:open:chrome"),
                InlineKeyboardButton("💬 Zalo", callback_data="pc:open:zalo"),
                InlineKeyboardButton("🎬 CapCut", callback_data="pc:open:capcut"),
            ],
            [
                InlineKeyboardButton("🤖 Antigravity", callback_data="pc:open:antigravity"),
                InlineKeyboardButton("📁 Explorer", callback_data="pc:open:explorer"),
                InlineKeyboardButton("📝 Notepad", callback_data="pc:open:notepad"),
            ],
            [
                InlineKeyboardButton("▶️ YouTube", callback_data="pc:open:youtube"),
                InlineKeyboardButton("⚙️ TaskMgr", callback_data="pc:open:taskmgr"),
            ],
            [
                InlineKeyboardButton("⌨️ Nhập tên App / Link khác...", callback_data="pc:open_ask"),
            ],
            [
                InlineKeyboardButton("⬅️ Quay lại Điều khiển PC", callback_data="pc:menu"),
            ],
        ]
    )


def build_windows_menu_markup(windows: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    for idx, w in enumerate(windows[:10]):
        title = str(w.get("title") or "Cửa sổ")[:32]
        buttons.append(
            [
                InlineKeyboardButton(f"🪟 {title}", callback_data=f"pc:wfocus:{idx}"),
                InlineKeyboardButton("❎", callback_data=f"pc:wclose:{idx}"),
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton("🔄 Tải lại", callback_data="pc:windows"),
            InlineKeyboardButton("⬅️ Điều khiển PC", callback_data="pc:menu"),
        ]
    )
    return InlineKeyboardMarkup(buttons)


def build_grid_elements_markup(elements: list[dict]) -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for idx, el in enumerate(elements[:10]):
        label = f"🖱️ {str(el.get('name') or 'Nút')[:20]}"
        row.append(InlineKeyboardButton(label, callback_data=f"pc:elclick:{idx}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append(
        [
            InlineKeyboardButton("🖱️ Nhập ô lưới / tên nút...", callback_data="pc:click_ask"),
            InlineKeyboardButton("🔄 Chụp lại lưới", callback_data="pc:grid"),
        ]
    )
    return InlineKeyboardMarkup(buttons)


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
    """Im lặng tuyệt đối với mọi tài khoản ngoài ALLOWED_USER_IDS để chống spam."""
    return


# -------------------------------------------------------------
# COMMAND HANDLERS
# -------------------------------------------------------------


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else None
    if ALLOWED_USER_IDS and (uid is None or not is_authorized(uid)):
        return
    await update.message.reply_text(f"🆔 Telegram User ID của bạn: {uid}")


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

    if kind == "pc_windows" and status == "done":
        try:
            wins = json.loads(task.get("output") or "[]")
        except Exception:
            wins = []
        _windows_cache[chat_id] = wins
        text = (
            "🪟 CỬA SỔ ĐANG MỞ TRÊN MÁY WINDOWS\n"
            "Bấm tên cửa sổ để chuyển sang, bấm ❎ để đóng:"
            if wins
            else "🪟 Không tìm thấy cửa sổ ứng dụng nào đang mở."
        )
        markup = build_windows_menu_markup(wins)
        msg_id = task.get("progress_msg_id")
        try:
            if msg_id:
                await _bot_app.bot.edit_message_text(
                    chat_id=chat_id, message_id=msg_id, text=text, reply_markup=markup
                )
            else:
                await _bot_app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except Exception as exc:
            logger.error("Lỗi gửi menu cửa sổ: %s", exc)
        return

    if kind == "pc_live_start" and status == "done":
        try:
            info = json.loads(task.get("output") or "{}")
            live_url = str(info.get("url") or "")
            exp_min = info.get("expires_min", 30)
        except Exception:
            live_url = ""
            exp_min = 30
        if live_url.startswith("https://"):
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🕹️ MỞ MÀN HÌNH LIVE (Trong Tele)", web_app=WebAppInfo(url=live_url))],
                    [InlineKeyboardButton("🌐 Mở bằng trình duyệt ngoài", url=live_url)],
                    [InlineKeyboardButton("⏹️ Tắt phiên Live", callback_data="pc:live_stop")],
                ]
            )
            text = (
                "🕹️ MÀN HÌNH LIVE ĐÃ SẴN SÀNG!\n\n"
                "• Bấm nút bên dưới để chạm tay trực tiếp điều khiển chuột & bàn phím máy tính.\n"
                "• Có 2 chế độ: 👆 Chạm đâu Click đó & 🖱️ Trackpad rê chuột chính xác + Zoom.\n"
                f"• Tự động tắt sau {exp_min} phút không thao tác (có khóa token riêng)."
            )
            msg_id = task.get("progress_msg_id")
            try:
                if msg_id:
                    await _bot_app.bot.edit_message_text(
                        chat_id=chat_id, message_id=msg_id, text=text, reply_markup=markup
                    )
                else:
                    await _bot_app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
            except Exception as exc:
                logger.error("Lỗi gửi nút Live Remote: %s", exc)
            return

    if kind == "pc_grid" and status == "done":
        try:
            elements = json.loads(task.get("output") or "[]")
        except Exception:
            elements = []
        _grid_elements_cache[chat_id] = elements
        text = (
            "🎯 Đã chụp lưới A1..L8! Bấm nhanh nút bên dưới để máy tự click, "
            "hoặc gõ `/click F4` / `/click <tên nút>`:"
            if elements
            else "🎯 Đã gửi ảnh lưới A1..L8! Gõ `/click F4` (ô lưới) hoặc `/click <tên nút>` để máy tự nhấp chuột:"
        )
        markup = build_grid_elements_markup(elements)
        msg_id = task.get("progress_msg_id")
        try:
            if msg_id:
                await _bot_app.bot.edit_message_text(
                    chat_id=chat_id, message_id=msg_id, text=text, reply_markup=markup
                )
            else:
                await _bot_app.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except Exception as exc:
            logger.error("Lỗi gửi menu lưới click: %s", exc)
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


async def pc_menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    worker = STORE.get_worker_status()
    w_state = "🟢 Online" if worker["online"] else "🔴 Offline"
    await update.message.reply_text(
        f"🖥️ ĐIỀU KHIỂN MÁY TÍNH WINDOWS\n"
        f"• Windows Worker: {w_state}\n\n"
        f"Mở app, tự nhấp chuột theo tên nút / lưới A1..L8, gõ chữ & chạy chuỗi tự động:",
        reply_markup=build_pc_control_markup(),
    )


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
    elif data == "pc:menu":
        await query.answer()
        worker = STORE.get_worker_status()
        w_state = "🟢 Online" if worker["online"] else "🔴 Offline"
        await query.edit_message_text(
            f"🖥️ ĐIỀU KHIỂN MÁY TÍNH WINDOWS\n• Windows Worker: {w_state}\n\nChọn thao tác bên dưới:",
            reply_markup=build_pc_control_markup(),
        )
    elif data == "pc:live_start":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_live_start",
            project="scratch",
            prompt="Khởi động màn hình Live điều khiển cảm ứng từ xa",
        )
        STORE.set_progress_msg_id(task["id"], query.message.message_id)
        await query.answer("Đang mở luồng Live...")
        await query.edit_message_text("🕹️ Đang bật Live Screen & tạo đường hầm HTTPS bảo mật (~5-10s)...")
    elif data == "pc:live_stop":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_live_stop",
            project="scratch",
            prompt="Tắt phiên điều khiển màn hình Live",
        )
        await query.answer("Đang tắt Live...")
        await query.edit_message_text(f"⏹️ Đang tắt phiên Live trên máy tính (Task #{task['id']})...")
    elif data == "pc:open_menu":
        await query.answer()
        await query.edit_message_text(
            "🚀 CHỌN APP / WEB MUỐN MỞ NHANH (hoặc nhập tên bất kỳ):",
            reply_markup=build_quick_apps_markup(),
        )
    elif data.startswith("pc:open:"):
        app_name = data.split(":", 2)[2]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_open",
            project="scratch",
            prompt=app_name,
        )
        await query.answer(f"Đang mở {app_name}...")
        await query.edit_message_text(f"🚀 Đang mở `{app_name}` trên máy Windows (Task #{task['id']})...")
    elif data == "pc:open_ask":
        _pending_input_mode[query.message.chat_id] = "pc_open"
        await query.answer("Gõ tên app hoặc link!")
        await query.edit_message_text(
            "🚀 Sếp hãy gõ tên App muốn mở (vd: `chrome`, `zalo`, `capcut`, `youtube.com`, `chrome https://google.com`):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "pc:grid":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_grid",
            project="scratch",
            prompt="Chụp màn hình kèm lưới tọa độ A1..L8",
        )
        STORE.set_progress_msg_id(task["id"], query.message.message_id)
        await query.answer("Đang chụp lưới...")
        await query.edit_message_text("🎯 Đang chụp màn hình kèm lưới A1..L8 và quét nút bấm...")
    elif data == "pc:windows":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_windows",
            project="scratch",
            prompt="Liệt kê các cửa sổ đang mở",
        )
        STORE.set_progress_msg_id(task["id"], query.message.message_id)
        await query.answer("Đang quét cửa sổ...")
        await query.edit_message_text("🪟 Đang quét các cửa sổ đang mở trên máy Windows...")
    elif data.startswith("pc:wfocus:"):
        idx_str = data.split(":", 2)[2]
        wins = _windows_cache.get(query.message.chat_id, [])
        if not idx_str.isdigit() or int(idx_str) >= len(wins):
            await query.answer("Danh sách cũ, hãy tải lại!", show_alert=True)
            return
        w = wins[int(idx_str)]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_focus",
            project="scratch",
            prompt=str(w["hwnd"]),
        )
        await query.answer(f"Chuyển sang {w['title'][:25]}...")
        await query.edit_message_text(f"🪟 Đang chuyển sang cửa sổ `{w['title']}` (Task #{task['id']})...")
    elif data.startswith("pc:wclose:"):
        idx_str = data.split(":", 2)[2]
        wins = _windows_cache.get(query.message.chat_id, [])
        if not idx_str.isdigit() or int(idx_str) >= len(wins):
            await query.answer("Danh sách cũ, hãy tải lại!", show_alert=True)
            return
        w = wins[int(idx_str)]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_close",
            project="scratch",
            prompt=str(w["hwnd"]),
        )
        await query.answer(f"Đang đóng {w['title'][:25]}...")
        await query.edit_message_text(f"❎ Đang gửi lệnh đóng cửa sổ `{w['title']}` (Task #{task['id']})...")
    elif data.startswith("pc:elclick:"):
        idx_str = data.split(":", 2)[2]
        els = _grid_elements_cache.get(query.message.chat_id, [])
        if not idx_str.isdigit() or int(idx_str) >= len(els):
            await query.answer("Danh sách cũ, hãy bấm Chụp lại lưới!", show_alert=True)
            return
        el = els[int(idx_str)]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_click",
            project="scratch",
            prompt=f"{el['x']} {el['y']}",
        )
        await query.answer(f"Đang click {el['name'][:25]}...")
        await query.edit_message_text(f"🖱️ Đang tự nhấp chuột vào `{el['name']}` ({el['x']}, {el['y']}) (Task #{task['id']})...")
    elif data == "pc:click_ask":
        _pending_input_mode[query.message.chat_id] = "pc_click"
        await query.answer("Nhập vị trí cần click!")
        await query.edit_message_text(
            "🖱️ Sếp hãy gõ tên nút (vd: `Play`, `Gửi`, `Đăng nhập`) HOẶC ô lưới (vd: `F4`) HOẶC tọa độ (vd: `960 540`):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "pc:type_ask":
        _pending_input_mode[query.message.chat_id] = "pc_type"
        await query.answer("Gõ văn bản cần nhập!")
        await query.edit_message_text(
            "⌨️ Sếp hãy gõ chữ muốn máy tự nhập vào ô đang chọn (thêm `--enter` ở cuối nếu muốn tự nhấn Enter):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "pc:key_ask":
        _pending_input_mode[query.message.chat_id] = "pc_key"
        await query.answer("Gõ phím cần bấm!")
        await query.edit_message_text(
            "🎹 Sếp hãy gõ phím hoặc tổ hợp phím (vd: `enter`, `esc`, `space`, `ctrl+c`, `alt+f4`, `win+d`, `f5`):",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "pc:macro_ask":
        _pending_input_mode[query.message.chat_id] = "pc_macro"
        await query.answer("Gõ chuỗi lệnh tự động!")
        await query.edit_message_text(
            "⚡ Gõ chuỗi thao tác phân tách bằng `->`:\n"
            "Ví dụ:\n`open chrome -> wait 2 -> click Địa chỉ -> type youtube.com --enter`",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("❌ Hủy nhập", callback_data="input:cancel")]]
            ),
        )
    elif data == "pc:stats":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_stats",
            project="scratch",
            prompt="Xem CPU / RAM / Pin máy Windows",
        )
        await query.answer("Đang đọc thông số...")
        await query.edit_message_text(f"📊 Đang lấy thông số CPU/RAM/Pin (Task #{task['id']})...")
    elif data == "pc:lock":
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_lock",
            project="scratch",
            prompt="Khóa màn hình Windows",
        )
        await query.answer("Đang khóa máy...")
        await query.edit_message_text(f"🔒 Đã gửi lệnh khóa màn hình (Task #{task['id']}).")
    elif data.startswith("pc:vol:"):
        act = data.split(":", 2)[2]
        task = STORE.enqueue(
            chat_id=query.message.chat_id,
            user_id=query.from_user.id,
            kind="pc_vol",
            project="scratch",
            prompt=act,
        )
        await query.answer(f"Âm lượng: {act}")
        await query.edit_message_text(f"🔊 Đã gửi lệnh âm lượng `{act}` (Task #{task['id']}).", reply_markup=build_pc_control_markup())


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
    await enqueue_and_reply(update, kind="onluyen_check", prompt="Kiểm tra bài tập cần làm trên Onluyen")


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


async def live_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    worker = STORE.get_worker_status()
    if not worker["online"]:
        await update.message.reply_text("🔴 Máy Windows Worker đang Offline — chưa bật được Live.")
        return
    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind="pc_live_start",
        project="scratch",
        prompt="Khởi động màn hình Live điều khiển cảm ứng từ xa",
    )
    sent = await update.message.reply_text("🕹️ Đang bật Live Screen & tạo đường hầm HTTPS bảo mật (~5-10s)...")
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def stoplive_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    await enqueue_and_reply(update, kind="pc_live_stop", prompt="Tắt phiên điều khiển màn hình Live")


async def open_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text(
            "🚀 CHỌN APP / WEB MUỐN MỞ (hoặc gõ `/open <tên app>`):",
            reply_markup=build_quick_apps_markup(),
        )
        return
    await enqueue_and_reply(update, kind="pc_open", prompt=arg)


async def click_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text("Cách dùng: `/click <tên nút | ô lưới F4 | x y>`")
        return
    await enqueue_and_reply(update, kind="pc_click", prompt=arg)


async def dblclick_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text("Cách dùng: `/dblclick <tên nút | ô lưới F4 | x y>`")
        return
    await enqueue_and_reply(update, kind="pc_dblclick", prompt=arg)


async def rclick_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text("Cách dùng: `/rclick <tên nút | ô lưới F4 | x y>`")
        return
    await enqueue_and_reply(update, kind="pc_rclick", prompt=arg)


async def grid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind="pc_grid",
        project="scratch",
        prompt="Chụp màn hình kèm lưới tọa độ A1..L8",
    )
    sent = await update.message.reply_text("🎯 Đang chụp màn hình kèm lưới A1..L8 và quét nút bấm...")
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def type_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text("Cách dùng: `/type <văn bản> [--enter]`")
        return
    await enqueue_and_reply(update, kind="pc_type", prompt=arg)


async def key_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text("Cách dùng: `/key <enter | esc | ctrl+c | alt+f4 | win+d>`")
        return
    await enqueue_and_reply(update, kind="pc_key", prompt=arg)


async def scroll_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else "down 5"
    await enqueue_and_reply(update, kind="pc_scroll", prompt=arg)


async def auto_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    arg = " ".join(context.args).strip() if context.args else ""
    if not arg:
        await update.message.reply_text(
            "Cách dùng: `/auto open chrome -> wait 2 -> click Địa chỉ -> type youtube.com --enter`"
        )
        return
    await enqueue_and_reply(update, kind="pc_macro", prompt=arg)


async def windows_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind="pc_windows",
        project="scratch",
        prompt="Liệt kê các cửa sổ đang mở",
    )
    sent = await update.message.reply_text("🪟 Đang quét các cửa sổ đang mở trên máy Windows...")
    STORE.set_progress_msg_id(task["id"], sent.message_id)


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
    if mode in ("pc_open", "pc_click", "pc_type", "pc_key", "pc_macro"):
        await enqueue_and_reply(update, kind=mode, prompt=text)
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


async def _flush_media_group(group_id: str) -> None:
    await asyncio.sleep(1.5)
    buf = _media_group_buffers.pop(group_id, None)
    if not buf or not _bot_app:
        return
    chat_id = buf["chat_id"]
    user_id = buf["user_id"]
    caption = buf["caption"]
    attachments = buf["attachments"]
    if caption:
        kind = "agy_send"
        prompt = caption
    else:
        kind = "download"
        prompt = f"Tải album {len(attachments)} file về máy"

    task = STORE.enqueue(
        chat_id=chat_id,
        user_id=user_id,
        kind=kind,
        project="scratch",
        prompt=prompt,
        attachments=attachments,
    )
    worker = STORE.get_worker_status()
    note = (
        "⏳ Máy Windows đang Online — sẽ xử lý ngay!"
        if worker["online"]
        else "📥 Máy Windows đang Offline — đã xếp hàng!"
    )
    sent = await _bot_app.bot.send_message(
        chat_id=chat_id,
        text=(
            f"📝 Đã gom album {len(attachments)} file vào Task #{task['id']} [{kind}]\n"
            f"Yêu cầu: {prompt[:200]}\n{note}"
        ),
    )
    STORE.set_progress_msg_id(task["id"], sent.message_id)


async def file_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    attachment = extract_attachment(update.message)
    if not attachment:
        return

    caption = (update.message.caption or "").strip()
    mg_id = update.message.media_group_id
    if mg_id:
        buf = _media_group_buffers.get(mg_id)
        if buf is None:
            buf = {
                "chat_id": update.effective_chat.id,
                "user_id": update.effective_user.id,
                "caption": caption,
                "attachments": [attachment],
                "task": None,
            }
            _media_group_buffers[mg_id] = buf
            buf["task"] = asyncio.create_task(_flush_media_group(mg_id))
        else:
            buf["attachments"].append(attachment)
            if caption and not buf["caption"]:
                buf["caption"] = caption
        return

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
    app.add_handler(CommandHandler("pc", pc_menu_command))
    app.add_handler(CommandHandler("live", live_command))
    app.add_handler(CommandHandler("stoplive", stoplive_command))
    app.add_handler(CommandHandler("open", open_command))
    app.add_handler(CommandHandler("click", click_command))
    app.add_handler(CommandHandler("dblclick", dblclick_command))
    app.add_handler(CommandHandler("rclick", rclick_command))
    app.add_handler(CommandHandler("grid", grid_command))
    app.add_handler(CommandHandler("type", type_command))
    app.add_handler(CommandHandler("key", key_command))
    app.add_handler(CommandHandler("scroll", scroll_command))
    app.add_handler(CommandHandler("auto", auto_command))
    app.add_handler(CommandHandler("windows", windows_command))
    app.add_handler(CommandHandler("cmd", cmd_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("shutdown", shutdown_command))
    app.add_handler(CommandHandler("abortshutdown", abort_shutdown_command))
    app.add_handler(CommandHandler("cancelinput", cancel_input_command))

    app.add_handler(CallbackQueryHandler(callback_router))

    app.add_handler(MessageHandler(filters.Regex("^🤖 Antigravity$"), anti_menu_command))
    app.add_handler(MessageHandler(filters.Regex("^📊 Trạng thái Live$"), status_command))
    app.add_handler(MessageHandler(filters.Regex("^🖥️ Điều khiển PC$"), pc_menu_command))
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

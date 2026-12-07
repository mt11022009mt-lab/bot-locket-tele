import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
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
    PROJECTS,
    get_allowed_user_ids,
    get_bot_token,
    get_bridge_secret,
)
from status_checker import check_all_services
from task_store import TaskStore

# Cấu hình UTF-8 cho console Windows nếu có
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

# Lưu project mặc định theo chat_id
_selected_project: dict[int, str] = {}
_main_loop: Optional[asyncio.AbstractEventLoop] = None
_bot_app: Optional[Application] = None


def get_project_for_chat(chat_id: int) -> str:
    return _selected_project.get(chat_id, "scratch")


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
        ["📊 Trạng thái Live", "🔄 Đánh thức Services"],
        ["📁 Chọn Dự án", "📋 Danh sách Task"],
        ["❓ Hướng dẫn"],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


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


async def send_task_result(task: dict) -> None:
    if not _bot_app:
        return
    chat_id = task["chat_id"]
    tid = task["id"]
    status = task["status"]
    proj = task["project"]
    kind = task["kind"]
    duration = ""
    if task.get("started_at") and task.get("finished_at"):
        secs = round(task["finished_at"] - task["started_at"], 1)
        duration = f" ({secs}s)"

    icon = "✅" if status == "done" else ("🚫" if status == "cancelled" else "❌")
    header = f"{icon} Task #{tid} [{kind} | {proj}] -> {status.upper()}{duration}\n"
    header += f"Yêu cầu: {task['prompt'][:160]}\n"
    header += "-" * 32 + "\n"

    body = task.get("output") or task.get("error") or "(Không có output)"
    full_text = header + body

    for chunk in split_message(full_text):
        try:
            await _bot_app.bot.send_message(chat_id=chat_id, text=chunk)
        except Exception as exc:
            logger.error("Không gửi được kết quả task %s về Telegram: %s", tid, exc)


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

    proj = get_project_for_chat(update.effective_chat.id)
    worker = STORE.get_worker_status()
    w_state = "🟢 Online" if worker["online"] else "🔴 Offline"

    text = (
        "🤖 ANTIGRAVITY REMOTE CONTROL\n\n"
        f"• Máy Windows Worker: {w_state}\n"
        f"• Dự án đang chọn: {proj} ({PROJECTS[proj]['name']})\n\n"
        "Cách dùng nhanh:\n"
        "• Nhắn thẳng yêu cầu bất kỳ → giao cho Antigravity xử lý code.\n"
        "• /status → check live Bot Zalo, Web, Supabase & máy Windows.\n"
        "• /cmd <lệnh> → chạy lệnh shell trên máy Windows.\n"
        "• /projects → chuyển dự án mục tiêu.\n"
        "• /tasks → xem hàng đợi & lịch sử task."
    )
    await update.message.reply_text(text, reply_markup=get_main_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    text = (
        "📖 HƯỚNG DẪN SỬ DỤNG\n\n"
        "1. Giám sát dịch vụ (chạy 24/7 trên Render):\n"
        "• /status — Check live Bot Zalo, ShopByBrays, Supabase & Worker\n"
        "• /wake — Gọi đánh thức toàn bộ services\n\n"
        "2. Giao việc cho Antigravity (cần Windows Worker bật):\n"
        "• Nhắn tin bất kỳ hoặc /do <yêu cầu> — Giao việc AI sửa code/test/git\n"
        "• /zalo <yêu cầu> — Giao thẳng vào dự án Bot Zalo\n"
        "• /web <yêu cầu> — Giao thẳng vào dự án Web 3D/SMM\n"
        "• /tele <yêu cầu> — Giao thẳng vào dự án Bot Telegram\n"
        "• /mess <yêu cầu> — Giao thẳng vào dự án Bot Messenger\n"
        "• /cmd <lệnh> — Chạy lệnh PowerShell trực tiếp (vd: /cmd git status)\n\n"
        "3. Quản lý hàng đợi & Điều khiển máy:\n"
        "• /projects — Chọn dự án mặc định\n"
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

    wait_msg = await update.message.reply_text("⏳ Đang kiểm tra trạng thái các hệ thống...")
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

    wait_msg = await update.message.reply_text("🔔 Đang gửi tín hiệu đánh thức các services...")
    results = await check_all_services(timeout=25.0)
    lines = ["🔔 KẾT QUẢ ĐÁNH THỨC SERVICES\n"]
    for item in results:
        icon = "🟢" if item["ok"] else "🔴"
        lines.append(f"{icon} {item['label']}: {item['detail']} ({item['latency_ms']}ms)")
    await wait_msg.edit_text("\n".join(lines))


async def projects_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    current = get_project_for_chat(update.effective_chat.id)
    buttons = []
    for key, info in PROJECTS.items():
        mark = "✅ " if key == current else ""
        buttons.append([InlineKeyboardButton(f"{mark}{key}: {info['name']}", callback_data=f"proj:{key}")])

    await update.message.reply_text(
        f"📁 Chọn dự án mặc định (hiện tại: {current}):",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def project_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_authorized(query.from_user.id):
        await query.answer("Không có quyền!", show_alert=True)
        return

    data = query.data or ""
    if data.startswith("proj:"):
        key = data.split(":", 1)[1]
        if key in PROJECTS:
            _selected_project[query.message.chat_id] = key
            await query.answer(f"Đã chọn: {key}")
            await query.edit_message_text(
                f"✅ Đã chuyển dự án mặc định sang: {key} ({PROJECTS[key]['name']})\n"
                f"Đường dẫn: {PROJECTS[key]['path']}"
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


async def use_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    if not context.args:
        return await projects_command(update, context)
    key = context.args[0].lower().strip()
    if key not in PROJECTS:
        valid = ", ".join(PROJECTS.keys())
        await update.message.reply_text(f"⚠️ Không có dự án '{key}'. Chọn một trong: {valid}")
        return
    _selected_project[update.effective_chat.id] = key
    await update.message.reply_text(f"✅ Dự án mặc định: {key} ({PROJECTS[key]['name']})")


async def enqueue_and_reply(
    update: Update,
    *,
    kind: str,
    project: str,
    prompt: str,
) -> None:
    prompt = prompt.strip()
    if not prompt:
        await update.message.reply_text("⚠️ Bạn chưa nhập nội dung yêu cầu.")
        return

    task = STORE.enqueue(
        chat_id=update.effective_chat.id,
        user_id=update.effective_user.id,
        kind=kind,
        project=project,
        prompt=prompt,
    )
    worker = STORE.get_worker_status()
    if worker["online"]:
        note = "⏳ Máy Windows đang Online — sẽ nhận và xử lý trong vài giây!"
    else:
        note = "📥 Máy Windows đang Offline — đã xếp hàng, bật máy lên là tự làm ngay!"

    await update.message.reply_text(
        f"📝 Đã tạo Task #{task['id']}\n"
        f"• Loại: {kind} | Dự án: {project}\n"
        f"• Nội dung: {prompt[:200]}\n"
        f"{note}"
    )


async def do_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    prompt = " ".join(context.args) if context.args else ""
    project = get_project_for_chat(update.effective_chat.id)
    await enqueue_and_reply(update, kind="agent", project=project, prompt=prompt)


def make_project_shortcut(project_key: str):
    async def _handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized(update.effective_user.id):
            return await deny_unauthorized(update)
        prompt = " ".join(context.args) if context.args else ""
        await enqueue_and_reply(update, kind="agent", project=project_key, prompt=prompt)

    return _handler


async def cmd_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)
    cmd_text = " ".join(context.args) if context.args else ""
    project = get_project_for_chat(update.effective_chat.id)
    await enqueue_and_reply(update, kind="shell", project=project, prompt=cmd_text)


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
            f"{ic} #{t['id']} [{t['kind']}|{t['project']}] {t['status']} — {t['prompt'][:60]}"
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
        project="scratch",
        prompt="shutdown /a",
    )


async def free_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_authorized(update.effective_user.id):
        return await deny_unauthorized(update)

    text = (update.message.text or "").strip()
    project = get_project_for_chat(update.effective_chat.id)
    await enqueue_and_reply(update, kind="agent", project=project, prompt=text)


async def post_init_callback(app: Application) -> None:
    global _main_loop, _bot_app
    _main_loop = asyncio.get_running_loop()
    _bot_app = app
    commands = [
        BotCommand("status", "Check live Zalo, Web, Supabase & Worker"),
        BotCommand("do", "Giao việc cho Antigravity AI"),
        BotCommand("cmd", "Chạy lệnh PowerShell trên máy Windows"),
        BotCommand("projects", "Chọn dự án mặc định"),
        BotCommand("tasks", "Xem danh sách task"),
        BotCommand("wake", "Đánh thức các service"),
        BotCommand("cancel", "Hủy task theo ID"),
        BotCommand("shutdown", "Tắt máy tính Windows từ xa"),
        BotCommand("abortshutdown", "Hủy lệnh tắt máy"),
        BotCommand("help", "Hướng dẫn sử dụng"),
        BotCommand("myid", "Xem Telegram User ID"),
    ]
    await app.bot.set_my_commands(commands)


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception:", exc_info=context.error)


def run_bot() -> None:
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init_callback).build()

    app.add_handler(CommandHandler("myid", myid_command))
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status_command))
    app.add_handler(CommandHandler("wake", wake_command))
    app.add_handler(CommandHandler("projects", projects_command))
    app.add_handler(CommandHandler("use", use_command))
    app.add_handler(CommandHandler("do", do_command))
    app.add_handler(CommandHandler("cmd", cmd_command))
    app.add_handler(CommandHandler("tasks", tasks_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("shutdown", shutdown_command))
    app.add_handler(CommandHandler("abortshutdown", abort_shutdown_command))

    for proj_key in ("zalo", "web", "tele", "mess", "scratch"):
        app.add_handler(CommandHandler(proj_key, make_project_shortcut(proj_key)))

    app.add_handler(CallbackQueryHandler(project_callback))

    app.add_handler(MessageHandler(filters.Regex("^📊 Trạng thái Live$"), status_command))
    app.add_handler(MessageHandler(filters.Regex("^🔄 Đánh thức Services$"), wake_command))
    app.add_handler(MessageHandler(filters.Regex("^📁 Chọn Dự án$"), projects_command))
    app.add_handler(MessageHandler(filters.Regex("^📋 Danh sách Task$"), tasks_command))
    app.add_handler(MessageHandler(filters.Regex("^❓ Hướng dẫn$"), help_command))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, free_text_handler))
    app.add_error_handler(global_error_handler)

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

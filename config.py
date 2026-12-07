import hashlib
import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def get_bot_token() -> str:
    return (
        os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        or os.getenv("BOT_TOKEN", "").strip()
    )


def get_allowed_user_ids() -> set[int]:
    raw = os.getenv("ALLOWED_USER_IDS", "").strip()
    if not raw:
        return set()
    return {int(x.strip()) for x in raw.split(",") if x.strip().isdigit()}


def get_bridge_secret() -> str:
    explicit = os.getenv("BRIDGE_SECRET", "").strip()
    if explicit:
        return explicit
    token = get_bot_token()
    if not token:
        return ""
    return hashlib.sha256(f"agy-bridge:{token}".encode("utf-8")).hexdigest()[:32]


RENDER_URL = os.getenv("RENDER_URL", "https://botlocket-bggr.onrender.com").rstrip("/")
PORT = int(os.getenv("PORT", "8080"))
WORKER_POLL_INTERVAL = float(os.getenv("WORKER_POLL_INTERVAL", "3.0"))
WORKER_OFFLINE_THRESHOLD = float(os.getenv("WORKER_OFFLINE_THRESHOLD", "20.0"))
AGENT_TIMEOUT_SECONDS = int(os.getenv("AGENT_TIMEOUT_SECONDS", "600"))
SHELL_TIMEOUT_SECONDS = int(os.getenv("SHELL_TIMEOUT_SECONDS", "120"))

# Mapping alias -> đường dẫn dự án trên máy Windows
DEFAULT_SCRATCH_ROOT = os.getenv(
    "SCRATCH_ROOT",
    r"C:\Users\Administrator\.gemini\antigravity\scratch",
)

PROJECTS: dict[str, dict[str, str]] = {
    "scratch": {
        "name": "Workspace Tổng (scratch)",
        "path": DEFAULT_SCRATCH_ROOT,
    },
    "zalo": {
        "name": "Bot Zalo (zalo-link-guard)",
        "path": rf"{DEFAULT_SCRATCH_ROOT}\zalo-link-guard",
    },
    "tele": {
        "name": "Bot Telegram (bot-locket-tele)",
        "path": rf"{DEFAULT_SCRATCH_ROOT}\locket_telegram_bot",
    },
    "web": {
        "name": "Web 3D / SMM (br34_3d_web)",
        "path": rf"{DEFAULT_SCRATCH_ROOT}\br34_3d_web",
    },
    "mess": {
        "name": "Bot Messenger (messenger-group-bot)",
        "path": rf"{DEFAULT_SCRATCH_ROOT}\messenger-group-bot",
    },
}

# Các dịch vụ live cần theo dõi 24/7 trên Render
LIVE_SERVICES: list[dict[str, str]] = [
    {
        "key": "zalo",
        "label": "🛡️ Bot Zalo (Render TK2)",
        "url": "https://zalo-link-guard-netf.onrender.com/health",
        "type": "zalo_health",
    },
    {
        "key": "web",
        "label": "🌐 ShopByBrays Web (Vercel)",
        "url": "https://shopbybrays.vercel.app",
        "type": "http",
    },
    {
        "key": "supabase",
        "label": "🗄️ Supabase (shopmmo)",
        "url": "https://fvkwcmztfxmdvyjlqcve.supabase.co/rest/v1/",
        "type": "supabase",
    },
]

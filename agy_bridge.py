import json
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

import httpx

from config import DEFAULT_SCRATCH_ROOT, get_allowed_user_ids, get_bot_token

ANTIGRAVITY_BRAIN_DIR = Path(
    r"C:\Users\Administrator\.gemini\antigravity\brain"
)
SYNC_STATE_FILE = Path(__file__).resolve().parent / "agy_sync_state.json"


def _clean_user_text(raw: str) -> str:
    text = raw.replace("<USER_REQUEST>", "").replace("</USER_REQUEST>", "").strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " ".join(lines)


def list_recent_conversations(limit: int = 5) -> list[dict[str, Any]]:
    """Đọc tối đa `limit` phiên chat chính gần nhất từ Antigravity brain logs."""
    if not ANTIGRAVITY_BRAIN_DIR.exists():
        return []

    log_files = sorted(
        ANTIGRAVITY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    results: list[dict[str, Any]] = []
    for log_path in log_files:
        conv_id = log_path.parent.parent.parent.name
        messages: list[dict[str, str]] = []
        first_user_msg = ""

        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue

                    mtype = obj.get("type", "")
                    content = str(obj.get("content") or "").strip()
                    if not content:
                        continue

                    if mtype == "USER_INPUT":
                        cleaned = _clean_user_text(content)
                        if cleaned:
                            if not first_user_msg:
                                first_user_msg = cleaned
                            messages.append({"role": "user", "text": cleaned[:220]})
                    elif mtype == "PLANNER_RESPONSE" and obj.get("source") == "MODEL":
                        # Bỏ qua JSON/tool noise nếu có, chỉ giữ text dễ đọc
                        cleaned = _clean_user_text(content)
                        if cleaned and not cleaned.startswith("{"):
                            messages.append({"role": "anti", "text": cleaned[:220]})
        except Exception:
            continue

        # Bỏ qua các subagent (không có USER_INPUT)
        if not first_user_msg:
            continue

        mtime = log_path.stat().st_mtime
        updated_str = datetime.fromtimestamp(mtime).strftime("%H:%M %d/%m")
        results.append(
            {
                "id": conv_id,
                "short_id": conv_id[:8],
                "title": first_user_msg[:48],
                "updated_at": updated_str,
                "messages": messages[-4:],
            }
        )
        if len(results) >= limit:
            break

    return results


def _run_ps(script: str, timeout: int = 20) -> tuple[int, str, str]:
    res = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def capture_screen_to_file() -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()

    ps = rf"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$bmp = New-Object System.Drawing.Bitmap $bounds.Width, $bounds.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$bmp.Save('{tmp_path}', [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()
"""
    code, _, err = _run_ps(ps, timeout=15)
    if code != 0 or not tmp_path.exists():
        raise RuntimeError(f"Không chụp được màn hình: {err}")
    return tmp_path


def send_photo_to_telegram(chat_id: int, photo_path: Path, caption: str = "") -> None:
    token = get_bot_token()
    if not token:
        return
    with httpx.Client(timeout=30.0) as client:
        with open(photo_path, "rb") as f:
            client.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": str(chat_id), "caption": caption[:1000]},
                files={"photo": ("screen.png", f, "image/png")},
            )


def focus_and_send_keys_to_antigravity(
    text_to_paste: Optional[str] = None,
    shortcut_keys: Optional[str] = None,
    press_enter: bool = False,
) -> None:
    """
    Focus cửa sổ Antigravity đang mở trên Windows desktop và gửi phím tắt / dán text.
    """
    set_clip = ""
    if text_to_paste is not None:
        encoded = text_to_paste.replace("'", "''")
        set_clip = f"Set-Clipboard -Value '{encoded}'\n"

    key_block = ""
    if shortcut_keys:
        key_block += f"[System.Windows.Forms.SendKeys]::SendWait('{shortcut_keys}')\nStart-Sleep -Milliseconds 350\n"
    if text_to_paste is not None:
        key_block += "[System.Windows.Forms.SendKeys]::SendWait('^v')\nStart-Sleep -Milliseconds 250\n"
    if press_enter:
        key_block += "[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')\n"

    ps = rf"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class WinApi {{
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}}
"@
$proc = Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue | Where-Object {{ $_.MainWindowHandle -ne 0 }} | Select-Object -First 1
if (-not $proc) {{
    Write-Error "Khong tim thay cua so Antigravity dang mo tren man hinh."
    exit 2
}}
[WinApi]::ShowWindow($proc.MainWindowHandle, 9) | Out-Null
[WinApi]::SetForegroundWindow($proc.MainWindowHandle) | Out-Null
Start-Sleep -Milliseconds 400
{set_clip}{key_block}
"""
    code, _, err = _run_ps(ps, timeout=20)
    if code != 0:
        raise RuntimeError(err or f"Lỗi điều khiển cửa sổ Antigravity (exit {code})")


def send_prompt_to_antigravity(chat_id: int, prompt: str) -> str:
    focus_and_send_keys_to_antigravity(
        text_to_paste=prompt,
        press_enter=True,
    )
    time.sleep(2.0)
    try:
        shot = capture_screen_to_file()
        try:
            send_photo_to_telegram(
                chat_id,
                shot,
                caption=f"✅ Đã bắn thẳng vào cửa sổ Antigravity:\n{prompt[:200]}",
            )
        finally:
            shot.unlink(missing_ok=True)
    except Exception:
        pass
    return f"Đã gửi thẳng vào cửa sổ Antigravity: {prompt[:200]}"


def create_new_antigravity_chat(chat_id: int) -> str:
    # Ctrl+Shift+L tạo phiên chat mới trong Antigravity Agent panel
    focus_and_send_keys_to_antigravity(shortcut_keys="^+l")
    time.sleep(1.0)
    try:
        shot = capture_screen_to_file()
        try:
            send_photo_to_telegram(
                chat_id,
                shot,
                caption="➕ Đã bấm tạo phiên chat mới (Ctrl+Shift+L) trên Antigravity!",
            )
        finally:
            shot.unlink(missing_ok=True)
    except Exception:
        pass
    return "Đã gửi lệnh tạo phiên chat mới trên Antigravity."


def send_text_to_telegram(chat_id: int, text: str) -> None:
    token = get_bot_token()
    if not token or not text.strip():
        return
    max_len = 3800
    chunks: list[str] = []
    remaining = text.strip()
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")

    with httpx.Client(timeout=20.0) as client:
        for ch in chunks:
            client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": str(chat_id), "text": ch},
            )


def send_document_to_telegram(chat_id: int, file_path: Path, caption: str = "") -> None:
    token = get_bot_token()
    if not token:
        raise RuntimeError("Thiếu TELEGRAM_BOT_TOKEN trên máy Windows.")
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"Không tìm thấy file: {file_path}")
    size_mb = file_path.stat().st_size / (1024 * 1024)
    if size_mb > 49.0:
        raise RuntimeError(f"File quá lớn ({size_mb:.1f} MB > 49 MB giới hạn Telegram).")

    with httpx.Client(timeout=120.0) as client:
        with open(file_path, "rb") as f:
            resp = client.post(
                f"https://api.telegram.org/bot{token}/sendDocument",
                data={"chat_id": str(chat_id), "caption": caption[:1000]},
                files={"document": (file_path.name, f)},
            )
            resp.raise_for_status()


def is_agy_sync_enabled() -> bool:
    if not SYNC_STATE_FILE.exists():
        return True
    try:
        data = json.loads(SYNC_STATE_FILE.read_text(encoding="utf-8"))
        return bool(data.get("enabled", True))
    except Exception:
        return True


def set_agy_sync_enabled(enabled: bool) -> bool:
    SYNC_STATE_FILE.write_text(
        json.dumps({"enabled": bool(enabled)}, indent=2),
        encoding="utf-8",
    )
    return bool(enabled)


def _is_main_conversation(log_path: Path) -> bool:
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 15:
                    break
                if '"USER_INPUT"' in line:
                    return True
    except Exception:
        pass
    return False


class TranscriptWatcher:
    """Theo dõi transcript.jsonl của Antigravity để đẩy câu trả lời mới về Telegram."""

    def __init__(self, brain_dir: Path = ANTIGRAVITY_BRAIN_DIR):
        self._brain_dir = brain_dir
        self._offsets: dict[Path, int] = {}
        self._main_cache: dict[Path, bool] = {}
        self._initialized = False

    def poll_new_replies(self) -> list[tuple[str, str]]:
        if not self._brain_dir.exists():
            return []

        now = time.time()
        candidates = sorted(
            self._brain_dir.glob("*/.system_generated/logs/transcript.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:10]

        if not self._initialized:
            for p in candidates:
                try:
                    self._offsets[p] = p.stat().st_size
                except Exception:
                    pass
            self._initialized = True
            return []

        replies: list[tuple[str, str]] = []
        for p in candidates:
            try:
                st = p.stat()
            except Exception:
                continue
            if now - st.st_mtime > 300:
                continue

            if p not in self._main_cache:
                self._main_cache[p] = _is_main_conversation(p)
            if not self._main_cache[p]:
                continue

            prev_offset = self._offsets.get(p, 0)
            if st.st_size <= prev_offset:
                continue

            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(prev_offset)
                    chunk = f.read()
                    self._offsets[p] = f.tell()
            except Exception:
                continue

            conv_id = p.parent.parent.parent.name[:8]
            for raw_line in chunk.splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except Exception:
                    continue
                if (
                    obj.get("source") == "MODEL"
                    and obj.get("type") == "PLANNER_RESPONSE"
                    and obj.get("status") == "DONE"
                ):
                    content = str(obj.get("content") or "").strip()
                    if content:
                        replies.append((conv_id, content))

        return replies

    def broadcast_new_replies(self) -> None:
        if not is_agy_sync_enabled():
            # Vẫn cập nhật offset để khi bật lại không bắn tin cũ
            self.poll_new_replies()
            return
        prev_time = getattr(self, "_last_reply_check", time.time())
        replies = self.poll_new_replies()
        self._last_reply_check = time.time()
        if not replies:
            return
        user_ids = get_allowed_user_ids()
        recent_files = find_newly_modified_scratch_files(since_ts=prev_time - 2.0, limit=3)
        for conv_id, content in replies:
            msg = f"🤖 Antigravity ({conv_id}) trả lời:\n\n{content}"
            for uid in user_ids:
                try:
                    send_text_to_telegram(uid, msg)
                    for fp in recent_files:
                        send_document_to_telegram(
                            uid, fp, caption=f"📎 File vừa tạo/sửa: {fp.name}"
                        )
                except Exception:
                    pass


_IGNORED_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "_tele_uploads"}
_IGNORED_EXTS = {".pyc", ".log", ".tmp", ".exe", ".dll", ".asar", ".bin"}


def find_newly_modified_scratch_files(since_ts: float, limit: int = 3) -> list[Path]:
    """Chỉ lấy các file thực sự vừa được tạo/sửa trong scratch kể từ `since_ts`."""
    root = Path(DEFAULT_SCRATCH_ROOT)
    if not root.exists():
        return []

    candidates: list[tuple[float, Path]] = []
    for p in root.rglob("*"):
        if any(part in _IGNORED_DIRS for part in p.parts):
            continue
        if not p.is_file() or p.suffix.lower() in _IGNORED_EXTS:
            continue
        try:
            st = p.stat()
            if st.st_mtime >= since_ts and 0 < st.st_size <= 49 * 1024 * 1024:
                candidates.append((st.st_mtime, p))
        except Exception:
            continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [p for _, p in candidates[:limit]]


def list_recent_scratch_files(limit: int = 8) -> list[dict[str, str]]:
    """Liệt kê các file mới sửa/tạo gần nhất trong workspace scratch để bấm chọn tải về Tele."""
    root = Path(DEFAULT_SCRATCH_ROOT)
    if not root.exists():
        return []

    candidates: list[tuple[float, Path]] = []
    for p in root.rglob("*"):
        if any(part in _IGNORED_DIRS for part in p.parts):
            continue
        if not p.is_file() or p.suffix.lower() in _IGNORED_EXTS:
            continue
        try:
            st = p.stat()
            if st.st_size == 0 or st.st_size > 49 * 1024 * 1024:
                continue
            candidates.append((st.st_mtime, p))
        except Exception:
            continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    results: list[dict[str, str]] = []
    for mtime, p in candidates[:limit]:
        rel = str(p.relative_to(root))
        results.append(
            {
                "name": p.name,
                "rel": rel,
                "path": str(p),
                "time": datetime.fromtimestamp(mtime).strftime("%H:%M %d/%m"),
            }
        )
    return results

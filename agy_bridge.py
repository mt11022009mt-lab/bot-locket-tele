import json
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx

from config import get_bot_token

ANTIGRAVITY_BRAIN_DIR = Path(
    r"C:\Users\Administrator\.gemini\antigravity\brain"
)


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

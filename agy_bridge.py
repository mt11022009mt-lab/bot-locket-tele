import base64
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx

from config import DEFAULT_SCRATCH_ROOT, get_allowed_user_ids, get_bot_token

ANTIGRAVITY_BRAIN_DIR = Path(
    r"C:\Users\Administrator\.gemini\antigravity\brain"
)
ANTIGRAVITY_EXE_PATHS = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity" / "Antigravity.exe",
    Path(r"C:\Users\Administrator\AppData\Local\Programs\antigravity\Antigravity.exe"),
)
SYNC_STATE_FILE = Path(__file__).resolve().parent / "agy_sync_state.json"
ACTIVE_CONV_FILE = Path(__file__).resolve().parent / "agy_active_conv.json"

# Chặn cửa sổ console đen bật lên khi gọi PowerShell ngầm (sửa lỗi che màn hình lúc chụp ảnh)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:  # Pillow là tuỳ chọn: có thì chụp màn hình không cần mở bất kỳ tiến trình con nào
    from PIL import ImageGrab
except Exception:
    ImageGrab = None

try:  # psutil để nhận diện đúng cửa sổ Antigravity theo PID (vì title đổi theo tên phiên chat)
    import psutil
except Exception:
    psutil = None

try:  # Windows UI Automation (chỉ có trên Windows Worker, Render Linux sẽ bỏ qua)
    import uiautomation as auto
except Exception:
    auto = None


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


def find_newest_main_conversation() -> str:
    """Trả về id của phiên chat chính (có USER_INPUT) mới nhất hiện có."""
    if not ANTIGRAVITY_BRAIN_DIR.exists():
        return ""
    log_files = sorted(
        ANTIGRAVITY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for log_path in log_files[:10]:
        if _is_main_conversation(log_path):
            return log_path.parent.parent.parent.name
    return ""


# -------------------------------------------------------------
# Trạng thái phiên chat đang theo dõi (đọc bởi Worker, ghi bởi lệnh từ Telegram)
# -------------------------------------------------------------


def _read_follow_state() -> dict[str, Any]:
    if not ACTIVE_CONV_FILE.exists():
        return {"active_conv_id": "", "auto": True}
    try:
        data = json.loads(ACTIVE_CONV_FILE.read_text(encoding="utf-8"))
        conv_id = str(data.get("active_conv_id") or "")
        auto = bool(data.get("auto", not conv_id))
        return {"active_conv_id": conv_id, "auto": auto}
    except Exception:
        return {"active_conv_id": "", "auto": True}


def _write_follow_state(conv_id: str, auto: bool) -> str:
    ACTIVE_CONV_FILE.write_text(
        json.dumps({"active_conv_id": conv_id, "auto": bool(auto)}, indent=2),
        encoding="utf-8",
    )
    return conv_id


def get_active_conv_id() -> str:
    """Trả về full conversation-id đang theo dõi ('' nếu đang ở chế độ tự nhận phiên mới)."""
    return str(_read_follow_state()["active_conv_id"])


def is_follow_auto() -> bool:
    """True nếu đang ở chế độ tự bám theo phiên chat mới nhất phát sinh USER_INPUT."""
    return bool(_read_follow_state()["auto"])


def set_active_conv_id(conv_id: str) -> str:
    """Ghim theo dõi đúng 1 phiên chat cụ thể (full conversation id)."""
    return _write_follow_state(conv_id.strip(), auto=False)


def set_follow_auto() -> str:
    """Chuyển sang chế độ tự nhận: theo dõi phiên chat mới nhất vừa phát sinh USER_INPUT."""
    return _write_follow_state("", auto=True)


def set_auto_follow_conv(conv_id: str) -> str:
    """Ở chế độ tự nhận, khi 1 phiên vừa phát sinh USER_INPUT thì bám theo phiên đó."""
    return _write_follow_state(conv_id.strip(), auto=True)


def _run_ps(script: str, timeout: int = 20) -> tuple[int, str, str]:
    res = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-Command", script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    return res.returncode, res.stdout.strip(), res.stderr.strip()


_FOCUS_ANTIGRAVITY_PS = r"""
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class WinApiFocus {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, UIntPtr dwExtraInfo);
}
"@
$proc = Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if (-not $proc) {
    Write-Error "Khong tim thay cua so Antigravity dang mo tren man hinh."
    exit 2
}
$hwnd = $proc.MainWindowHandle
if ([WinApiFocus]::IsIconic($hwnd)) {
    [WinApiFocus]::ShowWindow($hwnd, 9) | Out-Null
} else {
    [WinApiFocus]::ShowWindow($hwnd, 5) | Out-Null
}
$fg = [WinApiFocus]::GetForegroundWindow()
$fgPid = 0
$targetPid = 0
$fgTid = [WinApiFocus]::GetWindowThreadProcessId($fg, [ref]$fgPid)
$targetTid = [WinApiFocus]::GetWindowThreadProcessId($hwnd, [ref]$targetPid)
$curTid = [WinApiFocus]::GetCurrentThreadId()
if ($fgTid -ne 0 -and $fgTid -ne $curTid) {
    [WinApiFocus]::AttachThreadInput($curTid, $fgTid, $true) | Out-Null
}
if ($targetTid -ne 0 -and $targetTid -ne $curTid) {
    [WinApiFocus]::AttachThreadInput($curTid, $targetTid, $true) | Out-Null
}
# Alt-key nudge để vượt Foreground Lock của Windows khi gọi từ background worker
[WinApiFocus]::keybd_event(0x12, 0, 0, [UIntPtr]::Zero)
[WinApiFocus]::keybd_event(0x12, 0, 2, [UIntPtr]::Zero)
[WinApiFocus]::BringWindowToTop($hwnd) | Out-Null
[WinApiFocus]::SetForegroundWindow($hwnd) | Out-Null
if ($targetTid -ne 0 -and $targetTid -ne $curTid) {
    [WinApiFocus]::AttachThreadInput($curTid, $targetTid, $false) | Out-Null
}
if ($fgTid -ne 0 -and $fgTid -ne $curTid) {
    [WinApiFocus]::AttachThreadInput($curTid, $fgTid, $false) | Out-Null
}
"""


def _find_antigravity_exe() -> Optional[Path]:
    for p in ANTIGRAVITY_EXE_PATHS:
        if p.exists():
            return p
    return None


def focus_antigravity_window() -> None:
    """Đưa cửa sổ Antigravity lên trên cùng; nếu chưa mở thì tự khởi động Antigravity.exe."""
    code, _, err = _run_ps(_FOCUS_ANTIGRAVITY_PS, timeout=15)
    if code == 0:
        time.sleep(0.4)
        return

    exe = _find_antigravity_exe()
    if exe is None:
        raise RuntimeError(err or "Không tìm thấy cửa sổ hoặc file Antigravity.exe.")

    subprocess.Popen(
        [str(exe)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )
    for _ in range(18):
        time.sleep(1.0)
        c2, _, _ = _run_ps(_FOCUS_ANTIGRAVITY_PS, timeout=10)
        if c2 == 0:
            time.sleep(3.0)  # đợi UI/panel chat load xong sau khi mở app
            return
    raise RuntimeError("Đã mở Antigravity.exe nhưng chưa thấy cửa sổ hiện lên sau 18s.")


def _get_antigravity_pids() -> set[int]:
    if psutil is None:
        return set()
    pids: set[int] = set()
    try:
        for p in psutil.process_iter(["pid", "name"]):
            if (p.info.get("name") or "").lower() == "antigravity.exe":
                pids.add(int(p.info["pid"]))
    except Exception:
        pass
    return pids


def _find_agy_uia_window():
    if auto is None:
        return None
    try:
        agy_pids = _get_antigravity_pids()
        root = auto.GetRootControl()
        fallback_win = None
        for win in root.GetChildren():
            if agy_pids and getattr(win, "ProcessId", 0) in agy_pids:
                rect = getattr(win, "BoundingRectangle", None)
                if rect and (rect.right - rect.left) > 200 and (rect.bottom - rect.top) > 200:
                    return win
                fallback_win = fallback_win or win
            name = (win.Name or "").lower()
            if "antigravity" in name:
                fallback_win = fallback_win or win
        return fallback_win
    except Exception:
        pass
    return None


def try_click_agy_uia_control(keywords: tuple[str, ...]) -> bool:
    """Dùng Windows UI Automation tìm và click đúng nút trên cửa sổ Antigravity."""
    win = _find_agy_uia_window()
    if win is None or auto is None:
        return False
    lowered = tuple(k.lower() for k in keywords)
    try:
        win.SetFocus()
        queue = [(win, 0)]
        visited = 0
        while queue and visited < 1200:
            ctrl, depth = queue.pop(0)
            visited += 1
            cname = (ctrl.Name or "").strip().lower()
            if cname and any(k in cname for k in lowered):
                if ctrl.ControlTypeName in ("ButtonControl", "MenuItemControl", "TabItemControl"):
                    rect = getattr(ctrl, "BoundingRectangle", None)
                    if rect and (rect.right - rect.left) > 5 and (rect.bottom - rect.top) > 5:
                        ctrl.Click(simulateMove=False)
                        return True
            if depth < 14:
                for ch in ctrl.GetChildren():
                    queue.append((ch, depth + 1))
    except Exception:
        pass
    return False


def try_focus_agy_chat_input() -> bool:
    """Tìm và focus đúng ô nhập chat trong cửa sổ Antigravity qua UI Automation."""
    win = _find_agy_uia_window()
    if win is None or auto is None:
        return False
    hints = ("ask", "chat", "message", "type", "prompt", "nhập", "anything")
    try:
        wrect = win.BoundingRectangle
        w_mid_y = (wrect.top + wrect.bottom) / 2
        best_edit = None
        best_score = -1
        queue = [(win, 0)]
        visited = 0
        while queue and visited < 1500:
            ctrl, depth = queue.pop(0)
            visited += 1
            ctype = ctrl.ControlTypeName
            if ctype in ("EditControl", "DocumentControl"):
                rect = getattr(ctrl, "BoundingRectangle", None)
                if rect:
                    cw = rect.right - rect.left
                    ch_h = rect.bottom - rect.top
                    if cw >= 120 and 18 <= ch_h <= 320:
                        cname = (ctrl.Name or "").strip().lower()
                        score = 0
                        if any(h in cname for h in hints):
                            score += 10
                        if rect.top >= w_mid_y:
                            score += 5
                        if score > best_score:
                            best_score = score
                            best_edit = ctrl
            if depth < 16:
                for ch in ctrl.GetChildren():
                    queue.append((ch, depth + 1))
        if best_edit is not None and best_score >= 5:
            best_edit.Click(simulateMove=False)
            return True
    except Exception:
        pass
    return False


def capture_screen_to_file() -> Path:
    """Chụp toàn màn hình ra file PNG mà KHÔNG mở bất kỳ cửa sổ console nào.

    Ưu tiên Pillow ImageGrab (thuần Python), nếu thiếu Pillow thì mới rơi xuống
    PowerShell chạy ẩn với CREATE_NO_WINDOW.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()

    if ImageGrab is not None:
        try:
            img = ImageGrab.grab(all_screens=True)
            img.save(str(tmp_path), "PNG")
            if tmp_path.exists() and tmp_path.stat().st_size > 0:
                return tmp_path
        except Exception:
            pass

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


def capture_antigravity_to_file() -> Path:
    """Đưa Antigravity lên trên cùng rồi mới chụp màn hình (không bị cửa sổ khác che)."""
    try:
        focus_antigravity_window()
    except Exception:
        pass  # vẫn chụp nếu không focus được
    return capture_screen_to_file()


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
    Text được mã hóa Base64 UTF-8 trước khi giải mã trong PowerShell để chống Command Injection.
    """
    set_clip = ""
    if text_to_paste is not None:
        b64 = base64.b64encode(text_to_paste.encode("utf-8")).decode("ascii")
        set_clip = (
            f"$clipText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))\n"
            "Set-Clipboard -Value $clipText\n"
        )

    key_block = ""
    if shortcut_keys:
        safe_keys = shortcut_keys.replace("'", "")
        key_block += f"[System.Windows.Forms.SendKeys]::SendWait('{safe_keys}')\nStart-Sleep -Milliseconds 350\n"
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


def _click_agy_chat_box_fallback(attempt: int = 0) -> None:
    """Click vào vùng ô nhập chat Ask anything... theo tỷ lệ cửa sổ Antigravity.

    attempt=0: giữa-dưới cửa sổ (chuẩn cho cả full-screen lẫn nửa màn hình).
    attempt=1: lệch phải nhẹ (khi sidebar trái mở rộng).
    attempt=2: lệch trái nhẹ (khi có panel phải).
    """
    ratios = (
        (0.50, 0.105),
        (0.64, 0.095),
        (0.36, 0.110),
    )
    rx, ry = ratios[attempt % len(ratios)]
    ps = rf"""
Add-Type @"
using System;
using System.Runtime.InteropServices;
public struct RECT_CHAT {{ public int Left; public int Top; public int Right; public int Bottom; }}
public class WinChatClick {{
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT_CHAT lpRect);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, int dx, int dy, uint dwData, IntPtr dwExtraInfo);
}}
"@
$proc = Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue | Where-Object {{ $_.MainWindowHandle -ne 0 }} | Select-Object -First 1
if ($proc) {{
    $r = New-Object RECT_CHAT
    [WinChatClick]::GetWindowRect($proc.MainWindowHandle, [ref]$r) | Out-Null
    $w = $r.Right - $r.Left
    $h = $r.Bottom - $r.Top
    $chatX = [int]($r.Left + $w * {rx})
    $offsetY = [Math]::Min(120, [int]($h * {ry}))
    $chatY = [int]($r.Bottom - $offsetY)
    [WinChatClick]::SetCursorPos($chatX, $chatY) | Out-Null
    Start-Sleep -Milliseconds 120
    [WinChatClick]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)
    [WinChatClick]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)
    Start-Sleep -Milliseconds 220
}}
"""
    _run_ps(ps, timeout=10)


def _snapshot_transcript_sizes() -> dict[Path, int]:
    """Ghi nhận kích thước hiện tại của các transcript.jsonl mới nhất để verify USER_INPUT."""
    if not ANTIGRAVITY_BRAIN_DIR.exists():
        return {}
    snap: dict[Path, int] = {}
    try:
        files = sorted(
            ANTIGRAVITY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:8]
        for p in files:
            try:
                snap[p] = p.stat().st_size
            except Exception:
                pass
    except Exception:
        pass
    return snap


def _verify_prompt_delivered(before_snap: dict[Path, int], timeout: float = 3.5) -> bool:
    """Kiểm tra trong `timeout` giây xem Antigravity có thực sự ghi USER_INPUT mới không."""
    if not ANTIGRAVITY_BRAIN_DIR.exists():
        return True  # Môi trường không có brain dir (unit test) -> không chặn
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            files = sorted(
                ANTIGRAVITY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:8]
            for p in files:
                prev_sz = before_snap.get(p, 0)
                cur_sz = p.stat().st_size
                if cur_sz > prev_sz:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(prev_sz)
                        added = f.read()
                    if '"USER_INPUT"' in added:
                        return True
        except Exception:
            pass
        time.sleep(0.35)
    return False


def send_prompt_to_antigravity(
    chat_id: int,
    prompt: str,
    attachment_paths: Optional[list[Path]] = None,
) -> str:
    """Bắn thẳng prompt (kèm đường dẫn file đính kèm nếu có) vào ô chat Antigravity IDE.

    Có tự động xác minh qua transcript.jsonl và retry tối đa 3 lần nếu click/focus bị trượt.
    """
    full_text = prompt
    if attachment_paths:
        listed = "\n".join(f"- {p}" for p in attachment_paths)
        full_text = (
            f"{prompt}\n\n"
            f"📎 File đính kèm từ Telegram đã được tải sẵn tại:\n{listed}"
        )

    delivered = False
    for attempt in range(3):
        before_snap = _snapshot_transcript_sizes()
        focus_antigravity_window()
        if attempt == 0 and try_focus_agy_chat_input():
            pass
        else:
            _click_agy_chat_box_fallback(attempt=attempt)
        shortcut = "^l" if attempt == 2 else None
        focus_and_send_keys_to_antigravity(
            text_to_paste=full_text,
            shortcut_keys=shortcut,
            press_enter=True,
        )
        if _verify_prompt_delivered(before_snap, timeout=3.2):
            delivered = True
            break
        time.sleep(0.5)

    time.sleep(1.2)
    status_prefix = (
        "✅ Đã gửi & XÁC NHẬN Antigravity đã nhận lệnh"
        if delivered
        else "⚠️ Đã thử gửi 3 lần nhưng chưa thấy Antigravity xác nhận nhận lệnh (xem ảnh bên dưới)"
    )
    try:
        shot = capture_screen_to_file()
        try:
            send_photo_to_telegram(
                chat_id,
                shot,
                caption=f"{status_prefix}:\n{prompt[:200]}",
            )
        finally:
            shot.unlink(missing_ok=True)
    except Exception:
        pass
    if not delivered:
        raise RuntimeError(
            "Đã thử focus & gửi 3 lần nhưng Antigravity chưa ghi nhận USER_INPUT. "
            "Hãy xem ảnh chụp màn hình vừa gửi (có thể màn hình đang bị khóa hoặc có hộp thoại che)."
        )
    return f"Đã gửi & xác nhận Antigravity nhận lệnh: {prompt[:200]}"


def create_new_antigravity_chat(chat_id: int) -> str:
    # Ưu tiên click đúng nút New Chat / New Conversation bằng UI Automation, fallback Ctrl+Shift+L
    focus_antigravity_window()
    clicked = try_click_agy_uia_control(("new conversation", "new chat", "start new"))
    if not clicked:
        focus_and_send_keys_to_antigravity(shortcut_keys="^+l")
    time.sleep(1.0)
    # Chuyển sang chế độ tự nhận: theo dõi chính phiên mới vừa tạo
    set_follow_auto()
    try:
        shot = capture_screen_to_file()
        try:
            send_photo_to_telegram(
                chat_id,
                shot,
                caption="➕ Đã tạo phiên chat mới (Ctrl+Shift+L) — sẽ tự động theo dõi phiên này!",
            )
        finally:
            shot.unlink(missing_ok=True)
    except Exception:
        pass
    return "Đã tạo phiên chat mới trên Antigravity và chuyển theo dõi sang phiên mới."


def get_today_token_usage_summary() -> str:
    """Tính nhanh tổng token đã ghi trong transcript.jsonl hôm nay."""
    if not ANTIGRAVITY_BRAIN_DIR.exists():
        return ""
    today = datetime.now().date()
    in_tok = 0
    out_tok = 0
    cache_tok = 0
    for log_path in ANTIGRAVITY_BRAIN_DIR.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            if datetime.fromtimestamp(log_path.stat().st_mtime).date() != today:
                continue
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if '"input_tokens"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    in_tok += int(obj.get("input_tokens") or 0)
                    out_tok += int(obj.get("output_tokens") or 0)
                    cache_tok += int(obj.get("cache_read_tokens") or 0)
        except Exception:
            continue
    return (
        f"📊 Token hôm nay: Input {in_tok:,} | Output {out_tok:,} | Cache {cache_tok:,}"
    )


def check_antigravity_quota(chat_id: int) -> str:
    """Mở menu Model -> hover View Usage trong Antigravity IDE rồi chụp bảng Usage gửi về Telegram."""
    focus_antigravity_window()

    # Tọa độ tỷ lệ đo trực tiếp trên cửa sổ Antigravity (tương thích mọi độ phân giải 16:9 / DPI):
    # - Nút chọn Model nằm ở x = left + 0.303 * width, y = bottom - 0.065 * height
    # - Mục 'View Usage >' nằm ngay phía trên nút Model: y = modelY - 0.045 * height (chỉ hover để bung bảng Usage)
    ps_click = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
public class WinUsage {
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, int dx, int dy, uint dwData, IntPtr dwExtraInfo);
}
"@
$proc = Get-Process -Name "Antigravity" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if ($proc) {
    $r = New-Object RECT
    [WinUsage]::GetWindowRect($proc.MainWindowHandle, [ref]$r) | Out-Null
    $w = $r.Right - $r.Left
    $h = $r.Bottom - $r.Top
    $modelX = [int]($r.Left + $w * 0.303)
    $modelY = [int]($r.Bottom - $h * 0.065)
    [WinUsage]::SetCursorPos($modelX, $modelY) | Out-Null
    Start-Sleep -Milliseconds 120
    [WinUsage]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)
    [WinUsage]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)
    Start-Sleep -Milliseconds 500
    $usageY = [int]($modelY - $h * 0.045)
    [WinUsage]::SetCursorPos($modelX, $usageY) | Out-Null
}
"""
    _run_ps(ps_click, timeout=10)

    time.sleep(0.7)
    usage_line = get_today_token_usage_summary()
    shot = capture_screen_to_file()
    try:
        caption = "📊 Bảng Usage / Quota Antigravity"
        if usage_line:
            caption = f"{caption}\n{usage_line}"
        send_photo_to_telegram(chat_id, shot, caption=caption)
    finally:
        shot.unlink(missing_ok=True)
        # Đóng nhẹ popup menu sau khi chụp xong
        _run_ps(
            "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.SendKeys]::SendWait('{ESC}')",
            timeout=5,
        )
    return usage_line or "Đã mở bảng Usage Antigravity và gửi ảnh về Telegram."


ONLUYEN_URL = "https://app.onluyen.vn/school/student/assignment"


def check_onluyen_assignments(chat_id: int) -> str:
    """Mở trang bài tập Onluyen trên Chrome đang đăng nhập sẵn và chụp gửi về Telegram."""
    chrome_candidates = [
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    chrome_exe = next((p for p in chrome_candidates if p.exists()), None)
    if chrome_exe:
        subprocess.Popen(
            [str(chrome_exe), ONLUYEN_URL],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    else:
        os.startfile(ONLUYEN_URL)

    # Đưa cửa sổ Chrome lên trên cùng và đợi trang tải xong danh sách bài tập
    time.sleep(1.5)
    focus_ps = r"""
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class ChromeWinApi {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@
$proc = Get-Process -Name "chrome" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
if ($proc) {
    [ChromeWinApi]::ShowWindow($proc.MainWindowHandle, 9) | Out-Null
    [ChromeWinApi]::SetForegroundWindow($proc.MainWindowHandle) | Out-Null
}
"""
    _run_ps(focus_ps, timeout=10)
    time.sleep(4.5)

    import hashlib

    seen_hashes: set[str] = set()
    sent_count = 0
    for page_idx in range(4):
        shot = capture_screen_to_file()
        try:
            digest = hashlib.sha256(shot.read_bytes()).hexdigest()
            if digest in seen_hashes:
                break
            seen_hashes.add(digest)
            sent_count += 1
            cap = (
                f"📚 Bài tập Onluyen ({ONLUYEN_URL})"
                if page_idx == 0
                else f"📚 Bài tập Onluyen (trang {page_idx + 1})"
            )
            send_photo_to_telegram(chat_id, shot, caption=cap)
        finally:
            shot.unlink(missing_ok=True)

        # Cuộn xuống 1 trang bằng Page Down để chụp phần bài tập bên dưới nếu còn
        scroll_ps = r"""
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.SendKeys]::SendWait('{PGDN}')
"""
        _run_ps(scroll_ps, timeout=10)
        time.sleep(0.8)

    return f"Đã mở trang bài tập Onluyen trên Chrome và gửi {sent_count} ảnh về Telegram."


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


_SENSITIVE_NAMES = {".env", "cookies", "login data", "local state"}
_SENSITIVE_EXTS = {".pem", ".key", ".p12", ".pfx"}
_BLOCKED_GETFILE_DIRS = {".chrome_debug", ".git"}


def is_safe_getfile_path(target: Path, workspace_root: Path) -> bool:
    """Chặn path traversal ra ngoài workspace và chặn tải file bí mật (.env, Cookies, key)."""
    try:
        resolved = target.resolve()
        root_resolved = workspace_root.resolve()
        if not resolved.is_relative_to(root_resolved):
            return False
    except Exception:
        return False

    name_lower = resolved.name.lower()
    if name_lower in _SENSITIVE_NAMES or name_lower.startswith(".env.") or "locket_session" in name_lower:
        return False
    if resolved.suffix.lower() in _SENSITIVE_EXTS:
        return False
    if any(part.lower() in _BLOCKED_GETFILE_DIRS for part in resolved.parts):
        return False
    return True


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
    """Theo dõi transcript.jsonl của Antigravity để đẩy câu trả lời mới về Telegram.

    Chỉ gửi câu trả lời (source=MODEL, type=PLANNER_RESPONSE, status=DONE) của
    ĐÚNG phiên chat đang được chọn theo dõi (active_conv_id). Các phiên khác
    hoạt động song song tuyệt đối không bị đẩy về Telegram.
    """

    def __init__(self, brain_dir: Path = ANTIGRAVITY_BRAIN_DIR):
        self._brain_dir = brain_dir
        self._offsets: dict[Path, int] = {}
        self._main_cache: dict[Path, bool] = {}
        self._initialized = False
        self._last_state_key = "__unset__"
        self._auto_conv = ""

    def _candidate_files(self) -> list[Path]:
        if not self._brain_dir.exists():
            return []
        return sorted(
            self._brain_dir.glob("*/.system_generated/logs/transcript.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:10]

    def _snapshot_offsets(self, candidates: list[Path]) -> None:
        for p in candidates:
            try:
                self._offsets[p] = p.stat().st_size
            except Exception:
                pass

    def poll_new_replies(self) -> list[tuple[str, str]]:
        candidates = self._candidate_files()
        if not candidates:
            return []

        state = _read_follow_state()
        if not self._initialized:
            self._snapshot_offsets(candidates)
            self._initialized = True
            self._last_state_key = state["active_conv_id"]
            self._auto_conv = state["active_conv_id"]
            return []

        # Đổi phiên theo dõi -> reset offset để không bắn lại tin cũ của phiên mới chọn
        if state["active_conv_id"] != self._last_state_key:
            self._snapshot_offsets(candidates)
            self._last_state_key = state["active_conv_id"]
            if not state["auto"]:
                self._auto_conv = state["active_conv_id"]

        replies: list[tuple[str, str]] = []
        for p in candidates:
            try:
                st = p.stat()
            except Exception:
                continue
            if time.time() - st.st_mtime > 900:
                continue

            if not self._main_cache.get(p):
                if _is_main_conversation(p):
                    self._main_cache[p] = True
                else:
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

            conv_id = p.parent.parent.parent.name
            for raw_line in chunk.splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except Exception:
                    continue

                mtype = obj.get("type", "")
                content = str(obj.get("content") or "").strip()

                if mtype == "USER_INPUT" and content and state["auto"]:
                    # Chế độ tự nhận: bám theo phiên chat mới nhất vừa phát sinh USER_INPUT
                    if conv_id != self._auto_conv:
                        self._auto_conv = conv_id
                        try:
                            set_auto_follow_conv(conv_id)
                        except Exception:
                            pass

                if (
                    obj.get("source") == "MODEL"
                    and mtype == "PLANNER_RESPONSE"
                    and obj.get("status") == "DONE"
                    and content
                ):
                    target = self._auto_conv if state["auto"] else state["active_conv_id"]
                    if target and conv_id == target:
                        replies.append((conv_id[:8], content))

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
        files_sent = False
        for conv_id, content in replies:
            msg = f"🤖 Antigravity ({conv_id}) trả lời:\n\n{content}"
            for uid in user_ids:
                try:
                    send_text_to_telegram(uid, msg)
                    if recent_files and not files_sent:
                        for fp in recent_files:
                            send_document_to_telegram(
                                uid, fp, caption=f"📎 File vừa tạo/sửa: {fp.name}"
                            )
                        files_sent = True
                except Exception:
                    pass


_IGNORED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "_tele_uploads",
    "locket_telegram_bot",
}
_IGNORED_FILES = {"agy_active_conv.json", "agy_sync_state.json", "tasks_state.json"}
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
        if not p.is_file() or p.name in _IGNORED_FILES or p.suffix.lower() in _IGNORED_EXTS:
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

"""Điều khiển máy tính Windows từ xa: mở app, quản lý cửa sổ, nhấp chuột theo tên/lưới/tọa độ,
nhập chữ, phím tắt, cuộn trang và chuỗi thao tác tự động (macro).

Toàn bộ lệnh chạy ẩn (CREATE_NO_WINDOW), ưu tiên Win32 API native (ctypes) + uiautomation + Pillow.
"""

from __future__ import annotations

import base64
import ctypes
import os
import re
import shutil
import subprocess
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Optional

from agy_bridge import (
    CREATE_NO_WINDOW,
    _run_ps,
    capture_screen_to_file,
    send_photo_to_telegram,
)

try:
    import psutil
except Exception:
    psutil = None

try:
    import uiautomation as auto
except Exception:
    auto = None

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:
    Image = None
    ImageDraw = None
    ImageFont = None

IS_WINDOWS = os.name == "nt"

# -------------------------------------------------------------
# Win32 Constants & Native Mouse / Keyboard / Window Helpers
# -------------------------------------------------------------

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_KEYUP = 0x0002
WM_CLOSE = 0x0010
SW_RESTORE = 9
SW_SHOW = 5
SW_MINIMIZE = 6
SW_MAXIMIZE = 3

VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "bksp": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pgup": 0x21,
    "pageup": 0x21,
    "pgdn": 0x22,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "volmute": 0xAD,
    "mute": 0xAD,
    "voldown": 0xAE,
    "volup": 0xAF,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    "stopmedia": 0xB2,
    "playpause": 0xB3,
}
for _i in range(1, 13):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)


def _user32():
    if not IS_WINDOWS:
        raise RuntimeError("Tính năng điều khiển PC chỉ hỗ trợ trên Windows.")
    return ctypes.windll.user32


def _kernel32():
    if not IS_WINDOWS:
        raise RuntimeError("Tính năng điều khiển PC chỉ hỗ trợ trên Windows.")
    return ctypes.windll.kernel32


def get_screen_size() -> tuple[int, int]:
    """Lấy kích thước màn hình chính (width, height)."""
    if not IS_WINDOWS:
        return (1920, 1080)
    u32 = _user32()
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass
    return (int(u32.GetSystemMetrics(0)), int(u32.GetSystemMetrics(1)))


def force_focus_hwnd(hwnd: int) -> bool:
    """Ép cửa sổ theo HWND lên foreground vượt Foreground Lock của Windows."""
    if not IS_WINDOWS or not hwnd:
        return False
    u32 = _user32()
    k32 = _kernel32()
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, SW_RESTORE)
    else:
        u32.ShowWindow(hwnd, SW_SHOW)

    fg = u32.GetForegroundWindow()
    fg_pid = wintypes.DWORD(0)
    tgt_pid = wintypes.DWORD(0)
    fg_tid = u32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid)) if fg else 0
    tgt_tid = u32.GetWindowThreadProcessId(hwnd, ctypes.byref(tgt_pid))
    cur_tid = k32.GetCurrentThreadId()

    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u32.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid:
            attached_tgt = bool(u32.AttachThreadInput(cur_tid, tgt_tid, True))
        # Alt-key nudge vượt Foreground Lock
        u32.keybd_event(0x12, 0, 0, 0)
        u32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)
        u32.BringWindowToTop(hwnd)
        ok = bool(u32.SetForegroundWindow(hwnd))
        return ok
    finally:
        if attached_tgt:
            u32.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            u32.AttachThreadInput(cur_tid, fg_tid, False)


def click_at(x: int, y: int, button: str = "left", double: bool = False) -> None:
    """Di chuyển chuột tới (x, y) và nhấp chuột bằng Win32 API native."""
    u32 = _user32()
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass
    u32.SetCursorPos(int(x), int(y))
    time.sleep(0.08)
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    clicks = 2 if double else 1
    for i in range(clicks):
        u32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.04)
        u32.mouse_event(up, 0, 0, 0, 0)
        if i + 1 < clicks:
            time.sleep(0.08)


def press_key_combo(combo: str) -> str:
    """Bấm phím hoặc tổ hợp phím (vd: 'enter', 'ctrl+c', 'alt+f4', 'win+d')."""
    parts = [p.strip().lower() for p in re.split(r"[+\s]+", combo.strip()) if p.strip()]
    if not parts:
        raise ValueError("Chưa nhập tên phím cần bấm.")

    vks: list[int] = []
    for p in parts:
        vk = VK_MAP.get(p)
        if vk is None:
            raise ValueError(f"Không nhận diện được phím '{p}'. Ví dụ hợp lệ: enter, esc, ctrl+c, alt+f4, win+d, f5")
        vks.append(vk)

    u32 = _user32()
    for vk in vks:
        u32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.03)
    for vk in reversed(vks):
        u32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)
    return "+".join(parts)


def set_clipboard_utf8(text: str) -> None:
    """Ghi text UTF-8 vào Windows Clipboard an toàn (Base64 qua PowerShell ẩn)."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    ps = (
        f"$clipText = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{b64}'))\n"
        "Set-Clipboard -Value $clipText\n"
    )
    code, _, err = _run_ps(ps, timeout=15)
    if code != 0:
        raise RuntimeError(f"Không ghi được clipboard: {err}")


def scroll_screen(direction: str = "down", amount: int = 5) -> str:
    """Cuộn chuột lên/xuống tại vị trí hiện tại (hoặc giữa màn hình)."""
    u32 = _user32()
    d = direction.strip().lower()
    clicks = max(1, min(int(amount), 30))
    delta = 120 * clicks if d in ("up", "len", "lên") else -120 * clicks
    u32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)
    return f"Đã cuộn {'lên' if delta > 0 else 'xuống'} {clicks} nấc."


# -------------------------------------------------------------
# Mở App & Quản lý Cửa Sổ
# -------------------------------------------------------------

APP_ALIASES: dict[str, list[str]] = {
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "chrome",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "msedge",
    ],
    "zalo": [
        r"%LOCALAPPDATA%\Programs\Zalo\Zalo.exe",
        r"%LOCALAPPDATA%\ZaloPC\Zalo.exe",
    ],
    "capcut": [
        r"%LOCALAPPDATA%\CapCut\Apps\CapCut.exe",
        r"%USERPROFILE%\Desktop\CapCut.lnk",
    ],
    "vscode": [
        r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
        "code",
    ],
    "code": [
        r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
        "code",
    ],
    "antigravity": [
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
    ],
    "anti": [
        r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe",
    ],
    "notepad": ["notepad.exe"],
    "calc": ["calc.exe"],
    "calculator": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "files": ["explorer.exe"],
    "cmd": ["cmd.exe"],
    "powershell": ["powershell.exe"],
    "taskmgr": ["taskmgr.exe"],
    "paint": ["mspaint.exe"],
    "settings": ["ms-settings:"],
    "control": ["control.exe"],
    "word": ["winword"],
    "excel": ["excel"],
    "powerpoint": ["powerpnt"],
    "spotify": [r"%APPDATA%\Spotify\Spotify.exe", "spotify"],
    "discord": [r"%LOCALAPPDATA%\Discord\Update.exe"],
    "telegram": [r"%APPDATA%\Telegram Desktop\Telegram.exe"],
    "obs": [r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"],
    "steam": [r"C:\Program Files (x86)\Steam\steam.exe"],
    "vlc": [r"C:\Program Files\VideoLAN\VLC\vlc.exe"],
    "youtube": ["https://www.youtube.com"],
    "facebook": ["https://www.facebook.com"],
    "fb": ["https://www.facebook.com"],
    "gmail": ["https://mail.google.com"],
    "chatgpt": ["https://chatgpt.com"],
    "gemini": ["https://gemini.google.com"],
    "onluyen": ["https://app.onluyen.vn/school/student/assignment"],
}


def _search_shortcut_by_name(query: str) -> Optional[Path]:
    """Tìm file shortcut (.lnk) trên Desktop và Start Menu khớp với tên app."""
    q = query.strip().lower()
    if not q:
        return None
    roots = [
        Path(os.path.expandvars(r"%USERPROFILE%\Desktop")),
        Path(os.path.expandvars(r"%PUBLIC%\Desktop")),
        Path(os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs")),
        Path(os.path.expandvars(r"%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs")),
    ]
    exact: Optional[Path] = None
    partial: Optional[Path] = None
    for root in roots:
        if not root.exists():
            continue
        try:
            for p in root.rglob("*.lnk"):
                stem = p.stem.lower()
                if stem == q:
                    exact = p
                    break
                if q in stem and partial is None:
                    partial = p
        except Exception:
            continue
        if exact:
            break
    return exact or partial


def resolve_app_target(query: str) -> tuple[str, list[str]]:
    """Phân giải tên app hoặc URL người dùng nhập thành (target, args)."""
    raw = query.strip()
    if not raw:
        raise ValueError("Chưa nhập tên app hoặc đường dẫn cần mở.")

    # Nếu là URL đầy đủ
    if re.match(r"^https?://", raw, re.IGNORECASE):
        return (raw, [])

    # Tách tên app và đối số (vd: "chrome https://youtube.com")
    parts = raw.split(None, 1)
    head = parts[0].strip('"').strip("'")
    extra_args = parts[1].split() if len(parts) > 1 else []
    head_lower = head.lower()

    # 1. Alias có sẵn
    if head_lower in APP_ALIASES:
        for cand in APP_ALIASES[head_lower]:
            expanded = os.path.expandvars(cand)
            if expanded.startswith(("http://", "https://", "ms-settings:")):
                return (expanded, [])
            if Path(expanded).exists():
                return (expanded, extra_args)
            found_which = shutil.which(expanded)
            if found_which:
                return (found_which, extra_args)

    # 2. Đường dẫn có sẵn trên đĩa
    raw_path = Path(os.path.expandvars(raw.strip('"').strip("'")))
    if raw_path.exists():
        return (str(raw_path), [])

    # 3. File thực thi trong PATH
    found_path = shutil.which(head)
    if found_path:
        return (found_path, extra_args)

    # 4. Tìm shortcut (.lnk) trên Desktop & Start Menu (thử cả nguyên chuỗi lẫn từ đầu)
    lnk = _search_shortcut_by_name(raw) or _search_shortcut_by_name(head)
    if lnk:
        return (str(lnk), extra_args)

    # 5. Nếu trông giống domain (vd: "youtube.com", "google.com")
    if "." in head and " " not in raw and not head.endswith((".exe", ".bat", ".lnk")):
        return (f"https://{raw}", [])

    raise FileNotFoundError(
        f"Không tìm thấy ứng dụng '{raw}' trên máy. Thử gõ tên khác (vd: chrome, zalo, capcut, notepad) "
        f"hoặc đường dẫn đầy đủ."
    )


def open_app(query: str, chat_id: Optional[int] = None, send_screenshot: bool = True) -> str:
    """Mở ứng dụng / website trên Windows và chụp màn hình xác nhận gửi về Telegram."""
    target, args = resolve_app_target(query)
    if target.startswith(("http://", "https://", "ms-settings:")) or target.lower().endswith(".lnk"):
        if IS_WINDOWS:
            os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(
            [target, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )

    time.sleep(2.2)
    if send_screenshot and chat_id is not None:
        try:
            shot = capture_screen_to_file()
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=f"🚀 Đã mở: {query}\n({Path(target).name if not target.startswith('http') else target})",
                )
            finally:
                shot.unlink(missing_ok=True)
        except Exception:
            pass
    return f"🚀 Đã mở `{query}` ({target})"


def list_open_windows(limit: int = 12) -> list[dict[str, Any]]:
    """Liệt kê các cửa sổ ứng dụng đang hiển thị trên desktop Windows."""
    if not IS_WINDOWS:
        return []
    u32 = _user32()
    results: list[dict[str, Any]] = []
    ignored_titles = {"program manager", "taskbar", "windows input experience", "settings"}

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, lparam):
        if not u32.IsWindowVisible(hwnd):
            return True
        length = u32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title or title.lower() in ignored_titles:
            return True
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc_name = ""
        if psutil is not None:
            try:
                proc_name = psutil.Process(int(pid.value)).name()
            except Exception:
                proc_name = ""
        results.append(
            {
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "process": proc_name,
                "title": title[:65],
            }
        )
        return True

    u32.EnumWindows(WNDENUMPROC(_cb), 0)
    return results[:limit]


def focus_window_by_query(query: str, chat_id: Optional[int] = None, send_screenshot: bool = True) -> str:
    """Đưa cửa sổ khớp tên/process/HWND lên trên cùng."""
    q = query.strip()
    windows = list_open_windows(limit=30)
    chosen: Optional[dict[str, Any]] = None
    if q.isdigit():
        hwnd_num = int(q)
        chosen = next((w for w in windows if w["hwnd"] == hwnd_num), None)
    if chosen is None:
        ql = q.lower()
        chosen = next(
            (w for w in windows if ql in w["title"].lower() or ql in w["process"].lower()),
            None,
        )
    if chosen is None:
        raise RuntimeError(f"Không tìm thấy cửa sổ đang mở nào khớp với '{query}'.")

    force_focus_hwnd(chosen["hwnd"])
    time.sleep(0.5)
    if send_screenshot and chat_id is not None:
        try:
            shot = capture_screen_to_file()
            try:
                send_photo_to_telegram(chat_id, shot, caption=f"🪟 Đã chuyển sang: {chosen['title']}")
            finally:
                shot.unlink(missing_ok=True)
        except Exception:
            pass
    return f"🪟 Đã chuyển sang cửa sổ: {chosen['title']} ({chosen['process']})"


def close_window_by_query(query: str) -> str:
    """Đóng cửa sổ khớp tên/process/HWND (gửi WM_CLOSE an toàn)."""
    q = query.strip()
    windows = list_open_windows(limit=30)
    chosen: Optional[dict[str, Any]] = None
    if q.isdigit():
        chosen = next((w for w in windows if w["hwnd"] == int(q)), None)
    if chosen is None:
        ql = q.lower()
        chosen = next(
            (w for w in windows if ql in w["title"].lower() or ql in w["process"].lower()),
            None,
        )
    if chosen is None:
        raise RuntimeError(f"Không tìm thấy cửa sổ nào khớp với '{query}'.")
    _user32().PostMessageW(chosen["hwnd"], WM_CLOSE, 0, 0)
    return f"❎ Đã gửi lệnh đóng cửa sổ: {chosen['title']}"


# -------------------------------------------------------------
# Lưới Tọa Độ (A1..L8) & Nhận diện Nút UIA để Tự Nhấp Chuột
# -------------------------------------------------------------

GRID_COLS = 12  # A..L
GRID_ROWS = 8   # 1..8
_GRID_CELL_RE = re.compile(r"^([A-La-l])([1-8])$")
_PIXEL_RE = re.compile(r"^(\d{1,4})[,\s]+(\d{1,4})$")
_PERCENT_RE = re.compile(r"^(\d{1,3}(?:\.\d+)?)%[,\s]+(\d{1,3}(?:\.\d+)?)%$")


def parse_coordinate_target(target: str, screen_w: int, screen_h: int) -> Optional[tuple[int, int, str]]:
    """Chuyển chuỗi tọa độ ('F4', '960 540', '50% 80%') thành (x, y, mô tả). Trả về None nếu là tên nút."""
    s = target.strip()
    m_grid = _GRID_CELL_RE.match(s)
    if m_grid:
        col_idx = ord(m_grid.group(1).upper()) - ord("A")
        row_idx = int(m_grid.group(2)) - 1
        cell_w = screen_w / GRID_COLS
        cell_h = screen_h / GRID_ROWS
        x = int((col_idx + 0.5) * cell_w)
        y = int((row_idx + 0.5) * cell_h)
        return (x, y, f"ô lưới {s.upper()} ({x}, {y})")

    m_pct = _PERCENT_RE.match(s)
    if m_pct:
        px = max(0.0, min(100.0, float(m_pct.group(1))))
        py = max(0.0, min(100.0, float(m_pct.group(2))))
        x = int(screen_w * px / 100.0)
        y = int(screen_h * py / 100.0)
        return (x, y, f"tọa độ {px:.0f}%, {py:.0f}% ({x}, {y})")

    m_px = _PIXEL_RE.match(s)
    if m_px:
        x = max(0, min(screen_w - 1, int(m_px.group(1))))
        y = max(0, min(screen_h - 1, int(m_px.group(2))))
        return (x, y, f"pixel ({x}, {y})")

    return None


def list_clickable_elements(limit: int = 12) -> list[dict[str, Any]]:
    """Quét cửa sổ đang active qua Windows UI Automation để lấy danh sách nút có thể click."""
    if auto is None or not IS_WINDOWS:
        return []
    clickable_types = {
        "ButtonControl",
        "MenuItemControl",
        "TabItemControl",
        "HyperlinkControl",
        "CheckBoxControl",
        "RadioButtonControl",
        "ListItemControl",
        "EditControl",
    }
    try:
        fg_win = auto.GetForegroundControl()
        if fg_win is None:
            return []
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        queue = [(fg_win, 0)]
        visited = 0
        while queue and visited < 900 and len(found) < limit:
            ctrl, depth = queue.pop(0)
            visited += 1
            ctype = getattr(ctrl, "ControlTypeName", "")
            name = (getattr(ctrl, "Name", "") or "").strip()
            if ctype in clickable_types and name and len(name) <= 60:
                rect = getattr(ctrl, "BoundingRectangle", None)
                if rect and (rect.right - rect.left) >= 8 and (rect.bottom - rect.top) >= 8:
                    key = name.lower()
                    if key not in seen:
                        seen.add(key)
                        cx = int((rect.left + rect.right) / 2)
                        cy = int((rect.top + rect.bottom) / 2)
                        found.append(
                            {
                                "name": name[:40],
                                "type": ctype.replace("Control", ""),
                                "x": cx,
                                "y": cy,
                            }
                        )
            if depth < 12:
                try:
                    for ch in ctrl.GetChildren():
                        queue.append((ch, depth + 1))
                except Exception:
                    pass
        return found
    except Exception:
        return []


def find_uia_element_coords(target_name: str) -> Optional[tuple[int, int, str]]:
    """Tìm phần tử UIA khớp tên `target_name` trên cửa sổ đang active (hoặc desktop)."""
    if auto is None or not IS_WINDOWS:
        return None
    q = target_name.strip().lower()
    if not q:
        return None

    roots = []
    try:
        fg = auto.GetForegroundControl()
        if fg is not None:
            roots.append(fg)
    except Exception:
        pass
    try:
        roots.append(auto.GetRootControl())
    except Exception:
        pass

    best: Optional[tuple[int, int, int, str]] = None  # (score, x, y, matched_name)
    for root_idx, root in enumerate(roots):
        max_visits = 1200 if root_idx == 0 else 600
        max_depth = 14 if root_idx == 0 else 6
        queue = [(root, 0)]
        visited = 0
        while queue and visited < max_visits:
            ctrl, depth = queue.pop(0)
            visited += 1
            name = (getattr(ctrl, "Name", "") or "").strip()
            if name:
                nl = name.lower()
                score = 0
                if nl == q:
                    score = 100
                elif nl.startswith(q):
                    score = 75
                elif q in nl:
                    score = 50
                if score > 0:
                    rect = getattr(ctrl, "BoundingRectangle", None)
                    if rect and (rect.right - rect.left) >= 6 and (rect.bottom - rect.top) >= 6:
                        ctype = getattr(ctrl, "ControlTypeName", "")
                        if ctype in ("ButtonControl", "HyperlinkControl", "MenuItemControl", "TabItemControl"):
                            score += 15
                        if root_idx == 0:
                            score += 10
                        cx = int((rect.left + rect.right) / 2)
                        cy = int((rect.top + rect.bottom) / 2)
                        if best is None or score > best[0]:
                            best = (score, cx, cy, f"nút '{name[:40]}' ({cx}, {cy})")
                        if score >= 120:
                            return (cx, cy, f"nút '{name[:40]}' ({cx}, {cy})")
            if depth < max_depth:
                try:
                    for ch in ctrl.GetChildren():
                        queue.append((ch, depth + 1))
                except Exception:
                    pass
        if best is not None:
            return (best[1], best[2], best[3])
    return None


def _draw_click_marker(img_path: Path, x: int, y: int) -> Path:
    """Vẽ dấu chấm tròn đỏ tại vị trí (x, y) vừa click lên ảnh chụp màn hình."""
    if Image is None or ImageDraw is None:
        return img_path
    try:
        with Image.open(img_path) as im:
            im = im.convert("RGBA")
            draw = ImageDraw.Draw(im)
            r1, r2 = 18, 6
            draw.ellipse((x - r1, y - r1, x + r1, y + r1), outline=(255, 45, 45, 255), width=4)
            draw.ellipse((x - r2, y - r2, x + r2, y + r2), fill=(255, 45, 45, 230))
            im.convert("RGB").save(img_path, "PNG")
    except Exception:
        pass
    return img_path


def capture_grid_screenshot(chat_id: int) -> tuple[str, list[dict[str, Any]]]:
    """Chụp màn hình kèm lưới ô cờ A1..L8 gửi về Telegram + trả về danh sách nút bấm nhanh."""
    shot = capture_screen_to_file()
    elements = list_clickable_elements(limit=10)
    try:
        if Image is not None and ImageDraw is not None:
            with Image.open(shot) as im:
                im = im.convert("RGBA")
                w, h = im.size
                overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                draw = ImageDraw.Draw(overlay)
                cell_w = w / GRID_COLS
                cell_h = h / GRID_ROWS

                for c in range(1, GRID_COLS):
                    x = int(c * cell_w)
                    draw.line([(x, 0), (x, h)], fill=(0, 230, 255, 130), width=1)
                for r in range(1, GRID_ROWS):
                    y = int(r * cell_h)
                    draw.line([(0, y), (w, y)], fill=(0, 230, 255, 130), width=1)

                try:
                    font = ImageFont.truetype("arial.ttf", 18)
                except Exception:
                    font = ImageFont.load_default()

                for c in range(GRID_COLS):
                    col_lbl = chr(ord("A") + c)
                    for r in range(GRID_ROWS):
                        lbl = f"{col_lbl}{r + 1}"
                        lx = int(c * cell_w) + 6
                        ly = int(r * cell_h) + 4
                        draw.rectangle([lx - 2, ly - 1, lx + 34, ly + 22], fill=(0, 0, 0, 155))
                        draw.text((lx + 2, ly), lbl, fill=(255, 240, 80, 255), font=font)

                combined = Image.alpha_composite(im, overlay).convert("RGB")
                combined.save(shot, "PNG")

        caption = (
            "🎯 Lưới điều khiển chuột (A1..L8)\n"
            "• Nhấp ô lưới: /click F4\n"
            "• Nhấp theo tên nút: /click Play\n"
            "• Nhấp đúp / chuột phải: /dblclick F4 | /rclick F4"
        )
        send_photo_to_telegram(chat_id, shot, caption=caption)
    finally:
        shot.unlink(missing_ok=True)
    return ("Đã gửi ảnh lưới tọa độ A1..L8 về Telegram.", elements)


def click_target(
    target: str,
    chat_id: Optional[int] = None,
    *,
    button: str = "left",
    double: bool = False,
    send_screenshot: bool = True,
) -> str:
    """Tự động nhấp chuột theo ô lưới (F4), tọa độ (960 540 / 50% 80%), hoặc tên nút trên màn hình."""
    sw, sh = get_screen_size()
    resolved = parse_coordinate_target(target, sw, sh)
    if resolved is None:
        resolved = find_uia_element_coords(target)
    if resolved is None:
        raise RuntimeError(
            f"Không tìm thấy nút '{target}' trên màn hình. "
            f"Hãy bấm 🎯 Chụp lưới & Click rồi dùng /click <ô lưới> (vd: /click F4)."
        )

    x, y, desc = resolved
    click_at(x, y, button=button, double=double)
    time.sleep(0.8)

    action_label = "Nhấp đúp" if double else ("Chuột phải" if button == "right" else "Đã click")
    if send_screenshot and chat_id is not None:
        try:
            shot = capture_screen_to_file()
            try:
                _draw_click_marker(shot, x, y)
                send_photo_to_telegram(chat_id, shot, caption=f"🖱️ {action_label} vào {desc}")
            finally:
                shot.unlink(missing_ok=True)
        except Exception:
            pass
    return f"🖱️ {action_label} vào {desc}"


def type_text_on_pc(
    text: str,
    chat_id: Optional[int] = None,
    *,
    press_enter: bool = False,
    send_screenshot: bool = True,
) -> str:
    """Dán văn bản UTF-8 vào vị trí đang focus trên máy Windows (không lỗi dấu tiếng Việt)."""
    cleaned = text
    if cleaned.endswith(" --enter"):
        cleaned = cleaned[:-8]
        press_enter = True
    set_clipboard_utf8(cleaned)
    time.sleep(0.1)
    press_key_combo("ctrl+v")
    time.sleep(0.2)
    if press_enter:
        press_key_combo("enter")
        time.sleep(0.6)

    if send_screenshot and chat_id is not None:
        try:
            shot = capture_screen_to_file()
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=f"⌨️ Đã nhập{' + Enter' if press_enter else ''}: {cleaned[:160]}",
                )
            finally:
                shot.unlink(missing_ok=True)
        except Exception:
            pass
    return f"⌨️ Đã nhập{' + Enter' if press_enter else ''}: {cleaned[:160]}"


def run_pc_macro(script_text: str, chat_id: Optional[int] = None) -> str:
    """Chạy chuỗi lệnh tự động nhiều bước phân tách bằng '->' hoặc xuống dòng.

    Ví dụ:
      open chrome -> wait 2 -> click Địa chỉ -> type youtube.com --enter
    """
    raw_steps: list[str] = []
    for line in script_text.splitlines():
        for seg in line.split("->"):
            s = seg.strip()
            if s:
                raw_steps.append(s)

    if not raw_steps:
        raise ValueError("Chưa có bước nào trong chuỗi macro.")
    if len(raw_steps) > 20:
        raise ValueError("Tối đa 20 bước trong 1 chuỗi macro để đảm bảo an toàn.")

    logs: list[str] = []
    for idx, step in enumerate(raw_steps, 1):
        parts = step.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("open", "mo", "mở", "app"):
            res = open_app(arg, chat_id=None, send_screenshot=False)
        elif cmd in ("focus", "switch", "win"):
            res = focus_window_by_query(arg, chat_id=None, send_screenshot=False)
        elif cmd == "close":
            res = close_window_by_query(arg)
        elif cmd in ("click", "bam", "bấm", "nhap"):
            res = click_target(arg, chat_id=None, send_screenshot=False)
        elif cmd in ("dblclick", "doubleclick"):
            res = click_target(arg, chat_id=None, double=True, send_screenshot=False)
        elif cmd in ("rclick", "rightclick"):
            res = click_target(arg, chat_id=None, button="right", send_screenshot=False)
        elif cmd in ("type", "go", "gõ", "paste"):
            res = type_text_on_pc(arg, chat_id=None, send_screenshot=False)
        elif cmd in ("key", "hotkey", "press"):
            combo = press_key_combo(arg)
            res = f"⌨️ Đã bấm phím `{combo}`"
        elif cmd == "scroll":
            sp = arg.split()
            direction = sp[0] if sp else "down"
            amt = int(sp[1]) if len(sp) > 1 and sp[1].isdigit() else 5
            res = scroll_screen(direction, amt)
        elif cmd in ("wait", "sleep", "doi", "đợi"):
            secs = max(0.1, min(15.0, float(arg or "1")))
            time.sleep(secs)
            res = f"⏱️ Đợi {secs:g}s"
        else:
            raise ValueError(
                f"Bước {idx} không hợp lệ: '{step}'. "
                f"Lệnh hỗ trợ: open, focus, close, click, dblclick, rclick, type, key, scroll, wait"
            )
        logs.append(f"{idx}. {res}")

    time.sleep(0.7)
    if chat_id is not None:
        try:
            shot = capture_screen_to_file()
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=f"🤖 Hoàn tất chuỗi {len(raw_steps)} bước!",
                )
            finally:
                shot.unlink(missing_ok=True)
        except Exception:
            pass
    return "✅ KẾT QUẢ CHUỖI TỰ ĐỘNG:\n" + "\n".join(logs)


def lock_pc() -> str:
    """Khóa màn hình Windows ngay lập tức."""
    _user32().LockWorkStation()
    return "🔒 Đã khóa màn hình máy tính Windows."


def adjust_volume(action: str) -> str:
    """Tăng / giảm / tắt tiếng loa hệ thống."""
    act = action.strip().lower()
    if act in ("mute", "tắt", "tat"):
        press_key_combo("volmute")
        return "🔇 Đã bật/tắt tiếng (Mute)."
    if act in ("up", "+", "tang", "tăng"):
        for _ in range(5):
            press_key_combo("volup")
        return "🔊 Đã tăng âm lượng (+10%)."
    if act in ("down", "-", "giam", "giảm"):
        for _ in range(5):
            press_key_combo("voldown")
        return "🔉 Đã giảm âm lượng (-10%)."
    raise ValueError("Dùng: up, down hoặc mute.")


def get_pc_stats() -> str:
    """Lấy thông số CPU, RAM, Ổ đĩa, Pin và top 5 app đang dùng nhiều RAM."""
    if psutil is None:
        return "⚠️ Chưa cài psutil trên máy Windows."
    cpu = psutil.cpu_percent(interval=0.4)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("C:\\" if IS_WINDOWS else "/")
    lines = [
        "📊 THÔNG SỐ MÁY TÍNH WINDOWS",
        f"• CPU: {cpu:.1f}%",
        f"• RAM: {mem.used / (1024**3):.1f} / {mem.total / (1024**3):.1f} GB ({mem.percent:.0f}%)",
        f"• Ổ C: {disk.used / (1024**3):.1f} / {disk.total / (1024**3):.1f} GB ({disk.percent:.0f}%)",
    ]
    try:
        batt = psutil.sensors_battery()
        if batt is not None:
            plug = "⚡ Đang sạc" if batt.power_plugged else "🔋 Dùng pin"
            lines.append(f"• Pin: {batt.percent:.0f}% ({plug})")
    except Exception:
        pass

    procs: list[tuple[float, str]] = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            mi = p.info.get("memory_info")
            if mi:
                procs.append((mi.rss / (1024**2), p.info.get("name") or "?"))
        except Exception:
            continue
    procs.sort(reverse=True)
    if procs:
        lines.append("\n🔝 Top 5 tiến trình tốn RAM:")
        for mb, pname in procs[:5]:
            lines.append(f"  - {pname}: {mb:.0f} MB")
    return "\n".join(lines)

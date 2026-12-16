"""Live Remote Desktop WebApp server cho máy Windows — mở ngay trong Telegram Mini App.

- Stream màn hình realtime qua MJPEG (Pillow ImageGrab, vẽ kèm vị trí con trỏ chuột).
- Nhận thao tác cảm ứng trực tiếp (Direct Touch: chạm click, chạm đúp, giữ chuột phải, kéo thả)
  và chế độ Trackpad (vuốt 1 ngón rê chuột chính xác, chạm 2 ngón chuột phải, vuốt 2 ngón cuộn).
- Gõ tiếng Việt UTF-8, bấm phím tắt nhanh, đổi chất lượng SD/MD/HD, tự tắt sau 30 phút idle.
- Công khai qua Cloudflare Quick Tunnel (HTTPS chuẩn cho Telegram WebAppInfo), khóa bằng token ngẫu nhiên.
"""

from __future__ import annotations

import ctypes
import hmac
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from agy_bridge import CREATE_NO_WINDOW
from pc_control import (
    IS_WINDOWS,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_WHEEL,
    click_at,
    get_screen_size,
    press_key_combo,
    set_clipboard_utf8,
)

try:
    from PIL import Image, ImageDraw, ImageGrab
except Exception:
    Image = None
    ImageDraw = None
    ImageGrab = None

logger = logging.getLogger("LiveRemote")

BASE_DIR = Path(__file__).resolve().parent
LOCAL_CLOUDFLARED = BASE_DIR / "bin" / "cloudflared.exe"
IDLE_TIMEOUT_SECONDS = 30 * 60  # Tự động tắt sau 30 phút không thao tác

_TRY_CF_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def get_cursor_pos() -> tuple[int, int]:
    if not IS_WINDOWS:
        return (0, 0)
    pt = _POINT()
    try:
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return (int(pt.x), int(pt.y))
    except Exception:
        return (0, 0)


def move_cursor_abs(x: int, y: int) -> None:
    if not IS_WINDOWS:
        return
    u32 = ctypes.windll.user32
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass
    u32.SetCursorPos(int(x), int(y))


def move_cursor_rel(dx: int, dy: int) -> tuple[int, int]:
    sw, sh = get_screen_size()
    cx, cy = get_cursor_pos()
    nx = max(0, min(sw - 1, cx + int(dx)))
    ny = max(0, min(sh - 1, cy + int(dy)))
    move_cursor_abs(nx, ny)
    return (nx, ny)


def mouse_button_event(action: str, x: Optional[int] = None, y: Optional[int] = None) -> None:
    """Thực hiện thao tác chuột low-level: down, up, click, dblclick, rclick."""
    if not IS_WINDOWS:
        return
    u32 = ctypes.windll.user32
    try:
        u32.SetProcessDPIAware()
    except Exception:
        pass
    if x is not None and y is not None:
        u32.SetCursorPos(int(x), int(y))
        time.sleep(0.02)

    if action == "down":
        u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    elif action == "up":
        u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    elif action == "rclick":
        u32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)
        time.sleep(0.03)
        u32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
    elif action == "dblclick":
        for i in range(2):
            u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.03)
            u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            if i == 0:
                time.sleep(0.06)
    else:  # click
        u32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.03)
        u32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)


def mouse_wheel(delta_ticks: int) -> None:
    if not IS_WINDOWS:
        return
    delta = max(-15, min(15, int(delta_ticks))) * 120
    ctypes.windll.user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, delta, 0)


def capture_jpeg_frame(quality_preset: str = "md") -> bytes:
    """Chụp màn hình chính -> vẽ con trỏ chuột -> nén JPEG siêu nhanh."""
    if ImageGrab is None or Image is None:
        raise RuntimeError("Thiếu Pillow (PIL) để stream màn hình.")

    presets = {
        "sd": (768, 48),
        "md": (1152, 62),
        "hd": (1600, 74),
    }
    max_w, jpeg_q = presets.get(quality_preset, presets["md"])

    img = ImageGrab.grab()
    orig_w, orig_h = img.size
    cx, cy = get_cursor_pos()

    if orig_w > max_w:
        scale = max_w / float(orig_w)
        new_h = max(1, int(orig_h * scale))
        img = img.resize((max_w, new_h), Image.Resampling.BILINEAR)
        px, py = int(cx * scale), int(cy * scale)
    else:
        px, py = cx, cy

    # Vẽ dấu con trỏ chuột dễ nhìn trên điện thoại
    if ImageDraw is not None and 0 <= px < img.width and 0 <= py < img.height:
        draw = ImageDraw.Draw(img)
        r = 7
        draw.ellipse((px - r, py - r, px + r, py + r), outline=(0, 240, 255), width=2)
        draw.ellipse((px - 2, py - 2, px + 2, py + 2), fill=(255, 60, 60))

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=jpeg_q, optimize=False)
    return buf.getvalue()


def handle_input_command(payload: dict[str, Any]) -> dict[str, Any]:
    """Xử lý JSON điều khiển từ WebApp (chạm, trackpad, kéo thả, cuộn, gõ chữ, phím tắt)."""
    sw, sh = get_screen_size()
    cmd = str(payload.get("type") or "").strip().lower()

    def _norm_xy() -> tuple[int, int]:
        nx = max(0.0, min(1.0, float(payload.get("nx", 0.5))))
        ny = max(0.0, min(1.0, float(payload.get("ny", 0.5))))
        return (int(nx * (sw - 1)), int(ny * (sh - 1)))

    if cmd in ("click", "dblclick", "rclick", "down", "up"):
        if "nx" in payload and "ny" in payload:
            x, y = _norm_xy()
            mouse_button_event(cmd, x, y)
            return {"ok": True, "x": x, "y": y}
        mouse_button_event(cmd)
        return {"ok": True}

    if cmd == "move":
        x, y = _norm_xy()
        move_cursor_abs(x, y)
        return {"ok": True, "x": x, "y": y}

    if cmd == "move_rel":
        dx = int(float(payload.get("dx", 0)))
        dy = int(float(payload.get("dy", 0)))
        nx, ny = move_cursor_rel(dx, dy)
        return {"ok": True, "x": nx, "y": ny}

    if cmd == "scroll":
        ticks = int(float(payload.get("delta", -3)))
        mouse_wheel(ticks)
        return {"ok": True}

    if cmd == "type":
        text = str(payload.get("text") or "")
        enter = bool(payload.get("enter", False))
        if text:
            set_clipboard_utf8(text)
            time.sleep(0.06)
            press_key_combo("ctrl+v")
            time.sleep(0.08)
        if enter:
            press_key_combo("enter")
        return {"ok": True}

    if cmd == "key":
        combo = str(payload.get("combo") or "").strip()
        pressed = press_key_combo(combo)
        return {"ok": True, "key": pressed}

    return {"ok": False, "error": f"Unknown input type: {cmd}"}


def find_cloudflared_binary() -> Optional[Path]:
    if LOCAL_CLOUDFLARED.exists():
        return LOCAL_CLOUDFLARED
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    return None


# -------------------------------------------------------------
# Giao diện WebApp Cảm Ứng Di Động (nhúng gọn, 0 CDN ngoài)
# -------------------------------------------------------------

LIVE_UI_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" />
<title>PC Live Control</title>
<style>
  :root {
    --bg: #0b0e14;
    --panel: #151a24;
    --btn: #222938;
    --btn-active: #0ea5e9;
    --danger: #ef4444;
    --text: #f1f5f9;
    --muted: #94a3b8;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; user-select: none; }
  html, body {
    margin: 0; padding: 0; width: 100%; height: 100%;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    overflow: hidden; display: flex; flex-direction: column;
  }
  .topbar {
    display: flex; align-items: center; gap: 6px; padding: 6px 8px;
    background: var(--panel); border-bottom: 1px solid #263042;
    overflow-x: auto; flex-shrink: 0;
  }
  .btn {
    background: var(--btn); color: var(--text); border: 1px solid #323e54;
    border-radius: 8px; padding: 6px 10px; font-size: 12px; font-weight: 600;
    white-space: nowrap; cursor: pointer; flex-shrink: 0;
  }
  .btn.active { background: var(--btn-active); border-color: #38bdf8; color: #04121f; }
  .btn.danger { background: #3b171b; border-color: #7f1d1d; color: #fca5a5; }
  .status-dot {
    width: 8px; height: 8px; border-radius: 50%; background: #22c55e; flex-shrink: 0;
  }
  .stage-wrap {
    position: relative; flex: 1; overflow: auto; background: #000;
    display: flex; align-items: center; justify-content: center;
    touch-action: none;
  }
  .screen-box {
    position: relative; display: inline-block; transform-origin: top left;
  }
  #screen {
    display: block; max-width: 100vw; max-height: 100%;
    object-fit: contain; pointer-events: none;
  }
  .touch-layer {
    position: absolute; inset: 0; z-index: 5; touch-action: none;
  }
  .ripple {
    position: absolute; width: 28px; height: 28px; border-radius: 50%;
    border: 2px solid #38bdf8; background: rgba(56,189,248,0.28);
    transform: translate(-50%, -50%) scale(0.5); pointer-events: none;
    animation: rip 0.35s ease-out forwards; z-index: 10;
  }
  @keyframes rip {
    to { transform: translate(-50%, -50%) scale(1.4); opacity: 0; }
  }
  .bottombar {
    background: var(--panel); border-top: 1px solid #263042;
    padding: 6px 8px; display: flex; flex-direction: column; gap: 6px; flex-shrink: 0;
  }
  .row { display: flex; gap: 6px; overflow-x: auto; align-items: center; }
  .type-row { display: none; gap: 6px; }
  .type-row.open { display: flex; }
  .type-input {
    flex: 1; background: #0d1119; color: var(--text); border: 1px solid #334155;
    border-radius: 8px; padding: 8px 10px; font-size: 14px; outline: none;
    user-select: text; -webkit-user-select: text;
  }
  .hint { font-size: 11px; color: var(--muted); text-align: center; }
</style>
</head>
<body>
  <div class="topbar">
    <span class="status-dot" id="dot"></span>
    <button class="btn active" id="modeDirect">👆 Chạm Click</button>
    <button class="btn" id="modeTrackpad">🖱️ Trackpad</button>
    <button class="btn" id="btnZoom">🔍 1x</button>
    <button class="btn" id="btnQual">📺 MD</button>
    <button class="btn" id="btnKbd">⌨️ Gõ chữ</button>
    <button class="btn" id="btnReload">🔄</button>
    <button class="btn danger" id="btnStop">⏹️ Tắt</button>
  </div>

  <div class="stage-wrap" id="stageWrap">
    <div class="screen-box" id="screenBox">
      <img id="screen" alt="Live PC Screen" />
      <div class="touch-layer" id="touchLayer"></div>
    </div>
  </div>

  <div class="bottombar">
    <div class="type-row" id="typeRow">
      <input class="type-input" id="typeInput" placeholder="Nhập chữ tiếng Việt để dán vào máy..." />
      <button class="btn active" id="sendText">Gửi</button>
      <button class="btn active" id="sendTextEnter">Gửi+↵</button>
    </div>
    <div class="row">
      <button class="btn" onclick="sendMouseAction('click')">L-Click</button>
      <button class="btn" onclick="sendMouseAction('dblclick')">2x Click</button>
      <button class="btn" onclick="sendMouseAction('rclick')">R-Click</button>
      <button class="btn" onclick="sendScroll(4)">⬆ Cuộn</button>
      <button class="btn" onclick="sendScroll(-4)">⬇ Cuộn</button>
      <button class="btn" onclick="sendKey('enter')">Enter</button>
      <button class="btn" onclick="sendKey('esc')">Esc</button>
      <button class="btn" onclick="sendKey('backspace')">⌫</button>
      <button class="btn" onclick="sendKey('tab')">Tab</button>
      <button class="btn" onclick="sendKey('space')">Space</button>
      <button class="btn" onclick="sendKey('ctrl+c')">Ctrl+C</button>
      <button class="btn" onclick="sendKey('ctrl+v')">Ctrl+V</button>
      <button class="btn" onclick="sendKey('ctrl+z')">Ctrl+Z</button>
      <button class="btn" onclick="sendKey('alt+tab')">Alt+Tab</button>
      <button class="btn" onclick="sendKey('alt+f4')">Alt+F4</button>
      <button class="btn" onclick="sendKey('win+d')">Desktop</button>
      <button class="btn" onclick="sendKey('f5')">F5</button>
    </div>
    <div class="hint" id="hintText">Chạm đâu click đó • Chạm đúp = Double Click • Giữ 0.5s = Chuột phải • Kéo = Kéo thả</div>
  </div>

<script>
const params = new URLSearchParams(location.search);
const TOKEN = params.get("t") || "";
let mode = "direct"; // "direct" | "trackpad"
let quality = "md";
let zoomLevel = 1;
const img = document.getElementById("screen");
const touchLayer = document.getElementById("touchLayer");
const screenBox = document.getElementById("screenBox");
const stageWrap = document.getElementById("stageWrap");
const hintText = document.getElementById("hintText");

function startStream() {
  img.src = `/stream?t=${encodeURIComponent(TOKEN)}&q=${quality}&ts=${Date.now()}`;
}
startStream();

async function postInput(body) {
  try {
    await fetch(`/api/input?t=${encodeURIComponent(TOKEN)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Live-Token": TOKEN },
      body: JSON.stringify(body),
    });
  } catch (e) {}
}

function sendMouseAction(type) { postInput({ type }); }
function sendScroll(delta) { postInput({ type: "scroll", delta }); }
function sendKey(combo) { postInput({ type: "key", combo }); }

function showRipple(clientX, clientY) {
  const rect = touchLayer.getBoundingClientRect();
  const el = document.createElement("div");
  el.className = "ripple";
  el.style.left = (clientX - rect.left) + "px";
  el.style.top = (clientY - rect.top) + "px";
  touchLayer.appendChild(el);
  setTimeout(() => el.remove(), 380);
}

function getNormCoords(clientX, clientY) {
  const rect = img.getBoundingClientRect();
  const nx = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  const ny = Math.max(0, Math.min(1, (clientY - rect.top) / rect.height));
  return { nx, ny };
}

// Mode switcher
document.getElementById("modeDirect").onclick = () => {
  mode = "direct";
  document.getElementById("modeDirect").classList.add("active");
  document.getElementById("modeTrackpad").classList.remove("active");
  hintText.textContent = "Chạm đâu click đó • Chạm đúp = Double Click • Giữ 0.5s = Chuột phải • Kéo = Kéo thả";
};
document.getElementById("modeTrackpad").onclick = () => {
  mode = "trackpad";
  document.getElementById("modeTrackpad").classList.add("active");
  document.getElementById("modeDirect").classList.remove("active");
  hintText.textContent = "Vuốt 1 ngón = Rê chuột • Chạm 1 ngón = Click • Chạm 2 ngón = Chuột phải • Vuốt 2 ngón = Cuộn";
};

// Zoom toggle
document.getElementById("btnZoom").onclick = (e) => {
  zoomLevel = zoomLevel === 1 ? 1.6 : (zoomLevel === 1.6 ? 2.3 : 1);
  e.target.textContent = `🔍 ${zoomLevel}x`;
  if (zoomLevel === 1) {
    img.style.maxWidth = "100vw";
    img.style.width = "";
    stageWrap.style.touchAction = "none";
  } else {
    img.style.maxWidth = "none";
    img.style.width = Math.round(window.innerWidth * zoomLevel) + "px";
    stageWrap.style.touchAction = "pan-x pan-y";
  }
};

// Quality toggle
document.getElementById("btnQual").onclick = (e) => {
  quality = quality === "md" ? "hd" : (quality === "hd" ? "sd" : "md");
  e.target.textContent = "📺 " + quality.toUpperCase();
  startStream();
};

// Keyboard drawer
const typeRow = document.getElementById("typeRow");
const typeInput = document.getElementById("typeInput");
document.getElementById("btnKbd").onclick = () => {
  typeRow.classList.toggle("open");
  if (typeRow.classList.contains("open")) typeInput.focus();
};
document.getElementById("sendText").onclick = async () => {
  const val = typeInput.value;
  if (!val) return;
  await postInput({ type: "type", text: val, enter: false });
  typeInput.value = "";
};
document.getElementById("sendTextEnter").onclick = async () => {
  const val = typeInput.value;
  await postInput({ type: "type", text: val, enter: true });
  typeInput.value = "";
};
typeInput.addEventListener("keydown", async (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    await postInput({ type: "type", text: typeInput.value, enter: true });
    typeInput.value = "";
  }
});

document.getElementById("btnReload").onclick = startStream;
document.getElementById("btnStop").onclick = async () => {
  if (!confirm("Tắt phiên điều khiển Live trên máy tính?")) return;
  await fetch(`/api/stop?t=${encodeURIComponent(TOKEN)}`, { method: "POST", headers: { "X-Live-Token": TOKEN } });
  document.body.innerHTML = "<div style='margin:auto;text-align:center;padding:24px'><h2>⏹️ Đã tắt phiên Live!</h2><p>Bạn có thể đóng cửa sổ này.</p></div>";
};

// Touch & Mouse gestures
let tStart = null;
let lastTapTime = 0;
let longPressTimer = null;
let isDragging = false;
let lastMoveSend = 0;
let prevTouch = null;
let twoFingerStartY = null;

touchLayer.addEventListener("touchstart", (e) => {
  if (zoomLevel > 1 && e.touches.length === 2) return; // cho phép scroll khi zoom
  e.preventDefault();
  if (e.touches.length === 2) {
    clearTimeout(longPressTimer);
    twoFingerStartY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
    tStart = { twoFinger: true, moved: false, time: Date.now() };
    return;
  }
  const t = e.touches[0];
  prevTouch = { x: t.clientX, y: t.clientY };
  tStart = { x: t.clientX, y: t.clientY, time: Date.now(), moved: false, longPressed: false };
  isDragging = false;

  if (mode === "direct") {
    longPressTimer = setTimeout(() => {
      if (tStart && !tStart.moved) {
        tStart.longPressed = true;
        const { nx, ny } = getNormCoords(tStart.x, tStart.y);
        showRipple(tStart.x, tStart.y);
        postInput({ type: "rclick", nx, ny });
      }
    }, 480);
  }
}, { passive: false });

touchLayer.addEventListener("touchmove", (e) => {
  if (!tStart) return;
  e.preventDefault();
  const now = Date.now();

  if (e.touches.length === 2 && twoFingerStartY !== null) {
    const curY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
    const dy = curY - twoFingerStartY;
    if (Math.abs(dy) > 22) {
      tStart.moved = true;
      twoFingerStartY = curY;
      sendScroll(dy > 0 ? 3 : -3);
    }
    return;
  }

  const t = e.touches[0];
  const dist = Math.hypot(t.clientX - tStart.x, t.clientY - tStart.y);
  if (dist > 10) {
    tStart.moved = true;
    clearTimeout(longPressTimer);
  }

  if (mode === "trackpad" && prevTouch) {
    const dx = (t.clientX - prevTouch.x) * 2.2;
    const dy = (t.clientY - prevTouch.y) * 2.2;
    prevTouch = { x: t.clientX, y: t.clientY };
    if (now - lastMoveSend > 28) {
      lastMoveSend = now;
      postInput({ type: "move_rel", dx, dy });
    }
  } else if (mode === "direct" && tStart.moved && !tStart.longPressed) {
    if (!isDragging) {
      isDragging = true;
      const startNorm = getNormCoords(tStart.x, tStart.y);
      postInput({ type: "down", nx: startNorm.nx, ny: startNorm.ny });
    }
    if (now - lastMoveSend > 45) {
      lastMoveSend = now;
      const curNorm = getNormCoords(t.clientX, t.clientY);
      postInput({ type: "move", nx: curNorm.nx, ny: curNorm.ny });
    }
  }
}, { passive: false });

touchLayer.addEventListener("touchend", (e) => {
  clearTimeout(longPressTimer);
  if (!tStart) return;
  e.preventDefault();

  if (tStart.twoFinger) {
    if (!tStart.moved && Date.now() - tStart.time < 300) {
      postInput({ type: "rclick" });
    }
    tStart = null; twoFingerStartY = null;
    return;
  }

  if (isDragging) {
    const ch = e.changedTouches[0];
    const endNorm = getNormCoords(ch.clientX, ch.clientY);
    postInput({ type: "up", nx: endNorm.nx, ny: endNorm.ny });
    isDragging = false; tStart = null; prevTouch = null;
    return;
  }

  if (!tStart.moved && !tStart.longPressed) {
    const now = Date.now();
    const isDouble = (now - lastTapTime) < 300;
    lastTapTime = now;

    if (mode === "trackpad") {
      postInput({ type: isDouble ? "dblclick" : "click" });
    } else {
      const { nx, ny } = getNormCoords(tStart.x, tStart.y);
      showRipple(tStart.x, tStart.y);
      postInput({ type: isDouble ? "dblclick" : "click", nx, ny });
    }
  }
  tStart = null; prevTouch = null;
}, { passive: false });

// Hỗ trợ click chuột nếu mở trên trình duyệt PC
touchLayer.addEventListener("click", (e) => {
  if (e.pointerType === "touch") return;
  const { nx, ny } = getNormCoords(e.clientX, e.clientY);
  showRipple(e.clientX, e.clientY);
  postInput({ type: "click", nx, ny });
});
</script>
</body>
</html>
"""


class LiveRemoteManager:
    """Quản lý vòng đời HTTP Live Server + Cloudflare Quick Tunnel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._tunnel_proc: Optional[subprocess.Popen] = None
        self._token: str = ""
        self._public_url: str = ""
        self._port: int = 0
        self._last_activity: float = 0.0
        self._watchdog_thread: Optional[threading.Thread] = None

    def _is_running_unlocked(self) -> bool:
        if self._server is None or self._tunnel_proc is None:
            return False
        return self._tunnel_proc.poll() is None and bool(self._public_url)

    def is_running(self) -> bool:
        with self._lock:
            return self._is_running_unlocked()

    def touch_activity(self) -> None:
        self._last_activity = time.time()

    def _build_handler(self, token: str):
        mgr = self

        class LiveHandler(BaseHTTPRequestHandler):
            def _check_token(self) -> bool:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                provided = (
                    (qs.get("t") or [""])[0].strip()
                    or self.headers.get("X-Live-Token", "").strip()
                )
                return bool(provided) and hmac.compare_digest(provided, token)

            def _send_bytes(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_bytes(200, b'{"ok":true}', "application/json")
                    return
                if not self._check_token():
                    self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                    return
                mgr.touch_activity()

                if parsed.path in ("/", "/index.html"):
                    self._send_bytes(200, LIVE_UI_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return

                qs = parse_qs(parsed.query)
                qual = (qs.get("q") or ["md"])[0].lower()

                if parsed.path == "/frame.jpg":
                    try:
                        jpg = capture_jpeg_frame(qual)
                        self._send_bytes(200, jpg, "image/jpeg")
                    except Exception as exc:
                        self._send_bytes(500, str(exc).encode("utf-8"), "text/plain")
                    return

                if parsed.path == "/stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        while mgr.is_running():
                            t0 = time.time()
                            jpg = capture_jpeg_frame(qual)
                            header = (
                                b"--frame\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(jpg)}\r\n\r\n".encode("ascii")
                            )
                            self.wfile.write(header + jpg + b"\r\n")
                            self.wfile.flush()
                            mgr.touch_activity()
                            elapsed = time.time() - t0
                            sleep_t = max(0.03, 0.085 - elapsed)  # ~11-15 fps mượt mà
                            time.sleep(sleep_t)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        pass
                    return

                self._send_bytes(404, b"Not found", "text/plain")

            def do_POST(self):
                parsed = urlparse(self.path)
                if not self._check_token():
                    self._send_bytes(403, b'{"error":"Forbidden"}', "application/json")
                    return
                mgr.touch_activity()

                if parsed.path == "/api/stop":
                    self._send_bytes(200, b'{"ok":true}', "application/json")
                    threading.Thread(target=mgr.stop, daemon=True).start()
                    return

                if parsed.path == "/api/input":
                    try:
                        length = int(self.headers.get("Content-Length", "0") or 0)
                        raw = self.rfile.read(min(length, 65536))
                        payload = json.loads(raw.decode("utf-8")) if raw else {}
                        res = handle_input_command(payload)
                        self._send_bytes(200, json.dumps(res).encode("utf-8"), "application/json")
                    except Exception as exc:
                        err = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                        self._send_bytes(400, err, "application/json")
                    return

                self._send_bytes(404, b'{"error":"Not found"}', "application/json")

            def log_message(self, format, *args):
                pass

        return LiveHandler

    def _start_idle_watchdog(self) -> None:
        def _watch():
            while self.is_running():
                time.sleep(15)
                if time.time() - self._last_activity > IDLE_TIMEOUT_SECONDS:
                    logger.info("LiveRemote tự động tắt do không có thao tác trong %ss.", IDLE_TIMEOUT_SECONDS)
                    self.stop()
                    break

        self._watchdog_thread = threading.Thread(target=_watch, daemon=True)
        self._watchdog_thread.start()

    def start(self, timeout_seconds: float = 22.0) -> dict[str, Any]:
        """Khởi động Live Server + Cloudflare Quick Tunnel và trả về link HTTPS bảo mật."""
        with self._lock:
            if self._is_running_unlocked():
                self._last_activity = time.time()
                return {
                    "url": f"{self._public_url}/?t={self._token}",
                    "expires_min": IDLE_TIMEOUT_SECONDS // 60,
                    "reused": True,
                }

            self._stop_unlocked()

            cf_bin = find_cloudflared_binary()
            if cf_bin is None:
                raise RuntimeError(
                    "Không tìm thấy cloudflared.exe để tạo link HTTPS Live. "
                    "Hãy kiểm tra file bin/cloudflared.exe trong thư mục bot."
                )

            self._token = secrets.token_urlsafe(24)
            handler_cls = self._build_handler(self._token)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            self._port = int(server.server_address[1])
            self._server = server
            threading.Thread(target=server.serve_forever, daemon=True).start()

            proc = subprocess.Popen(
                [
                    str(cf_bin),
                    "tunnel",
                    "--url",
                    f"http://127.0.0.1:{self._port}",
                    "--no-autoupdate",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=CREATE_NO_WINDOW,
            )
            self._tunnel_proc = proc

            found_url = ""
            url_event = threading.Event()

            def _read_tunnel_logs():
                nonlocal found_url
                if proc.stdout is None:
                    return
                for line in proc.stdout:
                    m = _TRY_CF_RE.search(line)
                    if m and not found_url:
                        found_url = m.group(0)
                        url_event.set()

            threading.Thread(target=_read_tunnel_logs, daemon=True).start()
            url_event.wait(timeout=timeout_seconds)

            if not found_url:
                self._stop_unlocked()
                raise RuntimeError(
                    "Không tạo được đường hầm HTTPS từ Cloudflare sau 22s (có thể mạng đang chập chờn)."
                )

            # Chờ DNS trycloudflare.com phân giải xong để user bấm nút trên Tele vào ăn ngay
            try:
                import httpx

                ready_deadline = time.time() + 10.0
                with httpx.Client(timeout=3.0) as hc:
                    while time.time() < ready_deadline:
                        try:
                            r = hc.get(f"{found_url}/health")
                            if r.status_code == 200:
                                break
                        except Exception:
                            pass
                        time.sleep(0.8)
            except Exception:
                time.sleep(2.5)

            self._public_url = found_url
            self._last_activity = time.time()
            self._start_idle_watchdog()
            return {
                "url": f"{self._public_url}/?t={self._token}",
                "expires_min": IDLE_TIMEOUT_SECONDS // 60,
                "reused": False,
            }

    def _stop_unlocked(self) -> None:
        if self._tunnel_proc is not None:
            try:
                self._tunnel_proc.terminate()
                self._tunnel_proc.wait(timeout=3)
            except Exception:
                try:
                    self._tunnel_proc.kill()
                except Exception:
                    pass
            self._tunnel_proc = None
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self._public_url = ""
        self._token = ""
        self._port = 0

    def stop(self) -> str:
        with self._lock:
            was_running = self._is_running_unlocked() or self._server is not None or self._tunnel_proc is not None
            self._stop_unlocked()
        return "⏹️ Đã tắt phiên điều khiển màn hình Live!" if was_running else "ℹ️ Hiện không có phiên Live nào đang chạy."


LIVE_MANAGER = LiveRemoteManager()

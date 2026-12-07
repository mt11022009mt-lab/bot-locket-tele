import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from agy_bridge import (
    CREATE_NO_WINDOW,
    send_photo_to_telegram,
    send_text_to_telegram,
)

logger = logging.getLogger("OnluyenAuto")

ONLUYEN_URL = "https://app.onluyen.vn/school/student/assignment"
CDP_URL = "http://127.0.0.1:9222"
CHROME_DEBUG_DIR = Path(__file__).resolve().parent / ".chrome_debug"
_SKIP_COPY_DIRS = {
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "CacheStorage",
    "GrShaderCache",
    "ShaderCache",
}


def _sync_default_profile_if_needed() -> None:
    """Copy profile Chrome Default (bỏ cache) sang .chrome_debug để mở được port 9222."""
    if (CHROME_DEBUG_DIR / "Default").exists():
        return
    src_root = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data"
    src_default = src_root / "Default"
    CHROME_DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    if (src_root / "Local State").exists():
        try:
            shutil.copy2(src_root / "Local State", CHROME_DEBUG_DIR / "Local State")
        except Exception:
            pass
    if src_default.exists():
        shutil.copytree(
            src_default,
            CHROME_DEBUG_DIR / "Default",
            ignore=lambda _d, names: [n for n in names if n in _SKIP_COPY_DIRS],
            dirs_exist_ok=True,
            ignore_dangling_symlinks=True,
        )


def _find_chrome_exe() -> Path:
    for candidate in (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ):
        if candidate.exists():
            return candidate
    raise FileNotFoundError("Không tìm thấy Google Chrome trên máy.")


def is_cdp_ready() -> bool:
    try:
        r = httpx.get(f"{CDP_URL}/json/version", timeout=1.5)
        return r.status_code == 200
    except Exception:
        return False


def ensure_chrome_cdp() -> None:
    """Đảm bảo Chrome đang chạy với --remote-debugging-port=9222 (dùng .chrome_debug)."""
    if is_cdp_ready():
        return

    chrome_exe = _find_chrome_exe()
    try:
        _sync_default_profile_if_needed()
    except Exception as exc:
        logger.warning("Không copy hết được profile Chrome (%s), dùng profile debug mới.", exc)
        CHROME_DEBUG_DIR.mkdir(parents=True, exist_ok=True)

    subprocess.Popen(
        [
            str(chrome_exe),
            "--remote-debugging-port=9222",
            f"--user-data-dir={CHROME_DEBUG_DIR}",
            "--no-first-run",
            ONLUYEN_URL,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )

    for _ in range(24):
        if is_cdp_ready():
            return
        time.sleep(0.5)
    raise RuntimeError("Không thể kết nối Chrome Debug Port 9222.")


def _get_or_open_onluyen_page(browser: Any):
    contexts = browser.contexts
    if not contexts:
        raise RuntimeError("Chrome không có context nào đang mở.")
    ctx = contexts[0]
    for page in ctx.pages:
        if "app.onluyen.vn" in (page.url or ""):
            page.bring_to_front()
            return page
    page = ctx.new_page()
    page.bring_to_front()
    return page


def _scan_pending_assignments(page: Any) -> list[str]:
    """Quét DOM trang assignment xem có bài tập nào trong tab 'Cần làm' không."""
    js = r"""
() => {
  const buttons = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
  const todoTab = buttons.find(el => (el.innerText || '').trim() === 'Cần làm');
  if (todoTab) todoTab.click();
  const actionLabels = ['Làm bài', 'Bắt đầu làm', 'Tiếp tục', 'Làm lại'];
  const found = [];
  for (const el of buttons) {
    const txt = (el.innerText || '').trim();
    if (actionLabels.some(lbl => txt === lbl || txt.includes(lbl))) {
      const card = el.closest('[class*="card"], [class*="item"], tr, li, div') || el.parentElement;
      const title = card ? (card.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 100) : txt;
      found.push(title);
    }
  }
  return found;
}
"""
    try:
        return page.evaluate(js) or []
    except Exception:
        return []


def _take_page_screenshot(page: Any, full_page: bool = False) -> Path:
    tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
    shot = Path(tmp.name)
    tmp.close()
    page.screenshot(path=str(shot), full_page=full_page)
    return shot


def check_onluyen_via_cdp(chat_id: int) -> str:
    from playwright.sync_api import sync_playwright

    ensure_chrome_cdp()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        page = _get_or_open_onluyen_page(browser)
        page.goto(ONLUYEN_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)

        items = _scan_pending_assignments(page)
        page.wait_for_timeout(800)

        shot = _take_page_screenshot(page, full_page=True)
        try:
            if not items:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption="✅ Hiện không có bài tập nào cần làm trên Onluyen!",
                )
                return "Không có bài tập nào cần làm trên Onluyen."
            preview = "\n".join(f"• {it}" for it in items[:8])
            from agy_bridge import get_bot_token

            token = get_bot_token()
            if token:
                reply_markup = json.dumps(
                    {
                        "inline_keyboard": [
                            [
                                {
                                    "text": f"⚡ Tự động giải {len(items)} bài ngay",
                                    "callback_data": "onluyen:solve",
                                }
                            ]
                        ]
                    },
                    ensure_ascii=False,
                )
                with httpx.Client(timeout=30.0) as client:
                    with open(shot, "rb") as f:
                        client.post(
                            f"https://api.telegram.org/bot{token}/sendPhoto",
                            data={
                                "chat_id": str(chat_id),
                                "caption": f"📚 Có {len(items)} bài tập cần làm trên Onluyen:\n{preview}"[:1000],
                                "reply_markup": reply_markup,
                            },
                            files={"photo": ("onluyen.png", f, "image/png")},
                        )
            else:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=f"📚 Có {len(items)} bài tập cần làm trên Onluyen:\n{preview}"[:1000],
                )
            return f"Tìm thấy {len(items)} bài tập cần làm."
        finally:
            shot.unlink(missing_ok=True)


def solve_onluyen_via_cdp(chat_id: int) -> str:
    from playwright.sync_api import sync_playwright

    ensure_chrome_cdp()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        page = _get_or_open_onluyen_page(browser)
        page.goto(ONLUYEN_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)

        items = _scan_pending_assignments(page)
        if not items:
            shot = _take_page_screenshot(page, full_page=True)
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption="✅ Hiện không có bài tập nào cần làm trên Onluyen!",
                )
            finally:
                shot.unlink(missing_ok=True)
            return "Không có bài tập nào cần làm."

        send_text_to_telegram(
            chat_id,
            f"📚 Tìm thấy {len(items)} bài cần làm. Đang mở bài đầu tiên và chạy tool Onluyen AI...",
        )

        # Click nút Làm bài / Bắt đầu làm đầu tiên
        clicked_start = page.evaluate(
            """() => {
              const labels = ['Làm bài', 'Bắt đầu làm', 'Tiếp tục'];
              const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
              for (const lbl of labels) {
                const b = btns.find(el => (el.innerText || '').trim().includes(lbl));
                if (b) { b.click(); return lbl; }
              }
              return '';
            }"""
        )
        page.wait_for_timeout(3000)

        # Nếu vào trang chi tiết có thêm nút 'Bắt đầu làm' / 'Làm bài' thì bấm tiếp
        page.evaluate(
            """() => {
              const labels = ['Bắt đầu làm', 'Làm bài', 'Bắt đầu'];
              const btns = Array.from(document.querySelectorAll('button, a'));
              for (const lbl of labels) {
                const b = btns.find(el => (el.innerText || '').trim() === lbl);
                if (b) { b.click(); return true; }
              }
              return false;
            }"""
        )
        page.wait_for_timeout(3000)

        # Bấm nút 'Tự Động Điền Siêu Tốc' của Onluyen AI v2.4 MAX
        tool_clicked = page.evaluate(
            """() => {
              const els = Array.from(document.querySelectorAll('button, div, span'));
              const btn = els.find(el => (el.innerText || '').includes('Tự Động Điền Siêu Tốc'));
              if (btn) { btn.click(); return true; }
              return false;
            }"""
        )

        page.wait_for_timeout(8000)
        shot = _take_page_screenshot(page, full_page=False)
        try:
            cap = (
                "⚡ Đã mở bài và bấm 'Tự Động Điền Siêu Tốc'! Chụp sau 8s:"
                if tool_clicked
                else f"⚠️ Đã mở bài ({clicked_start}) nhưng chưa thấy nút 'Tự Động Điền Siêu Tốc'."
            )
            send_photo_to_telegram(chat_id, shot, caption=cap)
        finally:
            shot.unlink(missing_ok=True)

        return (
            "Đã bấm 'Tự Động Điền Siêu Tốc' và gửi ảnh về Telegram."
            if tool_clicked
            else "Đã mở bài nhưng chưa tìm thấy nút tool Onluyen AI."
        )

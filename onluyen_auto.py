import json
import logging
import os
import re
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
            "--remote-debugging-address=127.0.0.1",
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
    """Quét DOM trang assignment xem có bài tập nào đang 'Chưa làm' / 'Đang làm' không."""
    js = r"""
() => {
  const clickables = Array.from(document.querySelectorAll('button, a, div, span'));
  const todoTab = clickables.find(el => (el.innerText || '').trim() === 'Cần làm');
  if (todoTab) todoTab.click();

  const statusLabels = ['Chưa làm', 'Đang làm', 'Làm bài', 'Bắt đầu làm', 'Tiếp tục'];
  const badges = Array.from(document.querySelectorAll('div, span, button, a')).filter(el => {
    if (el.children.length > 0) return false;
    const t = (el.innerText || '').trim();
    return statusLabels.includes(t);
  });

  const found = [];
  const seen = new Set();
  for (const el of badges) {
    const card = el.closest('[class*="card"], [class*="item"], [class*="assignment"], tr, li') || el.parentElement?.parentElement || el.parentElement;
    const title = card ? (card.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120) : (el.innerText || '').trim();
    if (title && !seen.has(title)) {
      seen.add(title);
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


def _scroll_all_to_load(page: Any) -> None:
    """Cuộn hết trang từ trên xuống dưới để DOM render đủ các môn bên dưới rồi cuộn lại lên đầu."""
    page.evaluate(
        """() => {
          const all = [document.scrollingElement, ...Array.from(document.querySelectorAll('div, main, section'))];
          let target = null;
          let bestSpan = 0;
          for (const el of all) {
            if (!el) continue;
            const span = el.scrollHeight - el.clientHeight;
            if (span > 60 && el.clientHeight > 200 && span > bestSpan) {
              bestSpan = span;
              target = el;
            }
          }
          if (!target) return;
          for (let y = 0; y <= target.scrollHeight; y += Math.max(300, Math.floor(target.clientHeight * 0.8))) {
            target.scrollTop = y;
          }
          target.scrollTop = target.scrollHeight;
        }"""
    )
    page.wait_for_timeout(600)
    page.evaluate(
        """() => {
          const all = [document.scrollingElement, ...Array.from(document.querySelectorAll('div, main, section'))];
          for (const el of all) {
            if (el && el.scrollHeight - el.clientHeight > 60 && el.clientHeight > 200) {
              el.scrollTop = 0;
            }
          }
        }"""
    )


def check_onluyen_via_cdp(chat_id: int) -> str:
    from playwright.sync_api import sync_playwright

    ensure_chrome_cdp()
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        page = _get_or_open_onluyen_page(browser)
        page.goto(ONLUYEN_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)

        _scroll_all_to_load(page)
        items = _scan_pending_assignments(page)
        page.wait_for_timeout(500)

        # Nếu có bài tập, cuộn tới thẻ 'Chưa làm' / 'Đang làm' đầu tiên để chụp đúng chỗ có bài
        if items:
            page.evaluate(
                """() => {
                  const labels = ['Chưa làm', 'Đang làm', 'Làm bài', 'Bắt đầu làm', 'Tiếp tục'];
                  const els = Array.from(document.querySelectorAll('div, span, button, a'));
                  const first = els.find(el => el.children.length === 0 && labels.includes((el.innerText || '').trim()));
                  if (first) first.scrollIntoView({ block: 'center' });
                }"""
            )
            page.wait_for_timeout(400)

        shot = _take_page_screenshot(page, full_page=False)
        try:
            if not items:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption="✅ Đã quét hết toàn bộ các môn bên dưới — hiện không có bài tập nào cần làm trên Onluyen!",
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


def is_zero_unanswered_modal(modal_text: str) -> bool:
    """Chỉ trả về True khi popup xác nhận ghi rõ còn 0 câu chưa làm."""
    if not modal_text:
        return False
    norm = re.sub(r"\s+", " ", modal_text.lower()).strip()
    if re.search(r"(?:còn\s*)?\b0\s*câu\s*chưa\s*làm\b", norm):
        return True
    if re.search(r"chưa\s*làm\s*[:\-]?\s*0\b", norm):
        return True
    return False


def _read_page_progress_state(page: Any) -> dict[str, Any]:
    js = r"""
() => {
  const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
  const finishBtn = btns.find(el => (el.innerText || '').trim() === 'Kết thúc' && el.offsetParent !== null);
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const hasFinish = !!finishBtn;
  // Đọc trạng thái trong widget Onluyen AI nếu có
  const aiBox = Array.from(document.querySelectorAll('div')).find(
    d => (d.innerText || '').includes('Onluyen AI') && (d.innerText || '').includes('Trạng thái:')
  );
  const aiText = aiBox ? (aiBox.innerText || '') : '';
  const isAiRunning = /đang\s*(giải|chạy|điền|xử lý|tìm)/i.test(aiText);
  const isAiDone = /hoàn\s*thành|đã\s*xong|xong\s*hết/i.test(aiText);
  return { hasFinish, isAiRunning, isAiDone, aiText: aiText.slice(0, 200), hasBody: bodyText.length > 0 };
}
"""
    try:
        return page.evaluate(js) or {}
    except Exception:
        return {}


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
            f"📚 Tìm thấy {len(items)} bài cần làm. Đang mở bài đầu tiên và bấm tool Onluyen AI...",
        )

        # Click vào thẻ bài tập 'Chưa làm' / 'Đang làm' đầu tiên
        clicked_start = page.evaluate(
            """() => {
              const labels = ['Chưa làm', 'Đang làm', 'Làm bài', 'Bắt đầu làm', 'Tiếp tục'];
              const els = Array.from(document.querySelectorAll('div, span, button, a'));
              for (const lbl of labels) {
                const badge = els.find(el => el.children.length === 0 && (el.innerText || '').trim() === lbl);
                if (badge) {
                  badge.scrollIntoView({ block: 'center' });
                  const card = badge.closest('[class*="card"], [class*="item"], [class*="assignment"], a, button') || badge;
                  card.click();
                  if (card !== badge) badge.click();
                  return lbl;
                }
              }
              return '';
            }"""
        )
        page.wait_for_timeout(3000)

        # Vào trang chi tiết -> bấm nút 'Bắt đầu làm' / 'Làm bài' / 'Tiếp tục' nếu có
        page.evaluate(
            """() => {
              const labels = ['Bắt đầu làm', 'Bắt đầu làm bài', 'Làm bài', 'Làm tiếp', 'Tiếp tục', 'Bắt đầu'];
              const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
              for (const lbl of labels) {
                const b = btns.find(el => (el.innerText || '').trim() === lbl || (el.innerText || '').trim().includes(lbl));
                if (b && b.offsetParent !== null) { b.click(); return true; }
              }
              return false;
            }"""
        )
        page.wait_for_timeout(3000)

        initial_state = _read_page_progress_state(page)
        had_finish_initially = bool(initial_state.get("hasFinish"))

        # Bấm nút 'Tự Động Điền Siêu Tốc' của Onluyen AI v2.4 MAX
        tool_clicked = page.evaluate(
            """() => {
              const els = Array.from(document.querySelectorAll('button, div, span'));
              const btn = els.find(el => (el.innerText || '').includes('Tự Động Điền Siêu Tốc'));
              if (btn) { btn.click(); return true; }
              return false;
            }"""
        )
        if not tool_clicked:
            shot = _take_page_screenshot(page, full_page=False)
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=f"⚠️ Đã mở bài ({clicked_start}) nhưng chưa thấy nút 'Tự Động Điền Siêu Tốc'.",
                )
            finally:
                shot.unlink(missing_ok=True)
            return "Chưa thấy nút 'Tự Động Điền Siêu Tốc'."

        send_text_to_telegram(
            chat_id,
            "⚡ Đã bấm 'Tự Động Điền Siêu Tốc'! Đang đợi tool giải xong tới nút 'Kết thúc' (tối đa 12 phút)...",
        )

        # Theo dõi tối đa 12 phút (144 * 5s)
        saw_running = False
        ready_to_finish = False
        for _ in range(144):
            page.wait_for_timeout(5000)
            st = _read_page_progress_state(page)
            if st.get("isAiRunning"):
                saw_running = True
            has_finish = bool(st.get("hasFinish"))

            # Chỉ coi là đã tới câu cuối khi:
            # 1) Widget báo hoàn thành, HOẶC
            # 2) Nút 'Kết thúc' mới xuất hiện (ban đầu chưa có), HOẶC
            # 3) Đã thấy AI chạy xong (saw_running -> không còn isAiRunning) và có nút 'Kết thúc'
            if has_finish and (
                st.get("isAiDone")
                or (not had_finish_initially)
                or (saw_running and not st.get("isAiRunning"))
            ):
                ready_to_finish = True
                break

        if not ready_to_finish:
            shot = _take_page_screenshot(page, full_page=False)
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption="⏰ Quá 12 phút chưa thấy hoàn tất/nút 'Kết thúc'. Sếp kiểm tra ảnh nhé!",
                )
            finally:
                shot.unlink(missing_ok=True)
            return "Quá thời gian chờ tool giải xong."

        # Bấm nút 'Kết thúc'
        clicked_finish = page.evaluate(
            """() => {
              const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
              const b = btns.find(el => (el.innerText || '').trim() === 'Kết thúc' && el.offsetParent !== null);
              if (b) { b.click(); return true; }
              return false;
            }"""
        )
        page.wait_for_timeout(1500)

        # Đọc nội dung popup xác nhận nộp bài
        modal_text = page.evaluate(
            """() => {
              const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .modal, .ant-modal, .swal2-popup'));
              const visible = dialogs.find(d => d.offsetParent !== null);
              return visible ? (visible.innerText || '') : (document.body ? document.body.innerText.slice(-800) : '');
            }"""
        )

        if not clicked_finish or not is_zero_unanswered_modal(modal_text):
            shot = _take_page_screenshot(page, full_page=False)
            try:
                send_photo_to_telegram(
                    chat_id,
                    shot,
                    caption=(
                        "⚠️ Đã tới bước Kết thúc nhưng KHÔNG tự nộp vì chưa xác nhận đủ '0 câu chưa làm'! "
                        "Sếp xem ảnh kiểm tra lại nhé."
                    ),
                )
            finally:
                shot.unlink(missing_ok=True)
            return "Dừng trước khi nộp vì chưa xác nhận được 0 câu chưa làm."

        # An toàn: 0 câu chưa làm -> bấm nút Nộp bài / Đồng ý / Xác nhận
        submitted = page.evaluate(
            """() => {
              const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .modal, .ant-modal, .swal2-popup'));
              const scope = dialogs.find(d => d.offsetParent !== null) || document;
              const btns = Array.from(scope.querySelectorAll('button, a'));
              const okLabels = ['Nộp bài', 'Đồng ý', 'Xác nhận', 'Có'];
              for (const lbl of okLabels) {
                const b = btns.find(el => (el.innerText || '').trim() === lbl || (el.innerText || '').trim().includes(lbl));
                if (b && b.offsetParent !== null) { b.click(); return lbl; }
              }
              return '';
            }"""
        )
        page.wait_for_timeout(2500)

        shot = _take_page_screenshot(page, full_page=False)
        try:
            cap = (
                f"✅ Đã kiểm tra 0 câu chưa làm và bấm '{submitted}' nộp bài xong!"
                if submitted
                else "⚠️ Đã thấy 0 câu chưa làm nhưng không tìm thấy nút bấm nộp bài trong popup."
            )
            send_photo_to_telegram(chat_id, shot, caption=cap)
        finally:
            shot.unlink(missing_ok=True)

        return (
            f"Đã giải xong và bấm '{submitted}' nộp bài (0 câu chưa làm)."
            if submitted
            else "Đã thấy 0 câu chưa làm nhưng chưa bấm được nút nộp."
        )

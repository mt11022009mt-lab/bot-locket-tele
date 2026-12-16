import json
import logging
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

import httpx

from agy_bridge import (
    TranscriptWatcher,
    capture_screen_to_file,
    check_antigravity_quota,
    create_new_antigravity_chat,
    is_agy_sync_enabled,
    is_safe_getfile_path,
    list_recent_conversations,
    list_recent_scratch_files,
    send_document_to_telegram,
    send_photo_to_telegram,
    send_prompt_to_antigravity,
    set_active_conv_id,
    set_agy_sync_enabled,
    set_follow_auto,
)
from live_remote import LIVE_MANAGER
from onluyen_auto import check_onluyen_via_cdp, solve_onluyen_via_cdp
from pc_control import (
    adjust_volume,
    capture_grid_screenshot,
    click_target,
    close_window_by_query,
    focus_window_by_query,
    get_pc_stats,
    list_open_windows,
    lock_pc,
    open_app,
    press_key_combo,
    run_pc_macro,
    scroll_screen,
    type_text_on_pc,
)
from config import (
    BASE_DIR,
    DEFAULT_SCRATCH_ROOT,
    RENDER_URL,
    SHELL_TIMEOUT_SECONDS,
    WORKER_POLL_INTERVAL,
    get_bot_token,
    get_bridge_secret,
)

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

_worker_handlers: list[logging.Handler] = [
    logging.FileHandler(BASE_DIR / "worker.log", encoding="utf-8")
]
if sys.stdout is not None:
    _worker_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    format="%(asctime)s - [WORKER] %(levelname)s: %(message)s",
    level=logging.INFO,
    handlers=_worker_handlers,
)
# Chặn httpx/httpcore ghi URL chứa Bot Token vào worker.log
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("AntigravityWorker")

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def resolve_workspace_path() -> Path:
    p = Path(DEFAULT_SCRATCH_ROOT)
    return p if p.exists() else BASE_DIR


def run_shell_task(prompt: str, cwd: Path) -> tuple[str, str, str]:
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", prompt],
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SHELL_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
        combined = "\n".join(
            part for part in (res.stdout.strip(), res.stderr.strip()) if part
        ).strip()
        if res.returncode == 0:
            return "done", combined or "(Lệnh hoàn tất, không có output)", ""
        return "failed", combined, f"Exit code: {res.returncode}"
    except subprocess.TimeoutExpired:
        return "failed", "", f"Quá thời gian ({SHELL_TIMEOUT_SECONDS}s)."
    except Exception as exc:
        return "failed", "", str(exc)


def download_telegram_attachments(
    task_id: str,
    attachments: list[dict],
    workspace_dir: Path,
) -> list[Path]:
    if not attachments:
        return []
    token = get_bot_token()
    if not token:
        raise RuntimeError("Thiếu TELEGRAM_BOT_TOKEN trên máy Windows để tải file từ Telegram.")

    upload_dir = workspace_dir / "_tele_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []

    with httpx.Client(timeout=60.0) as tg_client:
        for idx, att in enumerate(attachments):
            file_id = att.get("file_id")
            raw_name = str(att.get("file_name") or f"file_{idx}")
            safe_name = Path(raw_name).name.replace("..", "_")
            if not file_id:
                continue
            meta = tg_client.get(
                f"https://api.telegram.org/bot{token}/getFile",
                params={"file_id": file_id},
            )
            meta.raise_for_status()
            payload = meta.json()
            if not payload.get("ok"):
                raise RuntimeError(f"Telegram getFile lỗi: {payload}")
            tg_path = payload["result"]["file_path"]

            dest = upload_dir / f"{task_id}_{safe_name}"
            with tg_client.stream(
                "GET", f"https://api.telegram.org/file/bot{token}/{tg_path}"
            ) as stream_resp:
                stream_resp.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in stream_resp.iter_bytes():
                        f.write(chunk)
            saved_paths.append(dest)

    return saved_paths


def execute_task(
    task: dict,
    on_progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str, str]:
    cwd = resolve_workspace_path()
    kind = task.get("kind", "agy_send")
    prompt = task.get("prompt", "")
    attachments = task.get("attachments") or []
    logger.info("Bắt đầu task #%s [%s] tại %s", task["id"], kind, cwd)

    saved_paths: list[Path] = []
    if attachments:
        if on_progress:
            on_progress(f"📥 Đang tải {len(attachments)} file từ Telegram...")
        try:
            saved_paths = download_telegram_attachments(task["id"], attachments, cwd)
        except Exception as exc:
            return "failed", "", f"Lỗi tải file từ Telegram: {exc}"

    if kind == "download":
        listed = "\n".join(f"- {p}" for p in saved_paths)
        return "done", f"📥 Đã tải file về máy:\n{listed}", ""

    if kind == "agy_list":
        try:
            convs = list_recent_conversations(limit=5)
            return "done", json.dumps(convs, ensure_ascii=False), ""
        except Exception as exc:
            return "failed", "", f"Lỗi đọc lịch sử Antigravity: {exc}"

    if kind == "agy_send":
        try:
            msg = send_prompt_to_antigravity(
                task["chat_id"], prompt, attachment_paths=saved_paths
            )
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi gửi vào Antigravity: {exc}"

    if kind == "agy_new":
        try:
            msg = create_new_antigravity_chat(task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi tạo phiên mới Antigravity: {exc}"

    if kind == "agy_quota":
        try:
            msg = check_antigravity_quota(task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi kiểm tra Quota Antigravity: {exc}"

    if kind in ("onluyen", "onluyen_check"):
        try:
            msg = check_onluyen_via_cdp(task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi kiểm tra bài tập Onluyen: {exc}"

    if kind == "onluyen_solve":
        try:
            msg = solve_onluyen_via_cdp(task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi tự động làm bài Onluyen: {exc}"

    if kind == "agy_follow":
        conv_id = prompt.strip()
        # Đã bấm theo dõi phiên nào thì luôn đảm bảo bật đồng bộ trả lời về Telegram
        set_agy_sync_enabled(True)
        if conv_id == "__auto__":
            set_follow_auto()
            return "done", "📌 Đã chuyển sang tự theo dõi phiên chat mới nhất của Antigravity (đồng bộ: BẬT).", ""
        set_active_conv_id(conv_id)
        return (
            "done",
            f"📌 Đã GHIM theo dõi phiên chat `{conv_id[:8]}` (đồng bộ: BẬT).\n"
            f"Mọi câu trả lời mới trong phiên này sẽ tự động gửi về Telegram.",
            "",
        )

    if kind == "agy_unfollow":
        set_follow_auto()
        return "done", "🔔 Đã bỏ ghim phiên chat — quay lại chế độ tự theo dõi phiên mới nhất.", ""

    if kind == "agy_sync":
        arg = prompt.strip().lower()
        if arg == "on":
            state = set_agy_sync_enabled(True)
        elif arg == "off":
            state = set_agy_sync_enabled(False)
        else:
            state = set_agy_sync_enabled(not is_agy_sync_enabled())
        label = "BẬT" if state else "TẮT"
        return "done", f"🔔 Đồng bộ câu trả lời Antigravity -> Telegram: {label}", ""

    if kind == "list_files":
        try:
            files = list_recent_scratch_files(limit=8)
            return "done", json.dumps(files, ensure_ascii=False), ""
        except Exception as exc:
            return "failed", "", f"Lỗi liệt kê file: {exc}"

    if kind == "getfile":
        raw_p = prompt.strip().strip('"').strip("'")
        target = Path(raw_p)
        if not target.is_absolute():
            target = cwd / target
        if not is_safe_getfile_path(target, cwd):
            return (
                "failed",
                "",
                "⛔ Từ chối gửi file: đường dẫn nằm ngoài workspace hoặc thuộc file nhạy cảm (.env / Cookies / key).",
            )
        try:
            send_document_to_telegram(
                task["chat_id"],
                target,
                caption=f"📎 File từ máy Windows: {target.name}",
            )
            return "done", f"📤 Đã gửi file về Telegram: {target}", ""
        except Exception as exc:
            return "failed", "", f"Lỗi gửi file: {exc}"

    if kind == "screen":
        try:
            shot = capture_screen_to_file()
            try:
                send_photo_to_telegram(
                    task["chat_id"],
                    shot,
                    caption="📸 Ảnh chụp màn hình máy Windows hiện tại",
                )
            finally:
                shot.unlink(missing_ok=True)
            return "done", "📸 Đã gửi ảnh chụp màn hình về Telegram.", ""
        except Exception as exc:
            return "failed", "", f"Lỗi chụp màn hình: {exc}"

    if kind == "shell":
        if on_progress:
            on_progress(f"🔧 Đang chạy lệnh: {prompt[:80]}")
        return run_shell_task(prompt, cwd)

    if kind == "pc_open":
        try:
            msg = open_app(prompt, chat_id=task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi mở ứng dụng: {exc}"

    if kind == "pc_windows":
        try:
            wins = list_open_windows(limit=12)
            return "done", json.dumps(wins, ensure_ascii=False), ""
        except Exception as exc:
            return "failed", "", f"Lỗi đọc danh sách cửa sổ: {exc}"

    if kind == "pc_focus":
        try:
            msg = focus_window_by_query(prompt, chat_id=task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi chuyển cửa sổ: {exc}"

    if kind == "pc_close":
        try:
            msg = close_window_by_query(prompt)
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi đóng cửa sổ: {exc}"

    if kind == "pc_grid":
        try:
            _, elements = capture_grid_screenshot(task["chat_id"])
            return "done", json.dumps(elements, ensure_ascii=False), ""
        except Exception as exc:
            return "failed", "", f"Lỗi chụp lưới điều khiển: {exc}"

    if kind == "pc_click":
        try:
            msg = click_target(prompt, chat_id=task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi nhấp chuột: {exc}"

    if kind == "pc_dblclick":
        try:
            msg = click_target(prompt, chat_id=task["chat_id"], double=True)
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi nhấp đúp chuột: {exc}"

    if kind == "pc_rclick":
        try:
            msg = click_target(prompt, chat_id=task["chat_id"], button="right")
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi nhấp chuột phải: {exc}"

    if kind == "pc_type":
        try:
            msg = type_text_on_pc(prompt, chat_id=task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi nhập văn bản: {exc}"

    if kind == "pc_key":
        try:
            combo = press_key_combo(prompt)
            time.sleep(0.5)
            try:
                shot = capture_screen_to_file()
                try:
                    send_photo_to_telegram(task["chat_id"], shot, caption=f"🎹 Đã bấm phím: {combo}")
                finally:
                    shot.unlink(missing_ok=True)
            except Exception:
                pass
            return "done", f"🎹 Đã bấm phím `{combo}`", ""
        except Exception as exc:
            return "failed", "", f"Lỗi bấm phím: {exc}"

    if kind == "pc_scroll":
        try:
            parts = prompt.strip().split()
            direction = parts[0] if parts else "down"
            amt = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 5
            msg = scroll_screen(direction, amt)
            time.sleep(0.4)
            try:
                shot = capture_screen_to_file()
                try:
                    send_photo_to_telegram(task["chat_id"], shot, caption=f"🖱️ {msg}")
                finally:
                    shot.unlink(missing_ok=True)
            except Exception:
                pass
            return "done", f"🖱️ {msg}", ""
        except Exception as exc:
            return "failed", "", f"Lỗi cuộn chuột: {exc}"

    if kind == "pc_macro":
        try:
            msg = run_pc_macro(prompt, chat_id=task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi chạy chuỗi tự động: {exc}"

    if kind == "pc_lock":
        try:
            return "done", lock_pc(), ""
        except Exception as exc:
            return "failed", "", f"Lỗi khóa màn hình: {exc}"

    if kind == "pc_vol":
        try:
            return "done", adjust_volume(prompt), ""
        except Exception as exc:
            return "failed", "", f"Lỗi chỉnh âm lượng: {exc}"

    if kind == "pc_stats":
        try:
            return "done", get_pc_stats(), ""
        except Exception as exc:
            return "failed", "", f"Lỗi đọc thông số máy: {exc}"

    if kind == "pc_live_start":
        try:
            info = LIVE_MANAGER.start()
            return "done", json.dumps(info, ensure_ascii=False), ""
        except Exception as exc:
            return "failed", "", f"Lỗi mở phiên điều khiển Live: {exc}"

    if kind == "pc_live_stop":
        try:
            return "done", LIVE_MANAGER.stop(), ""
        except Exception as exc:
            return "failed", "", f"Lỗi tắt phiên Live: {exc}"

    # Mọi yêu cầu văn bản thông thường: bắn thẳng vào cửa sổ Antigravity IDE
    try:
        msg = send_prompt_to_antigravity(
            task["chat_id"], prompt, attachment_paths=saved_paths
        )
        return "done", msg, ""
    except Exception as exc:
        return "failed", "", f"Lỗi gửi vào Antigravity: {exc}"


def main() -> None:
    secret = get_bridge_secret()
    if not secret:
        logger.error("Thiếu BRIDGE_SECRET hoặc TELEGRAM_BOT_TOKEN trong .env!")
        sys.exit(1)

    hostname = socket.gethostname()
    headers = {"X-Bridge-Secret": secret}
    watcher = TranscriptWatcher()
    watcher.poll_new_replies()
    logger.info("🚀 Windows Local Worker khởi động (host=%s, server=%s)", hostname, RENDER_URL)

    with httpx.Client(timeout=20.0, headers=headers) as client:
        while True:
            try:
                watcher.broadcast_new_replies()
            except Exception as exc:
                logger.debug("TranscriptWatcher lỗi nhẹ: %s", exc)

            try:
                resp = client.post(
                    f"{RENDER_URL}/api/worker/poll",
                    json={"hostname": hostname, "current_task_id": None},
                )
                if resp.status_code != 200:
                    logger.warning("Poll trả về HTTP %s: %s", resp.status_code, resp.text[:200])
                    time.sleep(WORKER_POLL_INTERVAL)
                    continue

                data = resp.json()
                task = data.get("task")
                if task:
                    def send_progress(line: str) -> None:
                        try:
                            client.post(
                                f"{RENDER_URL}/api/worker/report",
                                json={
                                    "task_id": task["id"],
                                    "status": "progress",
                                    "output": line,
                                },
                            )
                        except Exception:
                            pass

                    status, output, error = execute_task(task, on_progress=send_progress)
                    logger.info("Task #%s kết thúc với status=%s", task["id"], status)
                    report_payload = {
                        "task_id": task["id"],
                        "status": status,
                        "output": output[:12000],
                        "error": error[:2000],
                    }
                    for rep_try in range(3):
                        try:
                            r_rep = client.post(
                                f"{RENDER_URL}/api/worker/report",
                                json=report_payload,
                            )
                            if r_rep.status_code < 500:
                                break
                        except Exception as rep_exc:
                            logger.warning("Gửi kết quả task #%s lần %s lỗi: %s", task["id"], rep_try + 1, rep_exc)
                        time.sleep(2.0 * (rep_try + 1))
                    continue
            except KeyboardInterrupt:
                logger.info("Worker dừng bởi người dùng.")
                break
            except Exception as exc:
                logger.warning("Lỗi kết nối Render (%s), thử lại sau 5s...", exc)
                time.sleep(5)
                continue

            time.sleep(WORKER_POLL_INTERVAL)


if __name__ == "__main__":
    main()

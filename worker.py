import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

import httpx

from agy_bridge import (
    TranscriptWatcher,
    capture_screen_to_file,
    create_new_antigravity_chat,
    extract_mentioned_files,
    is_agy_sync_enabled,
    list_recent_conversations,
    list_recent_scratch_files,
    send_document_to_telegram,
    send_photo_to_telegram,
    send_prompt_to_antigravity,
    set_agy_sync_enabled,
)
from config import (
    AGENT_TIMEOUT_SECONDS,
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
logger = logging.getLogger("AntigravityWorker")


def resolve_workspace_path() -> Path:
    p = Path(DEFAULT_SCRATCH_ROOT)
    return p if p.exists() else BASE_DIR


def find_codex_executable() -> Optional[str]:
    for candidate in ("codex.cmd", "codex.exe", "codex"):
        found = shutil.which(candidate)
        if found:
            return found
    npm_codex = Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd"
    if npm_codex.exists():
        return str(npm_codex)
    return None


def parse_codex_json_event(line: str) -> tuple[Optional[str], Optional[str]]:
    """
    Parse một dòng JSONL từ `codex exec --json`.
    Trả về (progress_text, final_agent_message).
    """
    stripped = line.strip()
    if not stripped.startswith("{"):
        return None, None
    try:
        evt = json.loads(stripped)
    except Exception:
        return None, None

    etype = evt.get("type", "")
    if etype == "thread.started":
        return "🚀 Khởi tạo phiên Antigravity AI", None
    if etype == "turn.started":
        return "🧠 Đang phân tích yêu cầu...", None
    if etype == "turn.completed":
        return "✅ Đã xử lý xong", None

    item = evt.get("item") or {}
    itype = item.get("type", "")

    if etype == "item.started":
        if itype == "command_execution":
            cmd = str(item.get("command") or "").strip()
            return f"🔧 Đang chạy: {cmd[:80]}", None
        if itype == "mcp_tool_call":
            tool = str(item.get("tool") or item.get("name") or "tool")
            return f"🔌 Gọi tool: {tool[:60]}", None
        if itype == "reasoning":
            return "🧠 Đang suy luận...", None

    if etype == "item.completed":
        if itype == "file_change":
            changes = item.get("changes") or []
            if changes and isinstance(changes, list):
                paths = ", ".join(str(c.get("path", "")) for c in changes[:3])
                return f"📝 Đã sửa file: {paths[:80]}", None
            return "📝 Đã cập nhật file", None
        if itype == "command_execution":
            cmd = str(item.get("command") or "").strip()
            code = item.get("exit_code")
            if code is not None and code != 0:
                return f"⚠️ Lệnh lỗi ({code}): {cmd[:60]}", None
        if itype == "agent_message":
            msg = str(item.get("text") or "").strip()
            if msg:
                return f"💬 {msg[:90]}", msg
        if itype == "error":
            err_msg = str(item.get("message") or "")
            if "Model metadata" in err_msg or "Exceeded skills context budget" in err_msg:
                return None, None
            if err_msg:
                return f"⚠️ {err_msg[:90]}", None

    return None, None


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


def run_agent_task(
    prompt: str,
    cwd: Path,
    on_progress: Optional[Callable[[str], None]] = None,
    attachment_paths: Optional[list[Path]] = None,
    chat_id: Optional[int] = None,
) -> tuple[str, str, str]:
    codex_bin = find_codex_executable()
    if not codex_bin:
        return (
            "failed",
            "",
            "Không tìm thấy codex CLI trên máy Windows. Hãy kiểm tra cài đặt `codex`.",
        )

    attach_section = ""
    image_args: list[str] = []
    if attachment_paths:
        paths_str = "\n".join(f"- {p}" for p in attachment_paths)
        attach_section = f"\n\nCác file người dùng gửi từ Telegram đã được tải sẵn về máy tại:\n{paths_str}"
        for p in attachment_paths:
            if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                image_args.extend(["-i", str(p)])

    full_prompt = (
        "Bạn là Antigravity Remote Worker đang thực thi yêu cầu từ Telegram cho chủ sở hữu.\n"
        f"Thư mục gốc chứa các dự án: {cwd}\n"
        "Hãy tự tìm đúng thư mục dự án liên quan trong workspace, thực hiện đúng yêu cầu, "
        "chạy test/kiểm tra nếu phù hợp, và tóm tắt ngắn gọn kết quả bằng tiếng Việt.\n\n"
        f"Yêu cầu:\n{prompt}{attach_section}"
    )

    with tempfile.NamedTemporaryFile(
        mode="w+", suffix=".txt", delete=False, encoding="utf-8"
    ) as tmp:
        out_path = Path(tmp.name)

    try:
        codex_model = os.getenv("CODEX_MODEL", "gpt-6-luna").strip()
        model_args = ["-m", codex_model] if codex_model else []
        cmd = [
            codex_bin,
            "exec",
            "--json",
            *model_args,
            "-C",
            str(cwd),
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            *image_args,
            "-o",
            str(out_path),
            full_prompt,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        last_agent_msg = ""
        last_error_msg = ""
        last_sent_at = 0.0
        start_at = time.time()
        changed_files: list[Path] = []

        if proc.stdout is not None:
            for line in iter(proc.stdout.readline, ""):
                if time.time() - start_at > AGENT_TIMEOUT_SECONDS:
                    proc.kill()
                    return "failed", "", f"Agent chạy quá thời gian ({AGENT_TIMEOUT_SECONDS}s)."

                stripped_line = line.strip()
                if stripped_line.startswith("{"):
                    try:
                        raw_evt = json.loads(stripped_line)
                        if raw_evt.get("type") == "turn.failed":
                            err_obj = raw_evt.get("error") or {}
                            if isinstance(err_obj, dict) and err_obj.get("message"):
                                last_error_msg = str(err_obj["message"])
                        if (
                            raw_evt.get("type") == "item.completed"
                            and (raw_evt.get("item") or {}).get("type") == "file_change"
                        ):
                            for ch in (raw_evt["item"].get("changes") or []):
                                fp = ch.get("path") if isinstance(ch, dict) else None
                                if fp:
                                    p = Path(fp)
                                    if not p.is_absolute():
                                        p = cwd / p
                                    changed_files.append(p)
                    except Exception:
                        pass

                prog, msg = parse_codex_json_event(line)
                if msg:
                    last_agent_msg = msg
                if prog and on_progress:
                    now = time.time()
                    if now - last_sent_at >= 2.0 or prog.startswith(("🚀", "✅", "📝")):
                        last_sent_at = now
                        on_progress(prog)

        returncode = proc.wait(timeout=30)

        final_msg = ""
        if out_path.exists():
            final_msg = out_path.read_text(encoding="utf-8", errors="replace").strip()
        if not final_msg:
            final_msg = last_agent_msg

        if returncode == 0:
            if chat_id:
                to_send: list[Path] = []
                seen_p: set[str] = set()
                for p in changed_files + extract_mentioned_files(final_msg):
                    k = str(p).lower()
                    if k not in seen_p and p.exists() and p.is_file():
                        seen_p.add(k)
                        to_send.append(p)
                for fp in to_send[:5]:
                    try:
                        send_document_to_telegram(
                            chat_id, fp, caption=f"📎 File vừa tạo/sửa: {fp.name}"
                        )
                    except Exception:
                        pass
            return "done", final_msg or "(Hoàn tất)", ""
        return "failed", final_msg or last_error_msg, f"Codex exit code: {returncode}"
    except Exception as exc:
        return "failed", "", str(exc)
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except Exception:
            pass


def execute_task(
    task: dict,
    on_progress: Optional[Callable[[str], None]] = None,
) -> tuple[str, str, str]:
    cwd = resolve_workspace_path()
    kind = task.get("kind", "agent")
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
            msg = send_prompt_to_antigravity(task["chat_id"], prompt)
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi gửi vào Antigravity: {exc}"

    if kind == "agy_new":
        try:
            msg = create_new_antigravity_chat(task["chat_id"])
            return "done", msg, ""
        except Exception as exc:
            return "failed", "", f"Lỗi tạo phiên mới Antigravity: {exc}"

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
    return run_agent_task(
        prompt,
        cwd,
        on_progress=on_progress,
        attachment_paths=saved_paths,
        chat_id=task.get("chat_id"),
    )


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
                    client.post(
                        f"{RENDER_URL}/api/worker/report",
                        json={
                            "task_id": task["id"],
                            "status": status,
                            "output": output[:12000],
                            "error": error[:2000],
                        },
                    )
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

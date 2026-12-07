import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

import httpx

from config import (
    AGENT_TIMEOUT_SECONDS,
    BASE_DIR,
    DEFAULT_SCRATCH_ROOT,
    PROJECTS,
    RENDER_URL,
    SHELL_TIMEOUT_SECONDS,
    WORKER_POLL_INTERVAL,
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


def resolve_project_path(project_key: str) -> Path:
    info = PROJECTS.get(project_key)
    if info:
        p = Path(info["path"])
        if p.exists():
            return p
    return Path(DEFAULT_SCRATCH_ROOT)


def find_codex_executable() -> Optional[str]:
    for candidate in ("codex.cmd", "codex.exe", "codex"):
        found = shutil.which(candidate)
        if found:
            return found
    npm_codex = Path(os.environ.get("APPDATA", "")) / "npm" / "codex.cmd"
    if npm_codex.exists():
        return str(npm_codex)
    return None


def get_git_status_short(cwd: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "status", "-s"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def run_shell_task(prompt: str, cwd: Path) -> tuple[str, str, str]:
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", prompt],
            cwd=str(cwd),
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


def run_agent_task(prompt: str, cwd: Path) -> tuple[str, str, str]:
    codex_bin = find_codex_executable()
    if not codex_bin:
        return (
            "failed",
            "",
            "Không tìm thấy codex CLI trên máy Windows. Hãy kiểm tra cài đặt `codex`.",
        )

    full_prompt = (
        "Bạn là Antigravity Remote Worker đang thực thi yêu cầu từ Telegram cho chủ sở hữu.\n"
        f"Thư mục làm việc: {cwd}\n"
        "Hãy thực hiện đúng yêu cầu, chạy test/kiểm tra nếu phù hợp, và tóm tắt ngắn gọn kết quả bằng tiếng Việt.\n\n"
        f"Yêu cầu:\n{prompt}"
    )

    with tempfile.NamedTemporaryFile(
        mode="w+", suffix=".txt", delete=False, encoding="utf-8"
    ) as tmp:
        out_path = Path(tmp.name)

    try:
        cmd = [
            codex_bin,
            "exec",
            "-C",
            str(cwd),
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "-o",
            str(out_path),
            full_prompt,
        ]
        res = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AGENT_TIMEOUT_SECONDS,
        )
        last_msg = ""
        if out_path.exists():
            last_msg = out_path.read_text(encoding="utf-8", errors="replace").strip()

        if not last_msg:
            last_msg = "\n".join(
                part for part in (res.stdout.strip(), res.stderr.strip()) if part
            ).strip()

        git_changes = get_git_status_short(cwd)
        if git_changes:
            last_msg = f"{last_msg}\n\n📂 Git status:\n{git_changes}".strip()

        if res.returncode == 0:
            return "done", last_msg or "(Hoàn tất)", ""
        return "failed", last_msg, f"Codex exit code: {res.returncode}"
    except subprocess.TimeoutExpired:
        return "failed", "", f"Agent chạy quá thời gian ({AGENT_TIMEOUT_SECONDS}s)."
    except Exception as exc:
        return "failed", "", str(exc)
    finally:
        try:
            out_path.unlink(missing_ok=True)
        except Exception:
            pass


def execute_task(task: dict) -> tuple[str, str, str]:
    cwd = resolve_project_path(task.get("project", "scratch"))
    kind = task.get("kind", "agent")
    prompt = task.get("prompt", "")
    logger.info("Bắt đầu task #%s [%s | %s] tại %s", task["id"], kind, task["project"], cwd)
    if kind == "shell":
        return run_shell_task(prompt, cwd)
    return run_agent_task(prompt, cwd)


def main() -> None:
    secret = get_bridge_secret()
    if not secret:
        logger.error("Thiếu BRIDGE_SECRET hoặc TELEGRAM_BOT_TOKEN trong .env!")
        sys.exit(1)

    hostname = socket.gethostname()
    headers = {"X-Bridge-Secret": secret}
    logger.info("🚀 Windows Local Worker khởi động (host=%s, server=%s)", hostname, RENDER_URL)

    with httpx.Client(timeout=20.0, headers=headers) as client:
        while True:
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
                    status, output, error = execute_task(task)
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

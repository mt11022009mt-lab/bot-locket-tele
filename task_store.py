import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from config import WORKER_OFFLINE_THRESHOLD


class TaskStore:
    """Lưu trữ hàng đợi task và trạng thái Windows Local Worker (thread-safe)."""

    def __init__(self, state_file: Optional[Path] = None, max_history: int = 50):
        self._lock = threading.Lock()
        self._state_file = state_file
        self._max_history = max_history
        self._tasks: dict[str, dict[str, Any]] = {}
        self._task_order: list[str] = []
        self._cancelled_ids: set[str] = set()
        self._worker: dict[str, Any] = {
            "hostname": None,
            "last_seen": 0.0,
            "current_task_id": None,
        }
        self._load()

    def _load(self) -> None:
        if not self._state_file or not self._state_file.exists():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
            tasks = data.get("tasks", [])
            for t in tasks[-self._max_history:]:
                tid = t.get("id")
                if not tid:
                    continue
                if t.get("status") == "running":
                    t["status"] = "failed"
                    t["error"] = "Server khởi động lại khi task đang chạy."
                self._tasks[tid] = t
                self._task_order.append(tid)
        except Exception:
            pass

    def _save_locked(self) -> None:
        if not self._state_file:
            return
        try:
            recent_ids = self._task_order[-self._max_history:]
            payload = {"tasks": [self._tasks[tid] for tid in recent_ids if tid in self._tasks]}
            self._state_file.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def enqueue(
        self,
        *,
        chat_id: int,
        user_id: int,
        kind: str,
        project: str,
        prompt: str,
        attachments: Optional[list[dict[str, str]]] = None,
    ) -> dict[str, Any]:
        with self._lock:
            task_id = uuid.uuid4().hex[:6]
            task = {
                "id": task_id,
                "chat_id": chat_id,
                "user_id": user_id,
                "kind": kind,  # "agent" | "shell" | "download"
                "project": project,
                "prompt": prompt,
                "attachments": attachments or [],
                "status": "pending",
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "progress_msg_id": None,
                "progress_lines": [],
                "output": "",
                "error": "",
            }
            self._tasks[task_id] = task
            self._task_order.append(task_id)
            if len(self._task_order) > self._max_history * 2:
                drop_ids = self._task_order[:-self._max_history]
                self._task_order = self._task_order[-self._max_history:]
                for did in drop_ids:
                    self._tasks.pop(did, None)
            self._save_locked()
            return dict(task)

    def poll_next(self, hostname: str, current_task_id: Optional[str] = None) -> tuple[Optional[dict[str, Any]], list[str]]:
        with self._lock:
            self._worker["hostname"] = hostname
            self._worker["last_seen"] = time.time()
            self._worker["current_task_id"] = current_task_id

            cancelled = list(self._cancelled_ids)
            next_task = None
            for tid in self._task_order:
                t = self._tasks.get(tid)
                if t and t["status"] == "pending":
                    t["status"] = "running"
                    t["started_at"] = time.time()
                    next_task = dict(t)
                    self._save_locked()
                    break
            return next_task, cancelled

    def set_progress_msg_id(self, task_id: str, msg_id: int) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task:
                task["progress_msg_id"] = msg_id
                self._save_locked()

    def update_progress(self, task_id: str, line: str) -> Optional[dict[str, Any]]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            clean = line.strip()
            if clean:
                lines = task.setdefault("progress_lines", [])
                if not lines or lines[-1] != clean:
                    lines.append(clean)
                    if len(lines) > 15:
                        task["progress_lines"] = lines[-15:]
                    self._save_locked()
            return dict(task)

    def report(
        self,
        *,
        task_id: str,
        status: str,
        output: str = "",
        error: str = "",
    ) -> Optional[dict[str, Any]]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            if status in ("done", "failed", "cancelled"):
                task["status"] = status
                task["finished_at"] = time.time()
                task["output"] = output
                task["error"] = error
                self._cancelled_ids.discard(task_id)
                if self._worker.get("current_task_id") == task_id:
                    self._worker["current_task_id"] = None
                self._save_locked()
            return dict(task)

    def cancel(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return None
            if task["status"] == "pending":
                task["status"] = "cancelled"
                task["finished_at"] = time.time()
                task["error"] = "Đã hủy theo yêu cầu."
                self._save_locked()
                return dict(task)
            if task["status"] == "running":
                self._cancelled_ids.add(task_id)
                return dict(task)
            return dict(task)

    def get_task(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            t = self._tasks.get(task_id)
            return dict(t) if t else None

    def list_recent(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            ids = list(reversed(self._task_order[-limit:]))
            return [dict(self._tasks[tid]) for tid in ids if tid in self._tasks]

    def get_worker_status(self) -> dict[str, Any]:
        with self._lock:
            last_seen = self._worker["last_seen"]
            age = (time.time() - last_seen) if last_seen > 0 else None
            online = age is not None and age <= WORKER_OFFLINE_THRESHOLD
            pending_count = sum(1 for t in self._tasks.values() if t["status"] == "pending")
            running_count = sum(1 for t in self._tasks.values() if t["status"] == "running")
            return {
                "online": online,
                "hostname": self._worker["hostname"],
                "last_seen": last_seen,
                "seconds_ago": round(age, 1) if age is not None else None,
                "current_task_id": self._worker["current_task_id"],
                "pending_count": pending_count,
                "running_count": running_count,
            }

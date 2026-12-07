import hmac
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from task_store import TaskStore

logger = logging.getLogger("BridgeServer")


def make_handler(
    store: TaskStore,
    bridge_secret: str,
    start_time: float,
    on_task_finished: Optional[Callable[[dict], None]] = None,
    on_task_progress: Optional[Callable[[dict], None]] = None,
    on_telegram_update: Optional[Callable[[dict], None]] = None,
    webhook_secret: str = "",
):
    class BridgeHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _is_authorized(self) -> bool:
            if not bridge_secret:
                return False
            provided = self.headers.get("X-Bridge-Secret", "").strip()
            return bool(provided) and hmac.compare_digest(provided, bridge_secret)

        def _read_json(self, max_bytes: int = 2 * 1024 * 1024) -> dict:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            if length > max_bytes:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()

        def do_GET(self):
            if self.path in ("/", "/health"):
                worker = store.get_worker_status()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "antigravity-remote-bot",
                        "uptime": round(time.time() - start_time, 1),
                        "worker": worker,
                    },
                )
                return

            if self.path == "/api/tasks":
                if not self._is_authorized():
                    self._send_json(401, {"error": "Unauthorized"})
                    return
                self._send_json(200, {"tasks": store.list_recent(20)})
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            if self.path == "/telegram-webhook":
                if not webhook_secret:
                    self._send_json(401, {"error": "Webhook secret not configured"})
                    return
                tg_sec = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "").strip()
                if not tg_sec or not hmac.compare_digest(tg_sec, webhook_secret):
                    self._send_json(401, {"error": "Invalid webhook secret"})
                    return
                try:
                    data = self._read_json()
                except ValueError:
                    self._send_json(413, {"error": "Payload too large"})
                    return
                except Exception:
                    self._send_json(400, {"error": "Invalid JSON"})
                    return
                if on_telegram_update:
                    try:
                        on_telegram_update(data)
                    except Exception as exc:
                        logger.error("Telegram update callback failed: %s", exc)
                self._send_json(200, {"ok": True})
                return

            if not self._is_authorized():
                self._send_json(401, {"error": "Unauthorized"})
                return

            try:
                data = self._read_json()
            except Exception:
                self._send_json(400, {"error": "Invalid JSON"})
                return

            if self.path == "/api/worker/poll":
                hostname = str(data.get("hostname") or "windows-pc")
                current_task_id = data.get("current_task_id")
                task, cancelled = store.poll_next(
                    hostname=hostname,
                    current_task_id=current_task_id,
                )
                self._send_json(
                    200,
                    {
                        "task": task,
                        "cancelled_task_ids": cancelled,
                    },
                )
                return

            if self.path == "/api/worker/report":
                task_id = str(data.get("task_id") or "").strip()
                status = str(data.get("status") or "").strip()
                output = str(data.get("output") or "")
                error = str(data.get("error") or "")
                if not task_id or status not in ("done", "failed", "cancelled", "progress"):
                    self._send_json(400, {"error": "Invalid task_id or status"})
                    return

                if status == "progress":
                    task = store.update_progress(task_id, output)
                    if task and on_task_progress:
                        try:
                            on_task_progress(task)
                        except Exception as exc:
                            logger.error("Progress callback failed: %s", exc)
                    self._send_json(200, {"ok": True})
                    return

                task = store.report(
                    task_id=task_id,
                    status=status,
                    output=output,
                    error=error,
                )
                if not task:
                    self._send_json(404, {"error": "Task not found"})
                    return

                if on_task_finished:
                    try:
                        on_task_finished(task)
                    except Exception as exc:
                        logger.error("Notify callback failed: %s", exc)

                self._send_json(200, {"ok": True, "task": task})
                return

            self._send_json(404, {"error": "Not found"})

        def log_message(self, format, *args):
            pass

    return BridgeHandler


def start_bridge_server(
    port: int,
    store: TaskStore,
    bridge_secret: str,
    on_task_finished: Optional[Callable[[dict], None]] = None,
    on_task_progress: Optional[Callable[[dict], None]] = None,
    on_telegram_update: Optional[Callable[[dict], None]] = None,
    webhook_secret: str = "",
) -> ThreadingHTTPServer:
    start_time = time.time()
    handler_cls = make_handler(
        store=store,
        bridge_secret=bridge_secret,
        start_time=start_time,
        on_task_finished=on_task_finished,
        on_task_progress=on_task_progress,
        on_telegram_update=on_telegram_update,
        webhook_secret=webhook_secret,
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Bridge & Health HTTP server listening on 0.0.0.0:%s", port)
    return server

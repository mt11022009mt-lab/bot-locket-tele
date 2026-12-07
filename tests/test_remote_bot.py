import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import bot  # noqa: E402
from bridge_server import start_bridge_server  # noqa: E402
from status_checker import check_single_service  # noqa: E402
from task_store import TaskStore  # noqa: E402
from worker import find_codex_executable, resolve_project_path, run_shell_task  # noqa: E402


class TestTaskStore(unittest.TestCase):
    def test_enqueue_poll_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "tasks.json"
            store = TaskStore(state_file=state_file)
            task = store.enqueue(
                chat_id=111,
                user_id=222,
                kind="agent",
                project="zalo",
                prompt="Fix bug A",
            )
            self.assertEqual(task["status"], "pending")

            polled, cancelled = store.poll_next(hostname="MY-PC")
            self.assertIsNotNone(polled)
            self.assertEqual(polled["id"], task["id"])
            self.assertEqual(polled["status"], "running")
            self.assertEqual(cancelled, [])

            done = store.report(task_id=task["id"], status="done", output="Fixed!")
            self.assertEqual(done["status"], "done")
            self.assertEqual(done["output"], "Fixed!")

            # Reload persistence
            store2 = TaskStore(state_file=state_file)
            loaded = store2.get_task(task["id"])
            self.assertEqual(loaded["status"], "done")

    def test_cancel_pending_and_running(self):
        store = TaskStore()
        t1 = store.enqueue(chat_id=1, user_id=1, kind="shell", project="tele", prompt="dir")
        c1 = store.cancel(t1["id"])
        self.assertEqual(c1["status"], "cancelled")

        t2 = store.enqueue(chat_id=1, user_id=1, kind="agent", project="tele", prompt="test")
        store.poll_next(hostname="PC")
        store.cancel(t2["id"])
        _, cancelled = store.poll_next(hostname="PC")
        self.assertIn(t2["id"], cancelled)


class TestBridgeServer(unittest.TestCase):
    def test_health_auth_poll_report(self):
        store = TaskStore()
        notified = []
        server = start_bridge_server(
            port=0,
            store=store,
            bridge_secret="super-secret",
            on_task_finished=lambda t: notified.append(t),
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(f"{base}/health")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["status"], "ok")

                # Wrong secret -> 401
                r_bad = client.post(
                    f"{base}/api/worker/poll",
                    headers={"X-Bridge-Secret": "wrong"},
                    json={"hostname": "PC"},
                )
                self.assertEqual(r_bad.status_code, 401)

                task = store.enqueue(
                    chat_id=10, user_id=20, kind="shell", project="tele", prompt="echo hi"
                )
                r_poll = client.post(
                    f"{base}/api/worker/poll",
                    headers={"X-Bridge-Secret": "super-secret"},
                    json={"hostname": "PC"},
                )
                self.assertEqual(r_poll.status_code, 200)
                self.assertEqual(r_poll.json()["task"]["id"], task["id"])

                r_rep = client.post(
                    f"{base}/api/worker/report",
                    headers={"X-Bridge-Secret": "super-secret"},
                    json={"task_id": task["id"], "status": "done", "output": "hi"},
                )
                self.assertEqual(r_rep.status_code, 200)
                self.assertEqual(len(notified), 1)
                self.assertEqual(notified[0]["output"], "hi")
        finally:
            server.shutdown()
            server.server_close()


class TestStatusChecker(unittest.TestCase):
    def test_supabase_401_is_healthy_and_540_is_down(self):
        async def _run():
            mock_client = MagicMock(spec=httpx.AsyncClient)
            resp_401 = MagicMock(status_code=401)
            mock_client.get = AsyncMock(return_value=resp_401)
            res_ok = await check_single_service(
                mock_client,
                {"key": "supabase", "label": "Supabase", "url": "https://x.supabase.co", "type": "supabase"},
            )
            self.assertTrue(res_ok["ok"])

            resp_540 = MagicMock(status_code=540)
            mock_client.get = AsyncMock(return_value=resp_540)
            res_paused = await check_single_service(
                mock_client,
                {"key": "supabase", "label": "Supabase", "url": "https://x.supabase.co", "type": "supabase"},
            )
            self.assertFalse(res_paused["ok"])

        asyncio.run(_run())


class TestBotSecurityAndHelpers(unittest.TestCase):
    def test_authorization_requires_non_empty_allowed_ids(self):
        with patch.object(bot, "ALLOWED_USER_IDS", set()):
            self.assertFalse(bot.is_authorized(123456))
        with patch.object(bot, "ALLOWED_USER_IDS", {123456}):
            self.assertTrue(bot.is_authorized(123456))
            self.assertFalse(bot.is_authorized(999999))

    def test_split_message(self):
        long_text = "\n".join(["line " + ("x" * 90) for _ in range(60)])
        chunks = bot.split_message(long_text, max_len=1000)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1000)

    def test_shutdown_confirm_callback_enqueues_shell_task(self):
        async def _run():
            fresh_store = TaskStore()
            query = MagicMock()
            query.from_user.id = 5678948474
            query.data = "sys:shutdown_confirm"
            query.message.chat_id = 5678948474
            query.answer = AsyncMock()
            query.edit_message_text = AsyncMock()
            update = MagicMock()
            update.callback_query = query

            with patch.object(bot, "ALLOWED_USER_IDS", {5678948474}), patch.object(bot, "STORE", fresh_store):
                await bot.project_callback(update, MagicMock())
                recent = fresh_store.list_recent(1)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0]["kind"], "shell")
                self.assertEqual(recent[0]["prompt"], "shutdown /s /t 15")

        asyncio.run(_run())


class TestWorkerHelpers(unittest.TestCase):
    def test_resolve_project_and_shell(self):
        p = resolve_project_path("tele")
        self.assertTrue(p.exists())
        status, out, err = run_shell_task("Write-Output 'ok_worker_test'", p)
        self.assertEqual(status, "done")
        self.assertIn("ok_worker_test", out)
        self.assertEqual(err, "")
        self.assertIsNotNone(find_codex_executable())


if __name__ == "__main__":
    unittest.main(verbosity=2)

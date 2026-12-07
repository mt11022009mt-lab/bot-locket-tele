import asyncio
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
from agy_bridge import (  # noqa: E402
    TranscriptWatcher,
    find_newly_modified_scratch_files,
    list_recent_conversations,
)
from bridge_server import start_bridge_server  # noqa: E402
from config import LIVE_SERVICES  # noqa: E402
from status_checker import check_single_service  # noqa: E402
from task_store import TaskStore  # noqa: E402
from worker import (  # noqa: E402
    find_codex_executable,
    parse_codex_json_event,
    resolve_workspace_path,
    run_shell_task,
)


class TestTaskStore(unittest.TestCase):
    def test_enqueue_poll_progress_and_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "tasks.json"
            store = TaskStore(state_file=state_file)
            task = store.enqueue(
                chat_id=111,
                user_id=222,
                kind="agent",
                project="scratch",
                prompt="Fix bug A",
            )
            self.assertEqual(task["status"], "pending")

            polled, cancelled = store.poll_next(hostname="MY-PC")
            self.assertIsNotNone(polled)
            self.assertEqual(polled["id"], task["id"])
            self.assertEqual(polled["status"], "running")
            self.assertEqual(cancelled, [])

            updated = store.update_progress(task["id"], "🔧 Đang chạy: npm test")
            self.assertEqual(updated["progress_lines"], ["🔧 Đang chạy: npm test"])

            done = store.report(task_id=task["id"], status="done", output="Fixed!")
            self.assertEqual(done["status"], "done")
            self.assertEqual(done["output"], "Fixed!")

            store2 = TaskStore(state_file=state_file)
            loaded = store2.get_task(task["id"])
            self.assertEqual(loaded["status"], "done")

    def test_cancel_pending_and_running(self):
        store = TaskStore()
        t1 = store.enqueue(chat_id=1, user_id=1, kind="shell", project="scratch", prompt="dir")
        c1 = store.cancel(t1["id"])
        self.assertEqual(c1["status"], "cancelled")

        t2 = store.enqueue(chat_id=1, user_id=1, kind="agent", project="scratch", prompt="test")
        store.poll_next(hostname="PC")
        store.cancel(t2["id"])
        _, cancelled = store.poll_next(hostname="PC")
        self.assertIn(t2["id"], cancelled)


class TestBridgeServer(unittest.TestCase):
    def test_health_auth_poll_progress_and_report(self):
        store = TaskStore()
        notified = []
        progressed = []
        tg_updates = []
        server = start_bridge_server(
            port=0,
            store=store,
            bridge_secret="super-secret",
            on_task_finished=lambda t: notified.append(t),
            on_task_progress=lambda t: progressed.append(t),
            on_telegram_update=lambda u: tg_updates.append(u),
            webhook_secret="wh-sec",
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(f"{base}/health")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["status"], "ok")

                r_bad = client.post(
                    f"{base}/api/worker/poll",
                    headers={"X-Bridge-Secret": "wrong"},
                    json={"hostname": "PC"},
                )
                self.assertEqual(r_bad.status_code, 401)

                task = store.enqueue(
                    chat_id=10, user_id=20, kind="shell", project="scratch", prompt="echo hi"
                )
                r_poll = client.post(
                    f"{base}/api/worker/poll",
                    headers={"X-Bridge-Secret": "super-secret"},
                    json={"hostname": "PC"},
                )
                self.assertEqual(r_poll.status_code, 200)
                self.assertEqual(r_poll.json()["task"]["id"], task["id"])

                r_prog = client.post(
                    f"{base}/api/worker/report",
                    headers={"X-Bridge-Secret": "super-secret"},
                    json={"task_id": task["id"], "status": "progress", "output": "🧠 Step 1"},
                )
                self.assertEqual(r_prog.status_code, 200)
                self.assertEqual(len(progressed), 1)

                r_rep = client.post(
                    f"{base}/api/worker/report",
                    headers={"X-Bridge-Secret": "super-secret"},
                    json={"task_id": task["id"], "status": "done", "output": "hi"},
                )
                self.assertEqual(r_rep.status_code, 200)
                self.assertEqual(len(notified), 1)
                self.assertEqual(notified[0]["output"], "hi")

                r_wh_bad = client.post(
                    f"{base}/telegram-webhook",
                    headers={"X-Telegram-Bot-Api-Secret-Token": "bad"},
                    json={"update_id": 1},
                )
                self.assertEqual(r_wh_bad.status_code, 401)

                r_wh_ok = client.post(
                    f"{base}/telegram-webhook",
                    headers={"X-Telegram-Bot-Api-Secret-Token": "wh-sec"},
                    json={"update_id": 2},
                )
                self.assertEqual(r_wh_ok.status_code, 200)
                self.assertEqual(tg_updates, [{"update_id": 2}])
        finally:
            server.shutdown()
            server.server_close()


class TestConfigAndStatus(unittest.TestCase):
    def test_only_zalo_and_web_br34_configured(self):
        keys = [s["key"] for s in LIVE_SERVICES]
        self.assertEqual(keys, ["zalo", "web"])

    def test_zalo_health_parse(self):
        async def _run():
            mock_client = MagicMock(spec=httpx.AsyncClient)
            resp = MagicMock(status_code=200)
            resp.json.return_value = {"botStatus": "running", "groups": 2, "uptime": 120}
            mock_client.get = AsyncMock(return_value=resp)
            res = await check_single_service(
                mock_client,
                {"key": "zalo", "label": "Zalo", "url": "https://x/health", "type": "zalo_health"},
            )
            self.assertTrue(res["ok"])
            self.assertIn("2 nhóm", res["detail"])

        asyncio.run(_run())

    def test_extract_attachment_document_and_photo(self):
        msg_doc = MagicMock()
        msg_doc.document.file_id = "doc123"
        msg_doc.document.file_name = "session.json"
        msg_doc.photo = []
        att_doc = bot.extract_attachment(msg_doc)
        self.assertEqual(att_doc, {"file_id": "doc123", "file_name": "session.json"})

        msg_photo = MagicMock()
        msg_photo.document = None
        ph = MagicMock()
        ph.file_id = "ph999"
        ph.file_unique_id = "u999"
        msg_photo.photo = [ph]
        att_ph = bot.extract_attachment(msg_photo)
        self.assertEqual(att_ph, {"file_id": "ph999", "file_name": "photo_u999.jpg"})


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
                await bot.callback_router(update, MagicMock())
                recent = fresh_store.list_recent(1)
                self.assertEqual(len(recent), 1)
                self.assertEqual(recent[0]["kind"], "shell")
                self.assertEqual(recent[0]["prompt"], "shutdown /s /t 15")

        asyncio.run(_run())

    def test_extract_attachment_document_and_photo(self):
        msg_doc = MagicMock()
        msg_doc.document.file_id = "doc123"
        msg_doc.document.file_name = "session.json"
        msg_doc.photo = []
        att_doc = bot.extract_attachment(msg_doc)
        self.assertEqual(att_doc, {"file_id": "doc123", "file_name": "session.json"})

        msg_photo = MagicMock()
        msg_photo.document = None
        ph = MagicMock()
        ph.file_id = "ph999"
        ph.file_unique_id = "u999"
        msg_photo.photo = [ph]
        att_ph = bot.extract_attachment(msg_photo)
        self.assertEqual(att_ph, {"file_id": "ph999", "file_name": "photo_u999.jpg"})


class TestWorkerHelpers(unittest.TestCase):
    def test_resolve_workspace_and_shell(self):
        p = resolve_workspace_path()
        self.assertTrue(p.exists())
        status, out, err = run_shell_task("Write-Output 'ok_worker_test'", p)
        self.assertEqual(status, "done")
        self.assertIn("ok_worker_test", out)
        self.assertEqual(err, "")
        self.assertIsNotNone(find_codex_executable())

    def test_parse_codex_json_event(self):
        prog, msg = parse_codex_json_event('{"type":"thread.started","thread_id":"abc"}')
        self.assertIn("Khởi tạo", prog)
        self.assertIsNone(msg)

        prog2, msg2 = parse_codex_json_event(
            '{"type":"item.completed","item":{"type":"agent_message","text":"Xong rồi"}}'
        )
        self.assertIn("Xong rồi", prog2)
        self.assertEqual(msg2, "Xong rồi")

    def test_list_recent_conversations_reads_real_or_empty(self):
        convs = list_recent_conversations(limit=5)
        self.assertIsInstance(convs, list)
        self.assertLessEqual(len(convs), 5)
        for c in convs:
            self.assertIn("short_id", c)
            self.assertIn("title", c)
            self.assertIn("messages", c)

    def test_transcript_watcher_emits_only_new_model_replies(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp)
            log_dir = brain / "conv-12345678" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            log_file = log_dir / "transcript.jsonl"
            log_file.write_text(
                json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "hi"}) + "\n"
                + json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"}) + "\n",
                encoding="utf-8",
            )

            watcher = TranscriptWatcher(brain_dir=brain)
            self.assertEqual(watcher.poll_new_replies(), [])

            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": ""}) + "\n")
                f.write(json.dumps({"source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "tool noise"}) + "\n")
                f.write(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "new reply!"}) + "\n")

            replies = watcher.poll_new_replies()
            self.assertEqual(replies, [("conv-123", "new reply!")])

    def test_find_newly_modified_scratch_files_filters_by_time_and_ext(self):
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            old_f = Path(tmp) / "old.txt"
            old_f.write_text("old", encoding="utf-8")
            since = _time.time() + 0.05
            _time.sleep(0.1)
            new_f = Path(tmp) / "new.txt"
            new_f.write_text("new", encoding="utf-8")
            exe_f = Path(tmp) / "app.exe"
            exe_f.write_bytes(b"MZ")

            with patch("agy_bridge.DEFAULT_SCRATCH_ROOT", tmp):
                found = find_newly_modified_scratch_files(since_ts=since, limit=5)
                self.assertEqual([p.resolve() for p in found], [new_f.resolve()])


if __name__ == "__main__":
    unittest.main(verbosity=2)

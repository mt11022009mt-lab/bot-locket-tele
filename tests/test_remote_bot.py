"""Test suite cho Antigravity Remote Telegram Bot.

Chạy: python -m unittest discover -s tests -v
Các module phụ thuộc máy Windows (telegram, httpx, config env) được import
an toàn: nếu thiếu thư viện hoặc môi trường thì test tương ứng bị skip.
"""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _try_import(name: str):
    try:
        return __import__(name)
    except Exception:
        return None


agy_bridge = _try_import("agy_bridge")
worker = _try_import("worker")


# -------------------------------------------------------------
# agy_bridge: text cleaning, trạng thái theo dõi, watcher lọc phiên
# -------------------------------------------------------------


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi (thiếu httpx?)")
class TestCleanUserText(unittest.TestCase):
    def test_removes_user_request_tags(self):
        cleaned = agy_bridge._clean_user_text("<USER_REQUEST>Sửa lỗi bot\nngay</USER_REQUEST>")
        self.assertEqual(cleaned, "Sửa lỗi bot ngay")

    def test_plain_text_unchanged(self):
        self.assertEqual(agy_bridge._clean_user_text("hello world"), "hello world")

    def test_joins_lines(self):
        self.assertEqual(agy_bridge._clean_user_text("a\n\nb"), "a b")


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi")
class TestFollowState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        patcher = mock.patch.object(agy_bridge, "ACTIVE_CONV_FILE", self.tmp_path / "agy_active_conv.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_default_state_is_auto(self):
        self.assertEqual(agy_bridge.get_active_conv_id(), "")
        self.assertTrue(agy_bridge.is_follow_auto())

    def test_set_active_conv_id_pins(self):
        agy_bridge.set_active_conv_id("abc12345-def6-7890")
        self.assertEqual(agy_bridge.get_active_conv_id(), "abc12345-def6-7890")
        self.assertFalse(agy_bridge.is_follow_auto())

    def test_set_follow_auto_resets(self):
        agy_bridge.set_active_conv_id("xyz")
        agy_bridge.set_follow_auto()
        self.assertEqual(agy_bridge.get_active_conv_id(), "")
        self.assertTrue(agy_bridge.is_follow_auto())

    def test_state_file_persists(self):
        agy_bridge.set_active_conv_id("persist-id")
        data = json.loads((self.tmp_path / "agy_active_conv.json").read_text(encoding="utf-8"))
        self.assertEqual(data["active_conv_id"], "persist-id")
        self.assertFalse(data["auto"])


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi")
class TestTranscriptWatcherFiltering(unittest.TestCase):
    """Watcher chỉ trả về câu trả lời MODEL/PLANNER_RESPONSE/DONE của đúng phiên đang theo dõi."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name)
        patcher = mock.patch.object(agy_bridge, "ACTIVE_CONV_FILE", self.brain / "agy_active_conv.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

        self.conv_a = self._make_conv("aaaaaaaa-1111-2222-3333-444444444444")
        self.conv_b = self._make_conv("bbbbbbbb-1111-2222-3333-444444444444")

    def _make_conv(self, conv_id: str) -> Path:
        log_dir = self.brain / conv_id / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        p = log_dir / "transcript.jsonl"
        self._append(p, {"type": "USER_INPUT", "content": f"<USER_REQUEST>Init {conv_id[:4]}</USER_REQUEST>"})
        return p

    @staticmethod
    def _append(path: Path, obj: dict) -> None:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _watcher(self) -> "agy_bridge.TranscriptWatcher":
        w = agy_bridge.TranscriptWatcher(brain_dir=self.brain)
        w.poll_new_replies()  # init: snapshot offset, không trả gì
        return w

    def test_only_followed_conversation_replies(self):
        agy_bridge.set_active_conv_id("aaaaaaaa-1111-2222-3333-444444444444")
        watcher = self._watcher()

        self._append(self.conv_a, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Trả lời phiên A"})
        self._append(self.conv_b, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Trả lời phiên B - phải bị lọc"})

        replies = watcher.poll_new_replies()
        self.assertEqual(len(replies), 1)
        self.assertTrue(replies[0][1].startswith("Trả lời phiên A"))

    def test_filters_non_model_events(self):
        agy_bridge.set_active_conv_id("aaaaaaaa-1111-2222-3333-444444444444")
        watcher = self._watcher()

        self._append(self.conv_a, {"source": "TOOL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "tool noise"})
        self._append(self.conv_a, {"source": "MODEL", "type": "OTHER", "status": "DONE", "content": "other type"})
        self._append(self.conv_a, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "STREAMING", "content": "chưa xong"})

        replies = watcher.poll_new_replies()
        self.assertEqual(replies, [])

    def test_pin_then_auto_tracks_newest_user_input(self):
        agy_bridge.set_follow_auto()
        watcher = self._watcher()

        self._append(self.conv_a, {"type": "USER_INPUT", "content": "<USER_REQUEST>Viết test</USER_REQUEST>"})
        self._append(self.conv_a, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Đã xong phiên A"})

        replies = watcher.poll_new_replies()
        self.assertEqual(len(replies), 1)
        self.assertIn("Đã xong phiên A", replies[0][1])
        # Chế độ auto phải tự bám theo đúng phiên vừa phát sinh USER_INPUT
        self.assertEqual(agy_bridge.get_active_conv_id(), "aaaaaaaa-1111-2222-3333-444444444444")

    def test_new_conversation_does_not_leak_when_pinned(self):
        agy_bridge.set_active_conv_id("aaaaaaaa-1111-2222-3333-444444444444")
        watcher = self._watcher()
        conv_c = self._make_conv("cccccccc-1111-2222-3333-444444444444")

        self._append(conv_c, {"type": "USER_INPUT", "content": "<USER_REQUEST>Phiên khác</USER_REQUEST>"})
        self._append(conv_c, {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Spam không mong muốn"})

        replies = watcher.poll_new_replies()
        self.assertEqual(replies, [])


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi")
class TestListRecentConversations(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        log_dir = self.brain / "dddddddd-1111-2222-3333-444444444444" / ".system_generated" / "logs"
        log_dir.mkdir(parents=True)
        entries = [
            {"type": "USER_INPUT", "content": "<USER_REQUEST>Sửa bug đăng nhập</USER_REQUEST>"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Đã sửa xong bug đăng nhập."},
        ]
        with open(log_dir / "transcript.jsonl", "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")

    def test_lists_conversation_with_title_and_messages(self):
        with mock.patch.object(agy_bridge, "ANTIGRAVITY_BRAIN_DIR", self.brain):
            convs = agy_bridge.list_recent_conversations(limit=5)
        self.assertEqual(len(convs), 1)
        self.assertEqual(convs[0]["id"], "dddddddd-1111-2222-3333-444444444444")
        self.assertIn("Sửa bug đăng nhập", convs[0]["title"])
        roles = [m["role"] for m in convs[0]["messages"]]
        self.assertEqual(roles, ["user", "anti"])

    def test_missing_brain_dir_returns_empty(self):
        with mock.patch.object(agy_bridge, "ANTIGRAVITY_BRAIN_DIR", Path(self._tmp.name) / "nope"):
            self.assertEqual(agy_bridge.list_recent_conversations(limit=5), [])


# -------------------------------------------------------------
# worker: mọi luồng văn bản/ảnh bắn thẳng vào Antigravity, bỏ Codex
# -------------------------------------------------------------


@unittest.skipIf(worker is None, "worker import lỗi")
class TestWorkerRouting(unittest.TestCase):
    def _task(self, kind: str, prompt: str = "Việc cần làm") -> dict:
        return {
            "id": "t1",
            "chat_id": 111,
            "user_id": 222,
            "kind": kind,
            "project": "scratch",
            "prompt": prompt,
            "attachments": [],
            "status": "running",
            "created_at": 0,
            "started_at": None,
            "finished_at": None,
            "progress_msg_id": None,
            "progress_lines": [],
            "output": "",
            "error": "",
        }

    def test_no_codex_left_in_worker(self):
        src = (PROJECT_ROOT / "worker.py").read_text(encoding="utf-8")
        self.assertNotIn("codex", src.lower())
        self.assertNotIn("find_codex_executable", src)
        self.assertNotIn("parse_codex_json_event", src)

    def test_plain_text_goes_to_antigravity_window(self):
        with mock.patch.object(worker, "send_prompt_to_antigravity", return_value="ok") as m:
            status, output, _ = worker.execute_task(self._task("agy_send", "Xin chào Anti"))
        self.assertEqual(status, "done")
        m.assert_called_once()
        self.assertEqual(m.call_args.args[1], "Xin chào Anti")

    def test_unknown_kind_defaults_to_antigravity(self):
        with mock.patch.object(worker, "send_prompt_to_antigravity", return_value="ok") as m:
            status, _, _ = worker.execute_task(self._task("anything_else", "Làm việc này"))
        self.assertEqual(status, "done")
        m.assert_called_once()

    def test_attachment_paths_forwarded_to_antigravity(self):
        att_path = Path("C:/tmp/_tele_uploads/anh.jpg")
        with mock.patch.object(worker, "send_prompt_to_antigravity", return_value="ok") as m, \
                mock.patch.object(worker, "download_telegram_attachments", return_value=[att_path]):
            status, _, _ = worker.execute_task({**self._task("agy_send", "Nhận ảnh"), "attachments": [{"file_id": "f", "file_name": "anh.jpg"}]})
        self.assertEqual(status, "done")
        self.assertEqual(m.call_args.kwargs.get("attachment_paths"), [att_path])

    def test_agy_follow_pins_conversation(self):
        with mock.patch.object(worker, "set_active_conv_id") as m, \
                mock.patch.object(worker, "set_agy_sync_enabled") as ms:
            status, output, _ = worker.execute_task(self._task("agy_follow", "abcd1234-full-id"))
        self.assertEqual(status, "done")
        m.assert_called_once_with("abcd1234-full-id")
        ms.assert_called_once_with(True)

    def test_agy_follow_auto_mode(self):
        with mock.patch.object(worker, "set_follow_auto") as m:
            status, _, _ = worker.execute_task(self._task("agy_follow", "__auto__"))
        self.assertEqual(status, "done")
        m.assert_called_once()

    def test_agy_unfollow(self):
        with mock.patch.object(worker, "set_follow_auto") as m:
            status, _, _ = worker.execute_task(self._task("agy_unfollow"))
        self.assertEqual(status, "done")
        m.assert_called_once()

    def test_agy_sync_on_off(self):
        with mock.patch.object(worker, "set_agy_sync_enabled", return_value=True) as m:
            status, output, _ = worker.execute_task(self._task("agy_sync", "on"))
        self.assertEqual(status, "done")
        m.assert_called_once_with(True)

        with mock.patch.object(worker, "is_agy_sync_enabled", return_value=True), \
                mock.patch.object(worker, "set_agy_sync_enabled", return_value=False) as mt:
            s2, o2, _ = worker.execute_task(self._task("agy_sync", "toggle"))
        self.assertEqual(s2, "done")
        mt.assert_called_once_with(False)

    def test_focus_ps_has_no_double_braces(self):
        self.assertNotIn("{{", agy_bridge._FOCUS_ANTIGRAVITY_PS)
        self.assertNotIn("}}", agy_bridge._FOCUS_ANTIGRAVITY_PS)

    def test_focus_auto_launches_antigravity_when_closed(self):
        fake_exe = Path(r"C:\fake\Antigravity.exe")
        with mock.patch.object(agy_bridge, "_run_ps", side_effect=[(2, "", "not open"), (0, "", "")]) as m_ps, \
                mock.patch.object(agy_bridge, "_find_antigravity_exe", return_value=fake_exe), \
                mock.patch.object(agy_bridge.subprocess, "Popen") as m_popen, \
                mock.patch.object(agy_bridge.time, "sleep"):
            agy_bridge.focus_antigravity_window()
        m_popen.assert_called_once()
        self.assertEqual(m_ps.call_count, 2)

    def test_screen_task_sends_photo(self):
        fake_shot = Path("fake.png")
        with mock.patch.object(worker, "capture_screen_to_file", return_value=fake_shot), \
                mock.patch.object(worker, "send_photo_to_telegram") as m, \
                mock.patch.object(Path, "unlink"):
            status, output, _ = worker.execute_task(self._task("screen"))
        self.assertEqual(status, "done")
        m.assert_called_once()

    def test_shell_task_runs_powershell_with_no_window_flag(self):
        fake = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(worker.subprocess, "run", return_value=fake) as m:
            status, output, _ = worker.execute_task(self._task("shell", "echo hi"))
        self.assertEqual(status, "done")
        self.assertEqual(m.call_args.kwargs.get("creationflags"), worker.CREATE_NO_WINDOW)

    def test_agy_quota_and_onluyen_tasks(self):
        with mock.patch.object(worker, "check_antigravity_quota", return_value="quota ok") as mq:
            s1, o1, _ = worker.execute_task(self._task("agy_quota"))
        self.assertEqual(s1, "done")
        self.assertEqual(o1, "quota ok")
        mq.assert_called_once()

        with mock.patch.object(worker, "check_onluyen_via_cdp", return_value="onluyen ok") as mo:
            s2, o2, _ = worker.execute_task(self._task("onluyen_check"))
        self.assertEqual(s2, "done")
        self.assertEqual(o2, "onluyen ok")
        mo.assert_called_once()

        with mock.patch.object(worker, "solve_onluyen_via_cdp", return_value="solved ok") as ms:
            s3, o3, _ = worker.execute_task(self._task("onluyen_solve"))
        self.assertEqual(s3, "done")
        self.assertEqual(o3, "solved ok")
        ms.assert_called_once()

    def test_onluyen_zero_unanswered_modal_guard(self):
        onluyen_auto = _try_import("onluyen_auto")
        if onluyen_auto is None:
            self.skipTest("onluyen_auto import lỗi")
        self.assertTrue(onluyen_auto.is_zero_unanswered_modal("Bạn còn 0 câu chưa làm. Chắc chắn nộp bài?"))
        self.assertTrue(onluyen_auto.is_zero_unanswered_modal("Số câu chưa làm: 0"))
        self.assertFalse(onluyen_auto.is_zero_unanswered_modal("Bạn còn 3 câu chưa làm. Chắc chắn nộp bài?"))
        self.assertFalse(onluyen_auto.is_zero_unanswered_modal("Bạn còn 10 câu chưa làm."))
        self.assertFalse(onluyen_auto.is_zero_unanswered_modal("Bạn có chắc chắn muốn nộp bài không?"))


# -------------------------------------------------------------
# bot: bỏ Codex & nút Tiến trình AI, có nút Theo dõi phiên này
# -------------------------------------------------------------


class TestBotSourceAndKeyboard(unittest.TestCase):
    BOT_SRC = (PROJECT_ROOT / "bot.py").read_text(encoding="utf-8")

    def test_no_codex_references_in_bot(self):
        self.assertNotIn("codex", self.BOT_SRC.lower())

    def test_progress_ai_button_removed(self):
        self.assertNotIn('["⚙️ Tiến trình AI"', self.BOT_SRC)
        self.assertNotIn('"⚙️ Tiến trình AI"]', self.BOT_SRC)

    def test_follow_button_present(self):
        self.assertIn("📌 Theo dõi phiên này", self.BOT_SRC)
        self.assertIn("agy:follow:", self.BOT_SRC)

    def test_main_keyboard_has_no_codex_or_progress_buttons(self):
        bot = _try_import("bot")
        if bot is None:
            self.skipTest("bot.py import lỗi (thiếu telegram?)")
        keyboard = bot.get_main_keyboard().keyboard
        flat = [btn.text if hasattr(btn, "text") else str(btn) for row in keyboard for btn in row]
        self.assertNotIn("⚙️ Tiến trình AI", flat)
        self.assertIn("🤖 Antigravity", flat)
        self.assertIn("📸 Chụp màn hình", flat)

    def test_agy_view_markup_has_follow_button(self):
        bot = _try_import("bot")
        if bot is None:
            self.skipTest("bot.py import lỗi (thiếu telegram?)")
        markup = bot.build_agy_view_markup("abcd1234")
        texts = [btn.text for row in markup.inline_keyboard for btn in row]
        datas = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("📌 Theo dõi phiên này", texts)
        self.assertIn("agy:follow:abcd1234", datas)


# -------------------------------------------------------------
# Sửa lỗi cửa sổ đen: mọi subprocess PowerShell phải có CREATE_NO_WINDOW
# -------------------------------------------------------------


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi")
class TestNoBlackWindow(unittest.TestCase):
    BRIDGE_SRC = (PROJECT_ROOT / "agy_bridge.py").read_text(encoding="utf-8")
    WORKER_SRC = (PROJECT_ROOT / "worker.py").read_text(encoding="utf-8")

    def test_bridge_subprocess_uses_create_no_window(self):
        self.assertIn("CREATE_NO_WINDOW", self.BRIDGE_SRC)
        # Mọi subprocess.run trong agy_bridge phải truyền creationflags
        for chunk in self.BRIDGE_SRC.split("subprocess.run"):
            if chunk.lstrip().startswith("("):
                call_head = chunk.split(")", 1)[0]
                if "creationflags" not in call_head:
                    # khối chuyển tiếp chuẩn của một lệnh gọi subprocess.run(...)
                    if "timeout=" in call_head or "capture_output" in call_head:
                        self.fail("subprocess.run thiếu creationflags=CREATE_NO_WINDOW trong agy_bridge.py")

    def test_worker_subprocess_uses_create_no_window(self):
        self.assertIn("CREATE_NO_WINDOW", self.WORKER_SRC)

    def test_run_ps_called_with_creationflags_kwarg(self):
        with mock.patch.object(agy_bridge.subprocess, "run") as m:
            m.return_value = mock.Mock(returncode=0, stdout="", stderr="")
            agy_bridge._run_ps("Write-Output hi")
        self.assertEqual(m.call_args.kwargs.get("creationflags"), agy_bridge.CREATE_NO_WINDOW)

    def test_capture_uses_pillow_or_hidden_ps(self):
        # Pillow ImageGrab ưu tiên; PowerShell fallback cũng phải chạy ẩn (đã test ở trên)
        has_pillow = agy_bridge.ImageGrab is not None
        if not has_pillow:
            self.assertIn("CREATE_NO_WINDOW", self.BRIDGE_SRC)


@unittest.skipIf(agy_bridge is None, "agy_bridge import lỗi")
class TestSecurityHardening(unittest.TestCase):
    def test_getfile_blocks_traversal_and_sensitive_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            safe = root / "notes.txt"
            env_f = root / ".env"
            key_f = root / "priv.key"
            chrome_cookie = root / ".chrome_debug" / "Default" / "Cookies"
            outside = root.parent / "outside.txt"

            self.assertTrue(agy_bridge.is_safe_getfile_path(safe, root))
            self.assertFalse(agy_bridge.is_safe_getfile_path(env_f, root))
            self.assertFalse(agy_bridge.is_safe_getfile_path(key_f, root))
            self.assertFalse(agy_bridge.is_safe_getfile_path(chrome_cookie, root))
            self.assertFalse(agy_bridge.is_safe_getfile_path(outside, root))

    def test_clipboard_paste_uses_base64_not_raw_interpolation(self):
        payload = "'; Remove-Item -Recurse C:\\; '"
        with mock.patch.object(agy_bridge, "_run_ps", return_value=(0, "", "")) as m:
            agy_bridge.focus_and_send_keys_to_antigravity(text_to_paste=payload, press_enter=True)
        ps_script = m.call_args.args[0]
        self.assertNotIn("Remove-Item", ps_script)
        self.assertIn("FromBase64String", ps_script)

    def test_bridge_server_rejects_empty_webhook_secret_and_adds_headers(self):
        bridge_server = _try_import("bridge_server")
        task_store = _try_import("task_store")
        httpx_mod = _try_import("httpx")
        if not (bridge_server and task_store and httpx_mod):
            self.skipTest("Thiếu dependency bridge_server/task_store/httpx")
        store = task_store.TaskStore()
        srv = bridge_server.start_bridge_server(
            port=0, store=store, bridge_secret="s", webhook_secret=""
        )
        port = srv.server_address[1]
        try:
            with httpx_mod.Client(timeout=5.0) as c:
                r_health = c.get(f"http://127.0.0.1:{port}/health")
                self.assertEqual(r_health.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(r_health.headers.get("Cache-Control"), "no-store")
                r_wh = c.post(f"http://127.0.0.1:{port}/telegram-webhook", json={"update_id": 1})
                self.assertEqual(r_wh.status_code, 401)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_unauthorized_user_gets_zero_replies(self):
        import asyncio
        bot = _try_import("bot")
        if bot is None:
            self.skipTest("bot.py import lỗi")

        async def _run():
            upd = mock.MagicMock()
            upd.effective_user.id = 999999999
            upd.message.reply_text = mock.AsyncMock()
            upd.callback_query.from_user.id = 999999999
            upd.callback_query.answer = mock.AsyncMock()

            with mock.patch.object(bot, "ALLOWED_USER_IDS", {5678948474}):
                await bot.deny_unauthorized(upd)
                await bot.myid_command(upd, mock.MagicMock())
                await bot.callback_router(upd, mock.MagicMock())

            upd.message.reply_text.assert_not_called()
            upd.callback_query.answer.assert_not_called()

        asyncio.run(_run())


class TestPcControlAndRetry(unittest.TestCase):
    def test_parse_coordinate_target_grid_percent_pixel_and_name(self):
        pc_control = _try_import("pc_control")
        if pc_control is None:
            self.skipTest("pc_control import lỗi")
        # Ô lưới A1 (1920x1080 -> 12x8 => cell 160x135, center = 80, 67)
        res_a1 = pc_control.parse_coordinate_target("a1", 1920, 1080)
        self.assertIsNotNone(res_a1)
        self.assertEqual((res_a1[0], res_a1[1]), (80, 67))
        # Phần trăm
        res_pct = pc_control.parse_coordinate_target("50% 50%", 1920, 1080)
        self.assertEqual((res_pct[0], res_pct[1]), (960, 540))
        # Pixel
        res_px = pc_control.parse_coordinate_target("320, 480", 1920, 1080)
        self.assertEqual((res_px[0], res_px[1]), (320, 480))
        # Tên nút -> None (sẽ tìm qua UIA)
        self.assertIsNone(pc_control.parse_coordinate_target("Đăng nhập", 1920, 1080))

    def test_resolve_app_target_urls_and_aliases(self):
        pc_control = _try_import("pc_control")
        if pc_control is None:
            self.skipTest("pc_control import lỗi")
        tgt, args = pc_control.resolve_app_target("https://youtube.com")
        self.assertEqual(tgt, "https://youtube.com")
        self.assertEqual(args, [])

        tgt2, _ = pc_control.resolve_app_target("youtube")
        self.assertEqual(tgt2, "https://www.youtube.com")

        tgt3, _ = pc_control.resolve_app_target("google.com")
        self.assertEqual(tgt3, "https://google.com")

    def test_send_prompt_retries_and_verifies_user_input(self):
        if agy_bridge is None:
            self.skipTest("agy_bridge import lỗi")
        with mock.patch.object(agy_bridge, "focus_antigravity_window"), \
                mock.patch.object(agy_bridge, "try_focus_agy_chat_input", return_value=False), \
                mock.patch.object(agy_bridge, "_click_agy_chat_box_fallback") as m_click, \
                mock.patch.object(agy_bridge, "focus_and_send_keys_to_antigravity") as m_send, \
                mock.patch.object(agy_bridge, "_snapshot_transcript_sizes", return_value={}), \
                mock.patch.object(agy_bridge, "_verify_prompt_delivered", side_effect=[False, True]), \
                mock.patch.object(agy_bridge, "capture_screen_to_file", return_value=Path("fake.png")), \
                mock.patch.object(agy_bridge, "send_photo_to_telegram"), \
                mock.patch.object(Path, "unlink"), \
                mock.patch.object(agy_bridge.time, "sleep"):
            out = agy_bridge.send_prompt_to_antigravity(123, "Test retry")
        self.assertIn("xác nhận", out.lower())
        self.assertEqual(m_send.call_count, 2)
        self.assertEqual(m_click.call_count, 2)

    def test_send_prompt_raises_when_all_3_attempts_unverified(self):
        if agy_bridge is None:
            self.skipTest("agy_bridge import lỗi")
        with mock.patch.object(agy_bridge, "focus_antigravity_window"), \
                mock.patch.object(agy_bridge, "try_focus_agy_chat_input", return_value=False), \
                mock.patch.object(agy_bridge, "_click_agy_chat_box_fallback"), \
                mock.patch.object(agy_bridge, "focus_and_send_keys_to_antigravity"), \
                mock.patch.object(agy_bridge, "_snapshot_transcript_sizes", return_value={}), \
                mock.patch.object(agy_bridge, "_verify_prompt_delivered", return_value=False), \
                mock.patch.object(agy_bridge, "capture_screen_to_file", return_value=Path("fake.png")), \
                mock.patch.object(agy_bridge, "send_photo_to_telegram"), \
                mock.patch.object(Path, "unlink"), \
                mock.patch.object(agy_bridge.time, "sleep"):
            with self.assertRaises(RuntimeError):
                agy_bridge.send_prompt_to_antigravity(123, "Fail all")

    def test_worker_routes_pc_control_tasks(self):
        if worker is None:
            self.skipTest("worker import lỗi")
        base = {
            "id": "p1",
            "chat_id": 111,
            "user_id": 222,
            "project": "scratch",
            "attachments": [],
        }
        with mock.patch.object(worker, "open_app", return_value="opened") as mo:
            s, o, _ = worker.execute_task({**base, "kind": "pc_open", "prompt": "chrome"})
            self.assertEqual((s, o), ("done", "opened"))
            mo.assert_called_once_with("chrome", chat_id=111)

        with mock.patch.object(worker, "click_target", return_value="clicked") as mc:
            s, o, _ = worker.execute_task({**base, "kind": "pc_click", "prompt": "F4"})
            self.assertEqual((s, o), ("done", "clicked"))
            mc.assert_called_once_with("F4", chat_id=111)

        with mock.patch.object(worker, "run_pc_macro", return_value="macro ok") as mm:
            s, o, _ = worker.execute_task({**base, "kind": "pc_macro", "prompt": "open notepad -> wait 1"})
            self.assertEqual((s, o), ("done", "macro ok"))
            mm.assert_called_once()

    def test_bot_main_keyboard_has_pc_control_button(self):
        bot = _try_import("bot")
        if bot is None:
            self.skipTest("bot.py import lỗi")
        kb = bot.get_main_keyboard().keyboard
        flat = [btn.text if hasattr(btn, "text") else str(btn) for row in kb for btn in row]
        self.assertIn("🖥️ Điều khiển PC", flat)
        pc_markup = bot.build_pc_control_markup()
        pc_texts = [btn.text for row in pc_markup.inline_keyboard for btn in row]
        self.assertIn("🕹️ Chạm màn hình Live", pc_texts)

    def test_live_remote_token_auth_and_worker_routing(self):
        live_remote = _try_import("live_remote")
        if live_remote is None or worker is None:
            self.skipTest("live_remote hoặc worker import lỗi")
        with mock.patch.object(worker.LIVE_MANAGER, "start", return_value={"url": "https://demo.trycloudflare.com/?t=abc", "expires_min": 30}):
            s, o, _ = worker.execute_task({"id": "l1", "chat_id": 1, "user_id": 2, "kind": "pc_live_start", "prompt": "", "attachments": []})
            self.assertEqual(s, "done")
            self.assertIn("https://demo.trycloudflare.com/?t=abc", o)
        with mock.patch.object(worker.LIVE_MANAGER, "stop", return_value="stopped"):
            s2, o2, _ = worker.execute_task({"id": "l2", "chat_id": 1, "user_id": 2, "kind": "pc_live_stop", "prompt": "", "attachments": []})
            self.assertEqual((s2, o2), ("done", "stopped"))


if __name__ == "__main__":
    unittest.main()

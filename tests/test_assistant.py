"""Messages Sentinel doesn't understand go to Claude (opt-in), locked down and capped per day."""

import _test_env  # noqa: F401  (isolates the event log)

import json
import types
import unittest
from unittest import mock

from sentinel.engine import assistant as am
from sentinel.engine.assistant import Assistant, build_command, build_context, split_command
from sentinel.engine.commands import parse_feature_toggle
from sentinel.notifications.telegram_notifier import TelegramNotifier


def _ok(result="It was quiet out back."):
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({"result": result, "is_error": False,
                                                                  "usage": {"input_tokens": 900, "output_tokens": 40}}),
                                 stderr="")


class TestLookingAtAPhoto(unittest.TestCase):
    def test_one_chosen_photo_goes_in_on_standard_input_with_no_tools(self):
        lines = [json.dumps({"type": "system"}), "not json", json.dumps({"type": "result", "result": '{"items": []}',
                                                                         "is_error": False, "usage": {}})]
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return types.SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")
        with mock.patch.object(am, "find_claude", return_value="/usr/bin/claude"):
            a = Assistant({"assistant_enabled": True}, run=run)
            self.assertEqual(a.look("SYSTEM", "What is kept here?", b"\xff\xd8jpeg", "things photo"), '{"items": []}')
            cmd, kw = calls[0]
            self.assertEqual(cmd[cmd.index("--tools") + 1], "")  # still no tools
            self.assertEqual(cmd[cmd.index("--input-format") + 1], "stream-json")
            self.assertNotIn("What is kept here?", cmd)  # the question goes with the photo
            sent = json.loads(kw["input"])["message"]["content"]
            self.assertEqual([part["type"] for part in sent], ["image", "text"])
            self.assertEqual(sent[0]["source"]["media_type"], "image/jpeg")
            self.assertIsNone(Assistant({}, run=run).look("S", "P", b"x", "things photo"))  # opt-in, like everything
            self.assertEqual(len(calls), 1)


class TestVoiceName(unittest.TestCase):
    def test_voice_prompt_uses_the_wake_word_name(self):
        with mock.patch.object(am, "find_claude", return_value="/usr/bin/claude"):
            calls = []
            a = Assistant({"assistant_enabled": True, "voice_name": "Jezebel"},
                          run=lambda cmd, **kw: calls.append(cmd) or _ok())
            a.ask("hi", "DATA", voice=True)
            system = calls[0][calls[0].index("--system-prompt") + 1]
            self.assertIn("You are Jezebel,", system)
            self.assertIn('"Huh?", "Come again?" or "What?" and nothing else', system)  # not a long "you can ask me about..."
            self.assertIn("sarcasm and sass is welcome", system)
            a.ask("hi", "DATA")
            self.assertNotIn("Jezebel", calls[1][calls[1].index("--system-prompt") + 1])
            a.ask("hi", "DATA", voice=True, name="Jarvis")  # woken with "Hey Jarvis"
            self.assertIn("You are Jarvis,", calls[2][calls[2].index("--system-prompt") + 1])


class TestAssistant(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.patch = mock.patch.object(am, "find_claude", return_value="/usr/bin/claude")
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def make(self, response=None, **settings):
        def run(cmd, **kw):
            self.calls.append((cmd, kw))
            return response or _ok()
        return Assistant({"assistant_enabled": True, **settings}, run=run)

    def test_off_by_default(self):
        a = Assistant({}, run=lambda *a, **k: self.fail("must not run"))
        self.assertIsNone(a.ask("hi", "DATA"))

    def test_locked_down_call(self):
        a = self.make()
        self.assertEqual(a.ask("was it busy out back?", "DATA\nNOW: ..."), "It was quiet out back.")
        cmd, kw = self.calls[0]
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")  # no tools at all
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "1")
        self.assertIn("--no-session-persistence", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
        self.assertIn("was it busy out back?", cmd[cmd.index("-p") + 1])
        self.assertNotIn("ANTHROPIC_API_KEY", kw["env"])  # bill the subscription, never the API
        self.assertTrue(kw["cwd"].endswith("sentinel-assistant"))
        self.assertEqual(kw["timeout"], am.TIMEOUT_SECONDS)

    def test_daily_limit(self):
        a = self.make(assistant_daily_limit=2)
        self.assertIsNotNone(a.ask("one", "D"))
        self.assertIsNotNone(a.ask("two", "D"))
        self.assertIsNone(a.ask("three", "D"))
        self.assertIn("limit", a.last_error)
        self.assertEqual(len(self.calls), 2)

    def test_signed_out(self):
        a = self.make(types.SimpleNamespace(returncode=1, stdout=json.dumps(
            {"result": "Login expired · Please run /login", "is_error": True}), stderr=""))
        self.assertIsNone(a.ask("hi", "D"))
        self.assertIn("signing in again", a.last_error)

    def test_own_token_used_when_present(self):
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", am._env() if not am._own_token() else {})
        with mock.patch.object(am, "_own_token", return_value="sk-test"):
            self.assertEqual(am._env()["CLAUDE_CODE_OAUTH_TOKEN"], "sk-test")
            a = self.make(types.SimpleNamespace(returncode=1, stdout=json.dumps(
                {"result": "Invalid API key · Please run /login", "is_error": True}), stderr=""))
            self.assertIsNone(a.ask("hi", "D"))
            self.assertIn("setup-token", a.last_error)

    def test_timeout(self):
        def run(cmd, **kw):
            raise am.subprocess.TimeoutExpired(cmd, 90)
        a = Assistant({"assistant_enabled": True}, run=run)
        self.assertIsNone(a.ask("hi", "D"))
        self.assertIn("too long", a.last_error)

    def test_command_has_fixed_system_prompt(self):
        web = build_command("/c", "p", "sonnet", web=True)
        self.assertEqual(web[web.index("--tools") + 1], "WebSearch")  # web search and nothing else
        self.assertEqual(web[web.index("--allowedTools") + 1], "WebSearch")
        self.assertGreater(int(web[web.index("--max-turns") + 1]), 1)
        cmd = build_command("/c", "p", "haiku")
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], am.SYSTEM_PROMPT)

    def test_context(self):
        v = types.SimpleNamespace(name="Katherine's Edge", owner="Katherine", aliases=["Kate", "Mom"])
        events = [{"ts": 1792957107.0 + i * 60, "description": f"event {i}", "grp": "person"} for i in range(200)]
        text = build_context(1792960000.0, events, [("Garage", True), ("Back Yard", False)],
                             "Home: Katherine's Edge (Garage)", [v],
                             {"temp": 69, "unit": "°F", "words": "Clear", "place": "Springfield, Ohio", "high": 70,
                              "low": 40, "wind": 2, "rain_today": 0}, "Help: ...")
        self.assertIn("Back Yard (OFFLINE)", text)
        self.assertIn("Katherine's Edge: Katherine / Kate, Mom", text)
        self.assertIn("only the latest 150 of 200 shown", text)
        self.assertIn("event 199", text)
        self.assertNotIn("event 49\n", text)
        self.assertIn("WEATHER in Springfield, Ohio: 69°F", text)


class TestTelegramRouting(unittest.TestCase):
    def notifier(self, available):
        n = TelegramNotifier({"telegram_enabled": False, "telegram_chat_ids": "42"})
        n.chat_ids = ["42"]
        n.assistant_available = (lambda: available) if available is not None else None
        n._sent = []
        n._send_message_to_chat = lambda chat, text, *a, **k: n._sent.append(text)
        return n

    def feed(self, n, text):
        body = json.dumps({"ok": True, "result": [{"update_id": 1, "message": {"chat": {"id": 42}, "text": text}}]})
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body.encode()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            n._process_pause_commands()

    def test_unknown_message_goes_to_claude_when_on(self):
        n = self.notifier(True)
        self.feed(n, "was it busy out back this afternoon")
        self.assertEqual(n.consume_free_text(), [("42", "was it busy out back this afternoon")])
        self.assertEqual(n._sent, [])
        self.feed(n, "status")  # built-in commands still handled by Sentinel
        self.assertEqual(n.consume_free_text(), [])

    def test_enable_alerts_means_messages(self):
        for phrase in ("enable alerts", "Enable notifications", "disable motion alerts"):
            changes, err = parse_feature_toggle(phrase)
            self.assertIsNone(err, phrase)
            self.assertEqual(list(changes), ["messages"], phrase)
        _, err = parse_feature_toggle("enable lasers")
        self.assertIn("alerts (messages)", err)

    def test_photos_and_strangers_are_logged_not_silent(self):
        n = self.notifier(True)
        body = json.dumps({"ok": True, "result": [{"update_id": 2, "message": {"chat": {"id": 42}, "voice": {}}}]})
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body.encode()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            n._process_pause_commands()
        self.assertIn("typed messages", n._sent[0])

    def test_photos_go_to_the_photo_handler_biggest_size(self):
        n = self.notifier(True)
        got = []
        n.photo_handler = lambda *a: got.append(a)
        body = json.dumps({"ok": True, "result": [{"update_id": 3, "message": {
            "chat": {"id": 42}, "from": {"first_name": "Sam"}, "caption": "how it fits",
            "photo": [{"file_id": "small", "width": 90, "height": 60}, {"file_id": "big", "width": 1280, "height": 960}]}}]})
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = body.encode()
        with mock.patch("urllib.request.urlopen", return_value=resp):
            n._process_pause_commands()
        self.assertEqual(got, [("42", "big", "photo.jpg", "how it fits")])
        self.assertEqual(n._sent, [])

    def test_half_known_command_goes_to_claude(self):
        n = self.notifier(True)
        self.feed(n, "enable lasers")
        self.assertEqual(n.consume_free_text(), [("42", "enable lasers")])
        self.assertEqual(n._sent, [])

    def test_button_runs_only_real_commands_and_never_loops_to_claude(self):
        self.assertTrue(TelegramNotifier.is_command("Enable messages"))
        self.assertTrue(TelegramNotifier.is_command("pause 30"))
        self.assertFalse(TelegramNotifier.is_command("rm -rf /"))
        self.assertFalse(TelegramNotifier.is_command("enable lasers"))
        n = self.notifier(True)
        n.route_text("42", "enable lasers", from_button=True)
        self.assertEqual(n.consume_free_text(), [])
        self.assertIn("Unknown", n._sent[0])

    def test_split_command(self):
        self.assertEqual(split_command("Alerts are off.\nCOMMAND: Enable messages"),
                         ("Alerts are off.", "Enable messages"))
        self.assertEqual(split_command("Just chatting."), ("Just chatting.", None))

    def test_help_text_when_off(self):
        n = self.notifier(False)
        self.feed(n, "was it busy out back this afternoon?")
        self.assertEqual(n.consume_free_text(), [])
        self.assertTrue(n._sent and "didn't catch that" in n._sent[0])


if __name__ == "__main__":
    unittest.main()


class TestWebSearch(unittest.TestCase):
    def test_only_spoken_questions_search_and_only_when_ticked(self):
        import sentinel.engine.assistant as am

        for settings, voice, want in (({"assistant_web_search": True}, True, True), ({"assistant_web_search": True}, False, False),
                                      ({}, True, False)):
            calls = []

            def run(cmd, **kw):
                calls.append((cmd, kw))
                return types.SimpleNamespace(returncode=0, stdout='{"result": "ok"}', stderr="")
            a = Assistant({"assistant_enabled": True, **settings}, run=run)
            with mock.patch.object(am, "find_claude", return_value="/c"):
                self.assertEqual(a.ask("any news today?", "DATA", voice=voice), "ok")
            cmd, kw = calls[0]
            self.assertEqual("WebSearch" in cmd, want)
            self.assertEqual(kw["timeout"], am.WEB_TIMEOUT_SECONDS if want else am.TIMEOUT_SECONDS)
            system = cmd[cmd.index("--system-prompt") + 1]
            self.assertEqual("You can search the web" in system, want)
            self.assertEqual("You can't look anything up" in system, voice and not want)


class TestTelegramListenerRestart(unittest.TestCase):
    def test_quick_off_and_on_keeps_listening(self):
        # Turned off and on again within one long poll: the bot must keep listening (bug hunt 2026-11-13)
        import threading
        import time as _time

        from sentinel.notifications.telegram_notifier import TelegramNotifier

        polls = threading.Event()

        def fake_loop(self):
            while self._listener_running and self.enabled and self.is_configured():
                polls.set()
                _time.sleep(0.3)  # (the long poll)

        with mock.patch.object(TelegramNotifier, "_listener_loop", fake_loop):
            n = TelegramNotifier({"telegram_enabled": True, "telegram_bot_token": "123456789:" + "A" * 35,
                                  "telegram_chat_ids": "42"})
            self.assertTrue(polls.wait(2))
            n.update_settings({"telegram_enabled": False})
            n.update_settings({"telegram_enabled": True})  # (while the old poll is still running)
            _time.sleep(1.0)
            self.assertTrue(n._listener_thread.is_alive(), "the bot stopped listening")
            n.update_settings({"telegram_enabled": False})

    def test_nothing_is_read_until_the_handlers_are_ready(self):
        # (bug hunt 2026-11-13: the engine's notifier listened from its constructor, before the command filters were
        # wired, so messages sent around a restart got the help text)
        import threading
        import time as _time

        from sentinel.notifications.telegram_notifier import TelegramNotifier

        polls = threading.Event()

        def fake_loop(self):
            while self._listener_running and self.enabled and self.is_configured():
                polls.set()
                _time.sleep(0.05)

        cfg = {"telegram_enabled": True, "telegram_bot_token": "123456789:" + "A" * 35, "telegram_chat_ids": "42"}
        with mock.patch.object(TelegramNotifier, "_listener_loop", fake_loop):
            n = TelegramNotifier(cfg, listen=False)
            n.update_settings(cfg)  # (a settings save meanwhile mustn't start it either)
            self.assertFalse(polls.wait(0.3))
            n.start_listening()
            self.assertTrue(polls.wait(2))
            n.stop_listening()
            n._listener_thread.join(2)
            self.assertFalse(n._listener_thread.is_alive())

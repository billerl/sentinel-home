"""Smart plugs: the Kasa wire format, outlets as switches, words -> switches, and the voice/Telegram/web paths."""

import _test_env  # noqa: F401  (isolates the event log)

import json
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from sentinel.engine import Engine
from sentinel.engine.switches import (SmartSwitches, _kasa_scramble, _kasa_unscramble, guess_icon)
from sentinel.notifications.telegram_notifier import TelegramNotifier
from sentinel.settings.manager import SettingsManager

NOW = 1_800_000_000.0


def ep40(lights=0, outlet=1):
    """An EP40 outdoor plug's answer (two outlets)."""
    return {"model": "EP40(US)", "alias": "TP-LINK_Smart Plug_00AA", "mac": "9C:53:22:00:00:AA",
            "deviceId": "800600", "children": [
        {"id": "80060000", "state": lights, "alias": "patio lights", "on_time": 0},
        {"id": "80060001", "state": outlet, "alias": "patio outlet", "on_time": 3600 if outlet else 0}]}


def hs103(on=0):
    return {"model": "HS103(US)", "alias": "Porch lamp", "mac": "50:C7:BF:00:00:01", "relay_state": on,
            "on_time": 60 if on else 0}


class FakeKasa:
    kind = "kasa"

    def __init__(self):
        self.devices = {"192.168.1.40": ep40(), "192.168.1.50": hs103()}
        self.calls = []
        self.dead = set()

    def discover(self, wait=2.0):
        return [(h, json.loads(json.dumps(i))) for h, i in self.devices.items() if h not in self.dead]

    def status(self, host):
        if host in self.dead:
            raise OSError("timed out")
        return json.loads(json.dumps(self.devices[host]))

    def set(self, host, child_id, on):
        if host in self.dead:
            raise OSError("timed out")
        self.calls.append((host, child_id, on))
        info = self.devices[host]
        if child_id:
            next(c for c in info["children"] if c["id"] == child_id)["state"] = int(on)
        else:
            info["relay_state"] = int(on)

    def rename(self, host, child_id, name):
        info = self.devices[host]
        (next(c for c in info["children"] if c["id"] == child_id) if child_id else info)["alias"] = name


class TestKasa(unittest.TestCase):
    def test_scramble_round_trip(self):
        text = '{"system":{"get_sysinfo":{}}}'
        self.assertNotEqual(_kasa_scramble(text), text.encode())
        self.assertEqual(_kasa_unscramble(_kasa_scramble(text)), text)
        self.assertEqual(_kasa_scramble("{")[0], 171 ^ ord("{"))  # the protocol's starting key

    def test_icons(self):
        self.assertEqual(guess_icon("patio lights"), "light")
        self.assertEqual(guess_icon("Christmas tree"), "tree")
        self.assertEqual(guess_icon("patio outlet"), "plug")
        self.assertEqual(guess_icon("Box fan"), "fan")


class TestSwitches(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-switches-")
        self.kasa = FakeKasa()
        self.sw = SmartSwitches(self.dir, drivers=[self.kasa], clock=lambda: NOW)
        self.sw.discover()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_outlets_are_switches(self):
        items = {s.name: s for s in self.sw.switches()}
        self.assertEqual(set(items), {"patio lights", "patio outlet", "Porch lamp"})
        self.assertEqual(items["patio lights"].device, "Kasa EP40")  # the plug's own default name is hidden
        self.assertEqual(items["patio lights"].id, "kasa-9c53220000aa-1")
        self.assertEqual(items["Porch lamp"].id, "kasa-50c7bf000001")
        self.assertEqual(items["patio outlet"].since, NOW - 3600)
        self.assertIsNone(items["patio lights"].since)

    def test_set_one_outlet(self):
        ok, said = self.sw.set("kasa-9c53220000aa-1", True)
        self.assertTrue(ok, said)
        self.assertEqual(self.kasa.calls, [("192.168.1.40", "80060000", True)])
        self.assertTrue(next(s for s in self.sw.switches() if s.name == "patio lights").on)
        self.assertFalse(self.sw.set("kasa-9c53220000aa-9", True)[0])
        self.assertFalse(self.sw.set("kasa-9c53220000aa", True)[0])  # a two-outlet plug needs the outlet
        self.assertFalse(self.sw.set("../etc", True)[0])

    def test_a_refusal_is_asked_once_more(self):
        naps, real = [], self.kasa.set
        self.sw._sleep = naps.append
        no = {"left": 1}

        def refuse_once(host, child_id, on):
            if no["left"]:
                no["left"] -= 1
                raise ValueError("the plug refused (error -1: busy)")
            real(host, child_id, on)
        self.kasa.set = refuse_once
        self.assertTrue(self.sw.set("kasa-9c53220000aa-1", True)[0])
        self.assertEqual(len(naps), 1)
        no["left"] = 2  # twice in a row: given up (no more waiting than one short pause)
        self.assertFalse(self.sw.set("kasa-9c53220000aa-1", False)[0])
        self.assertEqual(len(naps), 2)

    def test_the_scans_short_outlet_ids_get_the_device_id_in_front(self):
        """A real EP40 answers the broadcast scan with "00"/"01" and refuses those ("entry not exist")."""
        real = self.kasa.discover

        def short_ids(wait=2.0):
            out = real(wait)
            for _, info in out:
                for c in info.get("children", []):
                    c["id"] = c["id"][-2:]
            return out
        self.kasa.discover = short_ids
        self.sw.discover()
        self.assertTrue(self.sw.set("kasa-9c53220000aa-2", False)[0])
        self.assertEqual(self.kasa.calls[-1], ("192.168.1.40", "80060001", False))

    def test_known_devices_survive_restart_and_moves(self):
        self.assertEqual(os.stat(os.path.join(self.dir, "switches.json")).st_mode & 0o777, 0o600)
        again = SmartSwitches(self.dir, drivers=[self.kasa], clock=lambda: NOW)
        again.poll()  # no broadcast needed: it remembers where they were
        self.assertEqual(len(again.switches()), 3)
        self.kasa.devices["192.168.1.99"] = self.kasa.devices.pop("192.168.1.40")  # router gave it a new address
        again.discover()
        self.assertTrue(again.set("kasa-9c53220000aa-2", False)[0])
        self.assertEqual(self.kasa.calls[-1][0], "192.168.1.99")

    def test_offline_after_three_misses(self):
        self.kasa.dead.add("192.168.1.50")
        self.sw.poll()
        self.sw.poll()
        self.assertTrue(next(s for s in self.sw.switches() if s.name == "Porch lamp").online)
        self.sw.poll()
        self.assertFalse(next(s for s in self.sw.switches() if s.name == "Porch lamp").online)
        ok, said = self.sw.set("kasa-50c7bf000001", True)
        self.assertFalse(ok)
        self.assertIn("isn't answering", said)

    def test_words(self):
        def names(text):
            parsed = self.sw.parse(text)
            return parsed and (parsed[0], sorted(s.name for s in parsed[1]))

        self.assertEqual(names("turn on the patio lights"), (True, ["patio lights"]))
        self.assertEqual(names("Patio light off"), (False, ["patio lights"]))
        self.assertEqual(names("switch the patio outlet off please"), (False, ["patio outlet"]))
        self.assertEqual(names("are the patio lights on"), (None, ["patio lights"]))
        self.assertEqual(names("is the porch lamp on or off"), (None, ["Porch lamp"]))
        self.assertEqual(names("lights on"), (True, ["Porch lamp", "patio lights"]))
        self.assertEqual(names("turn off patio"), (False, ["patio lights", "patio outlet"]))
        for other in ("turn on alerts", "turn the music off", "enable recording", "come on", "is anyone home"):
            self.assertIsNone(self.sw.parse(other), other)

    def test_command_reply(self):
        self.assertEqual(self.sw.command("turn on the patio lights", "voice"), "Okay, turning on the patio lights.")
        self.assertEqual(self.sw.command("are the patio lights on", "voice"), "patio lights are on.")
        self.assertEqual(self.sw.command("is the porch lamp on", "voice"), "Porch lamp is off.")
        self.assertIsNone(self.sw.command("what time is it", "voice"))

    def test_rename_writes_to_the_plug(self):
        ok, name = self.sw.rename("kasa-9c53220000aa-1", "  String  lights ")
        self.assertTrue(ok)
        self.assertEqual(name, "String lights")
        self.assertEqual(self.kasa.devices["192.168.1.40"]["children"][0]["alias"], "String lights")
        self.assertFalse(self.sw.rename("kasa-9c53220000aa-2", "porch lamp")[0])  # taken
        self.assertFalse(self.sw.rename("kasa-9c53220000aa-2", "<script>")[0])
        self.assertFalse(self.sw.rename("kasa-9c53220000aa-2", "x" * 31)[0])


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-switches-")
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)
        manager = SettingsManager(settings_file=os.path.join(self.dir, "settings.json"))
        manager.settings.update({"volume": 0, "assistant_enabled": True})
        self.engine = Engine(manager)
        self.kasa = FakeKasa()
        self.engine.switches = SmartSwitches(self.dir, drivers=[self.kasa])
        self.engine.switches.discover()
        self.engine.telegram.switch_filter = lambda text: self.engine.switches.parse(text) is not None
        self.sent = []
        self.engine.telegram.reply_to_chat = lambda chat, text: self.sent.append((chat, text)) or True

    def tearDown(self):
        os.chdir(self.old_cwd)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_voice_switches_straight_away(self):
        reply = self.engine.answer_voice("Turn on the patio lights.", lambda _s: None)
        self.assertEqual(reply.text, "Okay, turning on the patio lights.")
        self.assertIsNone(reply.confirm)
        self.assertEqual(self.kasa.calls, [("192.168.1.40", "80060000", True)])

    def test_voice_playback_goes_to_the_tv(self):
        """2026-11-06: "Pause the TV" went to Claude ("I can only turn the TV on or off ..."). And the TV is
        the default, unless Spotify is named."""
        tv = FakeTV()
        tv.on = True
        self.engine.switches = SmartSwitches(self.dir, drivers=[self.kasa, tv])
        self.engine.switches.discover()
        self.engine.switches._after = lambda seconds, fn: fn() or mock.Mock()
        with mock.patch.object(self.engine.spotify, "connected", return_value=True), \
                mock.patch.object(self.engine.spotify, "command", return_value="Paused.") as spotify:
            for text, said, key in (("Pause the TV.", "Okay, paused.", "KEY_PAUSE"),
                                    ("Pause.", "Okay, paused.", "KEY_PAUSE"),
                                    ("Play.", "Okay, playing.", "KEY_PLAY"),
                                    ("Rewind 30 seconds.", "Okay, back 30 seconds.", "KEY_PLAY"),  # after the arrows
                                    ("Mute for 2 minutes.", "Okay, muting the TV for 2 minutes.", "KEY_MUTE")):
                self.assertEqual(self.engine.answer_voice(text, lambda _s: None).text, said, text)
                self.assertEqual(tv.calls[-1][1], key, text)
            spotify.assert_not_called()
            self.assertEqual(self.engine.answer_voice("Pause the music.", lambda _s: None).text, "Paused.")
            spotify.assert_called_once()

    def test_voice_sleep_timer_is_just_a_chime(self):
        tv = FakeTV()
        tv.on = True
        self.engine.switches = SmartSwitches(self.dir, drivers=[self.kasa, tv])
        self.engine.switches.discover()
        self.engine.switches._after = lambda seconds, fn: mock.Mock()
        for text in ("Sleep 30.", "Sleep timer, an hour.", "Turn off the TV in 45 minutes.", "Cancel the sleep timer."):
            reply = self.engine.answer_voice(text, lambda _s: None)
            self.assertTrue(reply.done, (text, reply.text))  # "Okay, ...": the chime, no words
        self.assertTrue(self.engine.switches.understands("sleep 30"))  # Telegram too

    def test_claude_suggestion_asks_first(self):
        with mock.patch.object(self.engine.assistant, "ask",
                               return_value="I can turn the porch lamp on for you.\nCOMMAND: Turn on porch lamp"), \
                mock.patch.object(self.engine.assistant, "remaining_today", return_value=5):
            reply = self.engine.answer_voice("it's dark at the front door", lambda _s: None)
        self.assertIn("Should I do that?", reply.text)
        self.assertEqual(self.kasa.calls, [])
        self.assertEqual(reply.confirm(), "Okay, turning on the Porch lamp.")

    def test_telegram(self):
        t = self.engine.telegram
        t.route_text("111", "Are the patio lights on?")  # not taken for a camera question
        t.route_text("111", "patio outlet off")
        self.assertEqual(t.consume_questions(), [])
        for chat, text in t.consume_switch_commands():
            self.engine._switch_reply(chat, text)
        self.assertEqual(self.sent, [("111", "💡 patio lights are off."), ("111", "💡 Okay, turning off the patio outlet.")])
        self.assertTrue(TelegramNotifier.is_command("Turn on patio lights"))  # Claude may offer it as a button
        self.assertFalse(TelegramNotifier.is_command("turn on the oven and burn the house down; rm -rf"))

    def test_claude_sees_them(self):
        self.assertIn("SMART PLUGS AND SWITCHES", self.engine.assistant_context())
        self.assertIn("patio outlet: on", self.engine.assistant_context())


class TestWeb(unittest.TestCase):
    def setUp(self):
        import socket

        import bcrypt

        from sentinel.web.frame_broker import FrameBroker
        from sentinel.web.server import WebServer

        self.dir = tempfile.mkdtemp(prefix="sentinel-switches-")
        self.kasa = FakeKasa()
        self.sw = SmartSwitches(self.dir, drivers=[self.kasa])
        self.sw.discover()
        manager = SettingsManager(settings_file=os.path.join(self.dir, "settings.json"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        manager.settings["web"].update({"enabled": True, "port": port})
        manager.settings["web"]["auth"].update({"username": "alex", "password_hash": bcrypt.hashpw(
            b"pw", bcrypt.gensalt(rounds=4)).decode()})
        self.server = WebServer(manager, FrameBroker(), engine=mock.Mock(switches=self.sw))
        self.assertTrue(self.server.start())
        self.server._auth.validate_session = lambda token, ip: mock.Mock(username="alex")
        self.client = self.server._app.test_client()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def post(self, path, body, header=True):
        return self.client.post(path, json=body, headers={"X-Sentinel-Request": "1"} if header else {})

    def test_list_and_set(self):
        data = self.client.get("/api/switches").get_json()
        self.assertEqual(len(data["switches"]), 3)
        r = self.post("/api/switches/set", {"id": "kasa-50c7bf000001", "on": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(next(s for s in r.get_json()["switches"] if s["name"] == "Porch lamp")["on"])
        self.assertEqual(self.post("/api/switches/set", {"id": "kasa-50c7bf000001", "on": "yes"}).status_code, 400)
        self.assertEqual(self.post("/api/switches/set", {"id": "kasa-50c7bf000001", "on": False}, header=False)
                         .status_code, 400)  # no cross-site requests
        self.assertEqual(len(self.kasa.calls), 1)



class FakeTV:
    """A Samsung TV as SamsungTVDriver presents it to SmartSwitches."""
    kind = "samsung"

    def __init__(self):
        self.on, self.calls, self.visible = False, [], None
        self.info = {"mac": "00:11:22:33:44:55", "model": "Samsung UN65NU6900", "alias": "TV"}

    def discover(self, wait=2.0):
        return [("192.168.1.60", self.status("192.168.1.60"))]

    def status(self, host):
        return {**self.info, "relay_state": int(self.on), "on_time": 0}

    def set(self, host, child_id, on):
        self.calls.append(("power", on))
        self.on = on

    def rename(self, host, child_id, name):
        self.info["alias"] = name

    def apps(self, host):
        return {"11101200001": "Netflix", "3201901017640": "Disney+", "3201707014489": "YouTube TV",
                "111299001912": "YouTube", "3201606009684": "Spotify - Music and Podcasts",
                "3201808016802": "Pluto TV: Free Movies & Shows"}

    def launch(self, host, app_id):
        self.calls.append(("launch", app_id))
        self.visible = self.apps(host)[app_id]

    def press(self, host, *keys):
        self.calls.append(("press",) + keys)

    def showing(self, host):
        return self.visible

    def type_text(self, host, text):
        self.calls.append(("type", text))

    def icon(self, host, app_id):
        return b"\x89PNG fake" if app_id == "11101200001" else None


class TestTV(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-switches-")
        self.kasa, self.tv = FakeKasa(), FakeTV()
        self.sw = SmartSwitches(self.dir, drivers=[self.kasa, self.tv], clock=lambda: NOW)
        self.sw.discover()
        sleep = mock.patch("sentinel.engine.switches.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_tv_is_a_switch(self):
        tv = next(s for s in self.sw.switches() if s.name == "TV")
        self.assertEqual(tv.icon, "tv")
        self.assertEqual(self.sw.command("turn on the TV", "voice"), "Okay, turning on the TV.")
        self.assertEqual(self.tv.calls, [("power", True)])
        self.assertEqual(self.sw.command("is the tv on", "telegram"), "TV is on.")

    def test_back_to_the_app_the_cameras_covered(self):
        # (2026-11-11: "go back to YouTube" went to Claude, whose "open YouTube" started the app over)
        tv = self.tv
        tv.behind = "YouTube TV"
        tv.show_live = lambda host, reload=False, path="": None
        tv.live_return = lambda host: tv.behind
        def live_back(host):
            tv.calls.append(("back",))
            name, tv.behind = tv.behind, None
            return name
        tv.live_back = live_back
        self.sw.command("turn on the TV", "voice")
        for said in ("go back to YouTube TV", "back to youtube", "Go back to the show", "take me back to what I was watching"):
            tv.behind = "YouTube TV"
            self.assertEqual(self.sw.command(said, "voice"), "Okay, back to YouTube TV on the TV.", said)
        self.assertEqual(tv.calls.count(("back",)), 4)
        self.assertNotIn(("launch", "3201707014489"), tv.calls)
        # nothing behind the cameras: "back to Netflix" just opens it; "back to the show" isn't a TV command
        self.assertEqual(self.sw.command("go back to Netflix", "voice"), "Okay, Netflix on the TV.")
        self.assertIsNone(self.sw.command("go back to the show", "voice"))
        # (still seeking, not this)
        self.assertEqual(self.sw.tv_parse("go back 30 seconds", bare=True)[0], "seek")

    def test_apps_by_name(self):
        self.assertEqual(self.sw.command("put on Netflix", "voice"), "Okay, Netflix on the TV.")
        self.assertEqual(self.tv.calls, [("power", True), ("launch", "11101200001")])  # it was off: on first
        self.assertEqual(self.sw.command("open disney plus on the tv", "voice"), "Okay, Disney+ on the TV.")
        self.assertEqual(self.sw.command("turn on youtube tv", "voice"), "Okay, YouTube TV on the TV.")
        self.assertEqual(self.sw.command("open youtube", "voice"), "Okay, YouTube on the TV.")
        self.assertEqual(self.sw.command("launch pluto", "voice"), "Okay, Pluto TV: Free Movies & Shows on the TV.")
        self.assertEqual(self.sw.command("what's on the tv", "voice"), "Pluto TV: Free Movies & Shows is on the TV.")

    def test_turn_on_the_tv_to_an_app(self):
        for text, app in (("turn on the TV to Netflix", "Netflix"), ("turn the tv on to disney plus", "Disney+"),
                          ("put the TV on YouTube TV", "YouTube TV"), ("switch the TV to youtube", "YouTube"),
                          ("Turn on the TV to Pluto TV please", "Pluto TV: Free Movies & Shows")):
            self.assertEqual(self.sw.command(text, "voice"), f"Okay, {app} on the TV.", text)
        self.assertEqual(self.tv.calls[:2], [("power", True), ("launch", "11101200001")])
        said = self.sw.command("turn on the TV to Judge Judy", "voice")
        self.assertTrue(said.startswith("I couldn't find Judge Judy on the TV. I can open its apps, like Netflix"), said)
        self.assertEqual(self.sw.command("turn the TV on", "voice"), "Okay, turning on the TV.")  # no app: just power
        self.assertNotIn("Gallery", self.sw._list_tv_apps())

    def test_open_spotify_for_play_on_the_tv(self):
        self.assertEqual(self.sw.open_app("tv", "spotify", "spotify"), "TV")
        self.assertEqual(self.tv.calls, [("power", True), ("launch", "3201606009684")])  # it was off: on first
        self.assertEqual(self.sw.open_app("tv", "spotify", "spotify"), "TV")
        self.assertEqual(self.tv.calls[-1], ("launch", "3201606009684"))
        self.assertEqual(len(self.tv.calls), 3)  # already on: no power button
        self.assertIsNone(self.sw.open_app("tv", "pandora", "spotify"))

    def test_volume_and_mute(self):
        self.assertEqual(self.sw.command("tv volume up", "voice"), "The TV is off.")
        self.tv.on = True
        self.sw.poll()
        self.assertEqual(self.sw.command("turn the tv down", "voice"), "Okay, turning the TV down.")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_VOLDOWN", "KEY_VOLDOWN", "KEY_VOLDOWN"))
        self.assertEqual(self.sw.command("mute the TV", "telegram"), "Okay, muting the TV.")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_MUTE"))

    def test_volume_through_the_soundbar(self):
        # the soundbar follows infrared only: the TV's own volume changed the TV, not the bar (2026-11-07)
        self.tv.on = True
        self.sw.poll()
        got = []
        self.sw.sound_keys = lambda key, times: got.append((key, times)) or True
        before = len(self.tv.calls)
        self.assertEqual(self.sw.command("turn the tv down", "voice"), "Okay, turning the TV down.")
        self.assertEqual(self.sw.command("mute the TV", "telegram"), "Okay, muting the TV.")
        tv_id = next(s.id for s in self.sw.switches() if s.icon == "tv")
        self.assertTrue(self.sw.tv_key(tv_id, "vol_up")[0])  # the web remote's volume key too
        self.assertEqual(got, [("KEY_VOLDOWN", 3), ("KEY_MUTE", 1), ("KEY_VOLUP", 1)])
        self.assertEqual(len(self.tv.calls), before)  # none of it went to the TV
        self.sw.sound_keys = lambda key, times: False  # no soundbar buttons taught: the TV's own, as before
        self.sw.command("turn the tv up", "voice")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_VOLUP", "KEY_VOLUP", "KEY_VOLUP"))

    def test_pause_play_and_skip(self):
        self.tv.on = True
        self.sw.poll()
        later = []
        self.sw._after = lambda seconds, fn: later.append((seconds, fn)) or mock.Mock()
        self.assertEqual(self.sw.command("pause the TV", "telegram"), "Okay, paused.")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_PAUSE"))
        self.assertEqual(self.sw.command("resume the tv", "voice"), "Okay, playing.")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_PLAY"))
        for text, said, keys in (("rewind 30 seconds", "Okay, back 30 seconds.", ["KEY_LEFT"] * 3),
                                 ("fast forward the TV 2 minutes", "Okay, ahead 2 minutes.", ["KEY_RIGHT"] * 12),
                                 ("skip ahead a minute and a half", "Okay, ahead 1 minute 30 seconds.", ["KEY_RIGHT"] * 9),
                                 ("go back two minutes on the TV", "Okay, back 2 minutes.", ["KEY_LEFT"] * 12),
                                 ("Fast-forward 1 minute 30 seconds.", "Okay, ahead 1 minute 30 seconds.", ["KEY_RIGHT"] * 9),
                                 ("rewind 15 seconds", "Okay, back 20 seconds.", ["KEY_LEFT"] * 2),  # 10 s a press
                                 ("rewind", "Okay, back 10 seconds.", ["KEY_LEFT"])):
            self.assertEqual(self.sw.command(text, "voice"), said, text)
            later.pop()[1]()  # the presses go out in the background, then Play (the apps wait on the new spot)
            self.assertEqual(self.tv.calls[-2:], [("press",) + tuple(keys), ("press", "KEY_PLAY")], text)

    def test_said_without_tv_it_is_the_tv_by_voice_while_on(self):
        """The user's rule: unless they say Spotify, the TV is the default."""
        for text in ("pause", "play", "rewind 30 seconds", "mute for 2 minutes"):
            self.assertIsNone(self.sw.command(text, "voice"), text)  # TV off: Spotify's (or nobody's)
        self.tv.on = True
        self.sw.poll()
        self.sw._after = lambda seconds, fn: mock.Mock()
        self.assertEqual(self.sw.command("pause", "voice"), "Okay, paused.")
        self.assertEqual(self.sw.command("mute", "voice"), "Okay, muting the TV.")
        self.assertIsNone(self.sw.command("pause", "telegram"))  # Telegram's "pause" pauses the alerts
        for text in ("pause the music", "pause spotify", "play some Tom Petty", "play on the TV", "go back", "skip",
                     "skip ahead", "go back to the beginning"):
            self.assertIsNone(self.sw.command(text, "voice"), text)

    def test_mute_for_a_while_with_a_real_timer(self):
        # (bug hunt 2026-11-13: the real timer helper returned None, so the unmute thought it was cancelled; the
        # tests' fake timers returned a Mock and hid it)
        import threading

        from sentinel.engine import switches as switches_mod

        self.tv.on = True
        self.sw.poll()
        self.assertIsInstance(switches_mod._after(60, lambda: None), threading.Timer)
        self.sw._after = lambda seconds, fn: switches_mod._after(0.05, fn)  # the real timer, just shorter
        self.sw.command("mute the TV for 2 minutes", "voice")
        threading.Event().wait(0.4)  # (time.sleep is patched out in these tests)
        self.assertEqual(self.tv.calls[-2:], [("press", "KEY_MUTE"), ("press", "KEY_MUTE")])  # sound back on

    def test_mute_for_a_while(self):
        self.tv.on = True
        self.sw.poll()
        timers = []
        self.sw._after = lambda seconds, fn: timers.append((seconds, fn, mock.Mock())) or timers[-1][2]
        self.assertEqual(self.sw.command("mute the TV for 2 minutes", "voice"), "Okay, muting the TV for 2 minutes.")
        self.assertEqual(self.tv.calls[-1], ("press", "KEY_MUTE"))
        self.assertEqual(timers[-1][0], 120)
        timers[-1][1]()  # 2 minutes later: sound back on
        self.assertEqual(self.tv.calls[-2:], [("press", "KEY_MUTE"), ("press", "KEY_MUTE")])
        presses = len(self.tv.calls)
        self.sw.command("mute for 30 seconds", "voice")
        self.assertEqual(self.sw.command("unmute the TV", "voice"), "Okay, unmuting the TV.")
        self.assertTrue(timers[-1][2].cancel.called)
        self.assertEqual(len(self.tv.calls), presses + 2)  # muted, unmuted: the timer won't press again
        self.sw.command("mute for 30 seconds", "voice")
        self.sw.command("mute the TV", "voice")  # already muted: stays muted, for good now
        self.assertEqual(len(self.tv.calls), presses + 3)
        self.tv.on = False
        self.sw.poll()
        self.sw.command("mute for 30 seconds", "voice")
        self.assertEqual(self.sw.command("mute the TV for 30 seconds", "voice"), "The TV is off.")

    def test_sleep_timer(self):
        """The TV just goes off when it runs out: not a word (the user is asleep in front of it)."""
        self.tv.on = True
        self.sw.poll()
        timers = []
        self.sw._after = lambda seconds, fn: timers.append((seconds, fn, mock.Mock())) or timers[-1][2]
        for text, seconds in (("sleep 30", 1800), ("Sleep timer forty five.", 2700), ("sleep timer an hour", 3600),
                              ("set a sleep timer for an hour and a half", 5400), ("sleep timer", 3600),
                              ("turn off the TV in 20 minutes", 1200), ("turn the TV off in 2 hours", 7200),
                              ("sleep 600", 4 * 3600)):
            said = self.sw.command(text, "voice")
            self.assertTrue(said.startswith("Okay, sleep timer: the TV goes off at "), (text, said))  # voice: a chime
            self.assertEqual(timers[-1][0], seconds, text)
        self.assertTrue(timers[-2][2].cancel.called)  # a new one replaces the old
        self.assertEqual(self.sw.command("cancel the sleep timer", "voice"), "Okay, sleep timer off.")
        self.assertTrue(timers[-1][2].cancel.called)
        self.assertEqual(self.sw.command("sleep timer off", "voice"), "No sleep timer is on.")
        calls = len(self.tv.calls)
        timers[-1][1]()  # a cancelled one firing anyway (Timer.cancel can lose the race): nothing happens
        self.assertEqual(len(self.tv.calls), calls)
        self.sw.command("sleep 30", "telegram")
        timers[-1][1]()  # half an hour later: off, nothing pressed but power
        self.assertEqual(self.tv.calls[calls:], [("power", False)])
        self.assertEqual(self.sw.command("sleep 30", "voice"), "The TV is off.")
        for text in ("sleep well", "go to sleep", "sleep"):
            self.assertIsNone(self.sw.command(text, "voice"), text)

    def test_sleep_timer_when_the_tv_was_already_turned_off(self):
        self.tv.on = True
        self.sw.poll()
        timers = []
        self.sw._after = lambda seconds, fn: timers.append(fn) or mock.Mock()
        self.sw.command("sleep 30", "voice")
        self.tv.on = False
        self.sw.poll()
        calls = len(self.tv.calls)
        timers[-1]()
        self.assertEqual(len(self.tv.calls), calls)  # off already: left alone (pressing power would turn it on)

    def test_sleep_times(self):
        from sentinel.engine.switches import sleep_duration
        for words, seconds in (("30", 1800), ("thirty", 1800), ("45 minutes", 2700), ("an hour", 3600),
                               ("2 hours", 7200), ("hour and a half", 5400), ("half an hour", 1800),
                               ("1 hour 30 minutes", 5400), ("90 minutes", 5400), ("a minute", 60), ("well", None)):
            self.assertEqual(sleep_duration(words), seconds, words)

    def test_times(self):
        from sentinel.engine.switches import tv_duration
        for words, seconds in (("30 seconds", 30), ("two minutes", 120), ("a minute", 60), ("90 secs", 90),
                               ("1 minute 30 seconds", 90), ("a minute and a half", 90), ("half a minute", 30),
                               ("forty five seconds", 45), ("a couple of minutes", 120), ("2 and a half minutes", None),
                               ("the beginning", None), ("1.5 minutes", 90)):
            self.assertEqual(tv_duration(words), seconds, words)

    def test_other_words_are_left_alone(self):
        self.assertEqual(self.sw.command("turn on the patio lights", "voice"), "Okay, turning on the patio lights.")
        self.assertNotIn(("launch",), [c[:1] for c in self.tv.calls])
        for text in ("put on some music", "play some Tom Petty", "open the garage", "turn on alerts"):
            self.assertIsNone(self.sw.command(text, "voice"), text)
            self.assertFalse(self.sw.understands(text), text)
        self.assertTrue(self.sw.understands("put on Netflix"))
        self.assertIn("TV apps (say 'open <app>'):", self.sw.summary())
        self.assertIn("Pluto TV", self.sw.summary())


class TestYouTubeKeyboard(unittest.TestCase):
    """YouTube's own search keyboard, typed by arrows and OK (checked on the Samsung, 2026-11-10: "JUDGE V")."""

    def setUp(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        self.drv = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        self.keys = []
        self.drv.press = lambda host, *keys: self.keys.extend(k[4:] for k in keys)

    def test_clear_type_and_search(self):
        self.drv.type_on_grid("tv", "Judge  v")
        self.assertEqual(" ".join(self.keys),
                         "DOWN DOWN DOWN DOWN RIGHT ENTER "  # CLEAR
                         "LEFT UP UP UP RIGHT RIGHT ENTER DOWN RIGHT RIGHT RIGHT RIGHT ENTER UP UP LEFT LEFT LEFT ENTER "
                         "RIGHT RIGHT RIGHT ENTER LEFT LEFT ENTER DOWN DOWN DOWN LEFT LEFT LEFT LEFT DOWN ENTER "
                         "UP ENTER DOWN RIGHT RIGHT ENTER")  # " V", SEARCH

    def test_numbers_swap_the_keyboard_and_back(self):
        self.drv.type_on_grid("tv", "A1b", start=(0, 0))
        self.assertEqual(" ".join(self.keys),
                         "DOWN DOWN DOWN DOWN RIGHT ENTER LEFT UP UP UP UP ENTER "  # CLEAR, A
                         "DOWN RIGHT RIGHT RIGHT RIGHT RIGHT RIGHT RIGHT ENTER LEFT LEFT LEFT LEFT LEFT LEFT LEFT UP ENTER "
                         "DOWN RIGHT RIGHT RIGHT RIGHT RIGHT RIGHT RIGHT ENTER LEFT LEFT LEFT LEFT LEFT LEFT UP ENTER "
                         "DOWN DOWN DOWN LEFT DOWN RIGHT RIGHT ENTER")

    def test_never_left_of_the_first_column(self):
        self.drv.type_on_grid("tv", "a v o h a")
        col = 0
        for k in self.keys:
            col += {"LEFT": -1, "RIGHT": 1}.get(k, 0)
            self.assertGreaterEqual(col, 0)

    def test_what_isnt_on_the_keyboard(self):
        with self.assertRaises(ValueError):
            self.drv.type_on_grid("tv", "café")
        self.assertEqual(self.keys, [])


class TestSamsungLiveView(unittest.TestCase):
    """"Show cameras" on a Samsung: Sentinel's page in the TV's own browser."""

    def setUp(self):
        patch = mock.patch("sentinel.engine.samsung_tv.OPEN_WAIT", 0)  # (no page ever checks in here)
        patch.start()
        self.addCleanup(patch.stop)
        on = mock.patch("sentinel.engine.samsung_tv.SamsungTVDriver.answering", lambda self, host, timeout=None: {})
        on.start()  # (the TV answers its info request; see the switched-off test below)
        self.addCleanup(on.stop)

    def test_a_stuck_remote_connection_keeps_the_full_app_list(self):
        # (2026-11-16: a hung TV's remote channel left only the 3 common apps it could find, for an hour)
        from sentinel.engine.samsung_tv import APPS_EVERY, APPS_RETRY, SamsungTVDriver
        drv = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        full = {"111": "Netflix", "222": "YouTube", "333": "Hulu", "444": "Plex"}
        drv._tvs = {"aa": {"host": "tv", "on_since": 1.0, "apps": dict(full), "icons": {"111": "/i.png"}, "apps_at": 0.0}}

        def stuck(host, timeout=10.0):
            raise OSError("_ssl.c:983: The handshake operation timed out")
        drv._remote = stuck
        drv._rest = lambda host, path: {"name": "Tubi"}
        self.assertEqual(drv.apps("tv"), full)
        tv = drv._tvs["aa"]
        self.assertEqual(tv["icons"], {"111": "/i.png"})
        self.assertAlmostEqual(tv["apps_at"], time.time() - APPS_EVERY + APPS_RETRY, delta=5)  # asked again soon
        self.assertEqual(drv.apps("tv"), full)  # (and not every time in between)

    def test_a_switched_off_tv_fails_at_once(self):
        # (bug hunt 2026-11-13: it asked about every installed app, ~2 s each, before failing)
        from sentinel.engine.samsung_tv import SamsungTVDriver
        drv = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        drv.live_url = "http://192.168.1.9:8088/"
        asked = []
        drv._visible_app = lambda host: asked.append(host)
        drv.answering = lambda host, timeout=None: None  # switched off
        with self.assertRaises(OSError):
            drv.show_live("tv")
        self.assertEqual(asked, [])
        drv._before_live["tv"] = "youtube"
        self.assertIsNone(drv.live_end("tv"))
        self.assertEqual(asked, [])

    def test_says_when_no_page_came_up(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        drv = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        drv.live_url = "http://192.168.1.9:8088/"
        drv._visible_app = lambda host: None
        drv._send = lambda host, messages: None  # the TV takes the command and does nothing
        with mock.patch("sentinel.engine.samsung_tv.PAGE_WAIT", 0):
            self.assertIs(drv.show_live("tv", path="#map=all"), False)
        drv._send = lambda host, messages: drv.page_poll("tv")  # the page checks in
        self.assertIs(drv.show_live("tv", path="#map=all"), True)

    def test_opens_the_page_in_the_browser(self):
        from sentinel.engine.samsung_tv import BROWSER_APP, SamsungTVDriver
        drv, sent = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-")), []
        drv._send = lambda host, messages: sent.extend(messages)
        self.assertIsNone(drv.live_app("tv"))  # not told where Sentinel is: no button
        with self.assertRaises(ValueError):
            drv.show_live("tv")
        SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[drv]).set_live_url("http://192.168.1.9:8088/")
        self.assertEqual(drv.live_app("tv"), BROWSER_APP)
        with mock.patch("sentinel.engine.samsung_tv.PAGE_WAIT", 0):
            drv.show_live("tv", reload=True)  # no page open: brought forward, then its address (a new tab)
        self.assertEqual([m["params"]["data"] for m in sent],
                         [{"appId": BROWSER_APP, "action_type": "NATIVE_LAUNCH"},
                          {"appId": BROWSER_APP, "action_type": "NATIVE_LAUNCH", "metaTag": "http://192.168.1.9:8088/"}])

    def test_an_open_page_is_told_instead_of_a_new_tab(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        drv, sent = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-")), []
        drv.live_url = "http://192.168.1.9:8088/"
        drv._visible_app = lambda host: None
        self.assertEqual(drv.page_poll("tv")["seq"], 0)  # nothing asked yet
        drv._send = lambda host, messages: sent.extend(messages) or drv.page_poll("tv")  # the page checks in
        drv.show_live("tv", path="#cam=abc")
        self.assertEqual(len(sent), 1)  # just brought forward
        cmd = drv.page_poll("tv")
        self.assertEqual((cmd["path"], cmd["reload"]), ("#cam=abc", False))
        self.assertGreater(cmd["seq"], 0)

    def test_back_to_what_the_cameras_covered_where_it_was(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        drv, sent, posted = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-")), [], []
        drv.live_url = "http://192.168.1.9:8088/"
        apps = {"11101200001": {"running": True, "visible": True}, "111299001912": {"running": False, "visible": False}}
        drv.apps = lambda host: {"11101200001": "Netflix", "111299001912": "YouTube"}
        drv._send = lambda host, messages: sent.extend(messages) or drv.page_poll("tv")

        def rest(host, path="", method="GET", timeout=None):
            app_id = path.split("/")[-1]
            if method == "POST":
                posted.append(app_id)
                apps[app_id].update(running=True, visible=True)
            return dict(apps[app_id])
        drv._rest = rest
        drv.show_live("tv")  # Netflix was on
        apps["11101200001"]["visible"] = False  # ...and keeps running behind the browser
        self.assertEqual(drv.live_return("tv"), "Netflix")
        native = {"works": True}

        def send(host, messages):
            sent.extend(messages)
            data = messages[-1]["params"]["data"]
            if data["appId"] in apps and (data["action_type"] == "DEEP_LINK" or native["works"]):
                apps[data["appId"]]["visible"] = True  # it came forward
            return drv.page_poll("tv")
        drv._send = send
        with mock.patch("sentinel.engine.samsung_tv.time.sleep"):
            self.assertEqual(drv.live_back("tv"), "Netflix")
        # resumed the way the browser is brought forward (a DEEP_LINK started YouTube over, 2026-11-11)
        self.assertEqual(sent[-1]["params"]["data"], {"appId": "11101200001", "action_type": "NATIVE_LAUNCH"})
        self.assertEqual(posted, [])  # not started over
        sent.clear()
        drv.launch("tv", "11101200001")  # already on screen: left alone
        self.assertEqual(sent, [])
        apps["11101200001"]["visible"], native["works"] = False, False  # an app that ignores NATIVE_LAUNCH
        with mock.patch("sentinel.engine.samsung_tv.RESUME_WAIT", 0.01):
            drv.launch("tv", "11101200001")
        self.assertEqual([m["params"]["data"]["action_type"] for m in sent], ["NATIVE_LAUNCH", "DEEP_LINK"])
        self.assertEqual(posted, [])
        self.assertIsNone(drv.live_return("tv"))  # once back, the button goes
        apps["11101200001"]["visible"] = True  # watching Netflix again
        drv.show_live("tv")
        apps["11101200001"].update(running=False, visible=False)  # the TV closed Netflix behind the map (memory)
        self.assertEqual(drv.live_return("tv"), "Netflix")  # still offered: Back opens it again
        self.assertEqual(drv.live_back("tv"), "Netflix")
        self.assertEqual(posted[-1], "11101200001")  # (started, from its first screen)
        posted.clear()
        apps["11101200001"]["visible"] = True
        apps["11101200001"]["visible"] = True  # watching Netflix again
        drv.show_live("tv")
        apps["11101200001"].update(running=False, visible=False)  # the TV closed Netflix behind the camera
        self.assertEqual(drv.live_end("tv"), "Netflix")  # time's up: opened again (from its first screen)
        self.assertEqual(posted[-1], "11101200001")
        drv.launch("tv", "111299001912")  # not running: started the usual way
        self.assertEqual(posted[-1], "111299001912")


    def test_a_failed_back_keeps_the_app_and_tries_the_tv_start(self):
        # 2026-11-10: the first failed Back press forgot YouTube TV, so every press after it failed too
        from sentinel.engine.samsung_tv import SamsungTVDriver
        drv, posted = SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-")), []
        drv._before_live["tv"] = "3201707014489"
        drv.apps = lambda host: {"3201707014489": "YouTube TV"}

        def fail(host, app_id, back=False):
            raise OSError("the TV closed the connection")
        drv.launch = fail

        def rest(host, path="", method="GET", timeout=None):
            if method == "POST":
                posted.append(path)
                if len(posted) == 1:
                    raise OSError("timed out")
            return {}
        drv._rest = rest
        with self.assertRaises(OSError):
            drv.live_back("tv")  # both ways failed...
        self.assertEqual(drv._before_live.get("tv"), "3201707014489")  # ...but it's still remembered
        self.assertEqual(drv.live_back("tv"), "YouTube TV")  # so the next press works
        self.assertEqual(posted, ["applications/3201707014489"] * 2)
        self.assertNotIn("tv", drv._before_live)

class TestCameraOnTV(unittest.TestCase):
    """A routine's "show the Front Door camera on the TV", then back to the show."""

    def setUp(self):
        self.now, self.timers = 1000.0, []
        self.sw = SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[], clock=lambda: self.now)
        self.sw._after = lambda delay, fn: self.timers.append(fn)
        self.tv = types.SimpleNamespace(live_url="http://192.168.1.9:8088/", shown=[], backs=0, covering=True)
        self.tv.show_live = lambda host, reload=False, path="": self.tv.shown.append(path)
        self.tv.live_end = lambda host: setattr(self.tv, "backs", self.tv.backs + 1) if self.tv.covering else None
        self.switch = types.SimpleNamespace(id="samsung-1", name="TV", on=True, online=True)
        self.sw._tv_for = lambda sid: (self.switch, self.tv, "192.168.1.55") if sid == "samsung-1" else None

    def run_timers(self):
        timers, self.timers = self.timers, []
        for fn in timers:
            fn()

    def test_shows_then_goes_back_and_more_sightings_keep_it_up(self):
        self.assertTrue(self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)[0])
        self.now += 40
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)  # still there: not reloaded, just longer
        self.assertEqual(self.tv.shown, ["#cam=abc"])
        self.now += 25
        self.run_timers()  # the first minute is up, but the second sighting asked for more
        self.assertEqual(self.tv.backs, 0)
        self.now += 40
        self.run_timers()
        self.assertEqual(self.tv.backs, 1)  # back to Netflix

    def test_a_pets_map_from_the_pet_tracker_page(self):
        # 2026-11-23 voice note: a "Show on TV" button with a TV picker, instead of asking Jarvis each time
        self.assertEqual(self.sw.tv_show_page("samsung-1", "Xena's location", "#map=3"),
                         (True, "Okay, Xena's location is on the TV."))
        self.assertEqual(self.tv.shown, ["#map=3"])
        self.assertFalse(self.sw.tv_show_page("nope", "Xena's location", "#map=3")[0])
        self.tv.live_url = None
        self.assertEqual(self.sw.tv_show_page("samsung-1", "Xena's location", "#map=3"), (False, "That TV can't show a map."))

    def test_off_tv_and_someone_already_changed_it(self):
        self.switch.on = False
        self.assertFalse(self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)[0])  # never turns the TV on
        self.assertEqual(self.tv.shown, [])
        self.switch.on = True
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)
        self.tv.covering = False  # someone tapped Back or opened YouTube
        self.now += 61
        self.run_timers()
        self.assertEqual(self.tv.backs, 0)  # leave them be

    def test_stays_while_the_visitor_moves_then_never_past_ten_minutes(self):
        # 2026-11-14 (the user): "as long as the person is there or until someone tells Jarvis to change it back"
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)
        for _ in range(4):  # standing at the door, shifting about: movement on that camera
            self.now += 50
            self.sw.keep_camera_up("#cam=abc")
            self.sw.keep_camera_up("#cam=other")  # (another camera's movement doesn't count)
            self.run_timers()
        self.assertEqual(self.tv.backs, 0)  # 200 s and still up
        self.now += 61
        self.run_timers()
        self.assertEqual(self.tv.backs, 1)  # a minute after the movement stopped: back to the show
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)  # a tree in the wind: movement all evening
        for _ in range(30):
            self.now += 30
            self.sw.keep_camera_up("#cam=abc")
            self.run_timers()
        self.assertEqual(self.tv.backs, 2)  # gone back after 10 minutes anyway

    def test_go_back_ends_this_visit(self):
        self.tv.live_back = lambda host: "YouTube TV"
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)
        self.assertEqual(self.sw.tv_live("samsung-1", False, back=True), (True, "YouTube TV"))
        self.now += 20
        self.sw.keep_camera_up("#cam=abc")
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)  # the same visitor seen again
        self.assertEqual(self.tv.shown, ["#cam=abc"])  # not brought back up
        self.now += 61
        self.run_timers()
        self.assertEqual(self.tv.backs, 0)  # (already back: nothing pressed)
        self.sw.tv_show_camera("samsung-1", "#cam=abc", 60)  # the next visitor: shown again
        self.assertEqual(self.tv.shown, ["#cam=abc", "#cam=abc"])


class TestOneCameraByVoice(unittest.TestCase):
    def test_show_me_the_front_door(self):
        tv = FakeTV()
        tv.live_url, tv.shown = "http://192.168.1.9:8088/", []
        tv.show_live = lambda host, reload=False, path="": tv.shown.append(path)
        sw = SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[FakeKasa(), tv], clock=lambda: NOW)
        sw.discover()
        sw.camera_lookup = lambda words: ("Front Door", "#cam=abc") if words.lower() == "front door" else None
        self.assertEqual(sw.command("Show me the front door", "voice"), "Okay, the Front Door camera is on the TV.")
        self.assertEqual(sw.command("put the front door camera on the TV", "voice"), "Okay, the Front Door camera is on the TV.")
        self.assertEqual(tv.shown, ["#cam=abc", "#cam=abc"])
        self.assertIsNone(sw.tv_parse("show me the weather"))  # not a camera: left for others

    def test_show_me_where_someone_is(self):
        tv = FakeTV()
        tv.live_url, tv.shown = "http://192.168.1.9:8088/", []
        tv.show_live = lambda host, reload=False, path="": tv.shown.append(path)
        sw = SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[FakeKasa(), tv], clock=lambda: NOW)
        sw.discover()
        sw.camera_lookup = lambda words: ("Kate's location", "#map=3") if words.lower() == "kate's location" else None
        self.assertEqual(sw.command("Show me Kate's location", "voice"), "Okay, Kate's location is on the TV.")
        self.assertEqual(tv.shown, ["#map=3"])

    def test_lets_play_darts(self):
        from sentinel.engine.switches import DARTS_WORDS

        for words in ("darts", "the dartboard", "a game of darts", "dart board", "the darts score", "darts scoreboard"):
            self.assertTrue(DARTS_WORDS.match(words), words)
        for words in ("dark side of the moon", "yahtzee", "front door"):
            self.assertFalse(DARTS_WORDS.match(words), words)
        tv = FakeTV()
        tv.live_url, tv.shown = "http://192.168.1.9:8088/", []
        tv.show_live = lambda host, reload=False, path="": tv.shown.append(path)
        sw = SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[FakeKasa(), tv], clock=lambda: NOW)
        sw.discover()
        sw.camera_lookup = lambda words: ("the darts scoreboard", "#map=darts") if DARTS_WORDS.match(words) else None
        for said in ("Let's play darts", "play darts on the TV", "show the dartboard on the TV", "put the darts score on the TV"):
            self.assertEqual(sw.command(said, "voice"), "Okay, the darts scoreboard is on the TV.", said)
        self.assertEqual(tv.shown[-1], "#map=darts")

    def test_lets_play_yahtzee(self):
        from sentinel.engine.switches import GAME_WORDS
        tv = FakeTV()
        tv.live_url, tv.shown = "http://192.168.1.9:8088/", []
        tv.show_live = lambda host, reload=False, path="": tv.shown.append(path)
        sw = SmartSwitches(tempfile.mkdtemp(prefix="sentinel-sw-"), drivers=[FakeKasa(), tv], clock=lambda: NOW)
        sw.discover()
        sw.camera_lookup = lambda words: ("the dice game", "#map=game") if GAME_WORDS.match(words) else None
        for said in ("Let's play Yahtzee", "lets play a game of yahtzee", "play yahtzee on the TV",
                     "start the dice game", "put the dice game on the TV", "can we play dice"):
            self.assertEqual(sw.command(said, "voice"), "Okay, the dice game is on the TV.", said)
        self.assertIsNone(sw.tv_parse("play some Tom Petty"))  # (still Spotify's)
        self.assertIsNone(sw.tv_parse("let's play a game"))
        self.assertEqual(set(tv.shown), {"#map=game"})


class TestSamsungDriver(unittest.TestCase):
    """The power dance: a TV that's off doesn't answer; the wake packet wakes only its network (picture
    still dark) and the power button lights the picture. Tested on a UN65NU6900, 2026-11-03."""

    def setUp(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        self.dir = tempfile.mkdtemp(prefix="sentinel-tv-")
        self.drv = SamsungTVDriver(self.dir)
        self.net, self.picture, self.log = False, False, []
        self.drv._rest = self.rest
        self.drv._wake = lambda mac, host: self.log.append("wake") or setattr(self, "net", True)
        self.drv.press = lambda host, *keys: self.log.append(keys) or self.power()
        self.drv._ready = lambda host: self.net  # fully awake (port 9197) as soon as it answers, unless a test says
        patches = [mock.patch("sentinel.engine.samsung_tv.time.sleep")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.drv._learn("192.168.1.60", {"device": {"type": "Samsung SmartTV", "name": "[TV] TV",
                                                    "modelName": "UN65NU6900", "wifiMac": "00:11:22:33:44:55"}})

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def rest(self, host, path="", method="GET", timeout=None):
        if not self.net:
            raise OSError("timed out")
        return {"device": {"type": "Samsung SmartTV"}}

    def power(self):
        self.picture = not self.picture
        self.net = self.picture

    def test_learns_the_tv(self):
        info = self.drv.status("192.168.1.60")
        self.assertEqual((info["alias"], info["model"], info["mac"], info["relay_state"]),
                         ("TV", "Samsung UN65NU6900", "001122334455", 0))  # off: not answering, no error
        with open(os.path.join(self.dir, "samsung_tv.json")) as f:
            self.assertIn("001122334455", json.load(f))
        self.assertEqual(oct(os.stat(os.path.join(self.dir, "samsung_tv.json")).st_mode & 0o777), "0o600")

    def test_on_wakes_then_presses_power(self):
        self.drv.set("192.168.1.60", None, True)
        self.assertEqual(self.log, ["wake", ("KEY_POWER",)])
        self.assertTrue(self.picture)
        self.log.clear()
        self.drv.set("192.168.1.60", None, True)  # already on: no button (it would switch it off)
        self.assertEqual(self.log, [])

    def test_too_deeply_asleep_the_infrared_power_button(self):
        # off a while: its Wi-Fi is gone and the wake packet does nothing (2026-11-04); a BroadLink's Power button
        self.drv._wake = lambda mac, host: self.log.append("wake")  # (no answer)
        pressed = []
        with mock.patch("sentinel.engine.samsung_tv.WAKE_SECONDS", 0):
            with self.assertRaises(OSError):
                self.drv.set("192.168.1.60", None, True)  # no BroadLink button taught: as before
            self.drv.ir_power = lambda: pressed.append("ir") or True
            with mock.patch("sentinel.engine.samsung_tv.IR_BOOT_SECONDS", 0):
                self.drv.set("192.168.1.60", None, True)
        self.assertEqual(pressed, ["ir"])
        self.assertTrue(self.drv._tvs["001122334455"].get("on_since"))
        self.assertNotIn(("KEY_POWER",), self.log)  # (nothing over the network: it isn't there)
        # "turn on YouTube" 15 s later, its network still not up: never the button again (it switched it off)
        with mock.patch("sentinel.engine.samsung_tv.WAKE_SECONDS", 0), \
                mock.patch("sentinel.engine.samsung_tv.IR_BOOT_SECONDS", 0):
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 1)  # starting up: still on
            self.drv.set("192.168.1.60", None, True)
        self.assertEqual(pressed, ["ir"])

    def test_two_requests_at_once_press_power_once(self):
        # A second tap (or the phone and a voice request together) while the first was still turning the TV on:
        # both pressed Power and the second switched it straight back off (2026-11-19 21:19, 2026-11-25 14:05).
        import threading as _th
        self.drv._wake = lambda mac, host: self.log.append("wake")  # deeply asleep: the infrared button
        pressed, inside, go = [], _th.Event(), _th.Event()

        def ir():
            pressed.append("ir")
            inside.set()
            go.wait(5)  # (the second request arrives while this one is still busy)
            self.net = self.picture = True
            return True
        self.drv.ir_power = ir
        with mock.patch("sentinel.engine.samsung_tv.WAKE_SECONDS", 0), \
                mock.patch("sentinel.engine.samsung_tv.IR_BOOT_SECONDS", 0):
            first = _th.Thread(target=self.drv.set, args=("192.168.1.60", None, True))
            first.start()
            self.assertTrue(inside.wait(5))
            second = _th.Thread(target=self.drv.set, args=("192.168.1.60", None, True))
            second.start()
            go.set()
            first.join(5)
            second.join(5)
        self.assertEqual(pressed, ["ir"])
        self.assertNotIn(("KEY_POWER",), self.log)
        self.assertTrue(self.picture)

    def test_found_at_a_new_address(self):
        # the router gave the TV a new address after a deep sleep (2026-11-10): .55 -> .245
        self.net = True
        seen = {"192.168.1.245"}
        self.drv.answering = lambda host, timeout=None: (
            {"device": {"type": "Samsung SmartTV", "wifiMac": "00:11:22:33:44:55", "modelName": "UN65NU6900"}}
            if host in seen else None)
        with mock.patch("sentinel.engine.samsung_tv._arp_hosts", lambda macs: ["192.168.1.245"]), \
                mock.patch("sentinel.engine.samsung_tv.socket.socket"):
            found = self.drv.discover(wait=0)
        self.assertEqual([h for h, _ in found], ["192.168.1.245"])
        self.assertEqual(self.drv._tvs["001122334455"]["host"], "192.168.1.245")

    def test_off_presses_power_once(self):
        self.net = self.picture = True
        self.drv._screen("001122334455", True)  # known to be on
        self.drv.set("192.168.1.60", None, False)
        self.drv.set("192.168.1.60", None, False)
        self.assertEqual(self.log, [("KEY_POWER",)])
        self.assertFalse(self.picture)

    def test_a_dark_wake_up_isnt_on(self):
        """Switched off, the TV wakes its network for ~2 minutes now and then with the screen dark."""
        clock = [NOW]
        with mock.patch("sentinel.engine.samsung_tv.time.time", side_effect=lambda: clock[0]):
            self.net = True  # awake, picture dark
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 0)
            clock[0] += 130
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 0)
            self.drv.set("192.168.1.60", None, True)  # 2026-11-03 13:18: this used to be taken for "already on"
            self.assertEqual(self.log, [("KEY_POWER",)])  # no wake packet needed: it's awake
            self.assertTrue(self.picture)
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 1)

    def test_power_press_lost_while_switching_off_is_pressed_again(self):
        """2026-11-03 18:39: 2.5 min after switch-off the TV still answered, the press was lost and it went away."""
        self.net, gone, first = True, [0], [True]
        real_rest = self.rest

        def rest(*a, **k):
            if gone[0]:
                gone[0] -= 1
                raise OSError("timed out")
            return real_rest(*a, **k)

        def press(host, *keys):
            self.log.append(keys)
            if first.pop() if first else False:
                gone[0] = 3  # finishing its shutdown: away for a while, then back with the picture still dark
                return
            self.power()
        self.drv._rest, self.drv.press = rest, press
        self.drv._off_at["192.168.1.60"] = time.time() - 150  # (Sentinel switched it off 2.5 min ago)
        self.drv.set("192.168.1.60", None, True)
        self.assertEqual([x for x in self.log if x != "wake"], [("KEY_POWER",), ("KEY_POWER",)])
        self.assertTrue(self.picture)

    def test_power_waits_until_fully_awake(self):
        """2026-11-03 18:48: power pressed 1 s after the wake was ignored; its last services start ~30 s later."""
        starting = [3]

        def ready(host):
            if starting[0]:
                starting[0] -= 1
                self.log.append("not ready")
                return False
            return self.net
        self.drv._ready = ready
        self.drv.set("192.168.1.60", None, True)
        self.assertEqual(self.log.index(("KEY_POWER",)), len(self.log) - 1)  # pressed only after...
        self.assertEqual(self.log.count("not ready"), 3)  # ...waiting through the start-up
        self.assertTrue(self.picture)

    def test_another_model_without_that_service_still_gets_the_press(self):
        self.drv._ready = lambda host: False
        self.drv.set("192.168.1.60", None, True)
        self.assertIn(("KEY_POWER",), self.log)
        self.assertTrue(self.picture)

    def test_off_works_on_a_tv_turned_on_with_its_own_remote(self):
        """2026-11-03 18:43: on with its own remote (cable, no app showing), "turn off the TV" said OK but did nothing."""
        clock = [NOW]
        with mock.patch("sentinel.engine.samsung_tv.time.time", side_effect=lambda: clock[0]):
            self.net = self.picture = True
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 0)  # not known to be on yet
            self.drv.set("192.168.1.60", None, False)
            self.assertEqual(self.log, [("KEY_POWER",)])
            self.assertFalse(self.picture)
            self.net = True  # still answering while it shuts down: asking again mustn't switch it back on
            clock[0] += 60
            self.drv.set("192.168.1.60", None, False)
            self.assertEqual(self.log, [("KEY_POWER",)])

    def test_on_with_its_own_remote_shows_after_a_while(self):
        clock = [NOW]
        with mock.patch("sentinel.engine.samsung_tv.time.time", side_effect=lambda: clock[0]):
            self.net = self.picture = True
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 0)
            clock[0] += 250  # longer than any dark wake-up
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 1)
            self.net = self.picture = False  # off with its own remote: gone at once
            clock[0] += 10
            self.assertEqual(self.drv.status("192.168.1.60")["relay_state"], 0)

    def test_never_woken_tv_says_so(self):
        self.drv._wake = lambda mac, host: self.log.append("wake")  # "Power On with Mobile" is off
        with mock.patch("sentinel.engine.samsung_tv.time.time", side_effect=[NOW + i for i in range(200)]):
            with self.assertRaises(OSError):
                self.drv.set("192.168.1.60", None, True)
        self.assertNotIn(("KEY_POWER",), self.log)

    def test_app_names(self):
        from sentinel.engine.switches import _app_words
        self.assertEqual(_app_words("Disney+"), _app_words("disney plus"))
        self.assertEqual(_app_words("Spotify - Music and Podcasts"), ["spotify"])
        self.assertEqual(_app_words("Pluto TV: Free Movies & Shows"), ["pluto", "tv"])
        self.assertNotEqual(_app_words("YouTube TV"), _app_words("YouTube"))


class TestSamsungStuckRemote(unittest.TestCase):
    """A TV whose remote channel says nothing (hung, or an Allow pop-up waiting) is given up on after a few seconds,
    once: 10 s and a second try froze the phone's remote for 20 s per tap (2026-11-20)."""

    def setUp(self):
        from sentinel.engine.samsung_tv import SamsungTVDriver
        self.dir = tempfile.mkdtemp(prefix="sentinel-tv-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.drv = SamsungTVDriver(self.dir)
        self.drv._tvs = {"aa": {"host": "tv", "token": "123", "on_since": 1.0}}

    def silent_socket(self, host, path, timeout):
        import socket
        self.timeouts.append(timeout)

        class Silent:
            def recv(self, n):
                raise socket.timeout("timed out")

            def close(self):
                pass
        return Silent()

    def test_a_silent_tv_is_given_up_on_quickly(self):
        from sentinel.engine.samsung_tv import HELLO_SECONDS, PAIR_SECONDS, STUCK
        self.timeouts = []
        self.drv._socket = self.silent_socket
        with self.assertRaises(OSError) as e:
            self.drv._remote("tv")
        self.assertEqual(str(e.exception), STUCK)
        self.assertIn("Allow", STUCK)
        self.drv._tvs["aa"]["token"] = ""  # never allowed yet: time to walk over and press Allow
        with self.assertRaises(OSError):
            self.drv._remote("tv")
        self.assertEqual(self.timeouts, [HELLO_SECONDS, PAIR_SECONDS])

    def test_a_press_waits_for_one_try_only(self):
        tries, clock = [], [1000.0]

        def stuck(host, timeout=None):
            tries.append(host)
            clock[0] += 4.0  # the hello wait ran out
            raise OSError("stuck")
        self.drv._remote = stuck
        with mock.patch("sentinel.engine.samsung_tv.time.time", lambda: clock[0]):
            with self.assertRaises(OSError):
                self.drv.press("tv", "KEY_HOME")
        self.assertEqual(len(tries), 1)

    def test_a_quick_refusal_is_tried_again(self):
        tries = []

        def refused(host, timeout=None):
            tries.append(host)
            raise OSError("connection refused")
        self.drv._remote = refused
        with self.assertRaises(OSError):
            self.drv.press("tv", "KEY_HOME")
        self.assertEqual(len(tries), 2)


class TestVoiceHint(unittest.TestCase):
    def test_tv_apps_in_the_hint(self):
        from sentinel.audio.voice import whisper_prompt
        hint = whisper_prompt(["Kate"], ["patio lights"], ["Netflix", "Disney+", "Paramount+"])
        self.assertIn("Turn on the TV to Netflix. Put on Disney Plus, Paramount Plus.", hint)
        self.assertNotIn("TV to", whisper_prompt(["Kate"], ["patio lights"]))
        hint = whisper_prompt(["Kate"], [], [], ["Mötley Crüe", "Shinedown", "Def Leppard"])
        self.assertIn("Play Mötley Crüe. Play some Shinedown, Def Leppard.", hint)


class TestRemote(unittest.TestCase):
    """The web remote: buttons from a fixed list, apps by id, typing, the TV's own app icons."""

    def setUp(self):
        import socket

        import bcrypt

        from sentinel.web.frame_broker import FrameBroker
        from sentinel.web.server import WebServer

        self.dir = tempfile.mkdtemp(prefix="sentinel-switches-")
        self.tv = FakeTV()
        self.sw = SmartSwitches(self.dir, drivers=[FakeKasa(), self.tv])
        self.sw.discover()
        sleep = mock.patch("sentinel.engine.switches.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)
        manager = SettingsManager(settings_file=os.path.join(self.dir, "settings.json"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        manager.settings["web"].update({"enabled": True, "port": port})
        manager.settings["web"]["auth"].update({"username": "alex", "password_hash": bcrypt.hashpw(
            b"pw", bcrypt.gensalt(rounds=4)).decode()})
        self.server = WebServer(manager, FrameBroker(), engine=mock.Mock(switches=self.sw))
        self.assertTrue(self.server.start())
        self.server._auth.validate_session = lambda token, ip: mock.Mock(username="alex")
        self.client = self.server._app.test_client()
        self.tv_id = "samsung-001122334455"

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def post(self, path, body, header=True):
        return self.client.post(path, json=body, headers={"X-Sentinel-Request": "1"} if header else {})

    def test_view_lists_apps_without_system_ones(self):
        self.tv.apps = lambda host: {"11101200001": "Netflix", "x1": "Gallery", "3201808016802": "Pluto TV: Free Movies & Shows"}
        v = self.client.get(f"/api/tv/{self.tv_id}").get_json()
        self.assertEqual(v["name"], "TV")
        self.assertEqual([a["name"] for a in v["apps"]], ["Netflix", "Pluto TV"])
        self.assertEqual(self.client.get("/api/tv/kasa-50c7bf000001").status_code, 404)  # a plug has no remote

    def test_buttons(self):
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/key", {"key": "up"}).status_code, 200)
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/key", {"key": "vol_down"}).status_code, 200)
        self.assertEqual(self.tv.calls, [("press", "KEY_UP"), ("press", "KEY_VOLDOWN")])
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/key", {"key": "KEY_FACTORY"}).status_code, 400)  # not on the list
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/key", {"key": "up"}, header=False).status_code, 400)
        self.assertEqual(len(self.tv.calls), 2)

    def test_apps_and_typing(self):
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/open", {"app": "11101200001"}).status_code, 200)
        self.assertEqual(self.tv.calls, [("power", True), ("launch", "11101200001")])  # it was off
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/open", {"app": "999"}).status_code, 400)
        self.assertEqual(self.post(f"/api/tv/{self.tv_id}/type", {"text": "judge judy"}).status_code, 200)
        self.assertEqual(self.tv.calls[-1], ("type", "judge judy"))

    def test_icons(self):
        r = self.client.get(f"/api/tv/{self.tv_id}/icon/11101200001")
        self.assertEqual((r.status_code, r.mimetype, r.data), (200, "image/png", b"\x89PNG fake"))
        self.assertEqual(self.client.get(f"/api/tv/{self.tv_id}/icon/3201808016802").status_code, 404)



GETEVENT = """add device 1: /dev/input/event0
  name:     "aml_keypad"
  events:
    KEY (0001): 0074
  input props:
    <none>
add device 2: /dev/input/event3
  name:     "cec_input"
  events:
    KEY (0001): 0001  0002  0003  0004  0005  0006  0007  0008
                0009  000a  000b  001c  0067  0069  006a  006c
                0071  0072  0073  008b  009e  00a4  00a8  00ac
                00c8  00c9  00d0  0161
    MSC (0004): 0004
  input props:
    <none>
"""


class FakeFireShell:
    """What a Fire TV answers to the ADB shell commands FireTVDriver sends."""

    def __init__(self):
        self.awake, self.focus, self.commands, self.uptime = True, "de.ozerov.fully", [], 50000.0

    def __call__(self, host, command, timeout=None):
        self.commands.append(command)
        if command.startswith("getprop ro.product.manufacturer"):
            return "Amazon\nAFTEAMR311\nAlex's 2nd TV\nG000SERIAL00001\n"
        if command.startswith("dumpsys power"):
            return "  mWakefulness=" + ("Awake" if self.awake else "Asleep") + "\n" + (
                f"{self.uptime:.2f} 9000.00\n" if "uptime" in command else "")
        if command.startswith("pm list packages -3"):
            return ("package:de.ozerov.fully\npackage:com.netflix.ninja\n---\npackage:com.amazon.avod\n"
                    "package:com.amazon.firebat\npackage:com.amazon.tv.launcher\npackage:com.droidlogic.factory\n"
                    "package:de.ozerov.fully\npackage:com.netflix.ninja\n")
        if command.startswith("getevent -p"):
            return GETEVENT
        if command.startswith("sendevent /dev/input/event3 0 0 0 && echo ok"):
            return "ok\n"
        if command.startswith("dumpsys window"):
            return f"  mCurrentFocus=Window{{7c9a212 u0 {self.focus}/{self.focus}.MainActivity}}\n"
        if "KEYCODE_WAKEUP" in command and "monkey" not in command:
            self.awake = True
        if "KEYCODE_SLEEP" in command:
            self.awake = False
        return ""


class TestFireTV(unittest.TestCase):
    def setUp(self):
        from sentinel.engine.fire_tv import FireTVDriver
        self.dir = tempfile.mkdtemp(prefix="sentinel-fire-")
        self.fire = FireTVDriver(self.dir)
        self.shell = FakeFireShell()
        self.fire._shell = self.shell
        self.fire._scan = lambda: ["192.168.1.70"]
        self.tv = FakeTV()
        self.sw = SmartSwitches(self.dir, drivers=[FakeKasa(), self.tv, self.fire], clock=lambda: NOW)
        self.sw.discover()
        sleeps = [mock.patch("sentinel.engine.switches.time.sleep"), mock.patch("sentinel.engine.fire_tv.time.sleep")]
        for p in sleeps:
            p.start()
            self.addCleanup(p.stop)
        fire = next(s for s in self.sw.switches() if s.device.startswith("Fire") or s.model.startswith("Fire"))
        self.assertTrue(self.sw.rename(fire.id, "Sentinel TV")[0])
        self.fire_id = fire.id

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_found_with_its_real_screen_state(self):
        fire = next(s for s in self.sw.switches() if s.id == self.fire_id)
        self.assertEqual((fire.name, fire.icon, fire.on, fire.model), ("Sentinel TV", "tv", True, "Fire TV AFTEAMR311"))
        self.assertTrue(self.fire_id.startswith("firetv-") and len(self.fire_id) == len("firetv-") + 12)
        self.assertEqual(self.sw.command("turn off the sentinel tv", "voice"), "Okay, turning off the Sentinel TV.")
        self.assertIn("input keyevent KEYCODE_SLEEP", self.shell.commands)
        self.assertFalse(next(s for s in self.sw.switches() if s.id == self.fire_id).on)
        self.assertEqual(oct(os.stat(os.path.join(self.dir, "fire_tv.json")).st_mode & 0o777), "0o600")

    def test_a_map_or_camera_on_the_sentinel_tv(self):
        # 2026-11-10: "show the planes on the Sentinel TV" went to the Samsung (the Fire TV couldn't show a map)
        self.tv.live_url = None
        self.tv.show_live = lambda host, reload=False, path="": self.fail("the Samsung was asked")
        self.sw.set_live_url("http://192.168.1.9:8088/")
        self.sw.camera_lookup = lambda words: ("the plane map", "#map=planes") if "planes" in words.lower() else None
        self.assertEqual(self.sw.command("show the planes on the sentinel tv", "voice"),
                         "Okay, the plane map is on the Sentinel TV.")
        self.assertEqual(self.sw.tv_page("192.168.1.70")["path"], "#map=planes")  # the kiosk page takes it
        # as heard on 2026-11-10 (went to Claude, then to the Samsung): four words before "TV"
        self.assertEqual(self.sw.command("Show planes on the fire or Sentinel TV.", "voice"),
                         "Okay, the plane map is on the Sentinel TV.")
        self.assertTrue(any("monkey -p de.ozerov.fully" in c for c in self.shell.commands))  # and is brought forward
        self.assertIn("Sentinel TV", self.sw.camera_tvs().values())  # routines can show a camera there too
        self.assertEqual(self.fire.live_end("192.168.1.70"), "the cameras")  # a routine's time is up: the grid
        self.assertEqual(self.sw.tv_page("192.168.1.70")["path"], "")
        self.assertIsNone(self.fire.live_end("192.168.1.70"))  # (already there)
        self.assertEqual(self.sw.tv_live(self.fire_id, False), (True, "showing"))  # Show cameras: closes a map too
        self.assertEqual(self.sw.tv_page("192.168.1.70")["path"], "")

    def test_the_live_view_comes_up_after_a_power_cut(self):
        # 2026-11-17: power back on, the Sentinel TV sat on Amazon's home screen (its screensaver), not the cameras
        launches = lambda: sum("monkey -p de.ozerov.fully" in c for c in self.shell.commands)
        self.shell.uptime, self.shell.focus = 95.0, "com.amazon.tv.launcher"
        self.sw.poll()
        self.assertEqual(launches(), 1)
        self.sw.poll()
        self.assertEqual(launches(), 1)  # once per start: going Home afterwards is the family's choice
        self.shell.uptime, self.shell.focus = 40.0, "com.netflix.ninja"  # started again, someone already watching
        self.sw.poll()
        self.sw.poll()
        self.assertEqual(launches(), 1)
        self.shell.uptime, self.shell.focus = 5000.0, "com.amazon.tv.launcher"  # long running: left alone
        self.fire._started.clear()
        self.sw.poll()
        self.assertEqual(launches(), 1)

    def test_a_map_shown_while_adb_is_busy(self):
        # 2026-11-14: the phone remote's screen mirror held the one ADB connection: the kiosk page took Xena's map by
        # itself, but Jarvis said "The Sentinel TV isn't answering"
        self.sw.set_live_url("http://192.168.1.9:8088/")
        self.sw.camera_lookup = lambda words: ("Grace's location", "#map=4") if "grace" in words.lower() else None
        real = self.shell

        def busy(host, command, timeout=None):
            if "monkey" in command:
                self.sw.tv_page("192.168.1.70")  # (the page checked in meanwhile)
                raise ConnectionRefusedError("adb busy")
            return real(host, command, timeout)

        self.fire._shell = busy
        self.assertEqual(self.sw.command("show grace on the sentinel tv", "voice"), "Okay, Grace's location is on the Sentinel TV.")

        def down(host, command, timeout=None):  # no page checking in either: really not answering
            if "monkey" in command:
                raise ConnectionRefusedError("adb busy")
            return real(host, command, timeout)

        self.fire._shell = down
        with mock.patch("sentinel.engine.fire_tv.PAGE_TAKE_WAIT", 0.05):
            self.assertIn("isn't answering", self.sw.command("show grace on the sentinel tv", "voice"))

    def test_after_a_restart_with_adb_refusing(self):
        # 2026-11-14: this PC lost power; afterwards the Fire TV reset every ADB connection for hours, dropped off
        # the TV list, and "show Xena's location on the Sentinel TV" went to the Samsung. Its kiosk page kept asking.
        self.tv.live_url = "http://192.168.1.9:8088/"  # (the Samsung can show maps too: it was the one used)
        self.tv.show_live = lambda host, reload=False, path="": self.fail("the Samsung was asked")
        self.fire._shell = lambda host, command, timeout=None: (_ for _ in ()).throw(ConnectionResetError("reset"))
        sw = SmartSwitches(self.dir, drivers=[FakeKasa(), self.tv, self.fire], clock=lambda: NOW)
        sw.set_live_url("http://192.168.1.9:8088/")
        sw.camera_lookup = lambda words: ("Grace's location", "#map=4") if "grace" in words.lower() else None
        with mock.patch("sentinel.engine.fire_tv.PAGE_TAKE_WAIT", 0.05):
            sw.poll()
            self.assertNotIn(self.fire_id, [s.id for s in sw.switches()])  # (nothing heard from it at all)
            reply = sw.command("show grace on the sentinel tv", "voice")
            self.assertIn("Sentinel TV isn't answering", reply)
            self.assertIn("didn't put it on another TV", reply)
            # its camera page asks what to show (no ADB needed): it's listed again and takes the map
            self.assertEqual(sw.tv_page("192.168.1.70")["path"], "")
            sw.poll()
            self.assertTrue(next(s for s in sw.switches() if s.id == self.fire_id).on)
            self.fire._page_seen["192.168.1.70"] = time.time() + 1  # (the page keeps asking every 2 s)
            self.assertEqual(sw.command("show grace on the sentinel tv", "voice"), "Okay, Grace's location is on the Sentinel TV.")
            self.assertEqual(sw.tv_page("192.168.1.70")["path"], "#map=4")

    def test_apps_are_what_people_open(self):
        self.assertEqual(self.fire.apps("192.168.1.70"), {"de.ozerov.fully": "Sentinel live view",
                                                          "com.netflix.ninja": "Netflix", "com.amazon.avod": "Prime Video"})

    def test_voice_hint_never_waits_for_a_tv(self):
        """Asked on every "Hey Jarvis": a sleeping Fire TV held the question up 10 s (2026-11-08)."""
        started = threading.Event()
        release = threading.Event()
        real = self.sw._list_tv_apps

        def slow():
            started.set()
            release.wait(5)
            return real()
        self.sw._list_tv_apps = slow
        self.assertEqual(self.sw.tv_apps(), [])  # nothing yet: answers at once and asks in the background
        self.assertTrue(started.wait(2))
        self.assertEqual(self.sw.tv_apps(), [])  # still asking: not asked twice
        release.set()
        for _ in range(100):
            if self.sw.tv_apps():
                break
            threading.Event().wait(0.01)  # (time.sleep is mocked here)
        self.assertIn("Netflix", self.sw.tv_apps())

    def test_asleep_fire_tv_isnt_asked_again_straight_away(self):
        from sentinel.engine import fire_tv
        self.fire.apps("192.168.1.70")
        mac = next(iter(self.fire._tvs))
        self.fire._tvs[mac]["apps_at"] = 0  # stale
        asked = []

        def asleep(host, command, timeout=None):
            asked.append(command)
            raise OSError("timed out")
        self.fire._shell = asleep
        self.assertIn("Netflix", self.fire.apps("192.168.1.70").values())  # what it had
        self.assertIn("Netflix", self.fire.apps("192.168.1.70").values())
        self.assertEqual(len(asked), 1)
        self.fire._apps_failed["192.168.1.70"] -= fire_tv.APPS_RETRY
        self.fire.apps("192.168.1.70")
        self.assertEqual(len(asked), 2)

    def test_commands_go_to_the_tv_named(self):
        self.assertEqual(self.sw.command("open prime video on the sentinel tv", "voice"), "Okay, Prime Video on the Sentinel TV.")
        self.assertIn("monkey -p com.amazon.avod", self.shell.commands[-1])
        self.assertEqual(self.sw.command("put on Netflix", "voice"), "Okay, Netflix on the TV.")  # the plain TV: the Samsung
        self.assertEqual(self.tv.calls[-1], ("launch", "11101200001"))
        self.assertEqual(self.sw.command("turn the fire tv down", "voice"), "Okay, turning the Sentinel TV down.")
        self.assertEqual(self.shell.commands[-1].count(" 1 114 1;"), 3)  # volume down x3, straight to its input device
        self.assertEqual(self.sw.command("what's on the sentinel tv", "telegram"), "Sentinel live view is on the Sentinel TV.")

    def test_cameras_on_the_tv(self):
        self.assertEqual(self.sw.command("put the cameras on the TV", "voice"), "Okay, showing the cameras on the Sentinel TV.")
        self.assertIn("monkey -p de.ozerov.fully", self.shell.commands[-1])
        self.assertEqual(self.sw.command("reload the cameras", "telegram"), "Okay, reloading the cameras on the Sentinel TV.")
        self.assertTrue(any(c == "am force-stop de.ozerov.fully" for c in self.shell.commands))
        self.assertTrue(self.sw.understands("show the live view on the sentinel tv"))
        self.assertFalse(self.sw.understands("show the cameras"))  # no TV named: left to the camera questions

    def test_buttons_go_straight_to_its_input_device(self):
        """`input keyevent` starts a Java program per press (~0.5-1 s on a Fire TV): the remote lagged."""
        self.fire.press("192.168.1.70", "KEY_UP")
        self.assertEqual(self.shell.commands[-1], "sendevent /dev/input/event3 1 103 1; sendevent /dev/input/event3 0 0 0; "
                                                  "sendevent /dev/input/event3 1 103 0; sendevent /dev/input/event3 0 0 0")
        self.fire.press("192.168.1.70", "KEY_ENTER")  # select: Android's own key (353 written directly selected nothing)
        self.assertEqual(self.shell.commands[-1], "input keyevent KEYCODE_DPAD_CENTER")
        self.fire.press("192.168.1.70", "KEY_CHUP")  # a key that device can't send: the slow way still works
        self.assertEqual(self.shell.commands[-1], "input keyevent KEYCODE_CHANNEL_UP")
        self.assertEqual(sum(c.startswith("getevent") for c in self.shell.commands), 1)  # looked up once

    def test_holding_home_opens_the_quick_menu(self):
        self.fire.press("192.168.1.70", "KEY_HOME_HOLD")
        self.assertEqual(self.shell.commands[-1], "input keyevent --longpress KEYCODE_HOME")  # a long press, not a tap
        self.assertTrue(self.fire.supports("KEY_HOME_HOLD"))
        self.assertFalse(self.fire.supports("KEY_SOURCE"))

    def test_without_access_to_its_input_devices(self):
        self.shell.commands.clear()
        self.fire._input.clear()
        with mock.patch.object(FakeFireShell, "__call__", lambda me, host, command, timeout=None:
                               me.commands.append(command) or ("" if command.startswith(("getevent", "sendevent")) else "")):
            self.fire.press("192.168.1.70", "KEY_UP")
        self.assertEqual(self.shell.commands[-1], "input keyevent KEYCODE_DPAD_UP")

    def test_remote(self):
        v = self.sw.tv_view(self.fire_id)
        self.assertTrue(v["live"])
        self.assertNotIn("source", v["keys"])  # no such button on a Fire TV
        self.assertIn("up", v["keys"])
        self.assertIn("home_hold", v["keys"])  # holding Home: the quick menu
        samsung = next(s.id for s in self.sw.switches() if s.id != self.fire_id and self.sw.tv_view(s.id))
        self.assertNotIn("home_hold", self.sw.tv_view(samsung)["keys"])  # a TV that can't hold a button: a plain Home
        self.assertEqual(self.sw.tv_key(samsung, "home_hold"), (False, "I don't know that button."))
        self.assertEqual([a["name"] for a in v["apps"]], ["Netflix", "Prime Video"])  # the live view has its own buttons
        self.assertEqual(self.sw.tv_key(self.fire_id, "source"), (False, "I don't know that button."))
        self.assertTrue(self.sw.tv_key(self.fire_id, "ok")[0])
        self.assertEqual(self.shell.commands[-1], "input keyevent KEYCODE_DPAD_CENTER")
        self.assertTrue(self.sw.tv_type(self.fire_id, "judge judy; rm -rf /")[0])
        self.assertEqual(self.shell.commands[-1], "input text judge%sjudy%srm%s-rf%s")  # no shell tricks get through
        self.sw.tv_type(self.fire_id, "don't stop")
        self.assertEqual(self.shell.commands[-1], "input text 'don'\"'\"'t%sstop'")
        self.assertTrue(self.sw.tv_live(self.fire_id, reload=False)[0])
        with self.assertRaises(ValueError):
            self.fire.launch("192.168.1.70", "x; reboot")


class FakeTasmota:
    """Tasmota's /cm?cmnd=... answers for a one-relay plug and a two-relay strip."""

    def __init__(self):
        self.devices = {
            "192.168.1.76": {"mac": "DC:4F:22:00:00:01", "names": ["Tasmota"], "device": "Smart plug", "power": ["OFF"]},
            "192.168.1.77": {"mac": "DC:4F:22:00:00:02", "names": ["lamp", "fan"], "device": "Strip", "power": ["ON", "OFF"]}}
        self.commands = []
        self.dead = set()

    def __call__(self, host, command, timeout=None):
        if host in self.dead or host not in self.devices:
            raise OSError("timed out")
        self.commands.append((host, command))
        d = self.devices[host]
        word, _, arg = command.partition(" ")
        if word == "Status" and arg == "0":
            sts = ({"POWER": d["power"][0]} if len(d["power"]) == 1 else
                   {f"POWER{i + 1}": p for i, p in enumerate(d["power"])})
            return {"Status": {"DeviceName": d["device"], "FriendlyName": d["names"]},
                    "StatusNET": {"Mac": d["mac"], "IPAddress": host}, "StatusSTS": {"Time": "x", **sts}}
        if word.startswith("Power"):
            n = int(word[5:] or 1)
            d["power"][n - 1] = arg.upper()
            return {"POWER" if len(d["power"]) == 1 else f"POWER{n}": arg.upper()}
        if word.startswith("FriendlyName"):
            d["names"][int(word[12:]) - 1] = arg
            return {"FriendlyName" + word[12:]: arg}
        if word == "DeviceName":
            d["device"] = arg
            return {"DeviceName": arg}
        return {"Command": "Unknown"}


class TestTasmota(unittest.TestCase):
    def setUp(self):
        from sentinel.engine.tasmota import TasmotaDriver
        self.dir = tempfile.mkdtemp(prefix="sentinel-tasmota-")
        self.fake = FakeTasmota()
        self.driver = TasmotaDriver()
        self.driver._command = self.fake
        self.scans = []
        self.driver._scan = lambda: self.scans.append(1) or ["192.168.1.1", "192.168.1.76", "192.168.1.77"]
        self.sw = SmartSwitches(self.dir, drivers=[self.driver], clock=lambda: NOW)
        self.sw.discover()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_plugs_and_relays_are_switches(self):
        items = {s.name: s for s in self.sw.switches()}
        self.assertEqual(set(items), {"Smart plug", "lamp", "fan"})  # Tasmota's default name -> the device name
        self.assertEqual(items["Smart plug"].id, "tasmota-dc4f22000001")
        self.assertEqual(items["fan"].id, "tasmota-dc4f22000002-2")
        self.assertEqual((items["lamp"].on, items["fan"].on, items["Smart plug"].on), (True, False, False))

    def test_switch_on_and_rename(self):
        self.assertTrue(self.sw.set("tasmota-dc4f22000001", True)[0])
        self.assertIn(("192.168.1.76", "Power On"), self.fake.commands)
        self.assertTrue(self.sw.set("tasmota-dc4f22000002-2", True)[0])
        self.assertIn(("192.168.1.77", "Power2 On"), self.fake.commands)
        self.assertEqual(self.sw.rename("tasmota-dc4f22000001", "Desk lamp"), (True, "Desk lamp"))
        self.assertEqual(self.fake.devices["192.168.1.76"]["names"][0], "Desk lamp")
        self.assertEqual(self.sw.command("turn off the desk lamp", "voice"), "Okay, turning off the Desk lamp.")

    def test_network_swept_only_when_needed(self):
        self.assertEqual(len(self.scans), 1)  # nothing known yet
        self.sw.discover()
        self.assertEqual(len(self.scans), 1)  # both answered where they were
        self.fake.devices["192.168.1.90"] = self.fake.devices.pop("192.168.1.76")  # DHCP moved it
        self.driver._scan = lambda: self.scans.append(1) or ["192.168.1.90", "192.168.1.77"]
        self.sw.discover()
        self.assertEqual(len(self.scans), 2)
        self.assertTrue(self.sw.set("tasmota-dc4f22000001", True)[0])
        self.assertEqual(self.fake.commands[-2], ("192.168.1.90", "Power On"))

    def test_other_web_servers_are_ignored(self):
        from sentinel.engine.tasmota import TasmotaDriver
        with self.assertRaises(ValueError):
            TasmotaDriver._info({"Status": {}, "StatusNET": "x", "StatusSTS": {}})
        with self.assertRaises(ValueError):
            TasmotaDriver._info({"hello": 1})


if __name__ == "__main__":
    unittest.main()

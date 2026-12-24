import _test_env  # noqa: F401  (keeps tests off the production log)

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from sentinel.engine import printer3d
from sentinel.engine.printer3d import (Printer3D, connect_packet, merge, parse_publish, printer_question,
                                       publish_packet, serial_from_cert, SHOW_WORDS)


def status(**changes):
    """A push_status the way a dual-nozzle Bambu printer sends it (made-up job)."""
    s = {
        "command": "push_status", "gcode_state": "IDLE", "subtask_name": "", "subtask_id": "0", "mc_percent": 0,
        "layer_num": 0, "total_layer_num": 0, "mc_remaining_time": 0, "stg_cur": -1, "print_error": 0, "hms": [],
        "bed_temper": 24.0, "bed_target_temper": 0.0, "spd_lvl": 2, "wifi_signal": "-50dBm",
        "lights_report": [{"node": "chamber_light", "mode": "on"}],
        "device": {"extruder": {"info": [{"id": 0, "temp": 25, "snow": 65535, "stat": 0},
                                         {"id": 1, "temp": (220 << 16) | 180, "snow": 1, "stat": 1}]},
                   "ctc": {"info": {"temp": 30}}},
        "ams": {"tray_now": "255", "ams": [{"id": "0", "humidity_raw": "40", "temp": "27.5", "tray": [
            {"id": "0", "tray_type": "PETG", "tray_sub_brands": "PETG Basic", "tray_color": "FFFFFFFF", "remain": 80},
            {"id": "1", "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "tray_color": "000000FF", "remain": 55},
            {"id": "2"}, {"id": "3"}]}]},
    }
    s.update(changes)
    return s


class FakeCamera:
    open = True
    error = ""

    def __init__(self):
        self.shots = 0

    def snapshot(self, wait=0.0, newer_than=0.0):
        self.shots += 1
        return b"\xff\xd8jpeg" + str(self.shots).encode()

    def jpeg(self):
        return b"", 0.0

    def start(self):
        pass

    def stop(self):
        pass


class Harness:
    def __init__(self):
        self.dir = tempfile.mkdtemp()
        self.sent, self.said = [], []
        self.p = Printer3D(self.dir, notify=lambda t, j, v: self.sent.append((t, j, v)), speak=self.said.append,
                           connect=False)
        self.p.camera = FakeCamera()
        self.p.online = True
        self.p.config = {"host": "192.168.1.50", "code": "abcd1234", "serial": "20P0TEST000000", "name": ""}
        self.p._later = lambda fn, *args: fn(*args)  # (in step, not in threads)

    def push(self, **changes):
        msg = {"print": dict(changes, command="push_status")}
        self.p._on_message("device/x/report", json.dumps(msg).encode())


class TestMqttBits(unittest.TestCase):
    def test_connect_packet_carries_the_login(self):
        pkt = connect_packet("cid", "bblp", "code1234", 60)
        self.assertEqual(pkt[0], 0x10)
        self.assertIn(b"MQTT", pkt)
        self.assertTrue(pkt.endswith(b"\x00\x04bblp\x00\x08code1234"))

    def test_publish_round_trip(self):
        pkt = publish_packet("device/X/request", b'{"a":1}')
        header, body = pkt[0], pkt[2:]
        self.assertEqual(parse_publish(header, body), ("device/X/request", b'{"a":1}'))

    def test_qos1_publish_skips_the_packet_id(self):
        body = b"\x00\x01t" + b"\x00\x07" + b"hello"
        self.assertEqual(parse_publish(0x32, body), ("t", b"hello"))

    def test_merge_keeps_what_the_update_left_out(self):
        state = {"a": 1, "device": {"bed": {"temp": 20}, "ctc": {"temp": 30}}}
        merge(state, {"device": {"bed": {"temp": 60}}, "b": [1]})
        self.assertEqual(state, {"a": 1, "b": [1], "device": {"bed": {"temp": 60}, "ctc": {"temp": 30}}})

    def test_serial_is_the_subject_name_not_the_issuer(self):
        der = (b"..\x06\x03\x55\x04\x03\x0c\x0bBBL Device CA" + b"...." +
               b"\x06\x03\x55\x04\x03\x0c\x0f20P0TEST0000001" + b"rest")
        self.assertEqual(serial_from_cert(der), "20P0TEST0000001")
        self.assertEqual(serial_from_cert(b"no names here"), "")


class TestView(unittest.TestCase):
    def test_idle_printer_view(self):
        h = Harness()
        h.push(**status())
        v = h.p.view()
        self.assertTrue(v["configured"])
        self.assertEqual(v["name"], "X2D")  # (from the serial's model prefix)
        self.assertEqual(v["words"], "Idle")
        self.assertFalse(v["printing"])
        temps = {t["name"]: (t["now"], t["target"]) for t in v["temps"]}
        self.assertEqual(temps["Right nozzle"], (25, 0))
        self.assertEqual(temps["Left nozzle"], (180, 220))  # (packed: target << 16 | now)
        self.assertEqual(temps["Chamber"], (30, 0))
        slots = v["filament"]["units"][0]["slots"]
        self.assertEqual([s["type"] for s in slots], ["PETG", "PLA", "", ""])
        self.assertEqual(slots[0]["color"], "#FFFFFF")
        self.assertTrue(slots[1]["active"])  # (the left nozzle is fed from AMS 0, slot 1)
        self.assertTrue(slots[2]["empty"])
        self.assertTrue(v["light"])
        self.assertEqual(v["filament"]["units"][0]["humidity"], 40)

    def test_partial_updates_are_merged(self):
        h = Harness()
        h.push(**status())
        h.push(bed_temper=55.5)
        temps = {t["name"]: t["now"] for t in h.p.view()["temps"]}
        self.assertEqual(temps["Bed"], 55.5)
        self.assertEqual(temps["Chamber"], 30)

    def test_view_never_shows_the_access_code(self):
        h = Harness()
        h.push(**status())
        self.assertNotIn("abcd1234", json.dumps(h.p.view()))

    def test_problem_words(self):
        h = Harness()
        h.push(**status(print_error=0x0700_8011))
        self.assertIn("0700-8011", h.p.view()["problem"])
        h.push(print_error=printer3d.CANCELLED)
        self.assertEqual(h.p.view()["problem"], "")


class TestPrintDiaryAndAlerts(unittest.TestCase):
    def start_print(self, h, layers=100):
        h.push(**status())  # (what the printer said when Sentinel connected: no "started" for that)
        h.push(gcode_state="PREPARE", subtask_name="Benchy", subtask_id="777", total_layer_num=layers,
               mc_remaining_time=90)
        h.push(gcode_state="RUNNING", layer_num=1, mc_percent=1)

    def test_a_whole_print(self):
        h = Harness()
        with mock.patch.object(printer3d.time, "sleep"):
            self.start_print(h)
            self.assertIn("started printing Benchy", h.sent[0][0])
            self.assertIn("1 hour 30 minutes", h.sent[0][0])
            for layer in range(2, 40):
                h.push(layer_num=layer, mc_percent=layer)
            first = [s for s in h.sent if "First layer" in s[0]]
            self.assertEqual(len(first), 1)
            self.assertTrue(first[0][1].startswith(b"\xff\xd8"))
            h.p._make_timelapse = lambda cur, folder, last: os.path.join(folder, "timelapse.mp4")
            with mock.patch.object(printer3d.time, "localtime", return_value=time.struct_time((2026, 1, 1, 15, 0, 0, 3, 1, 0))):
                h.push(gcode_state="FINISH", mc_percent=100)
        text, jpeg, video = h.sent[-1]
        self.assertIn("finished Benchy", text)
        self.assertTrue(jpeg)
        self.assertTrue(video.endswith("timelapse.mp4"))
        self.assertEqual(len(h.said), 1)  # (3 pm: Jarvis says it)
        entry = h.p.journal["prints"][0]
        self.assertEqual((entry["name"], entry["result"]), ("Benchy", "finished"))
        self.assertIsNone(h.p.journal["current"])
        frames = os.path.join(h.p.folder, "prints", entry["id"], "frames")
        self.assertTrue(os.path.isdir(frames))
        self.assertEqual(len(os.listdir(frames)), 39)  # one picture per layer on a 100-layer print
        self.assertIsNotNone(h.p.print_file(entry["id"], "cover.jpg"))
        self.assertIsNone(h.p.print_file("../../etc", "cover.jpg"))
        self.assertIsNone(h.p.print_file(entry["id"], "bambu.json"))

    def test_tall_prints_take_a_picture_every_few_layers(self):
        h = Harness()
        self.start_print(h, layers=2000)
        for layer in range(2, 101):
            h.push(layer_num=layer)
        cur = h.p.journal["current"]
        self.assertEqual(len(os.listdir(h.p._frames_dir(cur))), 20)  # every 5th layer of 2000

    def test_a_camera_someone_else_is_watching_is_reported_once(self):
        # 2026-12-22: Bambu Studio's camera view stayed open all night, so a whole print got no pictures in silence.
        h = Harness()
        h.p.camera.snapshot = lambda wait=0.0, newer_than=0.0: None
        self.start_print(h)
        for layer in range(2, 30):
            h.push(layer_num=layer)
        warned = [s for s in h.sent if "📷" in s[0]]
        self.assertEqual(len(warned), 1)
        self.assertIn("Bambu Studio", warned[0][0])
        self.assertIn("no timelapse", warned[0][0])

    def test_a_camera_that_gives_pictures_now_and_then_is_not_reported(self):
        h = Harness()
        shots = iter(range(1000))
        h.p.camera.snapshot = lambda wait=0.0, newer_than=0.0: None if next(shots) % 3 else b"\xff\xd8jpeg"
        self.start_print(h)
        for layer in range(2, 30):
            h.push(layer_num=layer)
        self.assertFalse([s for s in h.sent if "📷" in s[0]])

    def test_the_layer_count_left_from_the_last_job_is_corrected(self):
        h = Harness()
        self.start_print(h, layers=79)  # (the printer still said the last job's count while getting ready)
        h.push(layer_num=2, total_layer_num=1000)
        self.assertEqual(h.p.journal["current"]["layers"], 1000)

    def test_no_alerts_for_a_print_already_finished_before_sentinel_started(self):
        h = Harness()
        h.push(**status(gcode_state="FINISH", subtask_name="Old cube", subtask_id="5", mc_percent=100))
        self.assertEqual(h.sent, [])
        self.assertEqual(h.p.journal["prints"], [])

    def test_restart_mid_print_carries_on_quietly(self):
        h = Harness()
        self.start_print(h)
        sent = len(h.sent)
        again = Printer3D(h.dir, notify=lambda t, j, v: h.sent.append((t, j, v)), connect=False)
        self.assertEqual(again.journal["current"]["name"], "Benchy")
        h.p = again
        h.p.camera = FakeCamera()
        h.p._later = lambda fn, *args: fn(*args)
        h.push(**status(gcode_state="RUNNING", subtask_name="Benchy", subtask_id="777", total_layer_num=100, layer_num=5))
        self.assertEqual(len([s for s in h.sent[sent:] if "started" in s[0]]), 0)

    def test_filament_runout_pause_is_announced_but_a_pause_from_the_screen_is_not(self):
        h = Harness()
        self.start_print(h)
        h.push(gcode_state="PAUSE", stg_cur=16)
        self.assertFalse([s for s in h.sent if "paused" in s[0]])
        h.push(gcode_state="RUNNING", stg_cur=0)
        h.push(gcode_state="PAUSE", stg_cur=6)
        paused = [s for s in h.sent if "paused" in s[0]]
        self.assertEqual(len(paused), 1)
        self.assertIn("out of filament", paused[0][0])

    def test_stopped_print_is_not_a_failure_and_not_spoken(self):
        h = Harness()
        self.start_print(h)
        h.p._make_timelapse = lambda cur, folder, last: None
        with mock.patch.object(printer3d.time, "sleep"):
            h.push(gcode_state="FAILED", print_error=printer3d.CANCELLED, mc_percent=12)
        self.assertIn("was stopped", h.sent[-1][0])
        self.assertEqual(h.p.journal["prints"][0]["result"], "cancelled")
        self.assertEqual(h.said, [])

    def test_failure_at_night_goes_to_telegram_not_out_loud(self):
        h = Harness()
        self.start_print(h)
        h.p._make_timelapse = lambda cur, folder, last: None
        night = time.struct_time((2026, 1, 1, 3, 0, 0, 3, 1, 0))
        with mock.patch.object(printer3d.time, "sleep"), mock.patch.object(printer3d.time, "localtime", return_value=night):
            h.push(gcode_state="FAILED", print_error=0x0300_8001, mc_percent=40)
        self.assertIn("stopped Benchy at 40%", h.sent[-1][0])
        self.assertEqual(h.p.journal["prints"][0]["result"], "failed")
        self.assertEqual(h.said, [])


class TestAnswers(unittest.TestCase):
    def test_questions(self):
        for text in ("How's the print going?", "how is the 3D print coming along", "How long is left on the print?",
                     "is the print done", "What's the 3D printer doing?", "is the X2D finished", "3D printer status",
                     "whats the bambu doing"):
            self.assertTrue(printer_question(text), text)
        for text in ("What time will the 3D print be done?", "Ask Sentinel when the 3D printer will be done.",
                     "when is the print going to be finished", "when does the 3D print finish", "will the print be ready",
                     "how long until the 3D print is done", "how much longer on the print", "when will the X2D be done"):
            self.assertTrue(printer_question(text), text)
        for text in ("print my boarding pass", "how's the weather", "is the printer out of ink", "what's on TV",
                     "when will the printer be done", "what time will the laundry be done", "print it when you're done",
                     "remind me when the game is over", "how long until the pizza is ready"):
            self.assertFalse(printer_question(text), text)

    def test_the_assistant_is_told_about_the_printer(self):
        from sentinel.engine.assistant import build_context
        with_it = build_context(0.0, [], [], "", [], None, "help", printer="The X2D is printing Benchy: 42% done.")
        self.assertIn("3D PRINTER RIGHT NOW", with_it)
        self.assertIn("printing Benchy: 42% done", with_it)
        self.assertNotIn("3D PRINTER", build_context(0.0, [], [], "", [], None, "help"))

    def test_tv_words(self):
        for words in ("the 3D printer", "3d printer", "the X2D", "the print"):
            self.assertTrue(SHOW_WORDS.match(words), words)
        self.assertFalse(SHOW_WORDS.match("printer"))  # (the paper one)

    def test_answer_while_printing(self):
        h = Harness()
        TestPrintDiaryAndAlerts().start_print(h)
        h.push(layer_num=42, mc_percent=42, mc_remaining_time=75)
        said = h.p.answer()
        self.assertIn("printing Benchy: 42% done, layer 42 of 100, about 1 hour 15 minutes left", said)

    def test_answer_when_not_set_up(self):
        p = Printer3D(tempfile.mkdtemp(), connect=False)
        self.assertIn("no 3D printer", p.answer())

    def test_commands_need_a_connection(self):
        p = Printer3D(tempfile.mkdtemp(), connect=False)
        self.assertFalse(p.command("light_on")[0])

    def test_command_waits_for_the_printer_and_reports_a_refusal(self):
        h = Harness()
        h.push(**status())
        sent = []

        def fake_request(payload):
            sent.append(payload)
            seq = payload["system"]["sequence_id"]
            reply = {"system": {"command": "ledctrl", "sequence_id": seq, "result": "failed", "reason": "no auth"}}
            h.p._on_message("t", json.dumps(reply).encode())
            return True

        h.p._request = fake_request
        ok, message = h.p.command("light_off")
        self.assertFalse(ok)
        self.assertIn("no auth", message)
        self.assertEqual(sent[0]["system"]["led_mode"], "off")


class TestStartPrint(unittest.TestCase):
    def test_start_print_waits_for_the_printer_to_get_going(self):
        h = Harness()
        h.push(**status())
        sent = []

        def fake_request(payload):
            sent.append(payload)
            body = payload["print"]
            h.p._on_message("t", json.dumps({"print": {"command": "project_file", "sequence_id": body["sequence_id"],
                                                       "result": "success"}}).encode())
            h.push(gcode_state="PREPARE", subtask_name="Hook", subtask_id="9")
            return True

        h.p._request = fake_request
        ok, message = h.p.start_print("Hook.gcode.3mf", "0-1", "abc", "Hook")
        self.assertTrue(ok, message)
        body = sent[0]["print"]
        self.assertEqual((body["command"], body["file"], body["ams_mapping"]), ("project_file", "Hook.gcode.3mf", [1]))
        self.assertEqual(body["ams_mapping2"], [{"ams_id": 0, "slot_id": 1}])
        self.assertFalse(h.p.start_print("Hook.gcode.3mf", "0-1", "abc", "Hook")[0])  # (busy now)

    def test_refused_start_says_so(self):
        h = Harness()
        h.push(**status())

        def refuse(payload):
            h.p._on_message("t", json.dumps({"print": {"command": "project_file", "result": "failed",
                                                       "sequence_id": payload["print"]["sequence_id"],
                                                       "reason": "unauthorized"}}).encode())
            return True

        h.p._request = refuse
        self.assertTrue(h.p.view()["can_start"])
        ok, message = h.p.start_print("Hook.gcode.3mf", "", "", "Hook")
        self.assertFalse(ok)
        self.assertIn("printer's screen", message)
        self.assertFalse(h.p.can_start)  # (remembered, across restarts too)
        self.assertFalse(Printer3D(h.dir, connect=False).can_start)
        self.assertTrue(h.p.command("allow_start")[0])
        self.assertTrue(h.p.can_start)


class TestSetup(unittest.TestCase):
    def test_config_file_is_private_and_bad_codes_are_refused(self):
        p = Printer3D(tempfile.mkdtemp(), connect=False)
        self.assertFalse(p.save_config("192.168.1.50", "x")[0])
        with mock.patch.object(Printer3D, "_probe", return_value="20P0TEST000000"):
            ok, _ = p.save_config("192.168.1.50", "abcd1234", "")
        self.assertTrue(ok)
        self.assertEqual(os.stat(p.config_path).st_mode & 0o777, 0o600)
        self.assertEqual(Printer3D(os.path.dirname(p.config_path), connect=False).config["code"], "abcd1234")
        with mock.patch.object(Printer3D, "_probe", return_value=None):
            self.assertFalse(p.save_config("192.168.1.50", "wrong999")[0])
        p.stop()


if __name__ == "__main__":
    unittest.main()

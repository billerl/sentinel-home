"""Turning a Samsung TV on (sentinel/engine/samsung_tv.py): the power button is a toggle, so a press on a picture
that's already lit switches it off. 2026-11-28 18:42: the wake packet lit the picture by itself and the one press
after it switched the TV straight back off. A pretend TV on a pretend clock, both kinds: a wake that lights the
picture, and a wake that only wakes its network."""

import _test_env  # noqa: F401  (isolates the event log)

import tempfile
import unittest
from unittest import mock

from sentinel.engine import samsung_tv as S

HOST, MAC = "192.168.1.55", "001122334455"


class PretendTV:
    """asleep (no network) / dark (network up, picture off) / lit / going (switched off: services stop, then its
    network a few seconds later)."""

    def __init__(self, wake_lights: bool):
        self.wake_lights, self.state, self.now, self.going_at = wake_lights, "asleep", 1000.0, 0.0
        self.presses, self.lit_times = 0, []

    def tick(self):
        if self.state == "going" and self.now - self.going_at >= 6:
            self.state = "asleep"

    def sleep(self, s):
        self.now += s
        self.tick()

    def time(self):
        return self.now

    def answering(self, host, timeout=None):
        self.tick()
        return {} if self.state in ("dark", "lit") or (self.state == "going" and self.now - self.going_at < 4) else None

    def ready(self, host):
        return self.state in ("dark", "lit")

    def wake(self, mac, host):
        if self.state == "asleep":
            self.state = "lit" if self.wake_lights else "dark"
            self.now += 5  # (its network takes a few seconds)

    def press(self, host, *keys):
        self.presses += 1
        if self.state == "dark":
            self.state = "lit"
        elif self.state == "lit":
            self.state, self.going_at = "going", self.now


class TestTurningOn(unittest.TestCase):
    def drive(self, wake_lights):
        tv = PretendTV(wake_lights)
        drv = S.SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        drv._remember(MAC, host=HOST, name="TV", token="t")
        for name, fake in (("answering", tv.answering), ("_ready", tv.ready), ("_wake", tv.wake),
                           ("press", tv.press), ("_app_on_screen", lambda host: False), ("_drop", lambda host: None)):
            setattr(drv, name, fake)
        clock = mock.patch.object(S, "time", mock.Mock(time=tv.time, sleep=tv.sleep))
        clock.start()
        self.addCleanup(clock.stop)
        return tv, drv

    def test_a_wake_that_lights_it_is_not_pressed_off(self):
        tv, drv = self.drive(wake_lights=True)
        with self.assertRaises(OSError) as e:  # the first time: pressed, seen switching off (the remote, this once)
            drv.set(HOST, None, True)
        self.assertIn("remote", str(e.exception))
        self.assertIn(tv.state, ("going", "asleep"))
        self.assertTrue(drv._tv(HOST)[1]["wake_lights"])  # remembered
        drv.set(HOST, None, False)
        tv.sleep(600)
        self.assertEqual(tv.state, "asleep")
        presses = tv.presses
        drv.set(HOST, None, True)  # the next time: no press at all
        self.assertEqual((tv.state, tv.presses), ("lit", presses))

    def test_a_wake_that_leaves_it_dark_is_pressed(self):
        tv, drv = self.drive(wake_lights=False)
        drv.set(HOST, None, True)
        self.assertEqual((tv.state, tv.presses), ("lit", 1))
        self.assertFalse(drv._tv(HOST)[1].get("wake_lights"))

    def test_a_second_tap_that_waited_never_presses(self):
        tv, drv = self.drive(wake_lights=True)
        drv._remember(MAC, wake_lights=True)
        asked = tv.now
        drv.set(HOST, None, True)
        drv._set(HOST, True, asked)  # (asked while the first was still going)
        self.assertEqual((tv.state, tv.presses), ("lit", 0))

    def test_dark_after_all_asking_again_presses_and_learns(self):
        tv, drv = self.drive(wake_lights=False)
        drv._remember(MAC, wake_lights=True)  # (wrongly: this time the wake left it dark)
        drv.set(HOST, None, True)
        self.assertEqual((tv.state, tv.presses), ("dark", 0))
        tv.sleep(20)
        drv.set(HOST, None, True)  # "turn on the TV" again
        self.assertEqual((tv.state, tv.presses), ("lit", 1))
        self.assertFalse(drv._tv(HOST)[1]["wake_lights"])
        drv.set(HOST, None, True)  # and once more: it's on now, left alone
        self.assertEqual((tv.state, tv.presses), ("lit", 1))

    def test_on_already_is_left_alone(self):
        tv, drv = self.drive(wake_lights=False)
        drv.set(HOST, None, True)
        tv.sleep(300)
        drv.set(HOST, None, True)
        self.assertEqual((tv.state, tv.presses), ("lit", 1))



class TestInfraredPower(unittest.TestCase):
    """2026-11-29: "why not just always use the IR power? It always works on the remote": a BroadLink's taught
    TV Power button is the first choice; the wake packet only without one."""

    def drive(self, wake_lights):
        tv, drv = TestTurningOn.drive(self, wake_lights)  # (the same pretend TV; not its tests)
        self.woken, self.ir = [], []
        real_wake = drv._wake
        drv._wake = lambda mac, host: (self.woken.append(1), real_wake(mac, host))

        def ir():
            self.ir.append(1)
            if tv.state == "asleep":
                tv.state = "lit"
                tv.now += 8
            else:
                tv.press(HOST)
                tv.presses -= 1  # (counted as infrared, not a network press)
            return True
        drv.ir_power = ir
        return tv, drv

    def test_asleep_just_the_infrared_button(self):
        for wake_lights in (True, False):  # (whatever the wake packet would have done)
            tv, drv = self.drive(wake_lights)
            drv.set(HOST, None, True)
            self.assertEqual((tv.state, len(self.ir), self.woken, tv.presses), ("lit", 1, [], 0))

    def test_awake_but_dark_the_infrared_button(self):
        tv, drv = self.drive(wake_lights=False)
        tv.state = "dark"  # (its network wakes by itself now and then, screen dark)
        drv.set(HOST, None, True)
        self.assertEqual((tv.state, len(self.ir), tv.presses), ("lit", 1, 0))

    def test_no_broadlink_answer_the_wake_packet(self):
        tv, drv = self.drive(wake_lights=False)
        drv.ir_power = lambda: False  # (its BroadLink is unplugged)
        drv.set(HOST, None, True)
        self.assertEqual((tv.state, tv.presses), ("lit", 1))
        self.assertTrue(self.woken)


class TestBackToTheLiveShow(unittest.TestCase):
    """2026-11-29: the camera page closed YouTube TV behind it; started again it's at "Who's watching"."""

    def drive(self, running):
        drv = S.SamsungTVDriver(tempfile.mkdtemp(prefix="sentinel-tv-"))
        self.presses, self.visible, self.started = [], {"on": running}, []
        app = "3201707014489"

        def rest(host, path="", method="GET", timeout=None):
            if method == "POST":
                self.started.append(path)
                self.visible["on"] = True
                return {}
            return {"running": running or bool(self.started), "visible": self.visible["on"]}
        drv._rest, drv._send, drv.press = rest, lambda host, msgs, gap=0.35: None, lambda host, *k: self.presses.extend(k)
        drv.apps = lambda host: {app: "YouTube TV"}
        drv._before_live["192.168.1.55"] = app
        for target, fake in ((S.time, "sleep"),):
            patch = mock.patch.object(target, fake, lambda s: None)
            patch.start()
            self.addCleanup(patch.stop)
        thread = mock.patch.object(S.threading, "Thread", lambda target, args, **kw: mock.Mock(start=lambda: target(*args)))
        thread.start()
        self.addCleanup(thread.stop)
        return drv

    def test_started_again_it_is_pressed_back_to_live(self):
        drv = self.drive(running=False)
        self.visible["on"] = False
        self.assertEqual(drv.live_back("192.168.1.55"), "YouTube TV")
        self.assertEqual(self.presses, ["KEY_ENTER", "KEY_DOWN", "KEY_ENTER", "KEY_ENTER"])

    def test_still_running_behind_it_comes_back_without_presses(self):
        drv = self.drive(running=True)
        self.visible["on"] = False
        calls = []
        drv._send = lambda host, msgs, gap=0.35: calls.append(1) or self.visible.update(on=True)
        drv.live_back("192.168.1.55")
        self.assertEqual((self.presses, self.started), ([], []))

    def test_someone_opened_something_else_meanwhile_stops_it(self):
        drv = self.drive(running=False)
        self.visible["on"] = False
        real = drv.press
        drv.press = lambda host, *k: (real(host, *k), self.visible.update(on=False))
        drv.live_back("192.168.1.55")
        self.assertEqual(self.presses, ["KEY_ENTER"])  # (after the first press it wasn't on screen any more)
        drv.launch("192.168.1.55", "3201707014489")  # opened by hand, not going back: no presses
        self.assertEqual(self.presses, ["KEY_ENTER"])


if __name__ == "__main__":
    unittest.main()

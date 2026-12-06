"""Tests for household vehicles: recognising the family's cars, presence, and questions about them."""

import _test_env  # noqa: F401  (isolates the event log)

import os
import shutil
import tempfile
import time
import types
import unittest

import numpy as np

from sentinel.detection.objects import Detection
from sentinel.engine.household import HouseholdStore, PresenceTracker, Vehicle
from sentinel.engine.questions import (HouseholdQuestion, VehicleStatus, answer_household, household_question,
                                       mentioned_vehicles)

COLOUR = np.zeros((360, 640, 3), dtype=np.uint8)
COLOUR[:] = (30, 120, 60)  # saturated = daytime colour picture
NIGHT = np.full((360, 640, 3), 90, dtype=np.uint8)  # grey = infrared


def unit(seed: int, base=None, noise=0.0) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=512) if base is None else base + np.random.default_rng(seed).normal(size=512) * noise
    return (v / np.linalg.norm(v)).astype(np.float32)


SIERRA, FUSION = unit(1), unit(2)


class TestMatching(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-hh-")
        self.store = HouseholdStore(self.dir)
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        self.fusion = self.store.save_vehicle("Elizabeth's Fusion", "Elizabeth", ["Lizzy"], "sedan")
        for i in range(4):
            self.store.add_sighting(0, "cam", "Garage", COLOUR, (10, 10, 100, 80), unit(10 + i, SIERRA, 0.008), self.sierra)
            self.store.add_sighting(0, "cam", "Garage", COLOUR, (10, 10, 100, 80), unit(20 + i, FUSION, 0.008), self.fusion)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_identifies_known_cars_and_refuses_strangers(self):
        self.assertEqual(self.store.identify(unit(99, SIERRA, 0.008), False)[0], self.sierra)
        self.assertEqual(self.store.identify(unit(98, FUSION, 0.008), False)[0], self.fusion)
        self.assertIsNone(self.store.identify(unit(97), False)[0])  # someone else's car
        between = (SIERRA + FUSION) / np.linalg.norm(SIERRA + FUSION)
        self.assertIsNone(self.store.identify(between, False)[0])  # too close to call

    def test_night_photos_are_used_at_night(self):
        night_look = unit(5)
        self.store.add_sighting(0, "cam", "Garage", NIGHT, (10, 10, 100, 80), night_look, self.sierra)
        self.assertEqual(self.store.identify(unit(96, night_look, 0.008), True)[0], self.sierra)
        self.assertIsNone(self.store.identify(unit(96, night_look, 0.008), False)[0])  # daytime refs don't look like that

    def test_groups_and_labelling(self):
        day = 86400
        ids = [self.store.add_sighting(time.time() - i * day, "cam", "Garage", COLOUR, (0, 0, 90, 70),
                                       unit(50 + i, FUSION, 0.006)) for i in range(3)]
        ids.append(self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), unit(77)))
        groups = self.store.suggestion_groups()
        self.assertEqual(len(groups), 1)  # the one-off car (seen on one day) isn't asked about
        self.assertEqual(sorted(groups[0]["ids"]), sorted(ids[:3]))
        self.assertEqual(groups[0]["days"], 3)
        self.assertTrue(os.path.isfile(self.store.crop_path(ids[0])))
        self.store.assign(ids[:3], self.fusion)
        self.assertEqual(self.store.suggestion_groups(), [])

    def test_night_photos_are_not_asked_about(self):
        for i in range(3):
            self.store.add_sighting(time.time() - i * 86400, "cam", "Garage", NIGHT, (0, 0, 90, 70), unit(80 + i, unit(8), 0.005))
        self.assertEqual(self.store.suggestion_groups(), [])

    def test_clear_matches_are_filed_automatically(self):
        sure = self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), unit(60, SIERRA, 0.004))
        unsure = self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), unit(61))
        self.assertEqual(self.store.auto_file(), 1)
        labelled = {s["id"]: s["vehicle_id"] for s in self.store.sightings(labelled=True)}
        self.assertEqual(labelled.get(sure), self.sierra)
        self.assertNotIn(unsure, labelled)

    def test_not_ours_hides_look_alikes(self):
        rv = unit(70)
        first = self.store.add_sighting(time.time(), "cam", "Front Door", COLOUR, (0, 0, 90, 70), rv)
        self.store.assign([first], None, ignore=True)
        later = [self.store.add_sighting(time.time() - i * 86400, "cam", "Front Door", COLOUR, (0, 0, 90, 70),
                                         unit(71 + i, rv, 0.005)) for i in range(3)]
        self.assertEqual(self.store.auto_file(), 3)
        self.assertEqual(self.store.suggestion_groups(), [])
        self.assertEqual([s for s in self.store.sightings() if s["id"] in later], [])


class TestLookAlikes(unittest.TestCase):
    """Cars CLIP can't tell apart (same shape from above): colour and who's already parked decide."""

    def setUp(self):
        from sentinel.engine.household import crop_colour
        self.crop_colour = crop_colour
        self.dir = tempfile.mkdtemp(prefix="sentinel-hh-")
        self.store = HouseholdStore(self.dir)
        self.blue = np.zeros((360, 640, 3), np.uint8); self.blue[:] = (200, 70, 20)
        self.red = np.zeros((360, 640, 3), np.uint8); self.red[:] = (20, 40, 200)
        self.shape = unit(3)
        self.edge = self.store.save_vehicle("Katherine's Edge", "Katherine", [], "suv")
        self.fusion = self.store.save_vehicle("Elizabeth's Fusion", "Elizabeth", [], "sedan")
        for i in range(4):
            self.store.add_sighting(0, "cam", "Garage", self.blue, (10, 10, 100, 80), unit(10 + i, self.shape, 0.01), self.edge)
            self.store.add_sighting(0, "cam", "Garage", self.red, (10, 10, 100, 80), unit(20 + i, self.shape, 0.01), self.fusion)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_colour_breaks_a_tie(self):
        look = unit(30, self.shape, 0.01)
        self.assertIsNone(self.store.identify(look, False)[0])  # shape alone: too close to call
        self.assertEqual(self.store.identify(look, False, colour=self.crop_colour(self.blue, (10, 10, 100, 80)))[0], self.edge)
        self.assertEqual(self.store.identify(look, False, colour=self.crop_colour(self.red, (10, 10, 100, 80)))[0], self.fusion)
        self.assertIsNone(self.crop_colour(NIGHT, (10, 10, 100, 80)))  # no colour in infrared
        lamp = np.zeros((360, 640, 3), np.uint8); lamp[:] = (10, 40, 90)  # dark, orange porch light
        self.assertIsNone(self.crop_colour(lamp, (10, 10, 100, 80)))  # lamp colours aren't paint colours
        self.assertIsNone(self.store.identify(unit(31), False, colour=self.crop_colour(self.red, (10, 10, 100, 80)))[0])  # a stranger stays a stranger

    def test_under_our_white_light_colour_decides(self):
        look = unit(30, self.shape, 0.024)  # shape matches less well under the lamp (~0.85)
        best = max(self.store.scores(look, False).values())
        self.assertTrue(0.80 <= best < 0.88, best)
        blue = self.crop_colour(self.blue, (10, 10, 100, 80))
        self.assertIsNone(self.store.identify(look, False, colour=blue)[0])
        self.assertEqual(self.store.identify(look, False, colour=blue, lit=True)[0], self.edge)

    def test_paint_colour_vetoes_automatic_filing(self):
        from sentinel.engine.household import colour_signature
        blue = colour_signature(self.blue[:224, :224])
        self.assertTrue(self.store.colour_agrees(self.edge, blue))
        self.assertFalse(self.store.colour_agrees(self.fusion, blue))  # a blue car isn't the red one
        self.assertTrue(self.store.colour_agrees(self.fusion, None))  # no colour (night): no veto

    def test_a_car_parked_elsewhere_is_ruled_out(self):
        look = unit(30, self.shape, 0.01)
        self.assertEqual(self.store.identify(look, False, exclude={self.edge})[0], self.fusion)


class TestNotOursDoesntSnowball(TestMatching):
    def test_hidden_photos_dont_hide_more(self):
        stranger = unit(70)
        first = self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), stranger)
        self.store.assign([first], None, ignore=True)
        # Each photo is like the previous one but drifts away from the stranger the user marked.
        chain, look = [], stranger
        for i in range(6):
            look = unit(200 + i, look, 0.0145)  # ~0.95 like the one before
            chain.append(self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), look))
        self.assertLess(float(stranger @ look), 0.85)
        for _ in range(6):  # hourly
            self.store.auto_file()
        visible = {s["id"] for s in self.store.sightings()}
        self.assertIn(chain[-1], visible)  # far from what the user marked: not hidden by a hidden photo
        self.assertEqual(len(self.store.ignored_embeddings()), 1)  # only the user's own mark counts

    def test_family_car_isnt_hidden_by_a_look_alike_stranger(self):
        stranger = unit(71, SIERRA, 0.02)  # a neighbour's truck, very like the Sierra
        first = self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), stranger)
        self.store.assign([first], None, ignore=True)
        mine = self.store.add_sighting(time.time(), "cam", "Garage", COLOUR, (0, 0, 90, 70), unit(72, SIERRA, 0.004))
        self.store.auto_file()
        self.assertEqual({s["id"]: s["vehicle_id"] for s in self.store.sightings(labelled=True)}.get(mine), self.sierra)


class _Det:
    """Returns whatever boxes the test sets."""

    def __init__(self):
        self.boxes = []
        self.people = []

    def detect(self, frame, min_score=0.45):
        return [Detection("car", 0.9, b) for b in self.boxes] + [Detection("person", 0.9, b) for b in self.people]


class _Clf:
    def __init__(self):
        self.looks = {}  # box -> embedding

    def embed(self, crop):
        return self.next


class TestPresence(unittest.TestCase):
    BOX = (100, 100, 200, 150)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-pres-")
        self.store = HouseholdStore(self.dir)
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        for i in range(3):
            self.store.add_sighting(0, "cam", "Garage", COLOUR, self.BOX, unit(10 + i, SIERRA, 0.008), self.sierra)
        self.det, self.clf = _Det(), _Clf()
        self.clf.next = unit(40, SIERRA, 0.008)
        self.changes = []
        self.cam = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        self.tracker = PresenceTracker(self.store, self.det, self.clf, cameras=lambda: [self.cam],
                                       on_change=lambda kind, cam, v, ts, jpeg: self.changes.append((kind, v.name, ts)))
        self.t = 1000.0

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def scan(self, boxes, frame=COLOUR):
        self.det.boxes = boxes
        self.tracker.scan(self.cam, frame, self.t)
        self.t += 60

    def test_arrives_and_leaves(self):
        self.scan([])  # baseline: empty driveway
        self.scan([self.BOX])
        self.assertEqual(self.changes, [])  # one sighting isn't parked yet
        self.scan([self.BOX])
        self.assertEqual(self.changes, [("arrived", "Alex's Sierra", 1060.0)])
        self.assertEqual(self.tracker.where_is(self.sierra)[0], "192.168.0.9")
        self.scan([])  # someone walks in front of it
        self.scan([self.BOX])
        self.assertEqual(len(self.changes), 1)  # still the same visit
        self.scan([]); self.scan([]); self.scan([])
        self.assertEqual(self.changes[-1], ("left", "Alex's Sierra", 1240.0))  # last time it was seen
        self.assertIsNone(self.tracker.where_is(self.sierra))

    def test_one_car_boxed_twice_is_one_parking(self):
        twin = (104, 103, 198, 148)  # the detector's second box on the same pickup ("car" and "truck")
        self.scan([])
        for _ in range(3):
            self.scan([self.BOX, twin])
        self.assertEqual(len(self.tracker.spots("192.168.0.9")), 1)
        self.assertEqual([c[:2] for c in self.changes], [("arrived", "Alex's Sierra")])

    def test_twin_parkings_from_before_are_merged(self):
        from sentinel.engine.household import Parked
        self.scan([])
        for _ in range(3):
            self.scan([self.BOX])
        named = self.tracker.spots("192.168.0.9")[0]
        self.tracker.parked["192.168.0.9"].append(Parked((103, 102, 199, 149), self.t, self.t, confirmed=True))
        self.scan([self.BOX])
        self.assertEqual(self.tracker.spots("192.168.0.9"), [named])  # the named one stays, silently
        self.assertEqual([c[0] for c in self.changes], ["arrived"])

    def test_a_handler_may_ask_the_tracker_where_cars_are(self):
        # A car routine with "only when nobody's home" asks where the cars are while its arrival is being handed on;
        # under the tracker's own lock that hung the tracker and object detection (bug hunt 2026-11-13)
        import threading

        asked = []

        def on_change(kind, cam, v, ts, jpeg):
            asked.append((kind, self.tracker.where_is(v.id) is not None, len(self.tracker.spots(cam.host))))

        self.tracker.on_change = on_change
        done = threading.Event()

        def drive():
            self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])
            self.scan([]); self.scan([]); self.scan([])
            done.set()

        threading.Thread(target=drive, daemon=True).start()
        self.assertTrue(done.wait(5), "the tracker hung handing on a car change")
        self.assertEqual(asked, [("arrived", True, 1), ("left", False, 0)])

    def test_a_failing_handler_doesnt_stop_the_tracker(self):
        def boom(*_a):
            raise RuntimeError("handler broke")

        self.tracker.on_change = boom
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])  # (logged, not raised)
        self.assertEqual(self.tracker.where_is(self.sierra)[0], "192.168.0.9")

    def test_a_missed_scan_keeps_the_spot(self):
        self.scan([])
        for _ in range(3):
            self.scan([self.BOX])
        self.scan([])  # the night detector missed it once
        self.assertEqual([p.box for p in self.tracker.spots(self.cam.host)], [self.BOX])
        self.scan([]); self.scan([])
        self.assertEqual(self.tracker.spots(self.cam.host), [])  # three misses: it left

    @staticmethod
    def textured(seed, night=False):
        rng = np.random.default_rng(seed)
        frame = np.repeat(rng.integers(40, 80 if night else 140, (360, 640, 1), dtype=np.uint8), 3, axis=2)
        return frame if night else frame + np.array([0, 60, 20], np.uint8)  # tinted: a colour picture

    def test_missed_car_on_an_unchanged_spot_stays(self):
        # Night 2026-10-29: the detector lost the parked Jeep, so it "left" at dusk and "came back"
        # whenever headlights lit it up.
        day = self.textured(1)
        self.scan([]); self.scan([self.BOX], day); self.scan([self.BOX], day)
        for _ in range(5):
            self.scan([], day)
        self.assertEqual(self.changes, [("arrived", "Alex's Sierra", 1060.0)])
        gone = self.textured(2)  # the spot looks different now: it really left
        self.scan([], gone); self.scan([], gone); self.scan([], gone)
        self.assertEqual(self.changes[-1][:2], ("left", "Alex's Sierra"))

    def test_after_the_light_changes_it_waits_longer(self):
        day = self.textured(1)
        self.scan([]); self.scan([self.BOX], day); self.scan([self.BOX], day)
        dusk = self.textured(3, night=True)  # infrared: can't compare with the daytime look
        for _ in range(7):
            self.scan([], dusk)
        self.assertEqual(len(self.changes), 1)
        self.scan([], dusk)
        self.assertEqual(self.changes[-1][:2], ("left", "Alex's Sierra"))

    def test_people_crossing_an_empty_spot_dont_keep_the_car(self):
        day = self.textured(1)
        self.scan([]); self.scan([self.BOX], day); self.scan([self.BOX], day)
        gone = self.textured(2)
        for _ in range(3):  # it left; someone keeps walking across where it stood
            self.scan([], gone); self.det.people = [(150, 120, 60, 120)]
        self.det.people = []
        self.scan([], gone); self.scan([], gone)  # (the people used to reset the count every time)
        self.assertEqual(self.changes[-1][:2], ("left", "Alex's Sierra"))

    def test_daytime_look_is_kept_for_the_morning(self):
        day, night = self.textured(1), self.textured(3, night=True)
        self.scan([]); self.scan([self.BOX], day); self.scan([self.BOX], day)
        self.scan([self.BOX], night)  # seen once in infrared too
        for _ in range(10):
            self.scan([], night)  # the rest of the night: missed, but the spot looks the same
        for _ in range(5):
            self.scan([], day)  # morning: compared with yesterday's daylight look
        self.assertEqual(len(self.changes), 1)

    def test_night_scans_also_look_at_a_contrast_stretched_copy(self):
        det = self.det
        det.detect = lambda frame, min_score=0.45: (
            [Detection("car", 0.9, self.BOX)] if frame.max() > 200 else [])  # only visible once stretched
        dark = self.textured(4, night=True)
        self.scan([], dark); self.scan([], dark); self.scan([], dark)
        self.assertEqual([p.box for p in self.tracker.spots(self.cam.host)], [self.BOX])

    def test_cars_already_parked_at_start_did_not_arrive(self):
        self.scan([self.BOX]); self.scan([self.BOX])
        self.assertEqual(self.changes, [])
        self.assertIsNotNone(self.tracker.where_is(self.sierra))

    def test_unknown_in_the_dark_is_named_later_with_its_arrival_time(self):
        self.scan([])
        self.clf.next = unit(60)  # infrared look it doesn't know yet
        self.scan([self.BOX], NIGHT); self.scan([self.BOX], NIGHT)
        self.assertEqual(self.changes, [])
        self.assertEqual(self.tracker.present()["192.168.0.9"][0].vehicle_id, None)
        self.clf.next = unit(41, SIERRA, 0.008)  # morning: colour again
        self.scan([self.BOX])
        self.assertEqual(self.changes, [])  # one match could be luck: wait for a second
        self.scan([self.BOX])
        self.assertEqual(self.changes, [("arrived", "Alex's Sierra", 1060.0)])

    def test_known_parked_car_files_its_night_photo(self):
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX]); self.scan([self.BOX])  # recognised by day
        self.clf.next = unit(62)  # dusk: infrared look it has never seen
        self.scan([self.BOX], NIGHT)
        night_refs = [s for s in self.store.sightings(labelled=True) if s["night"]]
        self.assertEqual(len(night_refs), 1)
        self.assertEqual(night_refs[0]["vehicle_id"], self.sierra)
        self.assertEqual(self.store.identify(unit(63, unit(62), 0.004), True)[0], self.sierra)  # next night: known

    def test_small_far_vehicles_are_ignored(self):
        self.scan([]); self.scan([(600, 10, 20, 15)]); self.scan([(600, 10, 20, 15)])
        self.assertEqual(self.tracker.present().get("192.168.0.9"), [])

    def test_state_survives_restart(self):
        path = os.path.join(self.dir, "presence.json")
        self.tracker.state_path = path
        self.t = time.time() - 300  # only recent parking is restored
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])
        self.tracker._save()
        again = PresenceTracker(self.store, self.det, self.clf, cameras=lambda: [self.cam],
                                on_change=lambda *a: self.changes.append(a), state_path=path)
        self.assertIsNotNone(again.where_is(self.sierra))

    def test_after_a_long_outage_cars_already_parked_dont_get_home_again(self):
        # (bug hunt 2026-11-13: every saved car was dropped as too old but the camera still counted as set up, so each
        # car in the driveway "got home" at the restart)
        path = os.path.join(self.dir, "presence.json")
        self.tracker.state_path = path
        self.t = time.time() - 3600
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])
        self.tracker._save()
        os.utime(path, (time.time() - 3600, time.time() - 3600))  # Sentinel was off for an hour
        self.changes.clear()
        self.tracker = PresenceTracker(self.store, self.det, self.clf, cameras=lambda: [self.cam],
                                       on_change=lambda kind, cam, v, ts, jpeg: self.changes.append((kind, v.name, ts)),
                                       state_path=path)
        self.t = time.time()
        for _ in range(4):
            self.scan([self.BOX])  # it's still there
        self.assertEqual(self.changes, [])

    def test_a_car_that_left_isnt_kept_by_its_neighbours_box(self):
        # Two cars side by side, boxes overlapping a little (IoU ~0.23). The first one drives off: its spot used to
        # take the neighbour's box as "partly hidden" and never leave (bug hunt 2026-11-13)
        left, right = (100, 100, 200, 150), (225, 100, 200, 150)
        self.scan([]); self.scan([left, right]); self.scan([left, right])
        self.assertEqual(len(self.tracker.spots(self.cam.host)), 2)
        for _ in range(6):
            self.scan([right], frame=self.textured(5))
        self.assertEqual([p.box for p in self.tracker.spots(self.cam.host)], [right])

    def test_a_not_ours_mark_is_kept_past_30_days(self):
        old = time.time() - 40 * 86400
        mine = self.store.add_sighting(old, "cam", "Garage", COLOUR, self.BOX, unit(70, SIERRA, 0.008), None)
        self.store.assign([mine], None, ignore=True)  # the family said "Not ours"
        stale = self.store.add_sighting(old, "cam", "Garage", COLOUR, self.BOX, unit(71, SIERRA, 0.008), None)
        self.store.prune()
        with self.store._connect() as conn:
            ids = {r[0] for r in conn.execute("SELECT id FROM sightings")}
        self.assertIn(mine, ids)
        self.assertNotIn(stale, ids)

    def test_restart_at_night_keeps_a_car_the_detector_misses(self):
        """2026-11-07 01:42: restarted at night, the Jeep at the edge of the view (which the detector misses in
        infrared) 'left' 3 minutes later and 'got home' again: the restored spot had no look to compare with."""
        path = os.path.join(self.dir, "presence.json")
        self.tracker.state_path = path
        self.t = time.time() - 300
        night = self.textured(3, night=True)
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX]); self.scan([self.BOX], night)
        self.tracker._save()
        self.changes.clear()
        self.tracker = PresenceTracker(self.store, self.det, self.clf, cameras=lambda: [self.cam],
                                       on_change=lambda kind, cam, v, ts, jpeg: self.changes.append((kind, v.name, ts)),
                                       state_path=path)
        for _ in range(10):
            self.scan([], night)  # missed every time, but the spot looks the same
        self.assertEqual(self.changes, [])
        gone = self.textured(2, night=True)
        self.scan([], gone); self.scan([], gone); self.scan([], gone)
        self.assertEqual(self.changes[-1][:2], ("left", "Alex's Sierra"))


class TestPresenceFlipFlops(TestPresence):
    """2026-10-25: cars 'got home' and 'left' over and over while parked in the Garage view."""

    def test_doors_open_and_people_loading_dont_make_it_leave(self):
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])
        doors_open = (60, 100, 290, 160)  # box much wider: IoU with the parked box ~0.6 -> 0.3
        for _ in range(4):
            self.scan([doors_open])
        self.det.people = [(150, 120, 40, 100)]  # someone standing in front hides the car completely
        for _ in range(4):
            self.scan([])
        self.det.people = []
        self.scan([self.BOX])
        self.assertEqual([c[0] for c in self.changes], ["arrived"])

    def test_one_lucky_match_doesnt_name_a_car(self):
        self.scan([])
        looks = [unit(70), unit(41, SIERRA, 0.008), unit(71), unit(72)]  # matches the Sierra only once
        for look in looks:
            self.clf.next = look
            self.scan([self.BOX])
        self.assertEqual(self.changes, [])
        self.assertIsNone(self.tracker.present()["192.168.0.9"][0].vehicle_id)

    def test_same_car_in_two_spots_arrives_and_leaves_once(self):
        other = (400, 100, 200, 150)
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])
        self.scan([self.BOX, other]); self.scan([self.BOX, other]); self.scan([self.BOX, other])
        self.assertEqual([c[0] for c in self.changes], ["arrived"])  # the second spot looks the same: not again
        self.scan([self.BOX]); self.scan([self.BOX]); self.scan([self.BOX])  # that one went
        self.assertEqual([c[0] for c in self.changes], ["arrived"])  # the car is still home
        self.scan([]); self.scan([]); self.scan([])
        self.assertEqual([c[0] for c in self.changes], ["arrived", "left"])

    def test_unsure_photos_arent_filed_under_the_car(self):
        self.scan([]); self.scan([self.BOX]); self.scan([self.BOX])  # the Sierra, recognised
        filed = len([x for x in self.store.sightings(labelled=True) if x["vehicle_id"] == self.sierra])
        self.clf.next = unit(80, SIERRA, 0.05)  # an hour later: only vaguely like it (another car in the spot?)
        self.t += 3600
        self.scan([self.BOX])
        self.assertEqual(len([x for x in self.store.sightings(labelled=True) if x["vehicle_id"] == self.sierra]), filed)


class TestDaylightRecheck(unittest.TestCase):
    """2026-11-03: a grey sedan pulled in before sunrise, was named the blue pickup in infrared, and kept that
    name all morning; then the pickup, parked elsewhere, was named the sedan. A guessed name is checked again
    once paint colours can be seen."""
    BOX = (100, 100, 200, 150)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-recheck-")
        self.store = HouseholdStore(self.dir)
        self.blue = np.zeros((360, 640, 3), np.uint8); self.blue[:] = (200, 70, 20)
        self.red = np.zeros((360, 640, 3), np.uint8); self.red[:] = (20, 40, 200)
        self.shape, self.ir = unit(3), unit(4)  # look-alikes from above by day; only the Sierra known in infrared
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        self.fusion = self.store.save_vehicle("Elizabeth's Fusion", "Elizabeth", [], "sedan")
        for i in range(4):
            self.store.add_sighting(0, "cam", "Garage", self.blue, self.BOX, unit(10 + i, self.shape, 0.01), self.sierra)
            self.store.add_sighting(0, "cam", "Garage", self.red, self.BOX, unit(20 + i, self.shape, 0.01), self.fusion)
            self.store.add_sighting(0, "cam", "Garage", NIGHT, self.BOX, unit(30 + i, self.ir, 0.01), self.sierra)
        self.det, self.clf = _Det(), _Clf()
        self.changes, self.renames, self.asked = [], [], []
        self.cam = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        self.tracker = PresenceTracker(
            self.store, self.det, self.clf, cameras=lambda: [self.cam],
            on_change=lambda kind, cam, v, ts, jpeg: self.changes.append((kind, v.name)),
            on_unknown=lambda cam, p, frame, sid, scores: self.asked.append(sid),
            on_renamed=lambda cam, p, old, new: self.renames.append((old.name, new.name if new else None)))
        self.t = 1000.0

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def scan(self, frame, look, boxes=None):
        self.det.boxes = [self.BOX] if boxes is None else boxes
        self.clf.next = look
        self.tracker.scan(self.cam, frame, self.t)
        self.t += 60

    def arrive_in_the_dark(self):
        self.scan(NIGHT, unit(50, self.ir, 0.01), boxes=[])
        self.scan(NIGHT, unit(51, self.ir, 0.01)); self.scan(NIGHT, unit(52, self.ir, 0.01))
        self.assertEqual(self.changes, [("arrived", "Alex's Sierra")])  # infrared: the best guess
        return self.tracker.present()["192.168.0.9"][0]

    def test_daylight_puts_a_wrong_name_right(self):
        parked = self.arrive_in_the_dark()
        for i in range(2):
            self.scan(self.red, unit(60 + i, self.shape, 0.01))
        self.assertEqual(self.renames, [])  # one or two doubtful looks aren't enough
        self.scan(self.red, unit(62, self.shape, 0.01))
        self.assertEqual(self.renames, [("Alex's Sierra", "Elizabeth's Fusion")])
        self.assertEqual(parked.vehicle_id, self.fusion)
        for i in range(3):
            self.scan(self.red, unit(63 + i, self.shape, 0.01), boxes=[])
        self.assertEqual(self.changes[-1], ("left", "Elizabeth's Fusion"))  # "X is leaving" uses the right name

    def test_a_right_name_stands(self):
        parked = self.arrive_in_the_dark()
        for i in range(6):
            self.scan(self.blue, unit(60 + i, self.shape, 0.01))
        self.assertEqual(self.renames, [])
        self.assertEqual(parked.vehicle_id, self.sierra)

    def test_not_that_car_but_whose_then_asks(self):
        parked = self.arrive_in_the_dark()
        for i in range(10):
            self.scan(self.red, unit(70 + i))  # red paint, but a shape it doesn't know
        self.assertEqual(self.renames, [("Alex's Sierra", None)])
        self.assertIsNone(parked.vehicle_id)
        self.assertEqual(len(self.asked), 1)  # "Whose car is this?"
        self.scan(self.red, unit(80, self.shape, 0.01)); self.scan(self.red, unit(81, self.shape, 0.01))
        self.assertEqual(parked.vehicle_id, self.fusion)  # named by daylight, never the ruled-out Sierra
        self.assertEqual(self.changes[-1], ("arrived", "Elizabeth's Fusion"))

    def test_a_name_the_family_gave_isnt_overruled(self):
        parked = self.arrive_in_the_dark()
        self.tracker.set_identity(parked, self.sierra)
        for i in range(5):
            self.scan(self.red, unit(60 + i, self.shape, 0.01))
        self.assertEqual(self.renames, [])
        self.assertEqual(parked.vehicle_id, self.sierra)

    def test_two_swapped_guesses_are_both_put_right(self):
        other = (400, 100, 200, 150)
        self.arrive_in_the_dark()  # the red Fusion, on BOX, named as the Sierra
        frame = self.red.copy(); frame[:, 380:] = self.blue[:, 380:]  # by day; the blue Sierra on the other spot
        tracker = self.tracker
        tracker.scan(self.cam, frame, self.t)  # (no boxes change yet: just daylight)
        for i in range(3):  # the Sierra pulls in; "the Sierra" is taken, so it's guessed to be the Fusion
            self.det.boxes = [self.BOX, other]
            self.clf.next = unit(90 + i, self.shape, 0.01)
            self.t += 60
            tracker.scan(self.cam, frame, self.t)
        for i in range(8):
            self.det.boxes = [self.BOX, other]
            self.clf.next = unit(100 + i, self.shape, 0.01)
            self.t += 60
            tracker.scan(self.cam, frame, self.t)
        spots = {p.box: p.vehicle_id for p in tracker.present()["192.168.0.9"]}
        self.assertEqual(spots, {self.BOX: self.fusion, other: self.sierra})
        self.assertEqual(self.asked, [])  # sorted out without bothering anyone

    def test_the_got_home_record_is_corrected(self):
        from sentinel.recordings.store import RecordingStore
        store = RecordingStore(os.path.join(self.dir, "rec"))
        store.add_event(500.0, "cam", "Garage", "household", "🏠 Alex's Sierra got home (Garage).",
                        label="arrived", vehicle_type=str(self.sierra))
        store.relabel_household_event(self.sierra, 500.0, self.fusion, "🏠 Elizabeth's Fusion got home (Garage).")
        self.assertIsNone(store.last_household_event(self.sierra, "arrived"))
        self.assertEqual(store.last_household_event(self.fusion, "arrived")["description"],
                         "🏠 Elizabeth's Fusion got home (Garage).")
        store.relabel_household_event(self.fusion, 500.0, None, "")
        self.assertEqual(store.event_count(), 0)


class TestFingerprintModel(unittest.TestCase):
    """2026-11-03: DINOv2 fingerprints replace CLIP's for telling the family's cars apart; the saved photos
    are redone from their crops, keeping the family's labels and CLIP's embedding (for the body type)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-fp-")
        self.store = HouseholdStore(self.dir)
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        self.blue = np.zeros((360, 640, 3), np.uint8); self.blue[:] = (200, 70, 20)
        self.red = np.zeros((360, 640, 3), np.uint8); self.red[:] = (20, 40, 200)
        self.ids = [self.store.add_sighting(0, "cam", "Garage", self.blue, (10, 10, 100, 80), unit(10 + i, SIERRA, 0.008),
                                            self.sierra) for i in range(3)]
        self.stranger = self.store.add_sighting(0, "cam", "Garage", self.red, (10, 10, 100, 80), unit(30))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    @staticmethod
    def fake_dino(crop):
        """384 numbers from the crop's colour: blue crops alike, red ones different."""
        v = np.random.default_rng(int(crop.mean(axis=(0, 1)).argmax())).normal(size=384)
        return (v / np.linalg.norm(v)).astype(np.float32)

    def test_saved_photos_are_redone_and_keep_their_labels(self):
        self.assertEqual(self.store.use_fingerprint("dinov2", self.fake_dino), 4)
        rows = {r["id"]: r for r in self.store.sightings(limit=10)}
        self.assertEqual({len(r["embedding"]) for r in rows.values()}, {384})
        self.assertEqual([rows[i]["vehicle_id"] for i in self.ids], [self.sierra] * 3)
        self.assertGreater(float(rows[self.ids[0]]["clip"] @ SIERRA), 0.95)  # CLIP kept for the body type
        self.assertEqual(self.store.bars.match, 0.84)
        look = self.store.look(self.blue, (10, 10, 100, 80))
        self.assertEqual(self.store.identify(look, False)[0], self.sierra)
        self.assertIsNone(self.store.identify(self.store.look(self.red, (10, 10, 100, 80)), False)[0])
        self.assertEqual(self.store.use_fingerprint("dinov2", self.fake_dino), 0)  # next start: nothing to redo

    def test_new_photos_keep_both(self):
        self.store.use_fingerprint("dinov2", self.fake_dino)
        sid = self.store.add_sighting(0, "cam", "Garage", self.blue, (10, 10, 100, 80),
                                      self.store.look(self.blue, (10, 10, 100, 80)), clip=unit(40))
        row = next(r for r in self.store.sightings(limit=10) if r["id"] == sid)
        self.assertEqual((len(row["embedding"]), len(row["clip"])), (384, 512))

    def test_nothing_is_named_while_photos_are_redone(self):
        self.store.ready = False
        self.assertEqual(self.store.identify(unit(41, SIERRA, 0.008), False), (None, 0.0))
        self.assertIsNone(self.store.confident(unit(41, SIERRA, 0.008), False))

    def test_parked_cars_are_fingerprinted_with_the_new_model(self):
        self.store.use_fingerprint("dinov2", self.fake_dino)
        det, clf = _Det(), _Clf()
        clf.next = unit(50)  # CLIP: only for the body type now
        changes = []
        tracker = PresenceTracker(self.store, det, clf, cameras=lambda: [],
                                  on_change=lambda kind, cam, v, ts, jpeg: changes.append((kind, v.name)))
        cam = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        box = (100, 100, 200, 150)
        for t, boxes in ((0, []), (60, [box]), (120, [box])):
            det.boxes = boxes
            tracker.scan(cam, self.blue, 1000.0 + t)
        self.assertEqual(changes, [("arrived", "Alex's Sierra")])


VEHICLES = [Vehicle(1, "Elizabeth's Fusion", "Elizabeth", ["Lizzy"], "sedan"),
            Vehicle(2, "Ben's Jeep", "Ben", [], "suv"),
            Vehicle(3, "Katherine's Edge", "Katherine", ["Kate"], "suv"),
            Vehicle(4, "Alex's Sierra", "Alex", [], "pickup"),
            Vehicle(5, "the blue Civic", "", [], "sedan")]


class TestHouseholdQuestions(unittest.TestCase):
    def q(self, text):
        return household_question(text, VEHICLES)

    def test_understands(self):
        self.assertEqual(self.q("When did Elizabeth get home?"), HouseholdQuestion("arrived", [1]))
        self.assertEqual(self.q("what time did lizzy get back"), HouseholdQuestion("arrived", [1]))
        self.assertEqual(self.q("When did Ben leave?"), HouseholdQuestion("left", [2]))
        self.assertEqual(self.q("did kate leave yet"), HouseholdQuestion("left", [3]))
        self.assertEqual(self.q("Is Kate home?"), HouseholdQuestion("present", [3]))
        self.assertEqual(self.q("is katherine here"), HouseholdQuestion("present", [3]))
        self.assertEqual(self.q("where is the blue civic"), HouseholdQuestion("present", [5]))
        self.assertEqual(self.q("is Alex's truck home?"), HouseholdQuestion("present", [4]))
        self.assertEqual(self.q("when did elizabeth or ben get home?"), HouseholdQuestion("arrived", [1, 2]))
        for text in ("What cars are in the driveway?", "which vehicles are home", "who's home?", "Who is home",
                     "is anyone home?"):
            self.assertEqual(self.q(text), HouseholdQuestion("list"), text)

    def test_leaves_other_messages(self):
        for text in ("did anyone come by?", "videos today", "status", "any deliveries today?", "lucky day"):
            self.assertIsNone(self.q(text), text)
        self.assertEqual(mentioned_vehicles("I love benches", VEHICLES), [])

    def test_answers(self):
        now = time.mktime((2026, 10, 21, 20, 0, 0, 0, 0, -1))
        at = lambda h, m=0: time.mktime((2026, 10, 21, h, m, 0, 0, 0, -1))  # noqa: E731
        statuses = {
            1: VehicleStatus("Elizabeth's Fusion", True, "Garage", at(17, 42), at(17, 42), at(7, 8)),
            2: VehicleStatus("Ben's Jeep", False, None, None, at(12, 0), at(18, 5)),
            3: VehicleStatus("Katherine's Edge", True, "Garage", None, None, None),
        }
        self.assertEqual(answer_household(HouseholdQuestion("arrived", [1]), statuses, [], now),
                         "Elizabeth's Fusion got home today at 5:42pm and is still here.")
        self.assertEqual(answer_household(HouseholdQuestion("arrived", [2]), statuses, [], now),
                         "Ben's Jeep got home today at 12:00pm, then left again today at 6:05pm.")
        self.assertIn("already parked when I started", answer_household(HouseholdQuestion("arrived", [3]), statuses, [], now))
        self.assertEqual(answer_household(HouseholdQuestion("left", [2]), statuses, [], now),
                         "Ben's Jeep left today at 6:05pm.")
        self.assertEqual(answer_household(HouseholdQuestion("present", [2]), statuses, [], now),
                         "No — Ben's Jeep isn't here; it left today at 6:05pm.")
        listing = answer_household(HouseholdQuestion("list"), statuses, ["Front Door"], now)
        self.assertIn("Home now: Elizabeth's Fusion (since today at 5:42pm), Katherine's Edge.", listing)
        self.assertIn("Away: Ben's Jeep (left today at 6:05pm).", listing)
        self.assertIn("Also 1 car I don't recognise (Front Door).", listing)
        self.assertIn("Vehicles page", answer_household(HouseholdQuestion("list"), {}, [], now))


class TestEngineHousehold(unittest.TestCase):
    def setUp(self):
        from sentinel.engine import Engine
        from sentinel.settings.manager import SettingsManager

        self.dir = tempfile.mkdtemp(prefix="sentinel-hhe-")
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)
        sm = SettingsManager(settings_file=os.path.join(self.dir, "settings.json"))
        self.engine = Engine(sm)

    def tearDown(self):
        os.chdir(self.old_cwd)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_save_validates(self):
        e = self.engine
        self.assertFalse(e.cars.save({"name": ""})[0])
        self.assertFalse(e.cars.save({"name": "<script>"})[0])
        self.assertFalse(e.cars.save({"name": "Ok", "kind": "tank"})[0])
        ok, vid = e.cars.save({"name": "Alex's Sierra", "owner": "Alex", "aliases": "Al, ", "kind": "pickup"})
        self.assertTrue(ok)
        v = e.household.vehicle(int(vid))
        self.assertEqual((v.name, v.owner, v.aliases, v.kind), ("Alex's Sierra", "Alex", ["Al"], "pickup"))
        self.assertFalse(e.cars.assign({"ids": "1", "vehicle": int(vid)})[0])
        self.assertFalse(e.cars.assign({"ids": [1], "vehicle": 999})[0])
        view = e.cars.view()
        self.assertEqual(view["vehicles"][0]["name"], "Alex's Sierra")
        self.assertTrue(e.cars.delete(int(vid))[0])
        self.assertEqual(e.cars.view()["vehicles"], [])


if __name__ == "__main__":
    unittest.main()



class TestFamilyCarIsNotADelivery(unittest.TestCase):
    def test_known_car_overrides_delivery_guess(self):
        from sentinel.engine.objects import Track
        from sentinel.detection.vehicle_type import VehicleType
        from sentinel.engine.camera import CameraPipeline

        d = tempfile.mkdtemp(prefix="sentinel-fam-")
        self.addCleanup(shutil.rmtree, d, True)
        store = HouseholdStore(d)
        truck = store.save_vehicle("Alex's Truck", "Alex", [], "pickup")
        for i in range(3):
            store.add_sighting(0, "cam", "Garage", COLOUR, (10, 10, 100, 80), unit(10 + i, SIERRA, 0.008), truck)
        clf = types.SimpleNamespace(embed=lambda crop: unit(55, SIERRA, 0.008),
                                    classify=lambda f, b, e=None: VehicleType("amazon", "Amazon van", True, 0.61, {}))
        pipe = CameraPipeline.__new__(CameraPipeline)
        pipe._detections = types.SimpleNamespace(household=store)
        pipe.detector = types.SimpleNamespace(recording=False)
        pipe._clip_labels, pipe.display_name = set(), "Garage"
        t = Track(1, "car", "vehicle", 0, 0, [(0, (10, 10, 100, 80))], 0.8, 2)
        t.see(COLOUR, (10, 10, 100, 80), 0)
        pipe._check_vehicle_type(clf, t)
        self.assertEqual(t.known_vehicle.name, "Alex's Truck")
        self.assertIsNone(t.vehicle_type)  # not "An Amazon van"

class TestAskWhoseCar(unittest.TestCase):
    BOX = (100, 100, 200, 150)

    def setUp(self):
        from sentinel.engine import Engine
        from sentinel.settings.manager import SettingsManager

        self.dir = tempfile.mkdtemp(prefix="sentinel-ask-")
        self.old_cwd = os.getcwd()
        os.chdir(self.dir)
        sm = SettingsManager(settings_file=os.path.join(self.dir, "settings.json"))
        sm.settings.update({"household_ask_start_hour": 0, "household_ask_end_hour": 24})
        self.engine = Engine(sm)
        e = self.engine
        self.sierra = e.household.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        self.fusion = e.household.save_vehicle("Elizabeth's Fusion", "Elizabeth", [], "sedan")
        for i in range(3):
            e.household.add_sighting(0, "cam", "Garage", COLOUR, self.BOX, unit(10 + i, SIERRA, 0.008), self.sierra)
            e.household.add_sighting(0, "cam", "Garage", COLOUR, self.BOX, unit(20 + i, FUSION, 0.008), self.fusion)
        self.sent, self.edits, self.toasts = [], [], []
        tg = e.telegram
        tg.enabled, tg.bot_token, tg.chat_ids = True, "123:abc", ["111"]
        tg.send_photo_with_buttons = lambda chat, jpeg, caption, rows: (self.sent.append((chat, caption, rows)), 42)[1]
        tg.edit_caption = lambda chat, mid, caption: self.edits.append((chat, mid, caption))
        tg.answer_button = lambda cb, text="": self.toasts.append(text)
        self.det, self.clf = _Det(), _Clf()
        self.changes = []
        self.cam = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        e.presence = PresenceTracker(e.household, self.det, self.clf, cameras=lambda: [self.cam],
                                     on_change=lambda kind, cam, v, ts, jpeg: self.changes.append((kind, v.name)),
                                     on_unknown=e.cars.ask_whose_car)
        self.t = time.time() - 600

    def tearDown(self):
        os.chdir(self.old_cwd)
        shutil.rmtree(self.dir, ignore_errors=True)

    def scan(self, boxes, frame=COLOUR):
        self.det.boxes = boxes
        self.engine.presence.scan(self.cam, frame, self.t)
        self.t += 60

    def park_stranger(self, look=unit(90, (SIERRA + FUSION * 1.4) / np.linalg.norm(SIERRA + FUSION * 1.4), 0.002), frame=COLOUR):
        self.clf.next = look
        self.scan([])
        for _ in range(4):
            self.scan([self.BOX], frame)

    def test_asks_once_with_likeliest_first(self):
        self.park_stranger()
        self.assertEqual(len(self.sent), 1)
        chat, caption, rows = self.sent[0]
        self.assertIn("Whose car is this?", caption)
        self.assertEqual(rows[0][0][0], "Elizabeth's Fusion")  # closer look than the Sierra
        self.assertEqual([b[0] for b in rows[-1]], ["Not ours", "Skip"])
        self.scan([self.BOX]); self.scan([self.BOX])
        self.assertEqual(len(self.sent), 1)  # never twice for the same parked car

    def test_answer_names_it_and_records_the_arrival(self):
        self.park_stranger()
        data = self.sent[0][2][0][0][1]  # first button: Elizabeth's Fusion
        self.engine.handle_button("111", 42, data, "cb1")
        self.assertEqual(self.toasts, ["Thanks!"])
        self.assertIn("That's Elizabeth's Fusion", self.edits[0][2])
        self.scan([self.BOX])
        self.assertEqual(self.changes, [("arrived", "Elizabeth's Fusion")])
        self.assertEqual(self.engine.presence.where_is(self.fusion)[0], "192.168.0.9")
        sid = int(data.split(":")[1])
        self.assertEqual({s["id"]: s["vehicle_id"] for s in self.engine.household.sightings(labelled=True)}[sid], self.fusion)

    def test_not_ours_stops_questions_and_hides_it(self):
        self.park_stranger()
        sid = int(self.sent[0][2][-1][0][1].split(":")[1])
        self.engine.handle_button("111", 42, f"hh:{sid}:x", "cb2")
        self.assertIn("not one of ours", self.edits[0][2])
        self.assertNotIn(sid, [s["id"] for s in self.engine.household.sightings()])
        self.assertTrue(self.engine.presence.present()["192.168.0.9"][0].ignored)

    def test_limits(self):
        self.engine.settings["household_ask_per_day"] = 0
        self.park_stranger()
        self.assertEqual(self.sent, [])
        self.engine.settings["household_ask_per_day"] = 3
        self.engine.presence.parked.clear()
        self.park_stranger(frame=NIGHT)
        self.assertEqual(self.sent, [])  # not at night: the photo wouldn't help anyone
        self.engine.presence.parked.clear()
        self.clf.next = unit(91, SIERRA, 0.004)
        self.scan([]); [self.scan([self.BOX]) for _ in range(4)]
        self.assertEqual(self.sent, [])  # recognised: nothing to ask

    def test_stale_or_foreign_buttons(self):
        self.engine.handle_button("111", 7, "hh:99999:s", "cb3")
        self.assertEqual(self.toasts, ["Skipped"])
        self.engine.handle_button("111", 7, "rm -rf", "cb4")
        self.assertEqual(self.toasts[-1], "")


class TestVoteNamesBeforeAsking(TestAskWhoseCar):
    """By daylight the AIs' vote gets the first say; the family is asked only when it isn't sure."""

    def setUp(self):
        super().setUp()
        self.jobs = []
        self.engine.presence.voter = types.SimpleNamespace(names=lambda: True,
                                                           submit=lambda job: (self.jobs.append(job), True)[1])

    def naming_job(self):
        jobs = [j for j in self.jobs if j.get("on_result")]
        self.assertEqual(len(jobs), 1)
        return jobs[0]

    def test_vote_names_it_and_nobody_is_asked(self):
        self.park_stranger()
        self.assertEqual(self.sent, [])  # waiting for the vote
        job = self.naming_job()
        self.assertFalse(job["night"])
        job["on_result"](self.fusion)
        self.scan([self.BOX])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.changes, [("arrived", "Elizabeth's Fusion")])
        parked = self.engine.presence.present()["192.168.0.9"][0]
        self.assertTrue(parked.unchecked)  # still a guess: daylight colour checks can drop it
        self.scan([self.BOX])
        self.assertEqual(len([j for j in self.jobs if j.get("on_result")]), 1)  # one naming vote per parking

    def test_not_sure_or_none_of_ours_asks(self):
        for outcome in (None, 0):
            self.engine.presence.parked.clear()
            self.sent.clear(); self.jobs.clear()
            self.park_stranger()
            self.naming_job()["on_result"](outcome)
            self.scan([self.BOX])
            self.assertEqual(len(self.sent), 1)
            self.assertIn("Whose car is this?", self.sent[0][1])

    def test_a_car_already_parked_elsewhere_isnt_taken(self):
        self.park_stranger()
        other = types.SimpleNamespace(vehicle_id=self.fusion, confirmed=True, missed=0)
        self.engine.presence.parked["other-cam"] = [other]
        self.naming_job()["on_result"](self.fusion)
        self.scan([self.BOX])
        self.assertEqual(len(self.sent), 1)

    def test_no_answer_in_time_asks(self):
        self.park_stranger()
        self.naming_job()
        for _ in range(16):
            self.scan([self.BOX])
        self.assertEqual(len(self.sent), 1)

    def test_switched_off_or_full_asks_straight_away(self):
        self.engine.presence.voter = types.SimpleNamespace(names=lambda: False, submit=lambda job: True)
        self.park_stranger()
        self.assertEqual(len(self.sent), 1)
        self.engine.presence.parked.clear()
        self.sent.clear()
        self.engine.presence.voter = types.SimpleNamespace(names=lambda: True, submit=lambda job: False)
        self.park_stranger()
        self.scan([self.BOX])
        self.assertEqual(len(self.sent), 1)

    test_asks_once_with_likeliest_first = None
    test_answer_names_it_and_records_the_arrival = None
    test_not_ours_stops_questions_and_hides_it = None
    test_limits = None
    test_stale_or_foreign_buttons = None


class TestAskSkipsCutOffCars(TestAskWhoseCar):
    BOX = (0, 100, 200, 150)  # touching the left edge of the picture

    def test_asks_once_with_likeliest_first(self):
        self.park_stranger()
        self.assertEqual(self.sent, [])

    test_answer_names_it_and_records_the_arrival = None
    test_not_ours_stops_questions_and_hides_it = None
    test_limits = None
    test_stale_or_foreign_buttons = None


class TestWrongCarButton(TestAskWhoseCar):
    """A car alert carries a button; the family says whose car it really was."""

    def alert(self, named=None):
        from sentinel.engine.objects import ObjectEvent, Track
        track = Track(1, "car", "vehicle", 0, 0, [(0, self.BOX)], 0.9, 3, best_frame=COLOUR, best_box=self.BOX)
        track.see(COLOUR, self.BOX)
        track.known_vehicle = self.engine.household.vehicle(named) if named else None
        event = ObjectEvent("192.168.0.9", "Garage", track, None, "🛻 Alex's Sierra is leaving the Garage.", COLOUR, time.time())
        pipeline = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        return self.engine.cars.fix_button(pipeline, event)

    def setUp(self):
        super().setUp()
        self.clf.next = unit(95, FUSION, 0.004)
        self.engine.detection_worker = types.SimpleNamespace(vehicle_classifier=self.clf)
        self.buttons = []
        self.engine.telegram.edit_buttons = lambda chat, mid, rows: self.buttons.append(rows)

    def test_correct_the_name(self):
        rows = self.alert(named=self.sierra)
        self.assertEqual(rows[0][0][0], "✏️ Wrong car?")
        self.engine.handle_button("111", 42, rows[0][0][1], "cb1")
        choices = self.buttons[-1]
        self.assertEqual([b[0] for b in choices[0]], ["Elizabeth's Fusion"])  # the car it was called isn't offered
        self.assertEqual([b[0] for b in choices[-1]], ["Not ours", "Cancel"])
        self.engine.handle_button("111", 42, choices[0][0][1], "cb2")
        self.assertEqual(self.toasts[-1], "Thanks!")
        self.assertIn("Corrected: that was Elizabeth's Fusion", self.edits[-1][2])
        self.assertTrue(self.edits[-1][2].startswith("🛻 Alex's Sierra is leaving"))  # the alert itself is kept
        filed = [s for s in self.engine.household.sightings(labelled=True) if s["auto"] == 0 and s["ts"] > 0]
        self.assertEqual([s["vehicle_id"] for s in filed], [self.fusion])
        self.engine.handle_button("111", 42, choices[0][0][1], "cb3")  # tapped twice
        self.assertEqual(self.toasts[-1], "That alert is too old to correct")

    def test_not_ours_and_cancel(self):
        rows = self.alert()
        self.assertEqual(rows[0][0][0], "🚗 Whose car is this?")
        data = rows[0][0][1]
        self.engine.handle_button("111", 42, data + ":c", "cb1")
        self.assertEqual(self.buttons[-1], rows)  # back to the single button
        self.engine.handle_button("111", 42, data + ":x", "cb2")
        self.assertIn("not one of ours", self.edits[-1][2])
        self.assertEqual(len(self.engine.household.ignored_embeddings()), 1)  # a "not ours" reference now

    def test_unnamed_alert_put_right_when_the_car_parks(self):
        rows = [[("🎬 Video", "vid:5")] + self.alert()[0]]
        sent = self.engine.cars.on_alert_sent(rows)
        sent("111", 77)
        pipeline = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        fusion = self.engine.household.vehicle(self.fusion)
        self.engine.cars.on_change("arrived", pipeline, fusion, time.time() + 90, None)
        self.assertEqual(self.edits[-1][:2], ("111", 77))
        self.assertIn("That was Elizabeth's Fusion", self.edits[-1][2])
        self.assertEqual(self.buttons[-1], [[("🎬 Video", "vid:5"), ("✏️ Wrong car?", rows[0][1][1])]])
        filed = [s for s in self.engine.household.sightings(labelled=True) if s["ts"] > 0]
        self.assertEqual([(s["vehicle_id"], s["auto"]) for s in filed], [(self.fusion, 1)])  # its photo: a reference
        # "Wrong car?" afterwards moves that same photo, it doesn't add another
        self.engine.handle_button("111", 77, rows[0][1][1], "cb1")
        self.engine.handle_button("111", 77, self.buttons[-1][0][0][1], "cb2")  # the Sierra
        filed = [s for s in self.engine.household.sightings(labelled=True) if s["ts"] > 0]
        self.assertEqual([(s["vehicle_id"], s["auto"]) for s in filed], [(self.sierra, 0)])

    def test_alert_left_alone_when_unsure(self):
        pipeline = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        fusion = self.engine.household.vehicle(self.fusion)
        self.engine.cars.on_alert_sent(self.alert())("111", 77)
        self.engine.cars.on_change("arrived", pipeline, fusion, time.time() + 20 * 60, None)  # long after
        self.engine.cars.on_alert_sent(self.alert())("111", 78)  # two unnamed cars about then
        self.engine.cars.on_change("arrived", pipeline, fusion, time.time() + 60, None)
        self.engine.cars.on_change("arrived", types.SimpleNamespace(host="other", display_name="Yard"), fusion,
                                   time.time(), None)  # another camera
        self.assertEqual(self.edits, [])
        self.clf.next = unit(96, SIERRA, 0.004)  # the photo looks like another of the family's cars
        self.engine.cars._fixes.clear()
        self.engine.cars.on_alert_sent(self.alert())("111", 79)
        self.engine.cars.on_change("left", pipeline, fusion, time.time() - 30, None)
        self.assertIn("That was Elizabeth's Fusion", self.edits[-1][2])  # the alert is put right ...
        self.assertEqual([s for s in self.engine.household.sightings(labelled=True) if s["ts"] > 0], [])  # ... unfiled

    def test_no_button_without_family_cars_or_for_bicycles(self):
        from sentinel.engine.objects import ObjectEvent, Track
        bike = Track(2, "bicycle", "vehicle", 0, 0, [(0, self.BOX)], 0.9, 3, best_frame=COLOUR, best_box=self.BOX)
        event = ObjectEvent("192.168.0.9", "Garage", bike, None, "🚲 Someone on a bicycle", COLOUR, time.time())
        self.assertIsNone(self.engine.cars.fix_button(types.SimpleNamespace(host="h", display_name="G"), event))

    def test_ask_limit_survives_a_restart(self):
        from sentinel.engine import Engine
        self.engine.settings["household_ask_per_day"] = 1
        self.park_stranger()
        self.assertEqual(len(self.sent), 1)
        again = Engine(self.engine.settings_manager)
        self.assertEqual(again.cars._ask_days, self.engine.cars._ask_days)

    test_asks_once_with_likeliest_first = None
    test_answer_names_it_and_records_the_arrival = None
    test_not_ours_stops_questions_and_hides_it = None
    test_limits = None
    test_stale_or_foreign_buttons = None

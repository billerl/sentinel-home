"""Tests for the AIs' vote on whose car is parked (car_vote.py) and the tracker handing photos to it."""

import _test_env  # noqa: F401  (isolates the event log)

import json
import os
import shutil
import tempfile
import time
import types
import unittest

import numpy as np

from sentinel.engine import car_vote as cv
from sentinel.engine.car_vote import NONE, CarVote, tally
from sentinel.engine.household import HouseholdStore, PresenceTracker
from test_household import COLOUR, NIGHT, SIERRA, _Clf, _Det, unit


class FakeOllama:
    """Answers /api/tags and /api/chat; ``picks`` maps model -> the letter it answers."""

    def __init__(self, picks, models=("qwen3.5:4b", "gemma3:4b")):
        self.picks, self.models, self.asked = picks, models, []

    def __call__(self, url, body=None, timeout=10):
        if url.endswith("/api/tags"):
            return json.dumps({"models": [{"name": m} for m in self.models]}).encode()
        req = json.loads(body)
        self.asked.append(req)
        answer = {"type": "pickup", "colour": "blue", "make": "GMC", "family_car": self.picks[req["model"]]}
        return json.dumps({"message": {"content": json.dumps(answer)}}).encode()


class TestTally(unittest.TestCase):
    def test_two_of_three(self):
        self.assertEqual(tally([1, 1, 2]), 1)
        self.assertEqual(tally([2, 1, 1]), 1)
        self.assertEqual(tally([NONE, 3, NONE]), NONE)  # two say "none of ours"

    def test_all_different_is_not_sure(self):
        self.assertIsNone(tally([1, 2, 3]))
        self.assertIsNone(tally([None, None, 1]))
        self.assertIsNone(tally([]))


class TestCarVote(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-vote-")
        self.store = HouseholdStore(self.dir)
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        self.fusion = self.store.save_vehicle("Kate's Fusion", "Kate", [], "sedan")
        self.store.save_vehicle("Ben's bike", "Ben", [], "motorcycle")  # no looks: not offered to the AIs
        self.store.set_looks(self.sierra, "red Toyota Tacoma pickup")
        self.store.set_looks(self.fusion, " white Subaru Outback wagon ")
        self.job = {"ts": 1000.0, "camera": "Garage", "parking": "cam@1000", "night": False, "jpeg": b"\xff\xd8x",
                    "tracker": None}

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def voter(self, picks):
        fake = FakeOllama(picks)
        return CarVote({}, self.store, self.dir, fetch=fake), fake

    def test_cars_listed_with_none_last(self):
        voter, _ = self.voter({})
        self.assertEqual(voter.cars(), [("A", "red Toyota Tacoma pickup", self.sierra),
                                        ("B", "white Subaru Outback wagon", self.fusion), ("C", "none of these", NONE)])
        text = cv.prompt([(c[0], c[1]) for c in voter.cars()], night=True)
        self.assertIn("A: red Toyota Tacoma pickup", text)
        self.assertIn("or C if none fits", text)
        self.assertIn("infrared", text)
        self.assertIn("middle of the photo", text)

    def test_agreement_skips_the_second_ai(self):
        voter, fake = self.voter({"qwen3.5:4b": "A", "gemma3:4b": "B"})
        result = voter.vote({**self.job, "fingerprint": {self.sierra: 0.91, self.fusion: 0.84}})
        self.assertEqual(result["result"], self.sierra)
        self.assertIsNone(result["second"])
        self.assertEqual([r["model"] for r in fake.asked], ["qwen3.5:4b"])
        self.assertFalse(fake.asked[0]["think"])
        self.assertEqual(fake.asked[0]["format"]["properties"]["family_car"]["enum"], ["A", "B", "C"])

    def test_disagreement_asks_the_tie_breaker(self):
        voter, fake = self.voter({"qwen3.5:4b": "B", "gemma3:4b": "B"})
        result = voter.vote({**self.job, "fingerprint": {self.sierra: 0.91, self.fusion: 0.84}})
        self.assertEqual(result["result"], self.fusion)  # the two AIs outvote the fingerprints
        self.assertEqual([r["model"] for r in fake.asked], ["qwen3.5:4b", "gemma3:4b"])

    def test_three_different_answers_are_not_sure(self):
        voter, _ = self.voter({"qwen3.5:4b": "B", "gemma3:4b": "C"})
        result = voter.vote({**self.job, "fingerprint": {self.sierra: 0.91}})
        self.assertIsNone(result["result"])

    def test_no_fingerprints_yet(self):
        voter, fake = self.voter({"qwen3.5:4b": "A", "gemma3:4b": "A"})
        result = voter.vote({**self.job, "fingerprint": {}})
        self.assertEqual(result["result"], self.sierra)
        self.assertEqual(len(fake.asked), 2)

    def test_record_writes_a_line_and_the_photo(self):
        voter, _ = self.voter({"qwen3.5:4b": "A", "gemma3:4b": "A"})
        job = {**self.job, "fingerprint": {self.sierra: 0.912345}}
        voter.record(job, voter.vote(job))
        line = voter.recent()[0]
        self.assertEqual(line["result"], self.sierra)
        self.assertEqual(line["fingerprint_scores"], {str(self.sierra): 0.912})
        self.assertTrue(os.path.exists(os.path.join(voter.photos, line["photo"])))

    def test_skips_without_the_models(self):
        fake = FakeOllama({}, models=("gemma3:4b",))
        voter = CarVote({}, self.store, self.dir, fetch=fake)
        self.assertFalse(voter.ready())

    def test_switched_off_or_full_queue(self):
        voter = CarVote({"car_vote_enabled": False}, self.store, self.dir, fetch=FakeOllama({}))
        self.assertFalse(voter.submit(dict(self.job)))
        voter = CarVote({}, self.store, self.dir, fetch=FakeOllama({}))
        for _ in range(cv.QUEUE_MAX):
            self.assertTrue(voter.submit(dict(self.job)))
        self.assertFalse(voter.submit(dict(self.job)))

    def test_a_car_waiting_to_be_named_goes_first_and_hears_back(self):
        self.assertTrue(CarVote({}, self.store, self.dir).names())
        self.assertFalse(CarVote({"car_vote_names": False}, self.store, self.dir).names())
        self.assertFalse(CarVote({"car_vote_enabled": False}, self.store, self.dir).names())
        voter, _ = self.voter({"qwen3.5:4b": "B", "gemma3:4b": "B"})
        heard = []
        voter.submit({**self.job, "fingerprint": {self.sierra: 0.8}})
        voter.submit({**self.job, "fingerprint": {self.sierra: 0.8}, "on_result": heard.append})
        self.assertIn("on_result", voter._queue[0])  # ahead of the photo that's only logged
        voter.start()
        try:
            for _ in range(100):
                if heard:
                    break
                time.sleep(0.05)
        finally:
            voter.stop()
        self.assertEqual(heard, [self.fusion])
        voter.answer({"on_result": heard.append}, None)  # not sure (or the AIs weren't there)
        self.assertEqual(heard, [self.fusion, None])

    def test_looks_survive_a_reopen_and_are_trimmed(self):
        again = HouseholdStore(self.dir)
        self.assertEqual(again.vehicle(self.fusion).looks, "white Subaru Outback wagon")


class TestTrackerHandsPhotosToTheVote(unittest.TestCase):
    BOX = (100, 100, 200, 150)

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="sentinel-vote-tr-")
        self.store = HouseholdStore(self.dir)
        self.sierra = self.store.save_vehicle("Alex's Sierra", "Alex", [], "pickup")
        for i in range(3):
            self.store.add_sighting(0, "cam", "Garage", COLOUR, self.BOX, unit(10 + i, SIERRA, 0.008), self.sierra)
        self.det, self.clf = _Det(), _Clf()
        self.clf.next = unit(40, SIERRA, 0.008)
        self.cam = types.SimpleNamespace(host="192.168.0.9", display_name="Garage")
        self.tracker = PresenceTracker(self.store, self.det, self.clf, cameras=lambda: [self.cam],
                                       on_change=lambda *a: None)
        self.jobs = []
        self.tracker.voter = types.SimpleNamespace(submit=self.jobs.append)
        self.t = 1000.0

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def scan(self, boxes, frame=COLOUR):
        self.det.boxes = boxes
        self.tracker.scan(self.cam, frame, self.t)
        self.t += 60

    def test_once_per_light_after_three_minutes(self):
        self.scan([])
        self.scan([self.BOX]); self.scan([self.BOX])
        self.assertEqual(self.jobs, [])  # parked, but not for long enough yet
        self.scan([self.BOX])
        self.assertEqual(len(self.jobs), 1)
        job = self.jobs[0]
        self.assertEqual((job["camera"], job["night"], job["tracker"]), ("Garage", False, self.sierra))
        self.assertGreater(job["fingerprint"][self.sierra], 0.9)
        self.assertTrue(job["jpeg"].startswith(b"\xff\xd8"))
        self.scan([self.BOX]); self.scan([self.BOX])
        self.assertEqual(len(self.jobs), 1)  # the same parking, the same light: once
        self.scan([self.BOX], frame=NIGHT)
        self.assertEqual(len(self.jobs), 2)  # dusk: once more in infrared
        self.assertTrue(self.jobs[1]["night"])

    def test_without_a_voter_nothing_changes(self):
        self.tracker.voter = None
        for _ in range(5):
            self.scan([self.BOX])
        self.assertEqual(self.jobs, [])


if __name__ == "__main__":
    unittest.main()
